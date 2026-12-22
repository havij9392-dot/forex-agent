from __future__ import annotations

import re
import sqlite3

from ..db import audit
from ..util import iso, strip_html, utcnow
from ..collectors.http import get_with_retry, make_client

MAX_CHARS = 6000
_SKIP_RE = re.compile(r"<(script|style|noscript|nav|header|footer|svg)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_P_RE = re.compile(r"<p[^>]*>(.*?)</p>", re.IGNORECASE | re.DOTALL)
_META_RE = re.compile(
    r'<meta[^>]+(?:name|property)=["\'](?:description|og:description)["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)


def extract_main_text(html: str) -> str:
    cleaned = _SKIP_RE.sub(" ", html)
    paragraphs = [strip_html(p) for p in _P_RE.findall(cleaned)]
    paragraphs = [p for p in paragraphs if len(p) >= 40]
    text = "\n".join(paragraphs)
    if len(text) < 200:
        meta = _META_RE.search(html)
        if meta:
            text = strip_html(meta.group(1))
    return text[:MAX_CHARS]


def fetch_content(conn: sqlite3.Connection, url: str) -> str | None:
    """Download an HTML article and return its main text (PDFs and failures return None)."""
    if not url or not url.lower().startswith("http"):
        return None
    if url.lower().split("?")[0].endswith(".pdf"):
        return None
    try:
        with make_client(timeout=30) as client:
            resp = get_with_retry(client, url, attempts=2)
        ctype = (resp.headers.get("content-type") or "").lower()
        if "html" not in ctype and "xml" not in ctype and "<html" not in resp.text[:500].lower():
            return None
        text = extract_main_text(resp.text)
        return text or None
    except Exception as exc:  # noqa: BLE001
        audit(conn, "fulltext_failed", f"{url[:150]} {type(exc).__name__}: {exc}")
        return None


def ensure_content(conn: sqlite3.Connection, news: dict) -> str:
    """Return stored content, fetching it once for important official items when missing."""
    content = news.get("content") or ""
    if content:
        return content
    if not news.get("url"):
        return ""
    text = fetch_content(conn, news["url"])
    if text:
        conn.execute(
            "UPDATE news_items SET content = ?, content_fetched_at = ? WHERE id = ?",
            (text, iso(utcnow()), news["id"]),
        )
        conn.commit()
    return text or ""
