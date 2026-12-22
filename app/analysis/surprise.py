from __future__ import annotations

import math
import sqlite3

from ..util import parse_number

MIN_HISTORY = 8
LOWER_IS_BETTER = ("unemployment", "jobless", "claims", "layoffs", "job cuts", "deficit",
                   "contraction", "borrowing")

# Releases that carry an actual/forecast number but are not FX fundamentals
# (energy inventories, bond auctions, weekly mortgage applications, retail sales surveys).
NOISE_TITLE_KEYWORDS = (
    "eia ", "api crude", "api gasoline", "crude oil stocks", "gasoline stocks", "distillate",
    "natural gas", "nopa", "soybean", "auction", "bid-to-cover", "allotted at high",
    "total accepted", "mba ", "redbook",
)


def is_fx_relevant(title: str) -> bool:
    """False for calendar rows that should never count as currency evidence."""
    t = (title or "").lower()
    return not any(k in t for k in NOISE_TITLE_KEYWORDS)


def polarity(title: str) -> int:
    """+1 when a higher number is better for the currency, -1 when lower is better."""
    lower = title.lower()
    return -1 if any(k in lower for k in LOWER_IS_BETTER) else 1


def _historical_sigma(
    conn: sqlite3.Connection, country: str, title: str, exclude_key: str
) -> tuple[float | None, int]:
    rows = conn.execute(
        """
        SELECT forecast, actual FROM calendar_events
        WHERE country = ? AND title = ? AND actual IS NOT NULL AND forecast IS NOT NULL
          AND event_key <> ?
        """,
        (country, title, exclude_key),
    ).fetchall()
    errors: list[float] = []
    for row in rows:
        f = parse_number(row["forecast"])
        a = parse_number(row["actual"])
        if f and a and f[1] == a[1]:
            errors.append(a[0] - f[0])
    n = len(errors)
    if n >= MIN_HISTORY:
        mean = sum(errors) / n
        variance = sum((e - mean) ** 2 for e in errors) / (n - 1)
        sd = math.sqrt(variance)
        if sd > 1e-9:
            return sd, n
    return None, n


def update_surprises(conn: sqlite3.Connection) -> int:
    """Recompute raw surprise (actual - forecast) and z-score when enough history exists.

    z is intentionally left NULL until MIN_HISTORY comparable releases are archived;
    we never fabricate a sigma.
    """
    rows = conn.execute(
        """
        SELECT id, event_key, country, title, forecast, actual
        FROM calendar_events
        WHERE actual IS NOT NULL AND forecast IS NOT NULL
        """
    ).fetchall()
    updated = 0
    for row in rows:
        f = parse_number(row["forecast"])
        a = parse_number(row["actual"])
        if not f or not a:
            conn.execute(
                "UPDATE calendar_events SET surprise_note = ? WHERE id = ?",
                ("عدد نامعتبر یا قابل مقایسه نیست", row["id"]),
            )
            continue
        if f[1] != a[1]:
            conn.execute(
                "UPDATE calendar_events SET surprise_z = NULL, surprise_dir = NULL, surprise_note = ? WHERE id = ?",
                (f"واحد ناهمخوان: forecast={row['forecast']} actual={row['actual']}", row["id"]),
            )
            continue

        diff = a[0] - f[0]
        if abs(diff) < 1e-12:
            direction = 0
        else:
            direction = (1 if diff > 0 else -1) * polarity(row["title"])
        sigma, n = _historical_sigma(conn, row["country"], row["title"], row["event_key"])
        z = round(diff / sigma, 2) if sigma else None
        sigma_label = "history" if sigma else "pending"
        note = f"diff={diff:+g}; sigma={sigma_label}; n={n}"
        conn.execute(
            "UPDATE calendar_events SET surprise_z = ?, surprise_dir = ?, surprise_note = ? WHERE id = ?",
            (z, direction, note, row["id"]),
        )
        updated += 1
    conn.commit()
    return updated
