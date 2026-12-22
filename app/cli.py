from __future__ import annotations

import argparse
import json
import sys
from datetime import timedelta

from .analysis.decision import ACTION_FA, REASON_FA, STATUS_FA, run_decisions
from .analysis.llm import llm_status, run_analysis
from .analysis.report import build_report
from .backtest.engine import DEFAULT_PARAMS, run_backtest
from .backtest.lab import format_lab_report, run_lab
from .backtest.report import format_backtest_report
from .collectors.calendar import collect_calendar_history
from .collectors.macro import collect_macro_history
from .db import audit, connect, init_db
from .notify import notify_decisions, send_telegram, telegram_enabled, test_message
from .pipeline.run_collect import run_all
from .util import iso, utcnow


def _fix_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass


def cmd_init(_args: argparse.Namespace) -> int:
    conn = connect()
    init_db(conn)
    conn.close()
    print("دیتابیس ساخته شد.")
    return 0


def cmd_collect(_args: argparse.Namespace) -> int:
    conn = connect()
    init_db(conn)
    results = run_all(conn)
    conn.close()
    print(json.dumps(results, ensure_ascii=False, indent=2, default=str))
    return 0


def cmd_report(_args: argparse.Namespace) -> int:
    conn = connect()
    init_db(conn)
    print(build_report(conn))
    conn.close()
    return 0


def _print_analysis(result: dict) -> None:
    status = llm_status()
    if result.get("error") == "no_llm_key":
        print("کلید مدل زبانی تنظیم نشده است. یک کلید رایگان (مثلاً Groq) در فایل .env بگذارید؛ راهنما در README.")
        return
    print(f"مدل: {status['provider']} / {status['model']} | تحلیل‌شده: {result['analyzed']} | ناموفق: {result['failed']} | کاندید: {result['candidates']}")
    for item in result["results"]:
        a = item["analysis"]
        print(f"\n- [{item['news_id']}] {item['title'][:100]}")
        print(f"  خلاصه: {a['summary_fa'] or '-'}")
        if not a["currencies"]:
            print("  ارز اثرگذار: نامشخص")
        for c in a["currencies"]:
            arrow = {2: "صعودی قوی", 1: "صعودی", 0: "بی‌اثر", -1: "نزولی", -2: "نزولی قوی"}.get(c["direction"], "?")
            print(f"  {c['currency']}: {arrow} | اطمینان {c['confidence']} | افق {c['horizon']} | کانال {c['channel']}")
            if c["reason_fa"]:
                print(f"      دلیل: {c['reason_fa']}")
        if a["contradictions"]:
            print("  تناقض: " + "؛ ".join(a["contradictions"]))
        if a["needs_more_data"]:
            print("  داده کافی نیست")


def cmd_analyze(args: argparse.Namespace) -> int:
    conn = connect()
    init_db(conn)
    result = run_analysis(conn, limit=args.limit, min_importance=args.min_importance)
    conn.close()
    _print_analysis(result)
    return 0


def _print_decisions(result: dict) -> None:
    c = result["counts"]
    print(f"موتور تصمیم — {result['decided_at']} UTC | سیگنال جدید: {c['issued']} | نگهداری: {c['hold']} | بدون معامله: {c['no_trade']}")
    for ch in result.get("lifecycle") or []:
        print(f"  رویداد چرخه عمر: {ch['signal_uid']} ({ch['pair']}) → {STATUS_FA.get(ch['status'], ch['status'])} | {ch['note']}")
    for r in result["results"]:
        if r["action"] == "NO_TRADE":
            continue
        act = ACTION_FA.get(r["action"], r["action"])
        reason = REASON_FA.get(r["reason_code"], r["reason_code"])
        print(f"  {r['pair']:<8} {act:<8} | امتیاز {r['score']:+.2f} | اطمینان {r['confidence']:.2f} | {reason}")
        sig = r.get("signal")
        if sig:
            print(f"      ورود {sig['entry_low']}–{sig['entry_high']} | SL {sig['stop_loss']} | TP {sig['take_profit']} | R:R {sig['risk_reward']} | درجه {sig['grade']} | تا {sig['expires_at']}")


def _print_notify(note: dict) -> None:
    if not note.get("enabled"):
        print("هشدار تلگرام: تنظیم نشده (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID خالی است)")
    elif note.get("sent") or note.get("failed"):
        print(f"هشدار تلگرام: ارسال‌شده {note['sent']} | ناموفق {note['failed']}")
    else:
        print("هشدار تلگرام: پیامی برای ارسال نبود")


def cmd_telegram_test(_args: argparse.Namespace) -> int:
    if not telegram_enabled():
        print("تلگرام تنظیم نشده است: TELEGRAM_BOT_TOKEN و TELEGRAM_CHAT_ID را در .env یا Secrets بگذارید.")
        return 1
    ok = send_telegram(test_message())
    print("پیام تست تلگرام ارسال شد." if ok else "ارسال پیام تست ناموفق بود (توکن/چت‌آیدی یا دسترسی شبکه را بررسی کنید).")
    return 0 if ok else 1


def cmd_decide(_args: argparse.Namespace) -> int:
    conn = connect()
    init_db(conn)
    result = run_decisions(conn)
    _print_decisions(result)
    _print_notify(notify_decisions(conn, result))
    conn.close()
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    conn = connect()
    init_db(conn)
    results = run_all(conn)
    print(json.dumps(results, ensure_ascii=False, indent=2, default=str))
    print()
    analysis = run_analysis(conn, limit=args.analyze_limit, min_importance=3)
    _print_analysis(analysis)
    print()
    decisions = run_decisions(conn)
    _print_decisions(decisions)
    _print_notify(notify_decisions(conn, decisions))
    print()
    print(build_report(conn))
    conn.close()
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    conn = connect()
    init_db(conn)
    if args.start:
        start = args.start
    else:
        start = (utcnow().date() - timedelta(days=args.days)).isoformat()
    stats = collect_calendar_history(conn, start, args.end, chunk_days=args.chunk_days)
    out = {"calendar": stats}
    if not args.calendar_only:
        out["macro_history"] = collect_macro_history(conn, days=args.days)
    conn.close()
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_backtest(args: argparse.Namespace) -> int:
    conn = connect()
    init_db(conn)
    params: dict = {}
    for key in ("min_score", "min_confidence", "min_agreement", "hold_days", "cost_mult", "sl_sigma", "tp_sigma"):
        val = getattr(args, key, None)
        if val is not None:
            params[key] = val
    res = run_backtest(conn, params=params or None, start=args.start, end=args.end,
                       with_sensitivity=not args.no_sensitivity)
    print(format_backtest_report(res))
    summary = {k: res[k] for k in ("params", "period", "data", "metrics", "halves", "breakdown",
                                   "cost_sensitivity", "grid")}
    cur = conn.execute(
        "INSERT INTO backtest_runs(created_at, params_json, summary_json) VALUES (?,?,?)",
        (iso(utcnow()), json.dumps(res["params"], ensure_ascii=False, default=str),
         json.dumps(summary, ensure_ascii=False, default=str)),
    )
    run_id = cur.lastrowid
    audit(conn, "backtest", f"run={run_id} trades={res['metrics']['n']} expectancy={res['metrics']['expectancy_r']} period={res['period']['start']}..{res['period']['end']}")
    conn.commit()
    conn.close()
    print(f"اجرا در جدول backtest_runs ذخیره شد (شناسه {run_id}).")
    return 0


def cmd_lab(args: argparse.Namespace) -> int:
    conn = connect()
    init_db(conn)
    lab = run_lab(conn, start=args.start, end=args.end)
    conn.close()
    print(format_lab_report(lab))
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    uvicorn.run("app.api.main:app", host=args.host, port=args.port, log_level="info")
    return 0


def main() -> int:
    _fix_console()
    parser = argparse.ArgumentParser(prog="forex-agent", description="Forex fundamental agent CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="ساخت دیتابیس").set_defaults(func=cmd_init)
    sub.add_parser("collect", help="جمع‌آوری داده از همه منابع").set_defaults(func=cmd_collect)
    sub.add_parser("report", help="چاپ گزارش وضعیت").set_defaults(func=cmd_report)

    p_an = sub.add_parser("analyze", help="تحلیل متنی اخبار مهم با مدل زبانی رایگان")
    p_an.add_argument("--limit", type=int, default=5)
    p_an.add_argument("--min-importance", type=int, default=3)
    p_an.set_defaults(func=cmd_analyze)

    p_run = sub.add_parser("run", help="جمع‌آوری + تحلیل + تصمیم + گزارش")
    p_run.add_argument("--analyze-limit", type=int, default=4)
    p_run.set_defaults(func=cmd_run)

    sub.add_parser("decide", help="اجرای موتور تصمیم و به‌روزرسانی سیگنال‌ها").set_defaults(func=cmd_decide)

    sub.add_parser("telegram-test", help="ارسال یک پیام تست به تلگرام برای بررسی اتصال").set_defaults(func=cmd_telegram_test)

    p_hist = sub.add_parser("history", help="گرفتن تقویم اقتصادی گذشته (با نتیجه واقعی) برای بک‌تست")
    p_hist.add_argument("--days", type=int, default=190, help="چند روز گذشته (پیش‌فرض ۱۹۰)")
    p_hist.add_argument("--start", default=None, help="تاریخ شروع YYYY-MM-DD (جای --days)")
    p_hist.add_argument("--end", default=None, help="تاریخ پایان YYYY-MM-DD")
    p_hist.add_argument("--chunk-days", type=int, default=30)
    p_hist.add_argument("--calendar-only", action="store_true", help="فقط تقویم؛ نرخ ارز و نرخ بهره تاریخی را نگیر")
    p_hist.set_defaults(func=cmd_history)

    p_bt = sub.add_parser("backtest", help="بک‌تست تاریخی غافلگیری تقویم + قدرت ارز")
    p_bt.add_argument("--start", default=None, help="YYYY-MM-DD (پیش‌فرض: اولین تاریخ با نوسان قابل محاسبه)")
    p_bt.add_argument("--end", default=None, help="YYYY-MM-DD")
    p_bt.add_argument("--hold-days", type=int, default=None)
    p_bt.add_argument("--cost-mult", type=float, default=None)
    p_bt.add_argument("--min-score", type=float, default=None)
    p_bt.add_argument("--min-confidence", type=float, default=None)
    p_bt.add_argument("--min-agreement", type=float, default=None)
    p_bt.add_argument("--sl-sigma", type=float, default=None)
    p_bt.add_argument("--tp-sigma", type=float, default=None)
    p_bt.add_argument("--no-sensitivity", action="store_true", help="رد کردن جدول‌های حساسیت (سریع‌تر)")
    p_bt.set_defaults(func=cmd_backtest)

    p_lab = sub.add_parser("lab", help="آزمایشگاه تحقیق: تست فرضیه‌ها برای بالا بردن نرخ برد (آموزش/آزمون)")
    p_lab.add_argument("--start", default=None)
    p_lab.add_argument("--end", default=None)
    p_lab.set_defaults(func=cmd_lab)

    p_serve = sub.add_parser("serve", help="اجرای API")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.set_defaults(func=cmd_serve)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
