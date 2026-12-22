"""Self-contained tests for the Telegram notifier.

Run:  .venv\\Scripts\\python.exe tests\\test_notify.py
No network is used: the sender is injected.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import notify as N  # noqa: E402

PASSED = 0


def check(cond: bool, msg: str) -> None:
    global PASSED
    assert cond, msg
    PASSED += 1


def sample_signal(direction: str = "BUY") -> dict:
    return {
        "signal_uid": "SIG-20261223-EURUSD-BUY-0030",
        "pair": "EUR/USD",
        "direction": direction,
        "entry_low": 1.0850,
        "entry_high": 1.0862,
        "stop_loss": 1.0790,
        "take_profit": 1.0940,
        "risk_reward": 1.67,
        "issued_at": "2026-12-23T00:30:00Z",
        "expires_at": "2026-12-27T00:30:00Z",
        "confidence": 0.81,
        "grade": "A",
        "fundamental_reason": "صعودی برای EUR: تورم بالاتر از انتظار",
        "risks_json": json.dumps(["تناقض در تحلیل X", "اسپرد فعلی ۱٫۱ پیپ", "ریسک سوم", "ریسک چهارم"], ensure_ascii=False),
        "invalidation": "رسیدن به حد ضرر",
    }


def clear_telegram_env() -> None:
    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        os.environ.pop(key, None)


def test_format_signal_buy() -> None:
    text = N.format_signal_message(sample_signal("BUY"))
    check("🟢" in text, "BUY message should carry the green circle")
    check("EUR/USD" in text and "خرید (BUY)" in text, "pair and side must be shown")
    check("1.085" in text and "1.0862" in text, "entry zone must be shown")
    check("1.079" in text and "1.094" in text, "stop loss and target must be shown")
    check("SIG-20261223-EURUSD-BUY-0030" in text, "signal uid must be shown")
    check("1.67" in text and "0.81" in text and "درجه A" in text, "rr, confidence and grade must be shown")
    check("تورم بالاتر از انتظار" in text, "fundamental reason must be shown")
    check("ریسک سوم" in text and "ریسک چهارم" not in text, "only first three risks are shown")
    check("نه دستور معامله" in text, "disclaimer must be present")
    check(text.startswith("#فارکس "), "forex signal must start with the #فارکس tag")


def test_format_signal_sell_and_bad_risks() -> None:
    sig = sample_signal("SELL")
    sig["risks_json"] = "not-json"
    text = N.format_signal_message(sig)
    check("🔴" in text and "فروش (SELL)" in text, "SELL message should carry the red circle")
    check("ریسک‌ها" not in text, "broken risks_json must be ignored silently")


def test_format_close_messages() -> None:
    t = N.format_close_message({"signal_uid": "U1", "pair": "GBP/USD", "status": "TargetHit", "price": 1.274, "note": "قیمت به هدف رسید"}, "BUY")
    check("🎯" in t and "به هدف رسید" in t and "GBP/USD BUY" in t, "target hit message")
    check(t.startswith("#فارکس "), "close message must start with the #فارکس tag")
    check("1.274" in t and "U1" in t, "price and uid in close message")
    s = N.format_close_message({"signal_uid": "U2", "pair": "USD/JPY", "status": "Stopped", "price": None, "note": "قیمت به حد ضرر رسید"}, "SELL")
    check("🛑" in s and "USD/JPY SELL" in s, "stopped message")
    check(" | قیمت" not in s, "no price suffix when price is None")
    e = N.format_close_message({"signal_uid": "U3", "pair": "EUR/GBP", "status": "Expired", "price": None, "note": "پایان اعتبار سیگنال"})
    check("⏳" in e and "منقضی شد" in e, "expired message without direction")


def test_disabled_without_credentials() -> None:
    clear_telegram_env()
    calls: list[str] = []
    note = N.notify_decisions(None, {"results": [{"action": "BUY", "signal": sample_signal()}], "lifecycle": []}, sender=lambda t: calls.append(t) or True)
    check(note == {"enabled": False, "sent": 0, "failed": 0}, "disabled notifier reports enabled=False")
    check(calls == [], "disabled notifier never calls sender")
    check(N.send_telegram("x") is False, "send_telegram returns False without credentials")


def test_sends_signal_and_lifecycle() -> None:
    os.environ["TELEGRAM_BOT_TOKEN"] = "dummy-token"
    os.environ["TELEGRAM_CHAT_ID"] = "12345"
    try:
        sent: list[str] = []
        decisions = {
            "results": [
                {"action": "BUY", "signal": sample_signal("BUY")},
                {"action": "NO_TRADE", "reason_code": "SCORE_BELOW_THRESHOLD"},
                {"action": "HOLD"},
            ],
            "lifecycle": [
                {"signal_uid": "U9", "pair": "AUD/USD", "status": "TargetHit", "price": 0.66, "note": "هدف"},
            ],
        }
        note = N.notify_decisions(None, decisions, sender=lambda t: sent.append(t) or True)
        check(note == {"enabled": True, "sent": 2, "failed": 0}, "one signal + one lifecycle message sent")
        check(len(sent) == 2 and "سیگنال جدید" in sent[0] and "به هدف رسید" in sent[1], "message contents")

        note2 = N.notify_decisions(None, decisions, sender=lambda t: False)
        check(note2 == {"enabled": True, "sent": 0, "failed": 2}, "failures are counted, never raised")

        note3 = N.notify_decisions(None, {"results": [{"action": "NO_TRADE"}], "lifecycle": []}, sender=lambda t: True)
        check(note3 == {"enabled": True, "sent": 0, "failed": 0}, "nothing to send is not an error")
    finally:
        clear_telegram_env()


def test_test_message() -> None:
    msg = N.test_message()
    check("اتصال تلگرام" in msg and "نه دستور معامله" in msg, "test message wording")
    check(msg.startswith("#فارکس "), "test message carries the forex tag")


def test_chat_ids_parsing() -> None:
    check(N.chat_ids("6090974409") == ["6090974409"], "single chat id")
    check(N.chat_ids("6090974409, -1001234567890") == ["6090974409", "-1001234567890"], "chat + channel")
    check(N.chat_ids("  -1001234567890 ,, ") == ["-1001234567890"], "spaces and empty parts ignored")
    check(N.chat_ids("") == [], "empty string gives no ids")


def test_send_telegram_fans_out() -> None:
    os.environ["TELEGRAM_BOT_TOKEN"] = "dummy-token"
    os.environ["TELEGRAM_CHAT_ID"] = "111, -100222"
    calls: list[str] = []

    class FakeResp:
        status_code = 200

        def json(self):
            return {"ok": True, "result": {"message_id": 1}}

    def fake_post(url, json=None, timeout=None):  # noqa: A002
        calls.append(json["chat_id"])
        return FakeResp()

    original = N.httpx.post
    N.httpx.post = fake_post
    try:
        check(N.telegram_enabled() is True, "enabled with token and two destinations")
        ok = N.send_telegram("سلام")
        check(ok is True and calls == ["111", "-100222"], "message is sent to chat and channel")
        calls.clear()
        N.httpx.post = lambda url, json=None, timeout=None: (_ for _ in ()).throw(RuntimeError("net down"))
        check(N.send_telegram("سلام") is False, "network errors are swallowed and reported as failure")
    finally:
        N.httpx.post = original
        clear_telegram_env()


def main() -> int:
    tests = [
        test_format_signal_buy, test_format_signal_sell_and_bad_risks, test_format_close_messages,
        test_disabled_without_credentials, test_sends_signal_and_lifecycle, test_test_message,
        test_chat_ids_parsing, test_send_telegram_fans_out,
    ]
    failed = 0
    for t in tests:
        try:
            t()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL - {t.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR - {t.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{PASSED} checks passed, {failed} test(s) failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
