from __future__ import annotations

from ..util import iso, utcnow

EXIT_FA = {"stop": "حد ضرر", "target": "هدف", "time": "پایان مدت", "eod": "پایان داده",
           "be_stop": "سر به سر بعد از برد جزئی"}


def _f(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "-"
    return f"{value:.{digits}f}"


def _pct(value: float, digits: int = 1) -> str:
    return f"{value * 100:.{digits}f}%"


def _metrics_line(m: dict) -> str:
    return (
        f"  معاملات: {m['n']:<4} | نرخ برد: {_pct(m['win_rate']):<6} | Profit Factor: {_f(m['profit_factor']):<5} | "
        f"Expectancy: {m['expectancy_r']:+.3f}R | میانگین برد: {m['avg_win_r']:+.2f}R | میانگین باخت: {m['avg_loss_r']:+.2f}R"
    )


def _metrics_line2(m: dict) -> str:
    return (
        f"  مجموع: {m['total_r']:+.2f}R | حداکثر افت: {m['max_dd_r']:.2f}R ({m['max_dd_pct']:.2f}%) | "
        f"بازده کل: {m['total_return_pct']:+.2f}% | شارپ: {m['sharpe']:+.2f} | t: {m['t_stat']:+.2f} | "
        f"میانگین نگهداری: {m.get('avg_holding_days', 0):.1f} روز"
    )


def format_backtest_report(res: dict) -> str:
    p = res["params"]
    d = res["data"]
    m = res["metrics"]
    out: list[str] = []
    add = out.append

    add("=" * 84)
    add("بک‌تست تاریخی — مؤلفه غافلگیری تقویم + قدرت ارز (بدون مؤلفه خبری مدل زبانی)")
    add(f"بازه: {res['period']['start']} تا {res['period']['end']} | روزهای کاری: {d['period_business_days']} | اجرا: {iso(utcnow())} UTC")
    add("=" * 84)

    add("\n[1] داده‌ها و محدوده")
    add(f"  سری قیمت: نرخ‌های مرجع روزانه ECB از {d['series_first']} تا {d['series_last']}")
    add(f"  رویدادهای تقویم با نتیجه واقعی (اهمیت ۳+): {d['events_in_period']} | رویدادهای ۴ ستاره: {d['high_impact_events']}")
    add(f"  زمان‌های کاندید ارزیابی: {d['candidates']}")
    sk = d.get("skipped") or {}
    if sk:
        labels = {
            "pair_busy": "جفت‌ارز درگیر معامله باز", "no_evidence": "بدون شواهد", "score_below": "امتیاز کم",
            "conflict": "شواهد متناقض", "low_conf": "اطمینان کم", "event_risk": "رویداد مهم نزدیک",
            "max_active": "سقف معاملات باز", "daily_limit": "سقف روزانه", "no_vol": "نوسان نامعلوم",
            "no_future_price": "قیمت بعدی موجود نیست",
        }
        add("  ردشده‌ها: " + " | ".join(f"{labels.get(k, k)}={v}" for k, v in sorted(sk.items())))

    add("\n[2] فرضیات (بدون نگاه به آینده)")
    add("  • ورود: اولین نرخ مرجع ECB که زمان انتشارش (۱۴:۰۰ UTC تابستان / ۱۵:۰۰ UTC زمستان) اکیداً بعد از زمان رویداد است.")
    add(f"  • خروج: سفارش‌های SL/TP روی قیمت‌های پایانی روزانه بررسی می‌شوند؛ اگر بسته‌شدن از SL/TP عبور کند، پرشدن روی همان قیمت فرض شده (ریسک گپ لحاظ نشده)؛ در غیر این صورت خروج در پایان {int(p['hold_days'])} روز کاری.")
    add(f"  • حد ضرر = {p['sl_sigma']}×نوسان روزانه، هدف = {p['tp_sigma']}×نوسان روزانه؛ نوسان فقط از {int(p['vol_lookback'])} روز کاری تا روز ورود محاسبه می‌شود.")
    add("  • شواهد: فقط رویدادهای با زمان ≤ زمان ارزیابی در پنجره ۴۸ ساعته؛ نیمه‌عمر کهنگی ۲۴ ساعت؛ وزن غافلگیری ۴ ستاره ۰٫۶ (۳ ستاره ۰٫۴۵).")
    add("  • قدرت ارز: فقط مشاهدات با تاریخ ≤ آخرین نرخ منتشرشده؛ وزن ۰٫۲۵ در امتیاز نهایی.")
    add(f"  • هزینه رفت‌وبرگشت: اسپرد مشاهده‌شده در ۲۲ دسامبر ۲۰۲۶ × {p['cost_mult']} (پیپ).")
    add(f"  • محدودیت‌ها: حداکثر {int(p['max_active'])} معامله باز هم‌زمان، {int(p['max_daily'])} ورود در ۲۴ ساعت، یک معامله باز در هر جفت‌ارز.")
    add(f"  • ریسک هر معامله: {p['risk_per_trade'] * 100:.2f}٪ سرمایه (برای منحنی سرمایه و شارپ).")
    add("  • آستانه‌ها: امتیاز ≥ " f"{p['min_score']} | اطمینان ≥ {p['min_confidence']} | توافق شواهد ≥ {p['min_agreement']}")

    add("\n[3] نتیجه کلی (تنظیمات پیش‌فرض موتور تصمیم)")
    add(_metrics_line(m))
    add(_metrics_line2(m))
    if m["n"]:
        add(f"  Payoff (میانگین برد ÷ میانگین باخت): {_f(m['payoff'])} | R:R برنامه‌ریزی‌شده: {_f(m.get('avg_planned_rr'))} | میانگین اطمینان: {_f(m.get('avg_confidence'))}")

    if res.get("cost_sensitivity"):
        add("\n[4] حساسیت به هزینه معاملاتی (همان معاملات، هزینه متفاوت)")
        add("  ضریب هزینه | معاملات | نرخ برد | Expectancy | Profit Factor | مجموع R")
        for c in res["cost_sensitivity"]:
            add(f"  {c['cost_mult']:>6.1f}×    | {c['n']:>7} | {_pct(c['win_rate']):>7} | {c['expectancy_r']:>+10.3f}R | {_f(c['profit_factor']):>13} | {c['total_r']:>+8.2f}R")

    if res.get("grid"):
        add("\n[5] حساسیت به آستانه امتیاز و مدت نگهداری (برای شفافیت؛ بهترین انتخاب نمی‌شود)")
        add("  آستانه امتیاز \\ مدت نگهداری")
        for hd in sorted({g["hold_days"] for g in res["grid"]}):
            add(f"    hold_days={hd}:")
            add("      آستانه | معاملات | نرخ برد | Expectancy | PF | مجموع R | حداکثر افت R")
            for g in res["grid"]:
                if g["hold_days"] != hd:
                    continue
                add(
                    f"      {g['min_score']:>5.2f}  | {g['n']:>7} | {_pct(g['win_rate']):>7} | "
                    f"{g['expectancy_r']:>+10.3f}R | {_f(g['profit_factor']):>4} | {g['total_r']:>+8.2f}R | {g['max_dd_r']:>10.2f}R"
                )

    halves = res.get("halves")
    if halves:
        add("\n[6] نیمه اول در برابر نیمه دوم بازه (پایداری در زمان)")
        add(f"  نیمه اول (تا {halves['mid'][:10]}):")
        add("  " + _metrics_line(halves["first"]))
        add("  " + _metrics_line2(halves["first"]))
        add(f"  نیمه دوم (از {halves['mid'][:10]}):")
        add("  " + _metrics_line(halves["second"]))
        add("  " + _metrics_line2(halves["second"]))

    bd = res.get("breakdown") or {}
    if bd and m["n"]:
        add("\n[7] تفکیک نتایج")
        for title, key, label in (("جفت‌ارز", "pair", "pair"), ("جهت", "direction", "direction"),
                                  ("دلیل خروج", "exit_reason", "exit_reason"), ("ماه", "month", "month")):
            groups = bd.get(key) or {}
            if not groups:
                continue
            add(f"  بر اساس {title}:")
            add("    گروه | معاملات | نرخ برد | Expectancy | مجموع R")
            for k, s in groups.items():
                name = EXIT_FA.get(k, k) if key == "exit_reason" else k
                add(f"    {name:<10} | {s['n']:>7} | {_pct(s['win_rate']):>7} | {s['expectancy_r']:>+10.3f}R | {s['total_r']:>+8.2f}R")

    trades = res.get("trades") or []
    if trades:
        add("\n[8] نمونه معاملات (۱۰ مورد اول به ترتیب زمان)")
        for t in trades[:10]:
            add(
                f"  {t['signal_time'][:16]} | {t['pair']} {t['direction']} | ورود {t['entry_date']} @ {t['entry']} | "
                f"SL {t['stop']} | TP {t['target']} | خروج {t['exit_date']} @ {t['exit']} ({EXIT_FA.get(t['exit_reason'], t['exit_reason'])}) | "
                f"{t['pips']:+.1f} پیپ = {t['r']:+.2f}R"
            )
            if t.get("evidence"):
                add("      شواهد: " + "؛ ".join(t["evidence"]))

    add("\n[9] هشدارها و تفسیر")
    if m["n"] == 0:
        add("  در این بازه هیچ معامله‌ای با آستانه‌های پیش‌فرض باز نشد. با آستانه‌های پایین‌تر در جدول [5] می‌توان دید که آیا شواهد کافی وجود دارد یا نه.")
    else:
        if m["n"] < 30:
            add(f"  • نمونه کوچک است (n={m['n']}); نتیجه می‌تواند شانسی باشد و نباید به آن اتکا کرد.")
        if abs(m["t_stat"]) < 2:
            add(f"  • از نظر آماری معنادار نیست (t={m['t_stat']:+.2f}؛ برای معناداری تقریبی حداقل |t|≈۲ لازم است).")
        else:
            add(f"  • t={m['t_stat']:+.2f}؛ در این نمونه نشانه‌ای از لبه آماری وجود دارد، ولی نمونه تاریخی کوتاه است.")
        add("  • این بک‌تست فقط مؤلفه غافلگیری تقویم + قدرت ارز را می‌سنجد؛ تحلیل خبری مدل زبانی وارد نشده چون تحلیل تاریخی وجود ندارد.")
        add("  • قیمت‌های روزانه ECB فقط بسته‌شدن روز را می‌بینند؛ برخورد لحظه‌ای به SL/TP دیده نمی‌شود و ریسک گپ لحاظ نشده (پرشدن روی SL/TP فرض شده).")
        add("  • اسپرد تاریخی واقعی در دسترس نیست؛ هزینه فرضی است و در جدول [4] حساسیت آن نشان داده شده.")
        add("  • جدول [5] برای شفافیت است، نه اجازه انتخاب بهترین پارامتر روی همین داده (ریسک بیش‌برازش).")
    add("  • نتیجه گذشته تضمین‌کننده آینده نیست.")
    add("\n" + "=" * 84)
    return "\n".join(out)
