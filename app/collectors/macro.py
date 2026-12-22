from __future__ import annotations

import csv
import io
import sqlite3
import zipfile
from datetime import date, datetime, timedelta

from ..config import BIS_AREAS
from ..db import record_source, save_raw
from ..util import iso, utcnow
from .http import get_with_retry, make_client

TREASURY_URL = (
    "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
    "daily-treasury-rates.csv/{year}/all?type=daily_treasury_yield_curve"
    "&field_tdr_date_value={year}&page&_format=csv"
)
NYFED_EFFR_URL = "https://markets.newyorkfed.org/api/rates/unsecured/effr/last/120.json"
CBOE_VIX_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"
FRANKFURTER_URL = "https://api.frankfurter.dev/v1/{start}..{end}?base=EUR&symbols=USD,GBP,JPY,CHF,AUD,NZD,CAD"
BIS_ZIP_URL = "https://data.bis.org/static/bulk/WS_CBPOL_csv_flat.zip"
KEEP_OBS = 400


def _insert(conn: sqlite3.Connection, series: str, obs_date: str, value: float, source: str, now: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO macro_observations(series_id, obs_date, value, source, fetched_at) VALUES (?,?,?,?,?)",
        (series, obs_date, value, source, now),
    )


def _collect_treasury(conn: sqlite3.Connection, now: str) -> dict:
    year = utcnow().year
    url = TREASURY_URL.format(year=year)
    try:
        with make_client(timeout=45) as client:
            resp = get_with_retry(client, url, attempts=3, pause=2.0)
        reader = csv.DictReader(io.StringIO(resp.text))
        rows = 0
        for row in reader:
            raw_date = (row.get("Date") or "").strip()
            try:
                d = datetime.strptime(raw_date, "%m/%d/%Y").date().isoformat()
            except ValueError:
                continue
            try:
                y2 = float(row.get("2 Yr") or "nan")
                y10 = float(row.get("10 Yr") or "nan")
            except ValueError:
                continue
            if y2 == y2:  # NaN check
                _insert(conn, "DGS2", d, y2, "us_treasury", now)
            if y10 == y10:
                _insert(conn, "DGS10", d, y10, "us_treasury", now)
            if y2 == y2 and y10 == y10:
                _insert(conn, "T10Y2Y", d, round(y10 - y2, 4), "us_treasury", now)
            rows += 1
        save_raw(conn, "us_treasury", url, resp.text)
        record_source(conn, "us_treasury", "macro", url, True)
        return {"ok": 1, "rows": rows}
    except Exception as exc:  # noqa: BLE001
        record_source(conn, "us_treasury", "macro", url, False, f"{type(exc).__name__}: {exc}")
        return {"ok": 0, "err": 1}


def _collect_nyfed(conn: sqlite3.Connection, now: str) -> dict:
    try:
        with make_client(timeout=30) as client:
            resp = get_with_retry(client, NYFED_EFFR_URL, attempts=3, pause=1.5)
        data = resp.json().get("refRates", [])
        rows = 0
        for item in data:
            eff_date = str(item.get("effectiveDate") or "").strip()
            try:
                value = float(item["percentRate"])
            except (KeyError, TypeError, ValueError):
                continue
            if eff_date:
                _insert(conn, "DFF", eff_date, value, "nyfed", now)
                rows += 1
        save_raw(conn, "nyfed_effr", NYFED_EFFR_URL, resp.text)
        record_source(conn, "nyfed_effr", "macro", NYFED_EFFR_URL, True)
        return {"ok": 1, "rows": rows}
    except Exception as exc:  # noqa: BLE001
        record_source(conn, "nyfed_effr", "macro", NYFED_EFFR_URL, False, f"{type(exc).__name__}: {exc}")
        return {"ok": 0, "err": 1}


def _collect_cboe(conn: sqlite3.Connection, now: str) -> dict:
    try:
        with make_client(timeout=45) as client:
            resp = get_with_retry(client, CBOE_VIX_URL, attempts=3, pause=1.5)
        reader = csv.DictReader(io.StringIO(resp.text))
        rows: list[tuple[str, float]] = []
        for row in reader:
            raw_date = (row.get("DATE") or "").strip()
            try:
                d = datetime.strptime(raw_date, "%m/%d/%Y").date().isoformat()
                close = float(row["CLOSE"])
            except (KeyError, TypeError, ValueError):
                continue
            rows.append((d, close))
        for d, close in rows[-KEEP_OBS:]:
            _insert(conn, "VIXCLS", d, close, "cboe", now)
        save_raw(conn, "cboe_vix", CBOE_VIX_URL, f"downloaded {len(resp.content)} bytes at {now}")
        record_source(conn, "cboe_vix", "macro", CBOE_VIX_URL, True)
        return {"ok": 1, "rows": len(rows[-KEEP_OBS:])}
    except Exception as exc:  # noqa: BLE001
        record_source(conn, "cboe_vix", "macro", CBOE_VIX_URL, False, f"{type(exc).__name__}: {exc}")
        return {"ok": 0, "err": 1}


def _collect_ecb_fx(conn: sqlite3.Connection, now: str, days: int = 180) -> dict:
    end = utcnow().date()
    start = end - timedelta(days=days)
    url = FRANKFURTER_URL.format(start=start.isoformat(), end=end.isoformat())
    try:
        with make_client(timeout=45) as client:
            resp = get_with_retry(client, url, attempts=3, pause=1.5)
        rates = resp.json().get("rates", {})
        rows = 0
        for day in sorted(rates):
            r = rates[day]
            try:
                eur_usd = float(r["USD"])
                # USD value of one unit of each currency, derived from ECB EUR reference rates
                fx = {
                    "FX_EUR": eur_usd,
                    "FX_GBP": eur_usd / float(r["GBP"]),
                    "FX_JPY": eur_usd / float(r["JPY"]),
                    "FX_CHF": eur_usd / float(r["CHF"]),
                    "FX_AUD": eur_usd / float(r["AUD"]),
                    "FX_NZD": eur_usd / float(r["NZD"]),
                    "FX_CAD": eur_usd / float(r["CAD"]),
                }
            except (KeyError, TypeError, ValueError, ZeroDivisionError):
                continue
            for series, value in fx.items():
                _insert(conn, series, day, round(value, 6), "ecb_frankfurter", now)
            rows += 1
        save_raw(conn, "ecb_fx", url, resp.text)
        record_source(conn, "ecb_fx", "macro", url, True)
        return {"ok": 1, "rows": rows}
    except Exception as exc:  # noqa: BLE001
        record_source(conn, "ecb_fx", "macro", url, False, f"{type(exc).__name__}: {exc}")
        return {"ok": 0, "err": 1}


def _collect_bis(conn: sqlite3.Connection, now: str, force: bool = False, keep: int = 40) -> dict:
    stats = {"ok": 0, "rows": 0}
    today = now[:10]
    fresh = conn.execute(
        "SELECT 1 FROM macro_observations WHERE series_id = 'CBPOL_USD' AND fetched_at LIKE ? LIMIT 1",
        (today + "%",),
    ).fetchone()
    if fresh and not force:
        return {"ok": 1, "rows": 0, "skipped_fresh": 1}
    try:
        with make_client(timeout=90) as client:
            resp = get_with_retry(client, BIS_ZIP_URL, attempts=2, pause=3.0)
        zf = zipfile.ZipFile(io.BytesIO(resp.content))
        text = zf.read(zf.namelist()[0]).decode("utf-8-sig", errors="replace")
        reader = csv.DictReader(io.StringIO(text))
        per_currency: dict[str, list[tuple[str, float]]] = {c: [] for c in BIS_AREAS.values()}
        for row in reader:
            area = str(row.get("REF_AREA:Reference area") or "").split(":")[0]
            currency = BIS_AREAS.get(area)
            if not currency:
                continue
            period = str(row.get("TIME_PERIOD:Time period or range") or "").strip()
            try:
                value = float(str(row.get("OBS_VALUE:Observation Value") or "").strip())
            except ValueError:
                continue
            per_currency[currency].append((period, value))
        for currency, rows in per_currency.items():
            rows.sort(key=lambda r: r[0])
            for period, value in rows[-keep:]:
                _insert(conn, f"CBPOL_{currency}", period, value, "bis", now)
                stats["rows"] += 1
        save_raw(conn, "bis_cbpol", BIS_ZIP_URL, f"downloaded {len(resp.content)} bytes at {now}")
        record_source(conn, "bis_cbpol", "macro", BIS_ZIP_URL, True)
        stats["ok"] = 1
    except Exception as exc:  # noqa: BLE001
        record_source(conn, "bis_cbpol", "macro", BIS_ZIP_URL, False, f"{type(exc).__name__}: {exc}")
    conn.commit()
    return stats


def collect_macro_history(conn: sqlite3.Connection, days: int = 1500) -> dict:
    """Backfill long history of ECB FX closes and BIS policy rates for backtesting."""
    now = iso(utcnow())
    results = {
        "ecb_fx": _collect_ecb_fx(conn, now, days=days),
        "bis": _collect_bis(conn, now, force=True, keep=max(40, days)),
    }
    conn.commit()
    return results


def collect_macro(conn: sqlite3.Connection) -> dict:
    now = iso(utcnow())
    results = {
        "treasury": _collect_treasury(conn, now),
        "nyfed": _collect_nyfed(conn, now),
        "cboe_vix": _collect_cboe(conn, now),
        "ecb_fx": _collect_ecb_fx(conn, now),
        "bis": _collect_bis(conn, now),
    }
    conn.commit()
    return results
