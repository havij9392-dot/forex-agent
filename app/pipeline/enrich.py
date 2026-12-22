from __future__ import annotations

import sqlite3

from .classify import classify_text
from .dedup import check_and_mark


def enrich_news(
    conn: sqlite3.Connection, news_id: int, title: str, summary: str, source: str, tier: int
) -> dict:
    info = classify_text(title, summary, source, tier)
    conn.execute(
        """
        INSERT OR REPLACE INTO news_entities(news_id, currencies, countries, topics, importance)
        VALUES (?,?,?,?,?)
        """,
        (
            news_id,
            ",".join(info["currencies"]),
            ",".join(info["countries"]),
            ",".join(info["topics"]),
            info["importance"],
        ),
    )
    conn.execute("UPDATE news_items SET importance = ? WHERE id = ?", (info["importance"], news_id))
    check_and_mark(conn, news_id, title)
    return info
