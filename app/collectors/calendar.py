from __future__ import annotations

import sqlite3
from datetime import timedelta

from ..analysis.surprise import update_surprises
from ..config import CURRENCIES
from ..db import record_source, save_raw
from ..util import iso, parse_iso, short_hash, utcnow
from .http import get_with_retry, make_client

# Primary: TradingView public economic calendar JSON (has actual + forecast + previous).
TV_URL = (
    "https://economic-calendar.tradingview.com/events"
    "?from={frm}&to={to}&countries=US,EU,GB,JP,CH,AU,NZ,CA"
)
TV_SOURCE = "tv_calendar"
TV_HEADERS = {
    "Origin": "https://www.tradingview.com",
    "Referer": "https://www.tradingview.com/",
    "Accept": "application/json",
}
TV_IMPACT = {1: ("High", 4), 0: ("Medium", 3), -1: ("Low", 2)}

# Fallback: Forex Factory weekly JSON feed (forecast/previous only, no actual).
FF_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
FF_SOURCE = "ff_calendar"
FF_IMPACT = {"High": 4, "Medium": 3, "Low": 2, "Holiday": 1}

UNITS = ("%", "K", "M", "B")


def _fmt_value(value, unit) -> str | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        text = f"{value:g}" if isinstance(value, float) else str(value)
        if unit in UNITS:
            text += unit
        return text
    text = str(value).strip()
    return text or None


def _upsert_event(
    conn: sqlite3.Connection,
    event_key: str,
    currency: str,
    title: str,
    event_time_iso: str,
    impact: str,
    impact_rank: int,
    forecast: str | None,
    previous: str | None,
    actual: str | None,
    source: str,
    now: str,
) -> str:
    existing = conn.execute(
        "SELECT actual FROM calendar_events WHERE event_key = ?", (event_key,)
    ).fetchone()
    if existing is None:
        conn.execute(
            """
            INSERT INTO calendar_events
                (event_key, country, title, event_time, impact, impact_rank,
                 forecast, previous, actual, actual_at, source, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (event_key, currency, title, event_time_iso, impact, impact_rank,
             forecast, previous, actual, now if actual else None, source, now, now),
        )
        return "new"
    conn.execute(
        """
        UPDATE calendar_events
        SET forecast = COALESCE(?, forecast),
            previous = COALESCE(?, previous),
            impact = ?, impact_rank = ?, updated_at = ?
        WHERE event_key = ?
        """,
        (forecast, previous, impact, impact_rank, now, event_key),
    )
    if actual and not existing["actual"]:
        conn.execute(
            "UPDATE calendar_events SET actual = ?, actual_at = ?, updated_at = ? WHERE event_key = ?",
            (actual, now, now, event_key),
        )
        return "actual_added"
    return "updated"


def _ingest_tv_rows(conn: sqlite3.Connection, rows: list[dict], stats: dict, now: str) -> None:
    for row in rows:
        currency = str(row.get("currency") or "").upper().strip()
        title = str(row.get("title") or "").strip()
        date_s = str(row.get("date") or "")
        if not currency or not title or not date_s or currency not in CURRENCIES:
            continue
        try:
            event_time_iso = iso(parse_iso(date_s))
        except ValueError:
            continue
        tv_id = str(row.get("id") or "")
        event_key = f"tv:{tv_id}" if tv_id else short_hash(f"{currency}|{title}|{event_time_iso}")
        impact, rank = TV_IMPACT.get(int(row.get("importance", -1)), ("Low", 2))
        forecast = _fmt_value(row.get("forecast"), row.get("unit"))
        previous = _fmt_value(row.get("previous"), row.get("unit"))
        actual = _fmt_value(row.get("actual"), row.get("unit"))
        result = _upsert_event(
            conn, event_key, currency, title, event_time_iso, impact, rank,
            forecast, previous, actual, TV_SOURCE, now,
        )
        stats["events_seen"] += 1
        if result == "new":
            stats["events_new"] += 1
        elif result == "actual_added":
            stats["actuals_added"] += 1


def _collect_tv(conn: sqlite3.Connection, now: str) -> dict:
    stats = {"events_seen": 0, "events_new": 0, "actuals_added": 0}
    start = (utcnow() - timedelta(days=1)).strftime("%Y-%m-%dT00:00:00.000Z")
    end = (utcnow() + timedelta(days=8)).strftime("%Y-%m-%dT23:59:59.000Z")
    url = TV_URL.format(frm=start, to=end)
    with make_client(timeout=40) as client:
        resp = get_with_retry(client, url, attempts=3, pause=2.0, headers=TV_HEADERS)
    payload = resp.json()
    if payload.get("status") != "ok":
        raise ValueError(f"unexpected status: {payload.get('status')}")
    rows = payload.get("result") or []
    save_raw(conn, TV_SOURCE, url, resp.text)
    record_source(conn, TV_SOURCE, "calendar", url, True)

    _ingest_tv_rows(conn, rows, stats, now)
    conn.commit()
    return stats


def collect_calendar_history(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str | None = None,
    chunk_days: int = 30,
) -> dict:
    """Fetch PAST calendar months from TradingView (with actual values) for backtesting.

    TradingView's public calendar endpoint returns historical releases including
    actual/forecast/previous, so the backtest can replay real surprises point-in-time.
    Events are stored in the same `calendar_events` table with the same `tv:{id}` keys.
    """
    import time
    from datetime import date

    start = date.fromisoformat(start_date)
    end = date.fromisoformat(end_date) if end_date else utcnow().date()
    stats = {"chunks": 0, "chunks_err": 0, "events_seen": 0, "events_new": 0, "actuals_added": 0}
    errors: list[str] = []
    now = iso(utcnow())
    cur = start
    while cur <= end:
        chunk_end = min(cur + timedelta(days=chunk_days - 1), end)
        url = TV_URL.format(
            frm=cur.strftime("%Y-%m-%dT00:00:00.000Z"),
            to=chunk_end.strftime("%Y-%m-%dT23:59:59.000Z"),
        )
        try:
            with make_client(timeout=40) as client:
                resp = get_with_retry(client, url, attempts=3, pause=2.0, headers=TV_HEADERS)
            payload = resp.json()
            if payload.get("status") != "ok":
                raise ValueError(f"unexpected status: {payload.get('status')}")
            rows = payload.get("result") or []
            save_raw(conn, "tv_calendar_history", url, resp.text)
            _ingest_tv_rows(conn, rows, stats, now)
            conn.commit()
            stats["chunks"] += 1
        except Exception as exc:  # noqa: BLE001
            conn.rollback()
            stats["chunks_err"] += 1
            errors.append(f"{cur}..{chunk_end}: {type(exc).__name__}: {exc}")
        cur = chunk_end + timedelta(days=1)
        if cur <= end:
            time.sleep(1.0)
    ok = stats["chunks"] > 0 and not errors
    record_source(conn, "tv_calendar_history", "calendar", TV_URL, ok, "; ".join(errors)[:500])
    conn.commit()
    if stats["chunks"] > 0:
        update_surprises(conn)
    return stats


def _collect_ff(conn: sqlite3.Connection, now: str) -> dict:
    stats = {"events_seen": 0, "events_new": 0, "actuals_added": 0}
    with make_client(timeout=30) as client:
        resp = get_with_retry(client, FF_URL, attempts=2)
    rows = resp.json()
    save_raw(conn, FF_SOURCE, FF_URL, resp.text)
    record_source(conn, FF_SOURCE, "calendar", FF_URL, True)
    for row in rows:
        currency = str(row.get("country") or "").upper().strip()
        title = str(row.get("title") or "").strip()
        if not currency or not title:
            continue
        try:
            event_time_iso = iso(parse_iso(str(row.get("date") or "")))
        except ValueError:
            continue
        event_key = short_hash(f"{currency}|{title}|{event_time_iso}")
        impact = str(row.get("impact") or "").strip()
        rank = FF_IMPACT.get(impact, 1)
        result = _upsert_event(
            conn, event_key, currency, title, event_time_iso, impact, rank,
            str(row.get("forecast") or "").strip() or None,
            str(row.get("previous") or "").strip() or None,
            str(row.get("actual") or "").strip() or None,
            FF_SOURCE, now,
        )
        stats["events_seen"] += 1
        if result == "new":
            stats["events_new"] += 1
        elif result == "actual_added":
            stats["actuals_added"] += 1
    conn.commit()
    return stats


def collect_calendar(conn: sqlite3.Connection) -> dict:
    now = iso(utcnow())
    try:
        stats = _collect_tv(conn, now)
        stats["source"] = TV_SOURCE
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        record_source(conn, TV_SOURCE, "calendar", TV_URL, False, f"{type(exc).__name__}: {exc}")
        conn.commit()
        try:
            stats = _collect_ff(conn, now)
            stats["source"] = FF_SOURCE
        except Exception as exc2:  # noqa: BLE001
            conn.rollback()
            record_source(conn, FF_SOURCE, "calendar", FF_URL, False, f"{type(exc2).__name__}: {exc2}")
            conn.commit()
            return {"events_seen": 0, "events_new": 0, "actuals_added": 0, "error": str(exc2)}
    update_surprises(conn)
    return stats
