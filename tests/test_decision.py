"""Self-contained tests for the decision engine.

Run:  .venv\\Scripts\\python.exe tests\\test_decision.py
Uses throw-away temp databases; never touches data/forex.db.
"""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.analysis import decision as D  # noqa: E402
from app.db import connect, init_db  # noqa: E402

NOW = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)  # Tuesday
PASSED = 0
_SEQ = 0


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def new_db():
    tmp = tempfile.mkdtemp(prefix="fx_test_")
    conn = connect(Path(tmp) / "t.db")
    init_db(conn)
    return conn


def add_quote(conn, pair: str, mid: float, spread_pips: float = 1.2, ts: datetime | None = None) -> None:
    ts = ts or (NOW - timedelta(minutes=2))
    pip = D.pip_size(pair)
    half = spread_pips * pip / 2.0
    bid, ask = round(mid - half, 6), round(mid + half, 6)
    conn.execute(
        "INSERT OR REPLACE INTO quotes(pair, ts, bid, ask, mid, spread, source) VALUES (?,?,?,?,?,?,?)",
        (pair, iso(ts), bid, ask, mid, round(ask - bid, 6), "test"),
    )
    conn.commit()


def add_analysis(conn, title: str, published: datetime, currencies: list[dict],
                 contradictions: list[str] | None = None, source: str = "test") -> int:
    global _SEQ
    _SEQ += 1
    cur = conn.execute(
        "INSERT INTO news_items(source, external_id, published_at, fetched_at, title, url, importance) "
        "VALUES (?,?,?,?,?,?,4)",
        (source, f"{title}|{iso(published)}|{_SEQ}", iso(published), iso(NOW), title, "https://example.com/news",),
    )
    nid = cur.lastrowid
    payload = {
        "relevant": True, "summary_fa": "خلاصه تست", "currencies": currencies,
        "contradictions": contradictions or [], "needs_more_data": False,
    }
    conf = max([c["confidence"] for c in currencies], default=0.0)
    conn.execute(
        "INSERT INTO analyses(news_id, kind, model, prompt_version, output_json, confidence, created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (nid, "llm", "test:model", "v1", json.dumps(payload, ensure_ascii=False), conf, iso(NOW)),
    )
    conn.commit()
    return nid


def add_event(conn, country: str, title: str, event_time: datetime, impact_rank: int = 4,
              forecast: str | None = None, actual: str | None = None, surprise_dir: int | None = None) -> None:
    now_iso = iso(NOW)
    conn.execute(
        """INSERT INTO calendar_events(event_key, country, title, event_time, impact, impact_rank,
               forecast, previous, actual, source, surprise_dir, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (f"test:{title}:{iso(event_time)}", country, title, iso(event_time),
         "High" if impact_rank >= 4 else "Medium", impact_rank, forecast, None, actual, "test",
         surprise_dir, now_iso, now_iso),
    )
    conn.commit()


def bullish_eur(conn, hours_ago: float = 2.0, conf: float = 0.9) -> None:
    add_analysis(conn, "ECB hikes rates by 25bp", NOW - timedelta(hours=hours_ago), [
        {"currency": "EUR", "direction": 2, "confidence": conf, "horizon": "swing",
         "channel": "rate_expectations", "reason_fa": "افزایش نرخ بهره"},
        {"currency": "USD", "direction": -1, "confidence": 0.8, "horizon": "swing",
         "channel": "rate_expectations", "reason_fa": "کاهش اختلاف نرخ بهره"},
    ])


def bearish_eur(conn, published: datetime, conf: float = 0.95) -> None:
    add_analysis(conn, f"ECB signals cuts ({iso(published)})", published, [
        {"currency": "EUR", "direction": -2, "confidence": conf, "horizon": "swing",
         "channel": "rate_expectations", "reason_fa": "چرخش به سمت کاهش نرخ"},
        {"currency": "USD", "direction": 1, "confidence": 0.85, "horizon": "swing",
         "channel": "rate_expectations", "reason_fa": "واگرایی سیاست پولی"},
    ])


def result_for(res: dict, pair: str) -> dict:
    return next(r for r in res["results"] if r["pair"] == pair)


def check(cond: bool, msg: str) -> None:
    global PASSED
    if not cond:
        raise AssertionError(msg)
    PASSED += 1
    print(f"  ok - {msg}")


# ---------------------------------------------------------------------------
def test_signal_issued_and_hold():
    print("[1] strong bullish EUR -> BUY EUR/USD, then HOLD on re-run")
    conn = new_db()
    add_quote(conn, "EUR/USD", 1.0700)
    for pair, mid in (("GBP/USD", 1.2790), ("USD/JPY", 161.65), ("USD/CHF", 0.8646),
                      ("AUD/USD", 0.6500), ("NZD/USD", 0.5386), ("USD/CAD", 1.4347),
                      ("EUR/GBP", 0.8367), ("EUR/JPY", 173.0), ("GBP/JPY", 206.77)):
        add_quote(conn, pair, mid)
    bullish_eur(conn)
    res = D.run_decisions(conn, now=NOW)
    r = result_for(res, "EUR/USD")
    check(r["action"] == "BUY" and r["reason_code"] == "SIGNAL_ISSUED", f"EUR/USD BUY issued (got {r['action']}/{r['reason_code']})")
    sig = r["signal"]
    check(sig["entry_low"] < sig["entry_high"], "entry zone ordered")
    check(sig["stop_loss"] < sig["entry_low"] < sig["take_profit"], "SL < entry < TP for BUY")
    check(sig["risk_reward"] >= 1.5, f"R:R {sig['risk_reward']} >= 1.5")
    check(sig["grade"] in ("A", "B", "C"), f"grade {sig['grade']}")
    issued_pairs = {r["pair"] for r in res["results"] if r["action"] in ("BUY", "SELL")}
    check(issued_pairs == {"EUR/USD", "EUR/GBP", "EUR/JPY"}, f"EUR pairs are the ones with enough evidence (got {sorted(issued_pairs)})")
    check(conn.execute("SELECT COUNT(*) c FROM decisions").fetchone()["c"] == 10, "10 decision rows stored")
    ev = conn.execute("SELECT status FROM signal_events WHERE signal_uid = ?", (sig["signal_uid"],)).fetchall()
    check([e["status"] for e in ev] == ["Active"], "signal_events has the Active event")

    res2 = D.run_decisions(conn, now=NOW + timedelta(minutes=1))
    r2 = result_for(res2, "EUR/USD")
    check(r2["action"] == "HOLD" and r2["reason_code"] == "ACTIVE_SIGNAL", f"re-run HOLD/ACTIVE_SIGNAL (got {r2['action']}/{r2['reason_code']})")
    check(conn.execute("SELECT COUNT(*) c FROM signals WHERE pair='EUR/USD'").fetchone()["c"] == 1, "no duplicate signal for EUR/USD")
    conn.close()


def test_capacity_limit():
    print("[1b] capacity: at most 3 active signals per run")
    conn = new_db()
    add_quote(conn, "EUR/USD", 1.0700)
    for pair, mid in (("GBP/USD", 1.2790), ("USD/JPY", 161.65), ("USD/CHF", 0.8646), ("AUD/USD", 0.6500)):
        add_quote(conn, pair, mid)
    bullish_eur(conn)
    add_analysis(conn, "Fed signals rate cuts", NOW - timedelta(hours=2), [
        {"currency": "USD", "direction": -2, "confidence": 0.95, "horizon": "swing",
         "channel": "rate_expectations", "reason_fa": "کاهش نرخ"},
        {"currency": "EUR", "direction": 1, "confidence": 0.8, "horizon": "swing",
         "channel": "rate_expectations", "reason_fa": "واگرایی سیاست"},
    ])
    res = D.run_decisions(conn, now=NOW)
    check(len(res["issued"]) == 3, f"3 signals issued (got {len(res['issued'])})")
    blocked = [x for x in res["results"] if x["reason_code"] == "MAX_OPEN_SIGNALS"]
    check(len(blocked) >= 1, "extra qualifying pairs blocked by MAX_OPEN_SIGNALS")
    conn.close()


def test_spread_gate():
    print("[2] wide spread -> NO_TRADE SPREAD_TOO_WIDE")
    conn = new_db()
    add_quote(conn, "EUR/USD", 1.0700, spread_pips=6.0)
    bullish_eur(conn)
    r = result_for(D.run_decisions(conn, now=NOW), "EUR/USD")
    check(r["action"] == "NO_TRADE" and r["reason_code"] == "SPREAD_TOO_WIDE", f"got {r['action']}/{r['reason_code']}")
    conn.close()


def test_stale_quote_gate():
    print("[3] stale quote -> NO_TRADE STALE_QUOTE")
    conn = new_db()
    add_quote(conn, "EUR/USD", 1.0700, ts=NOW - timedelta(hours=2))
    bullish_eur(conn)
    r = result_for(D.run_decisions(conn, now=NOW), "EUR/USD")
    check(r["action"] == "NO_TRADE" and r["reason_code"] == "STALE_QUOTE", f"got {r['action']}/{r['reason_code']}")
    conn.close()


def test_event_risk_gate():
    print("[4] high-impact EUR event in 20 min -> NO_TRADE EVENT_RISK")
    conn = new_db()
    add_quote(conn, "EUR/USD", 1.0700)
    bullish_eur(conn)
    add_event(conn, "EUR", "ECB Rate Decision", NOW + timedelta(minutes=20), impact_rank=4)
    r = result_for(D.run_decisions(conn, now=NOW), "EUR/USD")
    check(r["action"] == "NO_TRADE" and r["reason_code"] == "EVENT_RISK", f"got {r['action']}/{r['reason_code']}")
    conn.close()


def test_market_closed_gate():
    print("[5] weekend -> NO_TRADE MARKET_CLOSED")
    conn = new_db()
    sat = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)  # Saturday
    add_quote(conn, "EUR/USD", 1.0700, ts=sat - timedelta(minutes=2))
    add_analysis(conn, "ECB hikes rates", sat - timedelta(hours=2), [
        {"currency": "EUR", "direction": 2, "confidence": 0.9, "horizon": "swing", "channel": "rate_expectations", "reason_fa": "x"},
        {"currency": "USD", "direction": -1, "confidence": 0.8, "horizon": "swing", "channel": "rate_expectations", "reason_fa": "y"},
    ])
    r = result_for(D.run_decisions(conn, now=sat), "EUR/USD")
    check(r["action"] == "NO_TRADE" and r["reason_code"] == "MARKET_CLOSED", f"got {r['action']}/{r['reason_code']}")
    conn.close()


def test_no_evidence():
    print("[6] no evidence -> NO_TRADE NO_EVIDENCE (even with strong rates)")
    conn = new_db()
    add_quote(conn, "EUR/USD", 1.0700)
    # strength alone must never trigger a trade
    for cur, rate in (("USD", 5.0), ("CHF", 0.0), ("EUR", 2.0), ("GBP", 4.0),
                      ("JPY", 1.0), ("AUD", 4.5), ("NZD", 3.0), ("CAD", 2.5)):
        conn.execute(
            "INSERT INTO macro_observations(series_id, obs_date, value, source) VALUES (?,?,?,?)",
            (f"CBPOL_{cur}", "2026-12-15", rate, "test"),
        )
    conn.commit()
    res = D.run_decisions(conn, now=NOW)
    check(res["counts"]["issued"] == 0 and res["counts"]["hold"] == 0, "no signals from strength alone")
    check(all(r["reason_code"] == "NO_EVIDENCE" for r in res["results"]), "all pairs NO_EVIDENCE")
    conn.close()


def test_score_threshold():
    print("[7] tiny evidence -> NO_TRADE SCORE_BELOW_THRESHOLD")
    conn = new_db()
    add_quote(conn, "EUR/USD", 1.0700)
    add_analysis(conn, "Minor EUR comment", NOW - timedelta(hours=2), [
        {"currency": "EUR", "direction": 1, "confidence": 0.4, "horizon": "swing", "channel": "other", "reason_fa": "x"},
    ])
    r = result_for(D.run_decisions(conn, now=NOW), "EUR/USD")
    check(r["action"] == "NO_TRADE" and r["reason_code"] == "SCORE_BELOW_THRESHOLD", f"got {r['action']}/{r['reason_code']}")
    conn.close()


def test_conflicting_evidence():
    print("[8] mixed EUR news -> NO_TRADE CONFLICTING_EVIDENCE")
    conn = new_db()
    add_quote(conn, "EUR/USD", 1.0700)
    for _ in range(2):
        add_analysis(conn, "ECB hikes rates by 25bp", NOW - timedelta(hours=2), [
            {"currency": "EUR", "direction": 2, "confidence": 1.0, "horizon": "swing",
             "channel": "rate_expectations", "reason_fa": "x"},
            {"currency": "USD", "direction": -1, "confidence": 0.85, "horizon": "swing",
             "channel": "rate_expectations", "reason_fa": "y"},
        ])
    for _ in range(2):
        add_analysis(conn, "ECB doves push back on hikes", NOW - timedelta(hours=2), [
            {"currency": "EUR", "direction": -2, "confidence": 0.7, "horizon": "swing",
             "channel": "rate_expectations", "reason_fa": "x"},
            {"currency": "USD", "direction": 1, "confidence": 0.7, "horizon": "swing",
             "channel": "rate_expectations", "reason_fa": "y"},
        ])
    r = result_for(D.run_decisions(conn, now=NOW), "EUR/USD")
    check(r["action"] == "NO_TRADE" and r["reason_code"] == "CONFLICTING_EVIDENCE", f"got {r['action']}/{r['reason_code']}")
    conn.close()


def test_low_confidence():
    print("[9] strong but low-confidence evidence -> NO_TRADE LOW_CONFIDENCE")
    conn = new_db()
    add_quote(conn, "EUR/USD", 1.0700)
    for _ in range(2):
        add_analysis(conn, "ECB source hints at hike", NOW - timedelta(hours=2), [
            {"currency": "EUR", "direction": 2, "confidence": 0.45, "horizon": "swing",
             "channel": "rate_expectations", "reason_fa": "x"},
        ])
    r = result_for(D.run_decisions(conn, now=NOW), "EUR/USD")
    # composite = 2 * (2*0.45*0.962) = 1.73 > 1.25; conf = 0.45*1.0*0.989 = 0.445 < 0.60
    check(r["action"] == "NO_TRADE" and r["reason_code"] == "LOW_CONFIDENCE", f"got {r['action']}/{r['reason_code']}")
    conn.close()


def test_calendar_surprise_evidence():
    print("[10] positive USD surprises -> USD/CHF BUY")
    conn = new_db()
    add_quote(conn, "USD/CHF", 0.8646)
    add_quote(conn, "GBP/USD", 1.2790)
    add_quote(conn, "USD/JPY", 161.65)
    add_quote(conn, "AUD/USD", 0.6500)
    add_event(conn, "USD", "Nonfarm Payrolls", NOW - timedelta(hours=1), 4, "100K", "180K", 1)
    add_event(conn, "USD", "ISM Services PMI", NOW - timedelta(hours=1), 4, "51.0", "54.0", 1)
    add_event(conn, "USD", "Retail Sales MoM", NOW - timedelta(hours=1), 4, "0.4%", "0.9%", 1)
    res = D.run_decisions(conn, now=NOW)
    r = result_for(res, "USD/CHF")
    check(r["action"] == "BUY" and r["reason_code"] == "SIGNAL_ISSUED", f"USD/CHF BUY (got {r['action']}/{r['reason_code']})")
    check(any(e["type"] == "calendar" for e in r["features"]["evidence"]), "calendar surprise present in evidence")
    r_gbp = result_for(res, "GBP/USD")
    check(r_gbp["action"] in ("SELL", "NO_TRADE"), f"GBP/USD reacts to USD strength ({r_gbp['action']}/{r_gbp['reason_code']})")
    conn.close()


def test_lifecycle_stop_target_expiry():
    print("[11] lifecycle: SL -> Stopped, TP -> TargetHit, expiry -> Expired")
    # SL
    conn = new_db()
    add_quote(conn, "EUR/USD", 1.0700)
    bullish_eur(conn)
    res = D.run_decisions(conn, now=NOW)
    sig = result_for(res, "EUR/USD")["signal"]
    uid = sig["signal_uid"]
    add_quote(conn, "EUR/USD", 1.0600, ts=NOW + timedelta(minutes=5))
    ch = D.update_active_signals(conn, now=NOW + timedelta(minutes=10))
    row = conn.execute("SELECT status FROM signals WHERE signal_uid = ?", (uid,)).fetchone()
    check(row["status"] == "Stopped", f"SL hit -> Stopped (got {row['status']})")
    check(any(c["signal_uid"] == uid and c["status"] == "Stopped" for c in ch), "lifecycle change reported")
    ev = [e["status"] for e in conn.execute("SELECT status FROM signal_events WHERE signal_uid = ? ORDER BY id", (uid,))]
    check(ev == ["Active", "Stopped"], f"events {ev}")
    conn.close()

    # TP
    conn = new_db()
    add_quote(conn, "EUR/USD", 1.0700)
    bullish_eur(conn)
    res = D.run_decisions(conn, now=NOW)
    sig = result_for(res, "EUR/USD")["signal"]
    uid = sig["signal_uid"]
    add_quote(conn, "EUR/USD", sig["take_profit"] + 0.01, ts=NOW + timedelta(minutes=5))
    D.update_active_signals(conn, now=NOW + timedelta(minutes=10))
    row = conn.execute("SELECT status FROM signals WHERE signal_uid = ?", (uid,)).fetchone()
    check(row["status"] == "TargetHit", f"TP hit -> TargetHit (got {row['status']})")
    conn.close()

    # Expiry
    conn = new_db()
    add_quote(conn, "EUR/USD", 1.0700)
    bullish_eur(conn)
    res = D.run_decisions(conn, now=NOW)
    sig = result_for(res, "EUR/USD")["signal"]
    uid = sig["signal_uid"]
    ch = D.update_active_signals(conn, now=NOW + timedelta(hours=97))
    row = conn.execute("SELECT status FROM signals WHERE signal_uid = ?", (uid,)).fetchone()
    check(row["status"] == "Expired", f"after expiry -> Expired (got {row['status']})")
    check(ch and ch[0]["status"] == "Expired", "expiry reported")
    conn.close()


def test_invalidation_on_opposite_signal():
    print("[12] opposite evidence -> old BUY Invalidated, new SELL issued")
    conn = new_db()
    add_quote(conn, "EUR/USD", 1.0700)
    for pair, mid in (("GBP/USD", 1.2790), ("USD/JPY", 161.65)):
        add_quote(conn, pair, mid)
    bullish_eur(conn)
    res = D.run_decisions(conn, now=NOW)
    old = result_for(res, "EUR/USD")["signal"]
    later = NOW + timedelta(hours=30)
    bearish_eur(conn, later - timedelta(hours=1))
    bearish_eur(conn, later - timedelta(hours=2))
    add_quote(conn, "EUR/USD", 1.0700, ts=later - timedelta(minutes=2))
    add_quote(conn, "GBP/USD", 1.2790, ts=later - timedelta(minutes=2))
    add_quote(conn, "USD/JPY", 161.65, ts=later - timedelta(minutes=2))
    res2 = D.run_decisions(conn, now=later)
    r = result_for(res2, "EUR/USD")
    check(r["action"] == "SELL" and r["reason_code"] == "SIGNAL_ISSUED", f"new SELL issued (got {r['action']}/{r['reason_code']})")
    old_row = conn.execute("SELECT status FROM signals WHERE signal_uid = ?", (old["signal_uid"],)).fetchone()
    check(old_row["status"] == "Invalidated", f"old BUY invalidated (got {old_row['status']})")
    new_uid = r["signal"]["signal_uid"]
    check(new_uid != old["signal_uid"], "new uid differs")
    events = [e["status"] for e in conn.execute("SELECT status FROM signal_events WHERE signal_uid = ? ORDER BY id", (old["signal_uid"],))]
    check(events == ["Active", "Invalidated"], f"old events {events}")
    conn.close()


def main() -> int:
    tests = [
        test_signal_issued_and_hold, test_capacity_limit, test_spread_gate, test_stale_quote_gate,
        test_event_risk_gate, test_market_closed_gate, test_no_evidence, test_score_threshold,
        test_conflicting_evidence, test_low_confidence, test_calendar_surprise_evidence,
        test_lifecycle_stop_target_expiry, test_invalidation_on_opposite_signal,
    ]
    failed = 0
    for t in tests:
        try:
            t()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL - {t.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR - {t.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{PASSED} checks passed, {failed} test(s) failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
