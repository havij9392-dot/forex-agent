"""Historical backtest engine.

Scope (honest): replays the **calendar-surprise + currency-strength** component of the
live decision engine on point-in-time data. The LLM news component cannot be replayed
yet because historical analyses do not exist; it is excluded and reported as such.

No look-ahead rules:
  * an event at time T may only use events with time <= T (within the 48h window);
  * entry price is the first ECB reference-rate fixing STRICTLY AFTER T;
  * volatility (sigma) uses only daily closes up to and including the entry date;
  * currency strength is computed with observations dated <= the last completed fixing;
  * exits use daily closes after entry (no intrabar knowledge).
"""
from __future__ import annotations

import calendar as _cal
import math
import sqlite3
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from ..analysis.decision import _confidence, _pair_closes, pip_size
from ..analysis.strength import compute_strength
from ..analysis.surprise import is_fx_relevant, polarity
from ..config import CURRENCIES, PAIRS
from ..util import iso, parse_iso, parse_number

# Observed Swissquote prime spreads on 2026-12-22 (pips). Used as round-trip cost
# assumption; sensitivity is reported at 0x and 2x.
DEFAULT_COST_PIPS: dict[str, float] = {
    "EUR/USD": 1.2, "GBP/USD": 1.2, "USD/JPY": 1.0, "USD/CHF": 1.5, "AUD/USD": 1.2,
    "NZD/USD": 1.7, "USD/CAD": 1.5, "EUR/GBP": 1.4, "EUR/JPY": 1.7, "GBP/JPY": 1.8,
}

DEFAULT_PARAMS: dict = {
    "min_score": 1.25,
    "min_confidence": 0.60,
    "min_agreement": 0.65,
    "surprise_weight": 0.6,
    "strength_weight": 0.25,
    "half_life_h": 24.0,
    "window_h": 48.0,
    "event_risk_min": 45.0,
    "sl_sigma": 1.2,
    "tp_sigma": 2.0,
    "vol_lookback": 20,
    "hold_days": 3,
    "max_active": 3,
    "max_daily": 6,
    "cost_mult": 1.0,
    "risk_per_trade": 0.005,
    "scale_out": 0,          # 1 = close tp1_frac at +tp1_sigma and move stop to breakeven
    "tp1_sigma": 1.0,
    "tp1_frac": 0.5,
    # optional entry filters (0 / large values = disabled)
    "min_trigger_rank": 0,
    "require_strength_align": 0,
    "max_top_age_h": 999.0,
    "min_evidence": 0,
    "max_pre_move_sigma": 999.0,
}

# Parameter grid reported as sensitivity analysis (NOT used to pick a winner).
GRID_MIN_SCORE = (0.75, 1.0, 1.25, 1.5, 1.75)
GRID_HOLD_DAYS = (2, 3, 5)
COST_MULTS = (0.0, 1.0, 2.0)


def _last_sunday(year: int, month: int) -> date:
    last = _cal.monthrange(year, month)[1]
    d = date(year, month, last)
    return d - timedelta(days=(d.weekday() + 1) % 7)


def eu_fix_time(d: date) -> datetime:
    """ECB reference rates are published around 16:00 CET: 14:00 UTC in summer (CEST), 15:00 UTC in winter."""
    start = _last_sunday(d.year, 3)
    end = _last_sunday(d.year, 10)
    hour = 14 if start <= d < end else 15
    return datetime(d.year, d.month, d.day, hour, 0, tzinfo=timezone.utc)


def _parse_day(value: str | date | None) -> date | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _load_events(conn: sqlite3.Connection, start_iso: str, end_iso: str) -> list[dict]:
    rows = conn.execute(
        """
        SELECT id, country, title, event_time, impact_rank, forecast, actual, surprise_dir
        FROM calendar_events
        WHERE actual IS NOT NULL AND forecast IS NOT NULL
          AND event_time >= ? AND event_time <= ? AND impact_rank >= 3
        ORDER BY event_time ASC
        """,
        (start_iso, end_iso),
    ).fetchall()
    events: list[dict] = []
    for r in rows:
        cur = r["country"]
        if cur not in CURRENCIES:
            continue
        if not is_fx_relevant(r["title"]):
            continue
        dir_ = r["surprise_dir"]
        if dir_ not in (-1, 1):
            f = parse_number(r["forecast"])
            a = parse_number(r["actual"])
            if not f or not a or f[1] != a[1]:
                continue
            diff = a[0] - f[0]
            if abs(diff) < 1e-12:
                continue
            dir_ = (1 if diff > 0 else -1) * polarity(r["title"])
        try:
            et = parse_iso(r["event_time"])
        except ValueError:
            continue
        events.append(
            {
                "id": r["id"], "currency": cur, "title": r["title"], "time": et,
                "impact_rank": int(r["impact_rank"]), "dir": int(dir_),
                "forecast": r["forecast"], "actual": r["actual"],
            }
        )
    return events


def _load_high_events(conn: sqlite3.Connection, start_iso: str, end_iso: str) -> dict[str, list[dict]]:
    rows = conn.execute(
        """
        SELECT country, title, event_time FROM calendar_events
        WHERE impact_rank >= 4 AND event_time >= ? AND event_time <= ?
        ORDER BY event_time ASC
        """,
        (start_iso, end_iso),
    ).fetchall()
    out: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if r["country"] not in CURRENCIES:
            continue
        try:
            out[r["country"]].append({"time": parse_iso(r["event_time"]), "title": r["title"]})
        except ValueError:
            continue
    return out


def prepare_context(
    conn: sqlite3.Connection,
    start: str | date | None = None,
    end: str | date | None = None,
    params: dict | None = None,
) -> dict:
    """Load point-in-time price series, events and strength scores once, reused by every simulation."""
    p = dict(DEFAULT_PARAMS)
    p.update(params or {})
    lookback = int(p["vol_lookback"])

    series: dict[str, list[tuple[str, float, datetime]]] = {}
    for pair in PAIRS:
        closes = _pair_closes(conn, pair, 100000)
        series[pair] = [(d, float(v), eu_fix_time(date.fromisoformat(d))) for d, v in closes]
    dates = sorted({d for s in series.values() for d, _, _ in s})
    if not dates:
        raise ValueError("no FX history in macro_observations (run collect first)")

    start_d = _parse_day(start)
    end_d = _parse_day(end) or date.fromisoformat(dates[-1])
    if start_d is None:
        # first date where every pair has enough closes for volatility
        need = lookback + 1
        firsts = [s[need - 1][0] for s in series.values() if len(s) >= need]
        if not firsts:
            raise ValueError("not enough FX history for the volatility lookback")
        start_d = date.fromisoformat(max(firsts))

    start_dt = datetime(start_d.year, start_d.month, start_d.day, tzinfo=timezone.utc)
    end_dt = datetime(end_d.year, end_d.month, end_d.day, 23, 59, 59, tzinfo=timezone.utc)

    event_start = iso(start_dt - timedelta(hours=float(p["window_h"]) + 24))
    event_end = iso(end_dt + timedelta(days=1))
    events = _load_events(conn, event_start, event_end)
    high_events = _load_high_events(conn, event_start, iso(end_dt + timedelta(days=1)))

    ev_by_cur: dict[str, list[dict]] = defaultdict(list)
    for e in events:
        ev_by_cur[e["currency"]].append(e)
    for cur in ev_by_cur:
        ev_by_cur[cur].sort(key=lambda e: e["time"])
    ev_times = {cur: [e["time"] for e in lst] for cur, lst in ev_by_cur.items()}

    # point-in-time strength per business date (cached once)
    strength_cache: dict[str, dict[str, float]] = {}
    for d in dates:
        if d < start_d.isoformat():
            continue
        rows = compute_strength(conn, as_of=d)["rows"]
        strength_cache[d] = {r["currency"]: r["score"] for r in rows}
    strength_dates = [(d, eu_fix_time(date.fromisoformat(d))) for d in sorted(strength_cache)]
    strength_fix_times = [x[1] for x in strength_dates]

    cand_times = sorted({e["time"] for e in events if start_dt <= e["time"] <= end_dt})
    period_days = [d for d in dates if start_d.isoformat() <= d <= end_d.isoformat()]

    return {
        "params": p,
        "series": series,
        "dates": dates,
        "period_days": period_days,
        "start_dt": start_dt,
        "end_dt": end_dt,
        "start_date": start_d.isoformat(),
        "end_date": end_d.isoformat(),
        "events": events,
        "ev_by_cur": ev_by_cur,
        "ev_times": ev_times,
        "high_events": high_events,
        "strength_cache": strength_cache,
        "strength_dates": strength_dates,
        "strength_fix_times": strength_fix_times,
        "cand_times": cand_times,
    }


def _strength_at(ctx: dict, t: datetime) -> dict[str, float]:
    idx = bisect_right(ctx["strength_fix_times"], t) - 1
    if idx < 0:
        return {}
    return ctx["strength_cache"][ctx["strength_dates"][idx][0]]


def _sigma_at(series: list[tuple[str, float, datetime]], idx: int, lookback: int) -> float | None:
    if idx < lookback:
        return None
    closes = [series[j][1] for j in range(idx - lookback, idx + 1)]
    rets = [
        math.log(closes[k + 1] / closes[k])
        for k in range(len(closes) - 1)
        if closes[k] > 0 and closes[k + 1] > 0
    ]
    if len(rets) < 8:
        return None
    mean = sum(rets) / len(rets)
    var = sum((x - mean) ** 2 for x in rets) / (len(rets) - 1)
    sd = math.sqrt(var)
    if sd <= 1e-12:
        return None
    return sd * closes[-1]


def _simulate_exit(
    series: list[tuple[str, float, datetime]], e_idx: int, direction: int,
    sl: float, tp: float, hold_days: int,
) -> tuple[int, float, str]:
    """Resting stop/limit orders checked on daily closes.

    When a close is beyond SL/TP the order is assumed filled at the SL/TP price
    (intrabar touch cannot be observed with daily data; gap risk is not modelled).
    """
    last = len(series) - 1
    i = e_idx + 1
    while i <= last and (i - e_idx) <= hold_days:
        px = series[i][1]
        if direction > 0:
            if px <= sl:
                return i, sl, "stop"
            if px >= tp:
                return i, tp, "target"
        else:
            if px >= sl:
                return i, sl, "stop"
            if px <= tp:
                return i, tp, "target"
        if (i - e_idx) >= hold_days:
            return i, px, "time"
        i += 1
    i = min(i, last)
    return i, series[i][1], "eod"


def _simulate_scaled_exit(
    series: list[tuple[str, float, datetime]], e_idx: int, direction: int, entry_px: float,
    sl_dist: float, tp_dist: float, tp1_dist: float, frac: float, hold_days: int, pip: float,
) -> tuple[int, float, str]:
    """Scale-out: close `frac` at +tp1_dist, move stop to breakeven, rest to tp_dist / time.

    Returns (exit_index, gross_pips_before_cost, reason).
    """
    last = len(series) - 1
    realized = 0.0  # weighted favourable move in price units
    remaining = 1.0
    tp1_hit = False
    i = e_idx + 1
    while i <= last and (i - e_idx) <= hold_days:
        px = series[i][1]
        move = (px - entry_px) * direction
        if not tp1_hit:
            if move <= -sl_dist:
                return i, -sl_dist / pip, "stop"
            if move >= tp1_dist:
                realized += frac * tp1_dist
                remaining = 1.0 - frac
                tp1_hit = True
                if move >= tp_dist:
                    realized += remaining * tp_dist
                    return i, realized / pip, "target"
            elif move >= tp_dist:  # tp_dist < tp1_dist (unusual config)
                return i, tp_dist / pip, "target"
        else:
            if move <= 0:
                return i, realized / pip, "be_stop"
            if move >= tp_dist:
                realized += remaining * tp_dist
                return i, realized / pip, "target"
        if (i - e_idx) >= hold_days:
            if tp1_hit:
                realized += remaining * max(move, 0.0)
                return i, realized / pip, "time"
            return i, move / pip, "time"
        i += 1
    i = min(i, last)
    move = (series[i][1] - entry_px) * direction
    if tp1_hit:
        realized += remaining * max(move, 0.0)
        return i, realized / pip, "eod"
    return i, move / pip, "eod"


def simulate(ctx: dict, params: dict | None = None) -> dict:
    """Replay the strategy over the prepared context. Returns trades + skip statistics."""
    p = dict(DEFAULT_PARAMS)
    p.update(params or {})
    window = timedelta(hours=float(p["window_h"]))
    risk_min = timedelta(minutes=float(p["event_risk_min"]))
    max_active = int(p["max_active"])
    max_daily = int(p["max_daily"])
    hold_days = int(p["hold_days"])
    lookback = int(p["vol_lookback"])

    trades: list[dict] = []
    open_until: dict[str, datetime] = {}
    entry_times: list[datetime] = []
    skipped: dict[str, int] = defaultdict(int)
    ev_by_cur, ev_times = ctx["ev_by_cur"], ctx["ev_times"]

    for T in ctx["cand_times"]:
        active = [pr for pr, until in open_until.items() if until > T]
        st = _strength_at(ctx, T)
        for pair in PAIRS:
            if open_until.get(pair) is not None and open_until[pair] > T:
                skipped["pair_busy"] += 1
                continue
            base, quote = pair.split("/")
            items: list[dict] = []
            for cur, sign in ((base, 1.0), (quote, -1.0)):
                times = ev_times.get(cur)
                if not times:
                    continue
                lo = bisect_left(times, T - window)
                hi = bisect_right(times, T)
                for e in ev_by_cur[cur][lo:hi]:
                    age_h = (T - e["time"]).total_seconds() / 3600.0
                    decay = 0.5 ** (age_h / float(p["half_life_h"]))
                    impact_factor = min(1.0, e["impact_rank"] / 4.0)
                    contrib = e["dir"] * float(p["surprise_weight"]) * impact_factor * decay
                    items.append(
                        {
                            "currency": cur, "title": e["title"], "direction": e["dir"],
                            "confidence": round(impact_factor, 2), "decay": decay, "age_h": age_h,
                            "pair_contribution": round(sign * contrib, 4),
                            "time": e["time"], "forecast": e["forecast"], "actual": e["actual"],
                            "rank": e["impact_rank"],
                        }
                    )
            if not items:
                skipped["no_evidence"] += 1
                continue
            evidence_score = sum(i["pair_contribution"] for i in items)
            s_base = st.get(base, 50.0)
            s_quote = st.get(quote, 50.0)
            strength_term = float(p["strength_weight"]) * (s_base - s_quote) / 18.0
            composite = evidence_score + strength_term
            direction = 1 if composite >= 0 else -1
            conf, agreement, _, _ = _confidence(items, direction)
            if abs(composite) < float(p["min_score"]):
                skipped["score_below"] += 1
                continue
            if agreement < float(p["min_agreement"]):
                skipped["conflict"] += 1
                continue
            if conf < float(p["min_confidence"]):
                skipped["low_conf"] += 1
                continue
            # --- optional research filters (disabled by default) ---
            if int(p.get("min_evidence", 0)) and len(items) < int(p["min_evidence"]):
                skipped["filter_evidence"] += 1
                continue
            trigger_ranks_pre = [i["rank"] for i in items if i["age_h"] <= (1.0 / 60.0)]
            if int(p.get("min_trigger_rank", 0)) and (not trigger_ranks_pre or max(trigger_ranks_pre) < int(p["min_trigger_rank"])):
                skipped["filter_trigger"] += 1
                continue
            top_item = max(items, key=lambda i: abs(i["pair_contribution"]))
            if top_item["age_h"] > float(p.get("max_top_age_h", 999.0)):
                skipped["filter_age"] += 1
                continue
            if int(p.get("require_strength_align", 0)) and not (strength_term * direction > 0):
                skipped["filter_strength"] += 1
                continue
            risk_end = T + risk_min
            if any(
                T < h["time"] <= risk_end
                for cur in (base, quote)
                for h in ctx["high_events"].get(cur, [])
            ):
                skipped["event_risk"] += 1
                continue
            if len(active) >= max_active:
                skipped["max_active"] += 1
                continue
            if sum(1 for t0 in entry_times if T - t0 < timedelta(hours=24)) >= max_daily:
                skipped["daily_limit"] += 1
                continue

            s = ctx["series"][pair]
            e_idx = next((i for i, (_, _, ft) in enumerate(s) if ft > T), None)
            if e_idx is None or e_idx >= len(s) - 1:
                skipped["no_future_price"] += 1
                continue
            if e_idx < lookback:
                skipped["no_vol"] += 1
                continue
            sigma = _sigma_at(s, e_idx, lookback)
            if not sigma:
                skipped["no_vol"] += 1
                continue

            entry_date, entry_px, entry_dt = s[e_idx]
            prev_close = s[e_idx - 1][1] if e_idx >= 1 else entry_px
            pre_move = direction * (entry_px - prev_close) / sigma
            if pre_move > float(p.get("max_pre_move_sigma", 999.0)):
                skipped["filter_premove"] += 1
                continue
            pip = pip_size(pair)
            sl_dist = float(p["sl_sigma"]) * sigma
            tp_dist = float(p["tp_sigma"]) * sigma
            sl = entry_px - direction * sl_dist
            tp = entry_px + direction * tp_dist
            cost_pips = DEFAULT_COST_PIPS.get(pair, 1.5) * float(p["cost_mult"])
            if int(p.get("scale_out", 0)):
                exit_idx, gross_pips, exit_reason = _simulate_scaled_exit(
                    s, e_idx, direction, entry_px, sl_dist, tp_dist,
                    float(p["tp1_sigma"]) * sigma, float(p["tp1_frac"]), hold_days, pip,
                )
                exit_px = entry_px + direction * gross_pips * pip
            else:
                exit_idx, exit_px, exit_reason = _simulate_exit(s, e_idx, direction, sl, tp, hold_days)
                gross_pips = (exit_px - entry_px) / pip * direction
            exit_date, _, exit_dt = s[exit_idx]
            net_pips = gross_pips - cost_pips
            risk_pips = sl_dist / pip
            r = net_pips / risk_pips if risk_pips > 0 else 0.0

            top = sorted(items, key=lambda i: abs(i["pair_contribution"]), reverse=True)[:3]
            trigger_ranks = [i["rank"] for i in items if i["age_h"] <= (1.0 / 60.0)]
            trades.append(
                {
                    "pair": pair,
                    "direction": "BUY" if direction > 0 else "SELL",
                    "signal_time": iso(T),
                    "entry_date": entry_date,
                    "entry": round(entry_px, 6),
                    "stop": round(sl, 6),
                    "target": round(tp, 6),
                    "sigma_pips": round(sigma / pip, 1),
                    "risk_pips": round(risk_pips, 1),
                    "rr_planned": round(tp_dist / sl_dist, 2),
                    "exit_date": exit_date,
                    "exit": round(exit_px, 6),
                    "exit_reason": exit_reason,
                    "gross_pips": round(gross_pips, 2),
                    "cost_pips": round(cost_pips, 2),
                    "pips": round(net_pips, 2),
                    "r": round(r, 3),
                    "score": round(composite, 3),
                    "confidence": conf,
                    "agreement": agreement,
                    "strength_term": round(strength_term, 3),
                    "holding_days": exit_idx - e_idx,
                    "evidence": [
                        f"{i['currency']} {i['title'][:50]} ({i['pair_contribution']:+.2f})" for i in top
                    ],
                    # --- research features (all known at signal/entry time) ---
                    "n_evidence": len(items),
                    "max_rank": max(i["rank"] for i in items),
                    "trigger_rank": max(trigger_ranks) if trigger_ranks else 0,
                    "top_age_h": round(top[0]["age_h"], 1),
                    "newest_age_h": round(min(i["age_h"] for i in items), 1),
                    "strength_align": bool(strength_term * direction > 0),
                    "pre_move_sigma": round(pre_move, 2),
                    "sigma_pct": round(sigma / entry_px * 100.0, 2),
                }
            )
            open_until[pair] = exit_dt
            active.append(pair)
            entry_times.append(T)

    return {"trades": trades, "skipped": dict(skipped)}


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------
def _summary(trades: list[dict], risk: float = 0.005) -> dict:
    n = len(trades)
    if n == 0:
        return {
            "n": 0, "win_rate": 0.0, "profit_factor": 0.0, "expectancy_r": 0.0,
            "avg_win_r": 0.0, "avg_loss_r": 0.0, "payoff": 0.0, "total_r": 0.0,
            "max_dd_r": 0.0, "max_dd_pct": 0.0, "total_return_pct": 0.0, "t_stat": 0.0,
        }
    rs = [t["r"] for t in trades]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    gross_win = sum(wins)
    gross_loss = -sum(losses)
    pf = (gross_win / gross_loss) if gross_loss > 1e-12 else (float("inf") if gross_win > 0 else 0.0)
    eq_r = peak_r = max_dd_r = 0.0
    eq = peak = 1.0
    max_dd_pct = 0.0
    for r in rs:
        eq_r += r
        peak_r = max(peak_r, eq_r)
        max_dd_r = max(max_dd_r, peak_r - eq_r)
        eq *= (1.0 + risk * r)
        peak = max(peak, eq)
        max_dd_pct = max(max_dd_pct, 1.0 - eq / peak)
    mean_r = sum(rs) / n
    sd = math.sqrt(sum((r - mean_r) ** 2 for r in rs) / (n - 1)) if n > 1 else 0.0
    return {
        "n": n,
        "win_rate": round(len(wins) / n, 3),
        "profit_factor": round(pf, 2) if pf != float("inf") else 99.0,
        "expectancy_r": round(mean_r, 3),
        "avg_win_r": round(sum(wins) / len(wins), 3) if wins else 0.0,
        "avg_loss_r": round(sum(losses) / len(losses), 3) if losses else 0.0,
        "payoff": round((sum(wins) / len(wins)) / abs(sum(losses) / len(losses)), 2) if wins and losses else 0.0,
        "total_r": round(sum(rs), 2),
        "max_dd_r": round(max_dd_r, 2),
        "max_dd_pct": round(max_dd_pct * 100, 2),
        "total_return_pct": round((eq - 1.0) * 100, 2),
        "t_stat": round(mean_r / sd * math.sqrt(n), 2) if sd > 0 else 0.0,
    }


def _daily_sharpe(trades: list[dict], period_days: list[str], risk: float) -> float:
    if not trades or len(period_days) < 2:
        return 0.0
    by_day: dict[str, float] = defaultdict(float)
    for t in trades:
        by_day[t["exit_date"]] += risk * t["r"]
    rets = [by_day.get(d, 0.0) for d in period_days]
    n = len(rets)
    mean = sum(rets) / n
    var = sum((x - mean) ** 2 for x in rets) / (n - 1)
    sd = math.sqrt(var)
    if sd <= 1e-12:
        return 0.0
    return round(mean / sd * math.sqrt(252), 2)


def _metrics(trades: list[dict], p: dict, period_days: list[str]) -> dict:
    m = _summary(trades, float(p["risk_per_trade"]))
    m["sharpe"] = _daily_sharpe(trades, period_days, float(p["risk_per_trade"]))
    if trades:
        m["avg_holding_days"] = round(sum(t["holding_days"] for t in trades) / len(trades), 1)
        m["avg_planned_rr"] = round(sum(t["rr_planned"] for t in trades) / len(trades), 2)
        m["avg_confidence"] = round(sum(t["confidence"] for t in trades) / len(trades), 2)
    else:
        m["avg_holding_days"] = 0.0
        m["avg_planned_rr"] = 0.0
        m["avg_confidence"] = 0.0
    return m


def _group_metrics(trades: list[dict], key_fn, risk: float) -> dict:
    groups: dict[str, list[dict]] = defaultdict(list)
    for t in trades:
        groups[str(key_fn(t))].append(t)
    return {k: _summary(v, risk) for k, v in sorted(groups.items())}


def run_backtest(
    conn: sqlite3.Connection,
    params: dict | None = None,
    start: str | date | None = None,
    end: str | date | None = None,
    with_sensitivity: bool = True,
) -> dict:
    base_params = dict(DEFAULT_PARAMS)
    base_params.update(params or {})
    ctx = prepare_context(conn, start=start, end=end, params=base_params)
    p = ctx["params"]
    risk = float(p["risk_per_trade"])

    sim = simulate(ctx, p)
    trades = sim["trades"]
    metrics = _metrics(trades, p, ctx["period_days"])

    mid_dt = ctx["start_dt"] + (ctx["end_dt"] - ctx["start_dt"]) / 2
    first_half = [t for t in trades if parse_iso(t["signal_time"]) < mid_dt]
    second_half = [t for t in trades if parse_iso(t["signal_time"]) >= mid_dt]
    halves = {
        "mid": iso(mid_dt),
        "first": _metrics(first_half, p, [d for d in ctx["period_days"] if d < mid_dt.date().isoformat()]),
        "second": _metrics(second_half, p, [d for d in ctx["period_days"] if d >= mid_dt.date().isoformat()]),
    }

    breakdown = {
        "pair": _group_metrics(trades, lambda t: t["pair"], risk),
        "direction": _group_metrics(trades, lambda t: t["direction"], risk),
        "exit_reason": _group_metrics(trades, lambda t: t["exit_reason"], risk),
        "month": _group_metrics(trades, lambda t: t["signal_time"][:7], risk),
    }

    cost_sensitivity: list[dict] = []
    grid: list[dict] = []
    if with_sensitivity:
        for mult in COST_MULTS:
            sp = dict(p)
            sp["cost_mult"] = mult
            s = simulate(ctx, sp)
            m = _metrics(s["trades"], sp, ctx["period_days"])
            cost_sensitivity.append({"cost_mult": mult, **m})
        for ms in GRID_MIN_SCORE:
            for hd in GRID_HOLD_DAYS:
                gp = dict(p)
                gp["min_score"] = ms
                gp["hold_days"] = hd
                gp["cost_mult"] = 1.0
                s = simulate(ctx, gp)
                m = _metrics(s["trades"], gp, ctx["period_days"])
                grid.append(
                    {
                        "min_score": ms, "hold_days": hd, "n": m["n"], "win_rate": m["win_rate"],
                        "expectancy_r": m["expectancy_r"], "profit_factor": m["profit_factor"],
                        "total_r": m["total_r"], "max_dd_r": m["max_dd_r"],
                    }
                )

    events_in_period = [e for e in ctx["events"] if ctx["start_dt"] <= e["time"] <= ctx["end_dt"]]
    high_in_period = sum(len(v) for v in ctx["high_events"].values())
    data_info = {
        "start": ctx["start_date"],
        "end": ctx["end_date"],
        "period_business_days": len(ctx["period_days"]),
        "series_first": ctx["dates"][0],
        "series_last": ctx["dates"][-1],
        "events_in_period": len(events_in_period),
        "candidates": len(ctx["cand_times"]),
        "high_impact_events": high_in_period,
        "skipped": sim["skipped"],
    }
    return {
        "params": p,
        "period": {"start": ctx["start_date"], "end": ctx["end_date"]},
        "data": data_info,
        "metrics": metrics,
        "halves": halves,
        "breakdown": breakdown,
        "cost_sensitivity": cost_sensitivity,
        "grid": grid,
        "trades": trades,
    }
