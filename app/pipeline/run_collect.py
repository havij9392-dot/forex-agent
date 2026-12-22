from __future__ import annotations

import sqlite3
import traceback

from ..collectors.calendar import collect_calendar
from ..collectors.macro import collect_macro
from ..collectors.prices import collect_quotes
from ..collectors.rss import collect_rss
from ..db import audit


def run_all(conn: sqlite3.Connection) -> dict:
    """Run every collector; a failing collector never stops the others."""
    results: dict[str, object] = {}
    steps = (
        ("rss", collect_rss),
        ("calendar", collect_calendar),
        ("quotes", collect_quotes),
        ("macro", collect_macro),
    )
    for name, func in steps:
        try:
            results[name] = func(conn)
        except Exception as exc:  # noqa: BLE001
            conn.rollback()
            results[name] = {"error": f"{type(exc).__name__}: {exc}"}
            audit(conn, f"collect_{name}_failed", traceback.format_exc()[-1500:])
        conn.commit()
    audit(conn, "collect", str(results)[:1500])
    conn.commit()
    return results
