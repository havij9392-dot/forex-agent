from __future__ import annotations

import sqlite3

from ..config import CURRENCIES

# Series FX_<CUR> stores the USD value of one unit of that currency (from ECB reference rates).
FX_SERIES: tuple[str, ...] = ("EUR", "GBP", "JPY", "CHF", "AUD", "NZD", "CAD")
MOMENTUM_LOOKBACK = 20
W_RATE = 0.65
W_MOMENTUM = 0.35


def _latest(conn: sqlite3.Connection, series_id: str, as_of: str | None = None) -> tuple[str, float] | None:
    if as_of:
        row = conn.execute(
            "SELECT obs_date, value FROM macro_observations WHERE series_id = ? AND obs_date <= ? "
            "AND value IS NOT NULL ORDER BY obs_date DESC LIMIT 1",
            (series_id, as_of),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT obs_date, value FROM macro_observations WHERE series_id = ? AND value IS NOT NULL "
            "ORDER BY obs_date DESC LIMIT 1",
            (series_id,),
        ).fetchone()
    return (row["obs_date"], float(row["value"])) if row else None


def _momentum(
    conn: sqlite3.Connection, series_id: str, lookback: int = MOMENTUM_LOOKBACK, as_of: str | None = None
) -> float | None:
    if as_of:
        rows = conn.execute(
            "SELECT obs_date, value FROM macro_observations WHERE series_id = ? AND obs_date <= ? "
            "AND value IS NOT NULL ORDER BY obs_date DESC LIMIT ?",
            (series_id, as_of, lookback + 1),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT obs_date, value FROM macro_observations WHERE series_id = ? ORDER BY obs_date DESC LIMIT ?",
            (series_id, lookback + 1),
        ).fetchall()
    rows = [r for r in rows if r["value"] is not None]
    if len(rows) < lookback + 1:
        return None
    latest, base = float(rows[0]["value"]), float(rows[-1]["value"])
    if base == 0:
        return None
    return (latest / base - 1.0) * 100.0


def _zscore(values: dict[str, float]) -> dict[str, float]:
    if not values:
        return {}
    mean = sum(values.values()) / len(values)
    var = sum((v - mean) ** 2 for v in values.values()) / len(values)
    sd = var ** 0.5
    if sd < 1e-12:
        return {k: 0.0 for k in values}
    return {k: (v - mean) / sd for k, v in values.items()}


def compute_strength(conn: sqlite3.Connection, as_of: str | None = None) -> dict:
    """MVP currency strength: policy-rate level (BIS) + 20-day FX momentum (ECB rates).

    USD momentum is approximated as the negative equal-weighted average of the seven
    other currencies' momentum (no free broad dollar index source is wired yet).
    Inflation, growth and yield differentials arrive in phase 2.

    When `as_of` (YYYY-MM-DD) is given, only observations on or before that date are
    used, which makes the calculation point-in-time for backtesting.
    """
    policy: dict[str, tuple[str, float]] = {}
    for cur in CURRENCIES:
        latest = _latest(conn, f"CBPOL_{cur}", as_of)
        if latest:
            policy[cur] = latest

    momentum: dict[str, float] = {}
    for cur in FX_SERIES:
        mom = _momentum(conn, f"FX_{cur}", MOMENTUM_LOOKBACK, as_of)
        if mom is not None:
            momentum[cur] = mom
    if momentum:
        momentum["USD"] = -sum(momentum.values()) / len(momentum)

    rate_z = _zscore({c: v for c, (_, v) in policy.items()})
    mom_z = _zscore(momentum)

    rows = []
    for cur in CURRENCIES:
        rz, mz = rate_z.get(cur), mom_z.get(cur)
        if rz is None and mz is None:
            continue
        if rz is not None and mz is not None:
            z = W_RATE * rz + W_MOMENTUM * mz
        else:
            z = rz if rz is not None else mz
        score = max(0.0, min(100.0, 50.0 + 18.0 * z))
        rate_date, rate_val = policy.get(cur, (None, None))
        rows.append(
            {
                "currency": cur,
                "score": round(score, 1),
                "z": round(z, 2),
                "policy_rate": rate_val,
                "policy_date": rate_date,
                "momentum_20d_pct": round(momentum[cur], 2) if cur in momentum else None,
            }
        )
    rows.sort(key=lambda r: r["score"], reverse=True)
    return {"rows": rows, "as_of": _latest(conn, "DGS2", as_of)}
