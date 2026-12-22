from __future__ import annotations

import json
from datetime import timedelta

from fastapi import FastAPI, Query

from ..config import CURRENCIES, get_settings
from ..db import connect
from ..util import iso, utcnow
from ..analysis.strength import compute_strength

app = FastAPI(title="Forex Fundamental Agent API", version="0.1.0")


def _rows(sql: str, params: tuple = ()) -> list[dict]:
    conn = connect()
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _one(sql: str, params: tuple = ()) -> dict | None:
    rows = _rows(sql, params)
    return rows[0] if rows else None


@app.get("/health")
def health() -> dict:
    s = get_settings()
    counts = {
        "news": _one("SELECT COUNT(*) AS c FROM news_items")["c"],
        "calendar_events": _one("SELECT COUNT(*) AS c FROM calendar_events")["c"],
        "quotes": _one("SELECT COUNT(*) AS c FROM quotes")["c"],
        "macro_observations": _one("SELECT COUNT(*) AS c FROM macro_observations")["c"],
        "decisions": _one("SELECT COUNT(*) AS c FROM decisions")["c"],
        "signals": _one("SELECT COUNT(*) AS c FROM signals")["c"],
        "active_signals": _one("SELECT COUNT(*) AS c FROM signals WHERE status = 'Active'")["c"],
    }
    last = _one("SELECT at, action FROM audit_log ORDER BY id DESC LIMIT 1")
    return {
        "status": "ok",
        "time_utc": iso(utcnow()),
        "llm_provider": s.llm_provider,
        "counts": counts,
        "last_audit": last,
    }


@app.get("/v1/news")
def news(limit: int = Query(20, ge=1, le=100), min_importance: int = Query(1, ge=1, le=5)) -> list[dict]:
    return _rows(
        """
        SELECT n.id, n.source, n.published_at, n.title, n.url, n.importance,
               COALESCE(e.currencies, '') AS currencies, COALESCE(e.topics, '') AS topics
        FROM news_items n LEFT JOIN news_entities e ON e.news_id = n.id
        WHERE n.is_duplicate = 0 AND n.importance >= ?
        ORDER BY n.published_at DESC LIMIT ?
        """,
        (min_importance, limit),
    )


@app.get("/v1/calendar")
def calendar(hours: int = Query(72, ge=1, le=720), min_impact: int = Query(1, ge=1, le=4)) -> list[dict]:
    now = iso(utcnow())
    end = iso(utcnow() + timedelta(hours=hours))
    marks = ",".join("?" for _ in CURRENCIES)
    return _rows(
        f"""
        SELECT country, title, event_time, impact, forecast, previous, actual,
               surprise_dir, surprise_z, surprise_note
        FROM calendar_events
        WHERE event_time BETWEEN ? AND ? AND impact_rank >= ? AND country IN ({marks})
        ORDER BY event_time ASC LIMIT 200
        """,
        (now, end, min_impact, *CURRENCIES),
    )


@app.get("/v1/quotes")
def quotes() -> list[dict]:
    return _rows(
        """
        SELECT q.pair, q.ts, q.bid, q.ask, q.spread
        FROM quotes q
        JOIN (SELECT pair, MAX(ts) AS ts FROM quotes GROUP BY pair) m
          ON m.pair = q.pair AND m.ts = q.ts
        ORDER BY q.pair
        """
    )


@app.get("/v1/macro/strength")
def strength() -> dict:
    conn = connect()
    try:
        return compute_strength(conn)
    finally:
        conn.close()


@app.get("/v1/decisions")
def decisions(limit: int = Query(50, ge=1, le=500), pair: str | None = None) -> list[dict]:
    if pair:
        return _rows(
            "SELECT * FROM decisions WHERE pair = ? ORDER BY id DESC LIMIT ?", (pair, limit)
        )
    return _rows("SELECT * FROM decisions ORDER BY id DESC LIMIT ?", (limit,))


@app.get("/v1/decisions/latest")
def decisions_latest() -> list[dict]:
    return _rows(
        """
        SELECT d.* FROM decisions d
        JOIN (SELECT pair, MAX(id) AS id FROM decisions GROUP BY pair) m ON m.id = d.id
        ORDER BY d.pair
        """
    )


@app.get("/v1/signals")
def signals(status: str | None = None, limit: int = Query(50, ge=1, le=200)) -> list[dict]:
    if status:
        return _rows(
            "SELECT * FROM signals WHERE status = ? ORDER BY issued_at DESC LIMIT ?", (status, limit)
        )
    return _rows(
        "SELECT * FROM signals ORDER BY issued_at DESC LIMIT ?", (limit,)
    )


@app.get("/v1/signals/{signal_uid}/events")
def signal_events(signal_uid: str) -> list[dict]:
    return _rows(
        "SELECT * FROM signal_events WHERE signal_uid = ? ORDER BY id ASC", (signal_uid,)
    )


@app.get("/v1/sources")
def sources() -> list[dict]:
    return _rows("SELECT * FROM sources ORDER BY kind, name")


@app.get("/v1/backtest/latest")
def backtest_latest() -> dict:
    row = _one("SELECT id, created_at, summary_json FROM backtest_runs ORDER BY id DESC LIMIT 1")
    if not row:
        return {"available": False}
    try:
        summary = json.loads(row["summary_json"] or "{}")
    except ValueError:
        summary = {}
    return {"available": True, "id": row["id"], "created_at": row["created_at"], "summary": summary}


@app.get("/v1/backtest/runs")
def backtest_runs(limit: int = Query(10, ge=1, le=50)) -> list[dict]:
    rows = _rows("SELECT id, created_at, params_json, summary_json FROM backtest_runs ORDER BY id DESC LIMIT ?", (limit,))
    out = []
    for r in rows:
        try:
            summary = json.loads(r["summary_json"] or "{}")
            params = json.loads(r["params_json"] or "{}")
        except ValueError:
            summary, params = {}, {}
        out.append({"id": r["id"], "created_at": r["created_at"], "params": params,
                    "period": summary.get("period"), "metrics": summary.get("metrics")})
    return out
