from __future__ import annotations

import json
import math
import os
import sqlite3
from datetime import datetime, timedelta

from ..config import CURRENCIES, PAIRS
from ..db import audit
from ..util import iso, parse_iso, utcnow
from .strength import compute_strength
from .surprise import is_fx_relevant

# ---------------------------------------------------------------------------
# Tunables (override any of them with env DECISION_<KEY>, e.g. DECISION_MIN_SCORE=0.9)
# ---------------------------------------------------------------------------
CFG_DEFAULTS: dict[str, float] = {
    "min_score": 1.25,            # minimum |composite| to consider a trade (validated in backtest lab)
    "min_confidence": 0.60,       # minimum confidence 0..1
    "min_agreement": 0.65,        # agreeing share of evidence weight
    "min_rr": 1.5,                # minimum reward / risk
    "evidence_window_h": 96.0,    # ignore news older than this
    "half_life_swing_h": 36.0,    # evidence decay half-life by horizon
    "half_life_intraday_h": 12.0,
    "half_life_default_h": 24.0,
    "surprise_window_h": 48.0,    # calendar surprises considered as evidence
    "surprise_weight": 0.6,       # weight of a 4-star surprise (scaled by impact/4)
    "strength_weight": 0.25,      # weight of currency-strength z difference
    "sl_sigma": 1.2,              # stop distance in daily sigmas
    "tp_sigma": 2.0,              # target distance in daily sigmas
    "entry_band_sigma": 0.1,      # half-width of entry zone around the quote
    "expiry_h": 96.0,             # signal validity (~3 business days, validated in backtest lab)
    "max_quote_age_min": 45.0,    # reject stale quotes
    "max_active_signals": 3,      # capacity: concurrent active signals
    "max_daily_signals": 6,       # capacity: signals issued in the last 24h
    "event_risk_min": 45.0,       # block new signals right before a 4-star event
    "vol_lookback": 20,           # days of ECB closes for volatility
}

# Normal (prime) spreads observed from the quote feed, plus a buffer.
MAX_SPREAD_PIPS: dict[str, float] = {
    "EUR/USD": 2.0, "GBP/USD": 2.5, "USD/JPY": 2.0, "USD/CHF": 2.5, "AUD/USD": 2.5,
    "NZD/USD": 3.0, "USD/CAD": 2.5, "EUR/GBP": 2.5, "EUR/JPY": 3.0, "GBP/JPY": 4.0,
}

# Used only when the ECB daily series cannot produce a volatility estimate.
FALLBACK_SIGMA_PIPS: dict[str, float] = {
    "EUR/USD": 45, "GBP/USD": 55, "USD/JPY": 50, "USD/CHF": 45, "AUD/USD": 45,
    "NZD/USD": 45, "USD/CAD": 45, "EUR/GBP": 40, "EUR/JPY": 60, "GBP/JPY": 85,
}

REASON_FA: dict[str, str] = {
    "SIGNAL_ISSUED": "سیگنال صادر شد",
    "ACTIVE_SIGNAL": "سیگنال فعال موجود است",
    "NO_EVIDENCE": "شواهد تازه‌ای وجود ندارد",
    "SCORE_BELOW_THRESHOLD": "امتیاز زیر آستانه",
    "CONFLICTING_EVIDENCE": "شواهد متناقض",
    "LOW_CONFIDENCE": "اطمینان کم",
    "EVENT_RISK": "رویداد مهم نزدیک است",
    "MARKET_CLOSED": "بازار تعطیل است",
    "NO_QUOTE": "قیمتی ثبت نشده",
    "STALE_QUOTE": "قیمت قدیمی است",
    "SPREAD_TOO_WIDE": "اسپرد بیش از حد مجاز",
    "MAX_OPEN_SIGNALS": "سقف سیگنال‌های فعال",
    "DAILY_LIMIT": "سقف سیگنال روزانه",
    "RR_TOO_LOW": "نسبت ریسک به ریوارد کم",
}

ACTION_FA: dict[str, str] = {
    "BUY": "خرید", "SELL": "فروش", "HOLD": "نگهداری", "NO_TRADE": "عدم معامله",
}

STATUS_FA: dict[str, str] = {
    "Active": "فعال", "TargetHit": "به هدف رسید", "Stopped": "حد ضرر خورد",
    "Expired": "منقضی شد", "Invalidated": "باطل شد",
}


def get_cfg() -> dict:
    cfg: dict = dict(CFG_DEFAULTS)
    for key, default in CFG_DEFAULTS.items():
        raw = os.getenv("DECISION_" + key.upper())
        if raw is None or not raw.strip():
            continue
        try:
            cfg[key] = int(float(raw)) if isinstance(default, int) else float(raw)
        except ValueError:
            continue
    return cfg


def pip_size(pair: str) -> float:
    return 0.01 if pair.endswith("JPY") else 0.0001


def _round_price(pair: str, value: float) -> float:
    return round(value, 3 if pair.endswith("JPY") else 5)


# ---------------------------------------------------------------------------
# Volatility (daily sigma in price units) from ECB daily reference rates
# ---------------------------------------------------------------------------
def _load_series(conn: sqlite3.Connection, series_id: str, n: int) -> dict[str, float]:
    rows = conn.execute(
        "SELECT obs_date, value FROM macro_observations WHERE series_id = ? AND value IS NOT NULL "
        "ORDER BY obs_date DESC LIMIT ?",
        (series_id, n),
    ).fetchall()
    return {r["obs_date"]: float(r["value"]) for r in rows}


def _pair_closes(conn: sqlite3.Connection, pair: str, n: int) -> list[tuple[str, float]]:
    base, quote = pair.split("/")
    if base == "USD":
        s = _load_series(conn, f"FX_{quote}", n + 1)
        return [(d, 1.0 / v) for d, v in sorted(s.items()) if v > 0]
    if quote == "USD":
        s = _load_series(conn, f"FX_{base}", n + 1)
        return [(d, v) for d, v in sorted(s.items()) if v > 0]
    sb = _load_series(conn, f"FX_{base}", n + 1)
    sq = _load_series(conn, f"FX_{quote}", n + 1)
    dates = sorted(set(sb) & set(sq))[-(n + 1):]
    return [(d, sb[d] / sq[d]) for d in dates if sq[d] > 0]


def pair_daily_sigma(conn: sqlite3.Connection, pair: str, lookback: int = 20) -> float:
    """Stdev of daily log returns over `lookback` days, converted to price units."""
    closes = _pair_closes(conn, pair, lookback)
    rets: list[float] = []
    for (_, p0), (_, p1) in zip(closes, closes[1:]):
        if p0 > 0 and p1 > 0:
            rets.append(math.log(p1 / p0))
    if len(rets) >= 8:
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
        sd = math.sqrt(var)
        if sd > 1e-9:
            return sd * closes[-1][1]
    return FALLBACK_SIGMA_PIPS.get(pair, 45) * pip_size(pair)


# ---------------------------------------------------------------------------
# Evidence gathering
# ---------------------------------------------------------------------------
def _gather_evidence(
    conn: sqlite3.Connection, now: datetime, cfg: dict
) -> tuple[dict[str, list[dict]], dict[str, list[dict]]]:
    news_ev: dict[str, list[dict]] = {c: [] for c in CURRENCIES}
    cal_ev: dict[str, list[dict]] = {c: [] for c in CURRENCIES}

    since = iso(now - timedelta(hours=cfg["evidence_window_h"]))
    rows = conn.execute(
        """
        SELECT a.id AS analysis_id, a.output_json, a.model,
               n.id AS news_id, n.title, n.url, n.source, n.published_at
        FROM analyses a JOIN news_items n ON n.id = a.news_id
        WHERE a.kind = 'llm' AND n.is_duplicate = 0 AND n.published_at >= ?
        ORDER BY n.published_at DESC
        """,
        (since,),
    ).fetchall()
    for r in rows:
        try:
            data = json.loads(r["output_json"] or "{}")
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        curs = data.get("currencies") or []
        if data.get("needs_more_data") and not curs:
            continue
        try:
            pub = parse_iso(r["published_at"])
        except ValueError:
            continue
        age_h = (now - pub).total_seconds() / 3600.0
        if age_h < -1.0:
            continue
        age_h = max(age_h, 0.0)
        contradictions = [str(c)[:200] for c in (data.get("contradictions") or [])][:3]
        for c in curs:
            if not isinstance(c, dict):
                continue
            cur = str(c.get("currency") or "").upper()
            if cur not in CURRENCIES:
                continue
            try:
                direction = int(c.get("direction") or 0)
                conf = float(c.get("confidence") or 0)
            except (TypeError, ValueError):
                continue
            if direction == 0 or conf <= 0:
                continue
            direction = max(-2, min(2, direction))
            conf = max(0.0, min(1.0, conf))
            horizon = str(c.get("horizon") or "none").lower()
            hl = {
                "swing": cfg["half_life_swing_h"],
                "intraday": cfg["half_life_intraday_h"],
            }.get(horizon, cfg["half_life_default_h"])
            decay = 0.5 ** (age_h / hl)
            news_ev[cur].append(
                {
                    "type": "news",
                    "news_id": r["news_id"],
                    "analysis_id": r["analysis_id"],
                    "title": r["title"],
                    "source": r["source"],
                    "url": r["url"],
                    "published_at": r["published_at"],
                    "age_h": round(age_h, 1),
                    "direction": direction,
                    "confidence": round(conf, 2),
                    "horizon": horizon,
                    "channel": c.get("channel") or "other",
                    "reason_fa": str(c.get("reason_fa") or "")[:300],
                    "contradictions": contradictions,
                    "decay": round(decay, 3),
                    "contribution": round(direction * conf * decay, 4),
                }
            )

    cal_since = iso(now - timedelta(hours=cfg["surprise_window_h"]))
    rows = conn.execute(
        """
        SELECT id, country, title, event_time, impact_rank, forecast, actual, surprise_dir
        FROM calendar_events
        WHERE actual IS NOT NULL AND forecast IS NOT NULL AND surprise_dir IN (-1, 1)
          AND event_time >= ? AND event_time <= ? AND impact_rank >= 3
        """,
        (cal_since, iso(now)),
    ).fetchall()
    for r in rows:
        cur = r["country"]
        if cur not in CURRENCIES:
            continue
        if not is_fx_relevant(r["title"]):
            continue
        try:
            et = parse_iso(r["event_time"])
        except ValueError:
            continue
        age_h = max((now - et).total_seconds() / 3600.0, 0.0)
        decay = 0.5 ** (age_h / cfg["half_life_default_h"])
        impact_factor = min(1.0, float(r["impact_rank"]) / 4.0)
        base_w = cfg["surprise_weight"] * impact_factor
        cal_ev[cur].append(
            {
                "type": "calendar",
                "event_id": r["id"],
                "title": r["title"],
                "source": "calendar",
                "url": "",
                "published_at": r["event_time"],
                "age_h": round(age_h, 1),
                "direction": int(r["surprise_dir"]),
                "confidence": round(impact_factor, 2),
                "horizon": "swing",
                "channel": "surprise",
                "reason_fa": f"واقعی {r['actual']} در برابر انتظار {r['forecast']}",
                "contradictions": [],
                "decay": round(decay, 3),
                "contribution": round(int(r["surprise_dir"]) * base_w * decay, 4),
            }
        )
    return news_ev, cal_ev


def _pair_evidence(
    pair: str, news_ev: dict[str, list[dict]], cal_ev: dict[str, list[dict]]
) -> list[dict]:
    base, quote = pair.split("/")
    items: list[dict] = []
    for cur, sign in ((base, 1.0), (quote, -1.0)):
        for it in news_ev[cur] + cal_ev[cur]:
            x = dict(it)
            x["currency"] = cur
            x["pair_contribution"] = round(sign * it["contribution"], 4)
            items.append(x)
    return items


def _confidence(
    items: list[dict], direction: int
) -> tuple[float, float, float, float]:
    agree_items = [i for i in items if i["pair_contribution"] * direction > 0]
    agree = sum(abs(i["pair_contribution"]) for i in agree_items)
    oppose = sum(abs(i["pair_contribution"]) for i in items if i["pair_contribution"] * direction < 0)
    total = agree + oppose
    agreement = agree / total if total > 0 else 0.0
    if agree_items and agree > 0:
        avg_conf = sum(i["confidence"] * abs(i["pair_contribution"]) for i in agree_items) / agree
        freshness = max(i["decay"] for i in agree_items)
    else:
        avg_conf, freshness = 0.0, 0.0
    conf = avg_conf * (0.55 + 0.45 * agreement) * (0.70 + 0.30 * freshness)
    return round(max(0.0, min(1.0, conf)), 2), round(agreement, 3), round(avg_conf, 2), round(freshness, 3)


# ---------------------------------------------------------------------------
# Session / capacity helpers
# ---------------------------------------------------------------------------
def _market_open(now: datetime) -> bool:
    """Spot FX is closed from Friday ~21:00 UTC until Sunday ~21:00 UTC."""
    wd = now.weekday()  # Mon=0 ... Sun=6
    if wd == 5:
        return False
    if wd == 4 and now.hour >= 21:
        return False
    if wd == 6 and now.hour < 21:
        return False
    return True


def _grade(conf: float, score: float) -> str:
    if conf >= 0.80 and abs(score) >= 1.5:
        return "A"
    if conf >= 0.68:
        return "B"
    return "C"


def _signal_uid(conn: sqlite3.Connection, pair: str, direction: str, now: datetime) -> str:
    compact = pair.replace("/", "")
    base = f"SIG-{now.strftime('%Y%m%d')}-{compact}-{direction}-{now.strftime('%H%M')}"
    uid, n = base, 2
    while conn.execute("SELECT 1 FROM signals WHERE signal_uid = ?", (uid,)).fetchone():
        uid = f"{base}-{n}"
        n += 1
    return uid


def _close_signal(
    conn: sqlite3.Connection, uid: str, status: str, now: datetime, price: float | None, note: str
) -> None:
    conn.execute(
        "UPDATE signals SET status = ?, updated_at = ? WHERE signal_uid = ?",
        (status, iso(now), uid),
    )
    conn.execute(
        "INSERT INTO signal_events(signal_uid, status, at, price, note) VALUES (?,?,?,?,?)",
        (uid, status, iso(now), price, note),
    )


# ---------------------------------------------------------------------------
# Signal lifecycle (price hits SL/TP, expiry)
# ---------------------------------------------------------------------------
def update_active_signals(conn: sqlite3.Connection, now: datetime | None = None) -> list[dict]:
    now = now or utcnow()
    changes: list[dict] = []
    rows = conn.execute("SELECT * FROM signals WHERE status = 'Active'").fetchall()
    for s in rows:
        pair = s["pair"]
        q = conn.execute(
            "SELECT ts, bid, ask, mid FROM quotes WHERE pair = ? ORDER BY ts DESC LIMIT 1", (pair,)
        ).fetchone()
        new_status: str | None = None
        note = ""
        exit_price: float | None = None
        if q:
            try:
                qts = parse_iso(q["ts"])
                issued = parse_iso(s["issued_at"])
            except ValueError:
                qts, issued = None, None
            # only quotes at/after issuance count, and never ones older than 6h
            if qts and issued and qts >= issued and (now - qts).total_seconds() <= 6 * 3600:
                exit_price = float(q["bid"] if s["direction"] == "BUY" else q["ask"])
                sl, tp = float(s["stop_loss"]), float(s["take_profit"])
                if s["direction"] == "BUY":
                    if exit_price <= sl:
                        new_status, note = "Stopped", "قیمت به حد ضرر رسید"
                    elif exit_price >= tp:
                        new_status, note = "TargetHit", "قیمت به هدف رسید"
                else:
                    if exit_price >= sl:
                        new_status, note = "Stopped", "قیمت به حد ضرر رسید"
                    elif exit_price <= tp:
                        new_status, note = "TargetHit", "قیمت به هدف رسید"
        if new_status is None and s["expires_at"]:
            try:
                exp = parse_iso(s["expires_at"])
            except ValueError:
                exp = None
            if exp and now >= exp:
                new_status, note = "Expired", "پایان اعتبار سیگنال"
        if new_status:
            _close_signal(conn, s["signal_uid"], new_status, now, exit_price, note)
            changes.append(
                {
                    "signal_uid": s["signal_uid"],
                    "pair": pair,
                    "status": new_status,
                    "price": exit_price,
                    "note": note,
                }
            )
    if changes:
        conn.commit()
    return changes


# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------
def _build_context(conn: sqlite3.Connection, now: datetime, cfg: dict) -> dict:
    news_ev, cal_ev = _gather_evidence(conn, now, cfg)
    strength_rows = compute_strength(conn)["rows"]
    strength = {r["currency"]: r["score"] for r in strength_rows}

    quotes: dict[str, dict] = {}
    rows = conn.execute(
        """
        SELECT q.pair, q.ts, q.bid, q.ask, q.mid
        FROM quotes q
        JOIN (SELECT pair, MAX(ts) AS ts FROM quotes GROUP BY pair) m
          ON m.pair = q.pair AND m.ts = q.ts
        """
    ).fetchall()
    for r in rows:
        try:
            ts_dt = parse_iso(r["ts"])
        except ValueError:
            continue
        quotes[r["pair"]] = {
            "bid": float(r["bid"]), "ask": float(r["ask"]), "mid": float(r["mid"]),
            "ts": r["ts"], "ts_dt": ts_dt,
        }

    marks = ",".join("?" for _ in CURRENCIES)
    # hard block: 4-star events starting within event_risk_min
    event_risk: dict[str, dict] = {}
    rows = conn.execute(
        f"""
        SELECT country, title, event_time, impact_rank FROM calendar_events
        WHERE event_time > ? AND event_time <= ? AND impact_rank >= 4 AND country IN ({marks})
        ORDER BY event_time ASC
        """,
        (iso(now), iso(now + timedelta(minutes=cfg["event_risk_min"])), *CURRENCIES),
    ).fetchall()
    for r in rows:
        event_risk.setdefault(r["country"], dict(r))

    # soft warning: 4-star events inside the signal validity window
    upcoming: dict[str, list[dict]] = {}
    rows = conn.execute(
        f"""
        SELECT country, title, event_time, impact_rank FROM calendar_events
        WHERE event_time > ? AND event_time <= ? AND impact_rank >= 4 AND country IN ({marks})
        ORDER BY event_time ASC
        """,
        (iso(now), iso(now + timedelta(hours=cfg["expiry_h"])), *CURRENCIES),
    ).fetchall()
    for r in rows:
        upcoming.setdefault(r["country"], []).append(dict(r))

    active = [dict(r) for r in conn.execute("SELECT * FROM signals WHERE status = 'Active'")]
    active_by_pair: dict[str, list[dict]] = {}
    for s in active:
        active_by_pair.setdefault(s["pair"], []).append(s)

    signals_today = conn.execute(
        "SELECT COUNT(*) AS c FROM signals WHERE issued_at >= ?",
        (iso(now - timedelta(hours=24)),),
    ).fetchone()["c"]

    sigma = {p: pair_daily_sigma(conn, p, int(cfg["vol_lookback"])) for p in PAIRS}

    return {
        "now": now,
        "cfg": cfg,
        "news_ev": news_ev,
        "cal_ev": cal_ev,
        "strength": strength,
        "quotes": quotes,
        "event_risk": event_risk,
        "upcoming": upcoming,
        "active_signals": active,
        "active_by_pair": active_by_pair,
        "signals_today": signals_today,
        "sigma": sigma,
    }


# ---------------------------------------------------------------------------
# Per-pair evaluation
# ---------------------------------------------------------------------------
def _evaluate_pair(conn: sqlite3.Connection, pair: str, ctx: dict) -> dict:
    cfg = ctx["cfg"]
    now: datetime = ctx["now"]
    base, quote = pair.split("/")
    items = _pair_evidence(pair, ctx["news_ev"], ctx["cal_ev"])
    evidence_score = sum(i["pair_contribution"] for i in items)

    s_base = ctx["strength"].get(base, 50.0)
    s_quote = ctx["strength"].get(quote, 50.0)
    strength_term = cfg["strength_weight"] * (s_base - s_quote) / 18.0
    composite = evidence_score + strength_term
    direction = 1 if composite >= 0 else -1
    action_dir = "BUY" if direction > 0 else "SELL"
    conf, agreement, avg_conf, freshness = _confidence(items, direction)

    features: dict = {
        "evidence_score": round(evidence_score, 3),
        "strength_term": round(strength_term, 3),
        "strength": {base: s_base, quote: s_quote},
        "composite": round(composite, 3),
        "direction": direction,
        "confidence_components": {
            "confidence": conf, "agreement": agreement,
            "avg_evidence_confidence": avg_conf, "freshness": freshness,
        },
        "evidence": sorted(items, key=lambda i: abs(i["pair_contribution"]), reverse=True)[:12],
    }

    active = ctx["active_by_pair"].get(pair, [])
    same_active = [s for s in active if s["direction"] == action_dir]

    def decision(action: str, reason: str, detail: str = "") -> dict:
        if detail:
            features["detail"] = detail
        return {
            "pair": pair, "action": action, "score": round(composite, 3),
            "confidence": conf, "reason_code": reason, "features": features,
        }

    total_w = sum(abs(i["pair_contribution"]) for i in items)
    if total_w < 1e-9:
        return decision("HOLD" if active else "NO_TRADE", "ACTIVE_SIGNAL" if active else "NO_EVIDENCE")
    if abs(composite) < cfg["min_score"]:
        if active:
            return decision("HOLD", "ACTIVE_SIGNAL", f"score={composite:.2f}")
        return decision("NO_TRADE", "SCORE_BELOW_THRESHOLD", f"|{composite:.2f}| < {cfg['min_score']}")
    if agreement < cfg["min_agreement"]:
        if active:
            return decision("HOLD", "ACTIVE_SIGNAL", f"agreement={agreement:.2f}")
        return decision("NO_TRADE", "CONFLICTING_EVIDENCE", f"agreement={agreement:.2f} < {cfg['min_agreement']}")
    if conf < cfg["min_confidence"]:
        if active:
            return decision("HOLD", "ACTIVE_SIGNAL", f"confidence={conf:.2f}")
        return decision("NO_TRADE", "LOW_CONFIDENCE", f"confidence={conf:.2f} < {cfg['min_confidence']}")

    # --- evidence is good enough to trade ---
    if same_active:
        return decision("HOLD", "ACTIVE_SIGNAL", f"active={same_active[0]['signal_uid']}")

    if not _market_open(now):
        return decision("NO_TRADE", "MARKET_CLOSED")

    q = ctx["quotes"].get(pair)
    if not q:
        return decision("NO_TRADE", "NO_QUOTE")
    age_min = (now - q["ts_dt"]).total_seconds() / 60.0
    spread_pips = (q["ask"] - q["bid"]) / pip_size(pair)
    features["quote"] = {
        "bid": q["bid"], "ask": q["ask"], "mid": q["mid"], "ts": q["ts"],
        "spread_pips": round(spread_pips, 2), "age_min": round(age_min, 1),
    }
    if age_min > cfg["max_quote_age_min"]:
        return decision("NO_TRADE", "STALE_QUOTE", f"age={age_min:.0f}min > {cfg['max_quote_age_min']:.0f}min")
    max_spread = MAX_SPREAD_PIPS.get(pair, 3.0)
    if spread_pips > max_spread:
        return decision("NO_TRADE", "SPREAD_TOO_WIDE", f"{spread_pips:.1f} > {max_spread} pips")

    ev = ctx["event_risk"].get(base) or ctx["event_risk"].get(quote)
    if ev:
        features["event_risk"] = ev
        return decision("NO_TRADE", "EVENT_RISK", f"{ev['country']} {ev['title']} @ {ev['event_time']}")

    other_active = [s for s in ctx["active_signals"] if s["pair"] != pair]
    if len(other_active) >= int(cfg["max_active_signals"]):
        return decision("NO_TRADE", "MAX_OPEN_SIGNALS", f"{len(other_active)} >= {int(cfg['max_active_signals'])}")
    if ctx["signals_today"] >= int(cfg["max_daily_signals"]):
        return decision("NO_TRADE", "DAILY_LIMIT", f"{ctx['signals_today']} in 24h")

    sigma = ctx["sigma"].get(pair) or FALLBACK_SIGMA_PIPS.get(pair, 45) * pip_size(pair)
    band = cfg["entry_band_sigma"] * sigma
    if direction > 0:
        entry_low = _round_price(pair, q["bid"])
        entry_high = _round_price(pair, q["ask"] + band)
        entry_mid = (entry_low + entry_high) / 2.0
        sl = _round_price(pair, entry_low - cfg["sl_sigma"] * sigma)
        tp = _round_price(pair, entry_high + cfg["tp_sigma"] * sigma)
        rr = (tp - entry_mid) / (entry_mid - sl) if entry_mid > sl else 0.0
    else:
        entry_low = _round_price(pair, q["bid"] - band)
        entry_high = _round_price(pair, q["ask"])
        entry_mid = (entry_low + entry_high) / 2.0
        sl = _round_price(pair, entry_high + cfg["sl_sigma"] * sigma)
        tp = _round_price(pair, entry_low - cfg["tp_sigma"] * sigma)
        rr = (entry_mid - tp) / (sl - entry_mid) if sl > entry_mid else 0.0
    rr = round(rr, 2)
    features["sizing"] = {
        "sigma": round(sigma, 6), "sigma_pips": round(sigma / pip_size(pair), 1),
        "entry_low": entry_low, "entry_high": entry_high, "entry_mid": round(entry_mid, 5),
        "stop_loss": sl, "take_profit": tp, "risk_reward": rr,
    }
    if rr < cfg["min_rr"]:
        return decision("NO_TRADE", "RR_TOO_LOW", f"rr={rr:.2f} < {cfg['min_rr']}")

    expires_at = iso(now + timedelta(hours=cfg["expiry_h"]))
    uid = _signal_uid(conn, pair, action_dir, now)
    grade = _grade(conf, composite)

    # --- narrative + provenance ---
    top = sorted(items, key=lambda i: abs(i["pair_contribution"]), reverse=True)[:4]
    parts = []
    for i in top:
        side = "صعودی" if i["pair_contribution"] > 0 else "نزولی"
        parts.append(
            f"{side} برای {i['currency']}: {i['title'][:70]} "
            f"(اثر {i['pair_contribution']:+.2f}، اطمینان {i['confidence']:.2f}، {i['age_h']:.0f} ساعت پیش)"
        )
    reason_fa = "؛ ".join(parts) + f". قدرت نسبی: {base} {s_base:.1f} در برابر {quote} {s_quote:.1f}."
    sources = [
        {
            "type": i["type"], "title": i["title"], "source": i["source"], "url": i["url"],
            "published_at": i["published_at"], "currency": i["currency"],
            "direction": i["direction"], "contribution": i["pair_contribution"],
            "confidence": i["confidence"],
        }
        for i in sorted(items, key=lambda i: abs(i["pair_contribution"]), reverse=True)[:12]
    ]
    risks: list[str] = []
    for i in top:
        if i["pair_contribution"] * direction > 0 and i.get("contradictions"):
            risks.append("تناقض در تحلیل «" + i["title"][:60] + "»: " + "؛ ".join(i["contradictions"]))
    if strength_term * direction < 0:
        risks.append(f"قدرت نسبی خلاف جهت سیگنال است ({base} {s_base:.1f} در برابر {quote} {s_quote:.1f})")
    for cur in (base, quote):
        for u in ctx["upcoming"].get(cur, [])[:2]:
            risks.append(f"رویداد مهم پیش‌رو: {u['country']} {u['title']} در {u['event_time']}")
    risks.append(f"اسپرد فعلی {spread_pips:.1f} پیپ")
    invalidation = (
        f"رسیدن قیمت به حد ضرر {sl} یا هدف {tp}، پایان اعتبار در {expires_at}، "
        "یا تغییر شواهد بنیادی در جهت مخالف."
    )

    signal = {
        "signal_uid": uid, "pair": pair, "direction": action_dir,
        "entry_low": entry_low, "entry_high": entry_high, "stop_loss": sl, "take_profit": tp,
        "risk_reward": rr, "issued_at": iso(now), "expires_at": expires_at,
        "confidence": conf, "grade": grade, "status": "Active",
        "fundamental_reason": reason_fa, "sources_json": json.dumps(sources, ensure_ascii=False),
        "risks_json": json.dumps(risks, ensure_ascii=False), "invalidation": invalidation,
        "updated_at": iso(now),
    }
    features["signal"] = {
        "signal_uid": uid, "grade": grade, "entry_low": entry_low, "entry_high": entry_high,
        "stop_loss": sl, "take_profit": tp, "risk_reward": rr, "expires_at": expires_at,
    }
    res = decision(action_dir, "SIGNAL_ISSUED")
    res["signal"] = signal
    return res


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def run_decisions(conn: sqlite3.Connection, now: datetime | None = None) -> dict:
    cfg = get_cfg()
    now = now or utcnow()
    lifecycle = update_active_signals(conn, now)
    ctx = _build_context(conn, now, cfg)
    results: list[dict] = []
    issued: list[str] = []
    for pair in PAIRS:
        res = _evaluate_pair(conn, pair, ctx)
        action = res["action"]
        if action in ("BUY", "SELL"):
            # an opposite active signal on this pair is invalidated by the new evidence
            for s in list(ctx["active_by_pair"].get(pair, [])):
                if s["direction"] != action:
                    q = ctx["quotes"].get(pair)
                    _close_signal(conn, s["signal_uid"], "Invalidated", now, q["mid"] if q else None,
                                  "شواهد بنیادی مخالف؛ سیگنال جدید صادر شد")
                    ctx["active_signals"] = [x for x in ctx["active_signals"] if x["signal_uid"] != s["signal_uid"]]
                    ctx["active_by_pair"][pair] = [x for x in ctx["active_by_pair"][pair] if x["signal_uid"] != s["signal_uid"]]
            sig = res["signal"]
            conn.execute(
                """
                INSERT INTO signals(signal_uid, pair, direction, entry_low, entry_high, stop_loss, take_profit,
                    risk_reward, issued_at, expires_at, confidence, grade, status, fundamental_reason,
                    sources_json, risks_json, invalidation, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (sig["signal_uid"], sig["pair"], sig["direction"], sig["entry_low"], sig["entry_high"],
                 sig["stop_loss"], sig["take_profit"], sig["risk_reward"], sig["issued_at"], sig["expires_at"],
                 sig["confidence"], sig["grade"], sig["status"], sig["fundamental_reason"],
                 sig["sources_json"], sig["risks_json"], sig["invalidation"], sig["updated_at"]),
            )
            conn.execute(
                "INSERT INTO signal_events(signal_uid, status, at, price, note) VALUES (?,?,?,?,?)",
                (sig["signal_uid"], "Active", iso(now), res["features"]["sizing"]["entry_mid"], "صدور سیگنال"),
            )
            ctx["active_signals"].append({"signal_uid": sig["signal_uid"], "pair": pair, "direction": action})
            ctx["active_by_pair"].setdefault(pair, []).append({"signal_uid": sig["signal_uid"], "pair": pair, "direction": action})
            ctx["signals_today"] += 1
            issued.append(sig["signal_uid"])
        conn.execute(
            """
            INSERT INTO decisions(pair, decided_at, action, score, confidence, reason_code, features_json)
            VALUES (?,?,?,?,?,?,?)
            """,
            (pair, iso(now), action, res["score"], res["confidence"], res["reason_code"],
             json.dumps(res["features"], ensure_ascii=False, default=str)),
        )
        results.append(res)
    counts = {
        "issued": len(issued),
        "hold": sum(1 for r in results if r["action"] == "HOLD"),
        "no_trade": sum(1 for r in results if r["action"] == "NO_TRADE"),
    }
    audit(conn, "decisions", f"issued={counts['issued']} hold={counts['hold']} no_trade={counts['no_trade']} uid={','.join(issued)}")
    conn.commit()
    return {"decided_at": iso(now), "counts": counts, "issued": issued, "results": results, "lifecycle": lifecycle}
