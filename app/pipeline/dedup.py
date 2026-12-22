from __future__ import annotations

import re
import sqlite3
from datetime import timedelta

from ..util import iso, utcnow

_NON_ALNUM = re.compile(r"[^a-z0-9 ]+")
_WS = re.compile(r"\s+")
LOOKBACK_HOURS = 72
JACCARD_THRESHOLD = 0.8
MIN_SHARED_TOKENS = 4


def normalize_title(title: str) -> str:
    text = title.lower()
    text = _NON_ALNUM.sub(" ", text)
    return _WS.sub(" ", text).strip()


def tokens(title: str) -> set[str]:
    return {w for w in normalize_title(title).split() if len(w) >= 4}


def check_and_mark(conn: sqlite3.Connection, news_id: int, title: str) -> tuple[bool, int]:
    """Mark news item as duplicate of a recent item when title is identical or near-identical.

    Returns (is_duplicate, cluster_id).
    """
    norm = normalize_title(title)
    toks = tokens(title)
    cutoff = iso(utcnow() - timedelta(hours=LOOKBACK_HOURS))
    rows = conn.execute(
        """
        SELECT id, cluster_id, title FROM news_items
        WHERE id <> ? AND is_duplicate = 0 AND published_at >= ?
        ORDER BY published_at DESC LIMIT 500
        """,
        (news_id, cutoff),
    ).fetchall()

    for row in rows:
        other_norm = normalize_title(row["title"])
        is_dup = other_norm == norm
        if not is_dup and toks:
            other_toks = tokens(row["title"])
            if other_toks:
                shared = len(toks & other_toks)
                union = len(toks | other_toks)
                if union and shared >= MIN_SHARED_TOKENS and (shared / union) >= JACCARD_THRESHOLD:
                    is_dup = True
        if is_dup:
            cluster_id = row["cluster_id"] or row["id"]
            conn.execute(
                "UPDATE news_items SET is_duplicate = 1, cluster_id = ? WHERE id = ?",
                (cluster_id, news_id),
            )
            return True, int(cluster_id)

    conn.execute("UPDATE news_items SET cluster_id = ? WHERE id = ?", (news_id, news_id))
    return False, news_id
