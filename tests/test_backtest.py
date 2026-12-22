"""Self-contained tests for the backtest engine (temp DBs, synthetic test data only).

Run:  .venv\\Scripts\\python.exe tests\\test_backtest.py
"""
from __future__ import annotations

import math
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.analysis.strength import compute_strength  # noqa: E402
from app.analysis.surprise import is_fx_relevant  # noqa: E402
from app.backtest import engine as E  # noqa: E402
from app.db import connect, init_db  # noqa: E402

PASSED = 0
BASE = {"EUR": 1.08, "GBP": 1.27, "JPY": 0.0062, "CHF": 1.15, "AUD": 0.65, "NZD": 0.54, "CAD": 0.72}


def check(cond: bool, msg: str) -> None:
    global PASSED
    if not cond:
        raise AssertionError(msg)
    PASSED += 1
    print(f"  ok - {msg}")


def bdays(start: date, n: int) -> list[date]:
    out: list[date] = []
    d = start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def new_db():
    tmp = tempfile.mkdtemp(prefix="fx_bt_")
    conn = connect(Path(tmp) / "t.db")
    init_db(conn)
    return conn


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def make_db(n_days: int = 32, wave: float = 0.004):
    conn = new_db()
    days = bdays(date(2026, 9, 7), n_days)
    for cur, base in BASE.items():
        for i, d in enumerate(days):
            # zero net drift over the 20-day lookback -> neutral currency strength in tests
            v = base * (1 + wave * math.sin(2 * math.pi * i / 20))
            conn.execute(
                "INSERT INTO macro_observations(series_id, obs_date, value, source) VALUES (?,?,?,?)",
                (f"FX_{cur}", d.isoformat(), round(v, 6), "test"),
            )
    conn.commit()
    return conn, days


def add_event(conn, country: str, title: str, when: datetime, forecast: str, actual: str,
              dir_: int, rank: int = 4) -> None:
    now = iso(when)
    conn.execute(
        """INSERT INTO calendar_events(event_key, country, title, event_time, impact, impact_rank,
               forecast, previous, actual, source, surprise_dir, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (f"test:{country}:{title}:{iso(when)}", country, title, iso(when),
         "High" if rank >= 4 else "Medium", rank, forecast, None, actual, "test", dir_, now, now),
    )
    conn.commit()


def scenario(conn, days):
    """Three USD positive 4-star surprises on days[22] at 10:00, 11:00 and 12:00 UTC (before the 14:00 CEST fix).

    A single 4-star surprise (0.6) is below the 1.25 score threshold; the three clustered
    surprises reach ~1.75 and trigger entries at 12:00.
    """
    t = datetime(days[22].year, days[22].month, days[22].day, tzinfo=timezone.utc)
    add_event(conn, "USD", "Non Farm Payrolls", t + timedelta(hours=10), "100K", "180K", 1)
    add_event(conn, "USD", "ISM Manufacturing PMI", t + timedelta(hours=11), "51.0", "54.0", 1)
    add_event(conn, "USD", "Retail Sales MoM", t + timedelta(hours=12), "0.4%", "0.9%", 1)
    return t


# ---------------------------------------------------------------------------
def test_fix_time_and_dst():
    print("[1] ECB fix time: 14:00 UTC in summer, 15:00 UTC in winter")
    check(E.eu_fix_time(date(2026, 7, 15)).hour == 14, "July fix at 14:00 UTC")
    check(E.eu_fix_time(date(2026, 12, 22)).hour == 15, "December fix at 15:00 UTC")


def test_exit_rules():
    print("[2] exit rules: SL/TP fills at order price, time exit, short side")
    ft = E.eu_fix_time(date(2026, 12, 22))
    series = [("d0", 1.0, ft), ("d1", 1.01, ft), ("d2", 1.05, ft), ("d3", 0.95, ft), ("d4", 1.0, ft)]
    check(E._simulate_exit(series, 0, 1, sl=0.98, tp=1.04, hold_days=5) == (2, 1.04, "target"), "long TP filled at TP")
    check(E._simulate_exit(series, 0, 1, sl=0.98, tp=1.10, hold_days=5) == (3, 0.98, "stop"), "long SL filled at SL")
    check(E._simulate_exit(series, 0, 1, sl=0.5, tp=2.0, hold_days=2) == (2, 1.05, "time"), "time exit at close")
    check(E._simulate_exit(series, 0, -1, sl=1.04, tp=0.96, hold_days=5) == (2, 1.04, "stop"), "short SL filled at SL")
    check(E._simulate_exit(series, 0, -1, sl=1.10, tp=0.99, hold_days=5) == (3, 0.99, "target"), "short TP filled at TP")


def test_signal_generation_and_entry_timing():
    print("[3] signal generation, entry at first fix after event, evidence only from the past")
    conn, days = make_db()
    scenario(conn, days)
    # noise event must be ignored as evidence
    add_event(conn, "USD", "EIA Crude Oil Stocks Change", datetime(days[21].year, days[21].month, days[21].day, 15, 30, tzinfo=timezone.utc), "100", "500", 1, rank=3)
    ctx = E.prepare_context(conn)
    sim = E.simulate(ctx)
    trades = sim["trades"]
    check(len(trades) >= 3, f"at least 3 trades issued (got {len(trades)})")
    t0 = trades[0]
    check(t0["signal_time"] == f"{days[22].isoformat()}T12:00:00Z", f"first trigger at 12:00 after 2nd surprise (got {t0['signal_time']})")
    check(t0["entry_date"] == days[22].isoformat(), f"event before 14:00 fix -> same-day entry (got {t0['entry_date']})")
    check(t0["direction"] == "SELL" and t0["pair"] == "EUR/USD", f"USD strength -> EUR/USD SELL (got {t0['pair']} {t0['direction']})")
    check(all("EIA" not in " ".join(t["evidence"]) for t in trades), "EIA oil event excluded from evidence")
    check(all(t["signal_time"][:10] >= days[20].isoformat() for t in trades), "no trades before the warm-up period ends")
    # sigma point-in-time: recompute from closes up to and including entry date
    s = ctx["series"]["EUR/USD"]
    e_idx = next(i for i, (d, _, _) in enumerate(s) if d == t0["entry_date"])
    closes = [s[j][1] for j in range(e_idx - 20, e_idx + 1)]
    rets = [math.log(closes[k + 1] / closes[k]) for k in range(len(closes) - 1)]
    mean = sum(rets) / len(rets)
    sd = math.sqrt(sum((x - mean) ** 2 for x in rets) / (len(rets) - 1))
    expected_sigma_pips = sd * closes[-1] / 0.0001
    check(abs(t0["sigma_pips"] - round(expected_sigma_pips, 1)) < 0.15, f"sigma uses only closes up to entry ({t0['sigma_pips']} vs {expected_sigma_pips:.1f} pips)")
    check(abs(t0["risk_pips"] - 1.2 * expected_sigma_pips) < 0.5, "risk = 1.2 * sigma")
    sigma_price = sd * closes[-1]
    expected_stop = t0["entry"] + 1.2 * sigma_price if t0["direction"] == "SELL" else t0["entry"] - 1.2 * sigma_price
    check(abs(t0["stop"] - expected_stop) < 2e-4, "stop = entry +/- 1.2 sigma on the correct side")
    conn.close()


def test_entry_after_fix_moves_to_next_day():
    print("[4] event after the fix -> entry at the next business day's fix")
    conn, days = make_db()
    t = datetime(days[22].year, days[22].month, days[22].day, tzinfo=timezone.utc)
    add_event(conn, "USD", "Non Farm Payrolls", t + timedelta(hours=14, minutes=30), "100K", "180K", 1)
    add_event(conn, "USD", "ISM Manufacturing PMI", t + timedelta(hours=15, minutes=0), "51.0", "54.0", 1)
    add_event(conn, "USD", "Retail Sales MoM", t + timedelta(hours=15, minutes=20), "0.4%", "0.9%", 1)
    ctx = E.prepare_context(conn)
    trades = E.simulate(ctx)["trades"]
    check(len(trades) >= 3, f"trades issued (got {len(trades)})")
    t0 = trades[0]
    check(t0["signal_time"] == f"{days[22].isoformat()}T15:20:00Z", f"trigger at 15:20 (got {t0['signal_time']})")
    check(t0["entry_date"] == days[23].isoformat(), f"entry next business day (got {t0['entry_date']})")
    conn.close()


def test_no_lookahead_truncation():
    print("[5] no look-ahead: truncating all data after cutoff leaves earlier entries identical")
    conn, days = make_db()
    scenario(conn, days)
    ctx = E.prepare_context(conn)
    full = E.simulate(ctx)["trades"]
    cutoff = days[22].isoformat()
    # truncated copy: drop everything strictly after the cutoff day
    conn2, _ = make_db()
    # copy rows from original DB up to the cutoff only
    for r in conn.execute("SELECT * FROM macro_observations WHERE obs_date <= ?", (cutoff,)):
        conn2.execute("INSERT OR REPLACE INTO macro_observations(series_id, obs_date, value, source) VALUES (?,?,?,?)",
                      (r["series_id"], r["obs_date"], r["value"], r["source"]))
    for r in conn.execute("SELECT * FROM calendar_events WHERE event_time <= ?", (cutoff + "T23:59:59Z",)):
        cols = ["event_key", "country", "title", "event_time", "impact", "impact_rank", "forecast",
                "previous", "actual", "source", "surprise_dir", "created_at", "updated_at"]
        conn2.execute(
            f"INSERT INTO calendar_events({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
            tuple(r[c] for c in cols),
        )
    conn2.commit()
    trunc = E.simulate(E.prepare_context(conn2))["trades"]
    keys = ("pair", "direction", "signal_time", "entry_date", "entry", "stop", "target", "sigma_pips", "score", "confidence")
    full_early = [tuple(t[k] for k in keys) for t in full if t["entry_date"] <= cutoff]
    trunc_early = [tuple(t[k] for k in keys) for t in trunc if t["entry_date"] <= cutoff]
    check(len(full_early) > 0, f"there are entries before cutoff ({len(full_early)})")
    check(full_early == trunc_early, "entries before cutoff identical with and without future data")
    conn.close()
    conn2.close()


def test_strength_point_in_time():
    print("[6] strength as-of is identical to computing on truncated data")
    conn, days = make_db()
    cutoff = days[22].isoformat()
    s1 = {r["currency"]: r["score"] for r in compute_strength(conn, as_of=cutoff)["rows"]}
    conn.execute("DELETE FROM macro_observations WHERE obs_date > ?", (cutoff,))
    conn.commit()
    s2 = {r["currency"]: r["score"] for r in compute_strength(conn)["rows"]}
    check(s1 == s2, "compute_strength(as_of=D) == compute_strength on data truncated at D")


def test_cost_sensitivity():
    print("[7] costs: 0x gives higher R than 1x by cost_pips / risk_pips")
    conn, days = make_db()
    scenario(conn, days)
    ctx = E.prepare_context(conn)
    t0 = E.simulate(ctx, {"cost_mult": 0.0})["trades"][0]
    t1 = E.simulate(ctx, {"cost_mult": 1.0})["trades"][0]
    t2 = E.simulate(ctx, {"cost_mult": 2.0})["trades"][0]
    check(t0["cost_pips"] == 0 and t1["cost_pips"] == E.DEFAULT_COST_PIPS[t1["pair"]], "cost applied per pair")
    check(abs((t0["r"] - t1["r"]) - t1["cost_pips"] / t1["risk_pips"]) < 0.01, "1x cost reduces R by cost/risk")
    check(abs((t1["r"] - t2["r"]) - t1["cost_pips"] / t1["risk_pips"]) < 0.01, "2x cost reduces R by another cost/risk")


def test_event_risk_gate():
    print("[8] a 4-star event within 45 min blocks new entries for its currency")
    conn, days = make_db()
    t = scenario(conn, days)
    add_event(conn, "EUR", "ECB Rate Decision", t + timedelta(hours=12, minutes=20), "2.5%", "2.75%", 1)
    ctx = E.prepare_context(conn)
    sim = E.simulate(ctx)
    check(sim["skipped"].get("event_risk", 0) >= 1, "event_risk skip recorded")
    check(all(not (x["signal_time"] == f"{days[22].isoformat()}T12:00:00Z" and "EUR" in x["pair"]) for x in sim["trades"]),
          "EUR pairs not entered at 12:00 (ECB event at 12:20)")
    check(any(x["pair"] == "USD/JPY" for x in sim["trades"]), "non-EUR pair still traded at 12:00")
    conn.close()


def test_noise_filter():
    print("[9] FX relevance filter")
    check(not is_fx_relevant("EIA Crude Oil Stocks Change"), "EIA crude oil excluded")
    check(not is_fx_relevant("52-Week Bill Auction Bid-to-Cover"), "bond auction excluded")
    check(not is_fx_relevant("MBA 30-Year Mortgage Rate"), "MBA mortgage rate excluded")
    check(is_fx_relevant("Non Farm Payrolls"), "NFP included")
    check(is_fx_relevant("ECB Rate Decision"), "ECB decision included")


def test_metrics_math():
    print("[10] metrics math sanity")
    trades = [
        {"r": 1.6, "exit_date": "2026-10-01", "holding_days": 3},
        {"r": -1.0, "exit_date": "2026-10-02", "holding_days": 2},
        {"r": -1.0, "exit_date": "2026-10-05", "holding_days": 4},
        {"r": 1.6, "exit_date": "2026-10-06", "holding_days": 3},
    ]
    s = E._summary(trades, 0.005)
    check(s["n"] == 4 and s["win_rate"] == 0.5, "n and win rate")
    check(abs(s["expectancy_r"] - 0.3) < 1e-9, "expectancy = mean(R) = 0.3")
    check(abs(s["profit_factor"] - 1.6) < 1e-9, "profit factor = 3.2 / 2.0 = 1.6")
    check(s["max_dd_r"] == 2.0, "max drawdown in R = 2.0")
    check(s["total_r"] == 1.2, "total R = 1.2")
    check(E._summary([], 0.005)["n"] == 0, "empty metrics handled")


def main() -> int:
    tests = [
        test_fix_time_and_dst, test_exit_rules, test_signal_generation_and_entry_timing,
        test_entry_after_fix_moves_to_next_day, test_no_lookahead_truncation,
        test_strength_point_in_time, test_cost_sensitivity, test_event_risk_gate,
        test_noise_filter, test_metrics_math,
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
