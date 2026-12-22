from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import feedparser

from ..db import record_source, save_raw
from ..pipeline.enrich import enrich_news
from ..util import iso, short_hash, strip_html, utcnow
from .http import get_with_retry, make_client

# tier 1 = official central bank / institution, tier 3 = general financial media
FEEDS: tuple[dict, ...] = (
    {"name": "fed_press", "url": "https://www.federalreserve.gov/feeds/press_all.xml", "tier": 1},
    {"name": "ecb_press", "url": "https://www.ecb.europa.eu/rss/press.html", "tier": 1},
    {"name": "boj_whatsnew", "url": "https://www.boj.or.jp/en/rss/whatsnew.xml", "tier": 1},
    {"name": "bis_press", "url": "https://www.bis.org/doclist/all_pressrels.rss", "tier": 1},
    {"name": "marketwatch_top", "url": "https://feeds.content.dowjones.io/public/rss/mw_topstories", "tier": 3},
)


def _entry_time(entry: dict) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        st = entry.get(key)
        if st:
            return datetime(*st[:6], tzinfo=timezone.utc)
    return None


def collect_rss(conn: sqlite3.Connection) -> dict:
    stats = {"feeds_ok": 0, "feeds_err": 0, "new_items": 0}
    with make_client() as client:
        for feed in FEEDS:
            name, url, tier = feed["name"], feed["url"], feed["tier"]
            try:
                resp = get_with_retry(client, url, attempts=3)
            except Exception as exc:  # noqa: BLE001 - keep the pipeline alive on any source failure
                record_source(conn, name, "rss", url, False, f"{type(exc).__name__}: {exc}")
                stats["feeds_err"] += 1
                conn.commit()
                continue

            record_source(conn, name, "rss", url, True)
            stats["feeds_ok"] += 1
            body = resp.text
            save_raw(conn, name, url, body)
            parsed = feedparser.parse(body)
            now = iso(utcnow())

            for entry in parsed.entries:
                title = strip_html(entry.get("title"))
                if not title:
                    continue
                link = str(entry.get("link") or "")
                external_id = str(
                    entry.get("id") or link or short_hash(title + str(entry.get("published", "")))
                )
                published = _entry_time(entry) or utcnow()
                summary = strip_html(entry.get("summary") or entry.get("description") or "")[:3000]
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO news_items
                        (source, source_url, external_id, published_at, fetched_at, title, summary, url)
                    VALUES (?,?,?,?,?,?,?,?)
                    """,
                    (name, url, external_id, iso(published), now, title, summary, link),
                )
                if cur.rowcount:
                    enrich_news(conn, int(cur.lastrowid), title, summary, name, tier)
                    stats["new_items"] += 1
            conn.commit()
    return stats
