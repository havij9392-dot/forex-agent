from __future__ import annotations

import sqlite3
from datetime import timedelta

from ..config import CURRENCIES
from ..util import iso, utcnow
from .decision import ACTION_FA, REASON_FA, STATUS_FA
from .strength import compute_strength

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _num(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "-"
    return f"{value:.{digits}f}"


def _pip_size(pair: str) -> float:
    return 0.01 if pair.endswith("JPY") else 0.0001


def build_report(conn: sqlite3.Connection) -> str:
    now = utcnow()
    now_iso = iso(now)
    out: list[str] = []
    add = out.append

    add("=" * 78)
    add(f"گزارش وضعیت سیستم تحلیل فاندامنتال فارکس — {now_iso} UTC")
    add("=" * 78)

    # ---------- 1) counts ----------
    news_total = conn.execute("SELECT COUNT(*) AS c FROM news_items").fetchone()["c"]
    news_dups = conn.execute("SELECT COUNT(*) AS c FROM news_items WHERE is_duplicate = 1").fetchone()["c"]
    cal_total = conn.execute("SELECT COUNT(*) AS c FROM calendar_events").fetchone()["c"]
    cal_actual = conn.execute("SELECT COUNT(*) AS c FROM calendar_events WHERE actual IS NOT NULL").fetchone()["c"]
    quotes_total = conn.execute("SELECT COUNT(*) AS c FROM quotes").fetchone()["c"]
    macro_total = conn.execute("SELECT COUNT(*) AS c FROM macro_observations").fetchone()["c"]
    signals_total = conn.execute("SELECT COUNT(*) AS c FROM signals").fetchone()["c"]

    add("\n[1] خلاصه داده‌های ذخیره‌شده")
    add(f"  اخبار: {news_total} (تکراری حذف‌شده: {news_dups}) | رویداد تقویم: {cal_total} (با نتیجه واقعی: {cal_actual})")
    add(f"  قیمت‌های ثبت‌شده: {quotes_total} | مشاهدات کلان: {macro_total} | سیگنال‌ها: {signals_total}")

    # ---------- 2) source health ----------
    add("\n[2] سلامت منابع")
    rows = conn.execute("SELECT * FROM sources ORDER BY kind, name").fetchall()
    for r in rows:
        status = "OK " if r["err_count"] == 0 or r["last_ok_at"] else "ERR"
        err = f" | آخرین خطا: {str(r['last_error'])[:70]}" if r["last_error"] and (r["last_error_at"] or "") > (r["last_ok_at"] or "") else ""
        add(f"  [{status}] {r['name']:<24} ok={r['ok_count']:<4} err={r['err_count']:<3} آخرین موفقیت: {r['last_ok_at'] or '-'}{err}")

    # ---------- 3) strength ----------
    add("\n[3] قدرت نسبی ارزها (فاز ۱: نرخ بهره BIS + مومنتوم ۲۰ روزه)")
    strength = compute_strength(conn)
    add("  ارز   | امتیاز ۰-۱۰۰ | نرخ بهره سیاستی | تاریخ نرخ | تغییر ۲۰ روزه ٪")
    for r in strength["rows"]:
        rate = f"{r['policy_rate']:.2f}%" if r["policy_rate"] is not None else "-"
        mom = f"{r['momentum_20d_pct']:+.2f}" if r["momentum_20d_pct"] is not None else "-"
        add(f"  {r['currency']}   | {r['score']:>6.1f}      | {rate:>10}     | {r['policy_date'] or '-':<10} | {mom:>8}")
    if strength["rows"]:
        ranked = [r["currency"] for r in strength["rows"]]
        add(f"  قوی‌ترین: {ranked[0]} | ضعیف‌ترین: {ranked[-1]}")

    # ---------- 4) US macro snapshot ----------
    add("\n[4] وضعیت کلان آمریکا (Treasury، NY Fed، CBOE)")
    labels = {
        "DFF": "نرخ مؤثر فدرال رزرو ٪", "DGS2": "بازده ۲ ساله ٪", "DGS10": "بازده ۱۰ ساله ٪",
        "T10Y2Y": "اختلاف ۱۰ و ۲ ساله ٪", "VIXCLS": "شاخص ترس VIX",
    }
    for sid, label in labels.items():
        row = conn.execute(
            "SELECT obs_date, value FROM macro_observations WHERE series_id = ? ORDER BY obs_date DESC LIMIT 1",
            (sid,),
        ).fetchone()
        if row:
            add(f"  {label:<26}: {row['value']:>8.2f}  ({row['obs_date']})")
        else:
            add(f"  {label:<26}: -")

    # ---------- 5) live quotes ----------
    add("\n[5] قیمت لحظه‌ای (Swissquote) و اسپرد")
    for pair in ("EUR/USD", "GBP/USD", "USD/JPY", "USD/CHF", "AUD/USD",
                 "NZD/USD", "USD/CAD", "EUR/GBP", "EUR/JPY", "GBP/JPY"):
        q = conn.execute(
            "SELECT * FROM quotes WHERE pair = ? ORDER BY ts DESC LIMIT 1", (pair,)
        ).fetchone()
        if not q:
            add(f"  {pair:<8}: -")
            continue
        spread_pips = (q["ask"] - q["bid"]) / _pip_size(pair)
        add(f"  {pair:<8}: bid={q['bid']:.5f} ask={q['ask']:.5f} اسپرد={spread_pips:.1f} پیپ  ({q['ts']})")

    # ---------- 6) upcoming high-impact events ----------
    add("\n[6] رویدادهای مهم پیش‌رو (۴۸ ساعت آینده، ارزهای هدف)")
    horizon = iso(now + timedelta(hours=48))
    marks = ",".join("?" for _ in CURRENCIES)
    events = conn.execute(
        f"""
        SELECT country, title, event_time, impact, forecast, previous
        FROM calendar_events
        WHERE event_time >= ? AND event_time <= ? AND impact_rank >= 4 AND country IN ({marks})
        ORDER BY event_time ASC LIMIT 12
        """,
        (now_iso, horizon, *CURRENCIES),
    ).fetchall()
    if not events:
        add("  (رویداد مهمی در ۴۸ ساعت آینده برای ارزهای هدف ثبت نشده)")
    for e in events:
        add(f"  {e['event_time']} | {e['country']} | [{e['impact']:<6}] {e['title']} | انتظار: {e['forecast'] or '-'} | قبلی: {e['previous'] or '-'}")

    # ---------- 7) surprises ----------
    add("\n[7] نتایج منتشرشده این هفته و غافلگیری (واقعی در برابر انتظار)")
    surprises = conn.execute(
        """
        SELECT country, title, event_time, forecast, actual, surprise_dir, surprise_z, surprise_note
        FROM calendar_events
        WHERE actual IS NOT NULL AND forecast IS NOT NULL
        ORDER BY event_time DESC LIMIT 15
        """
    ).fetchall()
    if not surprises:
        add("  (هنوز نتیجه‌ای با انتظار قابل مقایسه ثبت نشده)")
    for s in surprises:
        z = f"z={s['surprise_z']:+.2f}" if s["surprise_z"] is not None else "z=در انتظار تاریخچه"
        dirn = {1: "بهتر", -1: "بدتر", 0: "بی‌تغییر"}.get(s["surprise_dir"], "-")
        add(f"  {s['event_time'][:16]} | {s['country']} | {s['title']}: انتظار {s['forecast']} → واقعی {s['actual']} | {dirn} | {z} | {s['surprise_note'] or ''}")

    # ---------- 8) latest important news ----------
    add("\n[8] مهم‌ترین اخبار ۷ روز گذشته (غیرتکراری)")
    week_ago = iso(now - timedelta(days=7))
    news = conn.execute(
        """
        SELECT n.published_at, n.importance, n.source, n.title,
               COALESCE(e.currencies, '') AS currencies, COALESCE(e.topics, '') AS topics
        FROM news_items n LEFT JOIN news_entities e ON e.news_id = n.id
        WHERE n.is_duplicate = 0 AND n.published_at >= ?
        ORDER BY n.importance DESC, n.published_at DESC LIMIT 15
        """,
        (week_ago,),
    ).fetchall()
    if not news:
        add("  (خبری ثبت نشده)")
    for n in news:
        add(f"  {n['published_at'][:16]} | اهمیت {n['importance']} | [{n['currencies'] or '-'}] ({n['topics'] or '-'}) | {n['source']}")
        add(f"      {n['title'][:150]}")

    # ---------- 9) LLM analyses ----------
    add("\n[9] تحلیل متنی مدل زبانی (آخرین موارد)")
    analyses = conn.execute(
        """
        SELECT a.created_at, a.model, a.output_json, n.title
        FROM analyses a LEFT JOIN news_items n ON n.id = a.news_id
        WHERE a.kind = 'llm' ORDER BY a.id DESC LIMIT 6
        """
    ).fetchall()
    if not analyses:
        add("  (هنوز تحلیلی انجام نشده — دستور analyze را اجرا کنید)")
    for a in analyses:
        try:
            import json as _json
            data = _json.loads(a["output_json"] or "{}")
        except ValueError:
            data = {}
        curs = data.get("currencies") or []
        cur_txt = "، ".join(
            f"{c['currency']} {c['direction']:+d} (اطمینان {c['confidence']})" for c in curs
        ) or "نامشخص"
        add(f"  {a['created_at'][:16]} | {a['model']}")
        add(f"      خبر: {(a['title'] or '')[:90]}")
        add(f"      اثر: {cur_txt}")
        if data.get("summary_fa"):
            add(f"      خلاصه: {data['summary_fa'][:160]}")

    # ---------- 10) decisions & signals ----------
    add("\n[10] موتور تصمیم و سیگنال‌ها")
    decisions = conn.execute(
        """
        SELECT d.* FROM decisions d
        JOIN (SELECT pair, MAX(id) AS id FROM decisions GROUP BY pair) m ON m.id = d.id
        ORDER BY d.pair
        """
    ).fetchall()
    if not decisions:
        add("  هنوز تصمیمی ثبت نشده — دستور decide (یا run) را اجرا کنید.")
    else:
        last_at = conn.execute("SELECT MAX(decided_at) AS t FROM decisions").fetchone()["t"]
        add(f"  آخرین تصمیم هر جفت‌ارز (ثبت‌شده در {last_at} UTC):")
        add("  جفت‌ارز  | اقدام        | امتیاز  | اطمینان | دلیل")
        for d in decisions:
            act = ACTION_FA.get(d["action"], d["action"])
            reason = REASON_FA.get(d["reason_code"], d["reason_code"] or "-")
            add(f"  {d['pair']:<8} | {act:<12} | {d['score']:>+6.2f}  | {d['confidence']:>6.2f}  | {reason}")

    active = conn.execute("SELECT * FROM signals WHERE status = 'Active' ORDER BY issued_at DESC").fetchall()
    add(f"\n  سیگنال‌های فعال: {len(active)}")
    for s in active:
        add(f"  {s['signal_uid']} | {s['pair']} {s['direction']} | ورود {s['entry_low']}–{s['entry_high']} | SL {s['stop_loss']} | TP {s['take_profit']} | R:R {s['risk_reward']} | اطمینان {s['confidence']} | درجه {s['grade']}")
        add(f"      اعتبار تا {s['expires_at']} | {s['fundamental_reason'][:170]}")
    recent = conn.execute(
        """
        SELECT e.signal_uid, e.status, e.at, e.price, e.note, s.pair, s.direction
        FROM signal_events e JOIN signals s ON s.signal_uid = e.signal_uid
        ORDER BY e.id DESC LIMIT 8
        """
    ).fetchall()
    if recent:
        add("\n  آخرین رویدادهای سیگنال:")
        for e in recent:
            pr = f"{e['price']:.5f}" if e["price"] is not None else "-"
            add(f"  {e['at'][:16]} | {e['signal_uid']} {e['pair']} {e['direction']} → {STATUS_FA.get(e['status'], e['status'])} | قیمت {pr} | {e['note'] or ''}")

    add("\n" + "=" * 78)
    return "\n".join(out)
