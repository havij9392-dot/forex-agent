from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from ..config import PAIRS
from ..db import record_source
from ..util import iso
from .http import get_with_retry, make_client

BASE_URL = "https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/"
SOURCE_NAME = "swissquote_quotes"
PREFERRED_PROFILES = ("prime", "standard", "premium", "elite")


def _fetch_pair(pair: str) -> tuple[str, dict | None, str]:
    url = BASE_URL + pair
    try:
        with make_client(timeout=20) as client:
            resp = get_with_retry(client, url, attempts=2)
            data = resp.json()
        if not isinstance(data, list) or not data:
            raise ValueError("empty quote payload")
        topo = data[0]
        prices = topo.get("spreadProfilePrices") or []
        if not prices:
            raise ValueError("no spread profile prices")
        pick = None
        for profile in PREFERRED_PROFILES:
            pick = next((p for p in prices if p.get("spreadProfile") == profile), None)
            if pick:
                break
        pick = pick or prices[0]
        bid, ask = float(pick["bid"]), float(pick["ask"])
        ts = datetime.fromtimestamp(int(topo["ts"]) / 1000, tz=timezone.utc)
        return pair, {"bid": bid, "ask": ask, "ts": iso(ts)}, ""
    except Exception as exc:  # noqa: BLE001
        return pair, None, f"{type(exc).__name__}: {exc}"


def collect_quotes(conn: sqlite3.Connection) -> dict:
    stats = {"pairs_ok": 0, "pairs_err": 0}
    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(_fetch_pair, PAIRS))
    for pair, quote, err in results:
        if not quote:
            stats["pairs_err"] += 1
            errors.append(f"{pair}: {err}")
            continue
        conn.execute(
            "INSERT OR IGNORE INTO quotes(pair, ts, bid, ask, mid, spread, source) VALUES (?,?,?,?,?,?,?)",
            (pair, quote["ts"], quote["bid"], quote["ask"], (quote["bid"] + quote["ask"]) / 2,
             round(quote["ask"] - quote["bid"], 6), "swissquote"),
        )
        stats["pairs_ok"] += 1

    ok = stats["pairs_ok"] > 0
    record_source(conn, SOURCE_NAME, "quote", BASE_URL, ok, "; ".join(errors)[:500] if not ok else "")
    conn.commit()
    return stats
