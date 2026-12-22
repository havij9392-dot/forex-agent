from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_NUM_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*([KMB])?\s*(%)?\s*$", re.IGNORECASE)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    """UTC ISO string without microseconds, e.g. 2026-12-22T16:05:00Z."""
    return dt.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    """Parse ISO-8601 strings (with or without offset) into aware UTC datetime."""
    text = (value or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def short_hash(text: str, n: int = 16) -> str:
    return sha256(text)[:n]


def strip_html(text: str | None) -> str:
    if not text:
        return ""
    cleaned = _TAG_RE.sub(" ", text)
    cleaned = (
        cleaned.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
        .replace("&quot;", '"').replace("&#39;", "'").replace("&nbsp;", " ")
    )
    return _WS_RE.sub(" ", cleaned).strip()


def parse_number(text: str | None) -> tuple[float, str] | None:
    """Parse economic calendar values such as '0.4%', '-12.5K', '1.2M', '45.2'.

    Returns (value, unit) where unit is '%', 'K', 'M', 'B' or ''.
    """
    if text is None:
        return None
    raw = str(text).strip().replace("\u2212", "-").replace(",", "")
    if raw in ("", "-", "N/A", "n/a"):
        return None
    m = _NUM_RE.match(raw)
    if not m:
        return None
    value = float(m.group(1))
    suffix = (m.group(2) or "").upper()
    if suffix == "K":
        value *= 1_000.0
    elif suffix == "M":
        value *= 1_000_000.0
    elif suffix == "B":
        value *= 1_000_000_000.0
    unit = "%" if m.group(3) else suffix
    return value, unit
