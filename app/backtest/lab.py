"""Research lab: systematic hypothesis testing for raising the win rate.

Protocol (pre-registered to limit overfitting):
  * One continuous backtest over the full history; trades are split chronologically:
    TRAIN = first 50% of the period, TEST = last 50%.
  * Every variant is one small, interpretable change (exit rule or entry filter).
  * A variant is ACCEPTED only if, versus baseline:
      - win rate is higher in BOTH halves,
      - expectancy > 0 in BOTH halves,
      - TEST profit factor >= 0.95 x baseline TEST profit factor,
      - TEST has at least MIN_TEST_TRADES trades.
  * The TEST half is never used to pick parameters; it is the referee.
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict

from ..util import parse_iso
from .engine import _summary, prepare_context, simulate

MIN_TEST_TRADES = 30

VARIANTS: list[tuple[str, dict]] = [
    # --- exit rules ---
    ("خروج: هدف ۱٫۲σ (R:R=1.0)", {"tp_sigma": 1.2}),
    ("خروج: هدف ۱٫۵σ (R:R=1.25)", {"tp_sigma": 1.5}),
    ("خروج: هدف ۲٫۵σ (R:R=2.08)", {"tp_sigma": 2.5}),
    ("خروج: SL ۱٫۵σ / TP ۲٫۰σ", {"sl_sigma": 1.5}),
    ("خروج: SL ۲٫۰σ / TP ۲٫۰σ", {"sl_sigma": 2.0}),
    ("خروج: نگهداری ۲ روز", {"hold_days": 2}),
    ("خروج: نگهداری ۳ روز", {"hold_days": 3}),
    ("خروج: نگهداری ۱۰ روز", {"hold_days": 10}),
    ("خروج پلکانی: نیم در ۰٫۸σ", {"scale_out": 1, "tp1_sigma": 0.8}),
    ("خروج پلکانی: نیم در ۱٫۰σ", {"scale_out": 1, "tp1_sigma": 1.0}),
    ("خروج پلکانی: نیم در ۱٫۲σ", {"scale_out": 1, "tp1_sigma": 1.2}),
    ("خروج پلکانی ۱٫۰σ + هدف ۱٫۵σ", {"scale_out": 1, "tp1_sigma": 1.0, "tp_sigma": 1.5}),
    # --- entry filters ---
    ("فیلتر: هم‌جهت با قدرت ارز", {"require_strength_align": 1}),
    ("فیلتر: امتیاز ≥ ۱٫۰", {"min_score": 1.0}),
    ("فیلتر: امتیاز ≥ ۱٫۲۵", {"min_score": 1.25}),
    ("فیلتر: اطمینان ≥ ۰٫۷۵", {"min_confidence": 0.75}),
    ("فیلتر: اطمینان ≥ ۰٫۸۵", {"min_confidence": 0.85}),
    ("فیلتر: توافق ≥ ۰٫۸", {"min_agreement": 0.8}),
    ("فیلتر: رویداد محرک ۴ ستاره", {"min_trigger_rank": 4}),
    ("فیلتر: تازگی شواهد ≤ ۶ ساعت", {"max_top_age_h": 6}),
    ("فیلتر: حداقل ۳ شاهد", {"min_evidence": 3}),
    ("فیلتر: ورود بدون تعقیب (≤ ۰٫۵σ)", {"max_pre_move_sigma": 0.5}),
    ("فیلتر: ورود بدون تعقیب (≤ ۰٫۲۵σ)", {"max_pre_move_sigma": 0.25}),
    # --- combinations ---
    ("ترکیب: هم‌جهت با قدرت + امتیاز ≥ ۱٫۰", {"require_strength_align": 1, "min_score": 1.0}),
    ("ترکیب: خروج پلکانی ۱٫۰σ + امتیاز ≥ ۱٫۰", {"scale_out": 1, "tp1_sigma": 1.0, "min_score": 1.0}),
    ("ترکیب: هدف ۱٫۵σ + امتیاز ≥ ۱٫۰", {"tp_sigma": 1.5, "min_score": 1.0}),
]


def _split(trades: list[dict], mid) -> tuple[list[dict], list[dict]]:
    train = [t for t in trades if parse_iso(t["signal_time"]) < mid]
    test = [t for t in trades if parse_iso(t["signal_time"]) >= mid]
    return train, test


def _bucket_report(trades: list[dict], mid, key_fn, buckets: list[tuple[str, object]], risk: float) -> list[dict]:
    """Win rate / expectancy per feature bucket in TRAIN and TEST (diagnostic, not a filter)."""
    train, test = _split(trades, mid)
    out = []
    for label, pred in buckets:
        tr = [t for t in train if pred(t)]
        te = [t for t in test if pred(t)]
        out.append(
            {
                "label": label,
                "train": _summary(tr, risk),
                "test": _summary(te, risk),
            }
        )
    return out


def run_lab(conn: sqlite3.Connection, start: str | None = None, end: str | None = None) -> dict:
    ctx = prepare_context(conn, start=start, end=end)
    mid = ctx["start_dt"] + (ctx["end_dt"] - ctx["start_dt"]) / 2
    risk = float(ctx["params"]["risk_per_trade"])

    base_sim = simulate(ctx, ctx["params"])
    base_train, base_test = _split(base_sim["trades"], mid)
    baseline = {
        "name": "پایه (تنظیمات فعلی موتور تصمیم)",
        "params": {},
        "all": _summary(base_sim["trades"], risk),
        "train": _summary(base_train, risk),
        "test": _summary(base_test, risk),
    }

    rows = [baseline]
    for name, overrides in VARIANTS:
        p = dict(ctx["params"])
        p.update(overrides)
        sim = simulate(ctx, p)
        tr, te = _split(sim["trades"], mid)
        rows.append(
            {
                "name": name, "params": overrides,
                "all": _summary(sim["trades"], risk),
                "train": _summary(tr, risk),
                "test": _summary(te, risk),
            }
        )

    bt, be = baseline["train"], baseline["test"]
    for r in rows[1:]:
        tr, te = r["train"], r["test"]
        r["dw_train"] = round(tr["win_rate"] - bt["win_rate"], 3)
        r["dw_test"] = round(te["win_rate"] - be["win_rate"], 3)
        r["accepted"] = bool(
            te["n"] >= MIN_TEST_TRADES
            and tr["win_rate"] > bt["win_rate"] and te["win_rate"] > be["win_rate"]
            and tr["expectancy_r"] > 0 and te["expectancy_r"] > 0
            and te["profit_factor"] >= be["profit_factor"] * 0.95
            and te["total_r"] > 0
        )

    base_trades = base_sim["trades"]
    diagnostics = {
        "هم‌جهت با قدرت ارز": _bucket_report(
            base_trades, mid, lambda t: t["strength_align"],
            [("بله", lambda t: t["strength_align"]), ("خیر", lambda t: not t["strength_align"])], risk),
        "اهمیت رویداد محرک": _bucket_report(
            base_trades, mid, lambda t: t["trigger_rank"],
            [("۴ ستاره", lambda t: t["trigger_rank"] >= 4), ("۳ ستاره", lambda t: t["trigger_rank"] == 3)], risk),
        "سن شاهد اصلی": _bucket_report(
            base_trades, mid, lambda t: t["top_age_h"],
            [("≤ ۲ ساعت", lambda t: t["top_age_h"] <= 2), ("۲ تا ۶ ساعت", lambda t: 2 < t["top_age_h"] <= 6),
             ("۶ تا ۱۲ ساعت", lambda t: 6 < t["top_age_h"] <= 12), ("۱۲ تا ۲۴ ساعت", lambda t: 12 < t["top_age_h"] <= 24),
             ("> ۲۴ ساعت", lambda t: t["top_age_h"] > 24)], risk),
        "حرکت قبل از ورود (σ)": _bucket_report(
            base_trades, mid, lambda t: t["pre_move_sigma"],
            [("< ۰٫۵−σ", lambda t: t["pre_move_sigma"] < -0.5), ("۰٫۵− تا ۰", lambda t: -0.5 <= t["pre_move_sigma"] < 0),
             ("۰ تا ۰٫۵σ", lambda t: 0 <= t["pre_move_sigma"] < 0.5), ("۰٫۵ تا ۱σ", lambda t: 0.5 <= t["pre_move_sigma"] < 1.0),
             ("≥ ۱σ", lambda t: t["pre_move_sigma"] >= 1.0)], risk),
        "قدرت امتیاز": _bucket_report(
            base_trades, mid, lambda t: abs(t["score"]),
            [("۰٫۷۵ تا ۱", lambda t: abs(t["score"]) < 1.0), ("۱ تا ۱٫۳", lambda t: 1.0 <= abs(t["score"]) < 1.3),
             ("۱٫۳ تا ۱٫۸", lambda t: 1.3 <= abs(t["score"]) < 1.8), ("≥ ۱٫۸", lambda t: abs(t["score"]) >= 1.8)], risk),
        "اطمینان": _bucket_report(
            base_trades, mid, lambda t: t["confidence"],
            [("< ۰٫۷", lambda t: t["confidence"] < 0.7), ("۰٫۷ تا ۰٫۸", lambda t: 0.7 <= t["confidence"] < 0.8),
             ("۰٫۸ تا ۰٫۹", lambda t: 0.8 <= t["confidence"] < 0.9), ("≥ ۰٫۹", lambda t: t["confidence"] >= 0.9)], risk),
        "نوسان روزانه (٪)": _bucket_report(
            base_trades, mid, lambda t: t["sigma_pct"],
            [("< ۰٫۴٪", lambda t: t["sigma_pct"] < 0.4), ("۰٫۴ تا ۰٫۶٪", lambda t: 0.4 <= t["sigma_pct"] < 0.6),
             ("۰٫۶ تا ۰٫۹٪", lambda t: 0.6 <= t["sigma_pct"] < 0.9), ("≥ ۰٫۹٪", lambda t: t["sigma_pct"] >= 0.9)], risk),
    }

    return {
        "period": {"start": ctx["start_date"], "end": ctx["end_date"], "mid": mid.strftime("%Y-%m-%d")},
        "baseline": baseline,
        "rows": rows,
        "diagnostics": diagnostics,
        "min_test_trades": MIN_TEST_TRADES,
    }


def _line(r: dict) -> str:
    tr, te, al = r["train"], r["test"], r["all"]
    acc = ""
    if "accepted" in r:
        acc = "✓ قبول" if r["accepted"] else "-"
    return (
        f"  {r['name']:<38} | {al['n']:>4} | {tr['win_rate'] * 100:>5.1f}% | {te['win_rate'] * 100:>5.1f}% | "
        f"{tr['expectancy_r']:>+6.3f} | {te['expectancy_r']:>+6.3f} | {tr['profit_factor']:>4.2f} | {te['profit_factor']:>4.2f} | "
        f"{te['total_r']:>+7.1f} | {acc}"
    )


def format_lab_report(lab: dict) -> str:
    out: list[str] = []
    add = out.append
    p = lab["period"]
    b = lab["baseline"]
    add("=" * 110)
    add("آزمایشگاه تحقیق — راه‌های بالا بردن نرخ برد (اعتبارسنجی روی نیمه آموزش / نیمه آزمون)")
    add(f"بازه: {p['start']} تا {p['end']} | مرز تقسیم: {p['mid']} | حداقل معامله نیمه آزمون: {lab['min_test_trades']}")
    add("=" * 110)

    add("\n[1] پایه (تنظیمات فعلی موتور تصمیم)")
    add(f"  کل: {b['all']['n']} معامله | نرخ برد {b['all']['win_rate'] * 100:.1f}% | Expectancy {b['all']['expectancy_r']:+.3f}R | PF {b['all']['profit_factor']:.2f} | مجموع {b['all']['total_r']:+.1f}R | t={b['all']['t_stat']:+.2f}")
    add(f"  آموزش: {b['train']['n']} معامله | نرخ برد {b['train']['win_rate'] * 100:.1f}% | Expectancy {b['train']['expectancy_r']:+.3f}R | PF {b['train']['profit_factor']:.2f}")
    add(f"  آزمون: {b['test']['n']} معامله | نرخ برد {b['test']['win_rate'] * 100:.1f}% | Expectancy {b['test']['expectancy_r']:+.3f}R | PF {b['test']['profit_factor']:.2f}")

    add("\n[2] آزمایش فرضیه‌ها (هر سطر یک تغییر کوچک نسبت به پایه)")
    add("  نام                                  |  n   | برد آموزش | برد آزمون | Exp آموزش | Exp آزمون | PF آموزش | PF آزمون | R آزمون | نتیجه")
    for r in lab["rows"][1:]:
        add(_line(r))

    accepted = [r for r in lab["rows"][1:] if r.get("accepted")]
    add("\n[3] فرضیه‌های پذیرفته‌شده (نرخ برد بالاتر در هر دو نیمه، Expectancy مثبت در هر دو، PF آزمون حفظ شده)")
    if not accepted:
        add("  هیچ فرضیه‌ای همه شرط‌ها را با هم پاس نکرد.")
    for r in accepted:
        add(f"  ✓ {r['name']}: برد آزمون {r['test']['win_rate'] * 100:.1f}% (تغییر {r['dw_test'] * 100:+.1f} واحد) | Expectancy آزمون {r['test']['expectancy_r']:+.3f}R | PF آزمون {r['test']['profit_factor']:.2f} | n آزمون {r['test']['n']}")

    add("\n[4] تشخیص: نرخ برد و Expectancy پایه به تفکیک ویژگی‌ها (کاوشی — مبنای انتخاب نیست)")
    for title, buckets in lab["diagnostics"].items():
        add(f"  {title}:")
        add("    دسته | n آموزش | برد آموزش | Exp آموزش | n آزمون | برد آزمون | Exp آزمون")
        for bkt in buckets:
            tr, te = bkt["train"], bkt["test"]
            add(
                f"    {bkt['label']:<12} | {tr['n']:>7} | {tr['win_rate'] * 100:>8.1f}% | {tr['expectancy_r']:>+9.3f} | "
                f"{te['n']:>7} | {te['win_rate'] * 100:>8.1f}% | {te['expectancy_r']:>+9.3f}"
            )

    add("\n[5] قواعد تفسیر")
    add("  • نرخ برد به‌تنهایی معیار نیست: هدف، Expectancy مثبت و PF بالای ۱ است؛ نرخ برد بالا با هدف کوچک و حد ضرر بزرگ می‌تواند Expectancy را خراب کند.")
    add("  • هر فرضیه فقط وقتی «قبول» است که در نیمه آموزش و نیمه آزمون هم‌زمان بهتر باشد؛ نیمه آزمون نقش داور را دارد.")
    add("  • حتی فرضیه پذیرفته‌شده هم باید بعد از فعال‌سازی، در اجرای زنده (paper) چند هفته تأیید شود.")
    add("=" * 110)
    return "\n".join(out)
