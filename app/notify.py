"""Telegram alerts for new and closed signals (optional, free).

Configure with TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (env vars or .env).
TELEGRAM_CHAT_ID can hold several destinations separated by commas, e.g. a
private chat plus a channel: "6090974409,-1001234567890".
When they are missing, every function here is a silent no-op so the pipeline
keeps working exactly as before.
"""
from __future__ import annotations

import json
import sqlite3

import httpx

from .analysis.decision import STATUS_FA
from .config import get_settings

# Hashtag shown on every message so the channel can tell forex apart from crypto.
FOREX_TAG = "#فارکس"

CLOSE_EMOJI: dict[str, str] = {
    "TargetHit": "🎯",
    "Stopped": "🛑",
    "Expired": "⏳",
    "Invalidated": "⚠️",
}


def chat_ids(raw: str | None = None) -> list[str]:
    """Split TELEGRAM_CHAT_ID into individual destination ids (chat and/or channels)."""
    text = get_settings().telegram_chat_id if raw is None else raw
    return [part.strip() for part in (text or "").split(",") if part.strip()]


def telegram_enabled() -> bool:
    s = get_settings()
    return bool(s.telegram_bot_token and chat_ids())


def _send_one(url: str, chat_id: str, text: str, timeout: float) -> bool:
    payload = {
        "chat_id": chat_id,
        "text": text[:4090],
        "disable_web_page_preview": True,
    }
    for _attempt in range(2):
        try:
            resp = httpx.post(url, json=payload, timeout=timeout)
            if resp.status_code == 200 and resp.json().get("ok"):
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


def send_telegram(text: str, timeout: float = 15.0) -> bool:
    """Send one plain-text message to every configured destination.

    Returns True only when every destination accepted the message; never raises.
    """
    s = get_settings()
    ids = chat_ids()
    if not (s.telegram_bot_token and ids):
        return False
    url = f"https://api.telegram.org/bot{s.telegram_bot_token}/sendMessage"
    results = [_send_one(url, cid, text, timeout) for cid in ids]
    return all(results)


def format_signal_message(sig: dict) -> str:
    arrow = "🟢" if sig["direction"] == "BUY" else "🔴"
    side = "خرید (BUY)" if sig["direction"] == "BUY" else "فروش (SELL)"
    lines = [
        f"{FOREX_TAG} {arrow} سیگنال جدید: {sig['pair']} — {side}",
        f"درجه {sig['grade']} | اطمینان {sig['confidence']:.2f} | R:R {sig['risk_reward']}",
        f"ورود: {sig['entry_low']} تا {sig['entry_high']}",
        f"حد ضرر: {sig['stop_loss']}",
        f"هدف: {sig['take_profit']}",
        f"اعتبار تا: {sig['expires_at']} UTC",
        f"شناسه: {sig['signal_uid']}",
        "",
        f"دلیل: {sig['fundamental_reason']}",
    ]
    try:
        risks = json.loads(sig.get("risks_json") or "[]")
    except (ValueError, TypeError):
        risks = []
    if risks:
        lines.append("ریسک‌ها: " + "؛ ".join(str(r) for r in risks[:3]))
    lines.append("")
    lines.append("این پیام پیشنهاد تحلیلی است، نه دستور معامله.")
    return "\n".join(lines)


def format_close_message(change: dict, direction: str | None = None) -> str:
    emoji = CLOSE_EMOJI.get(change.get("status", ""), "ℹ️")
    status_fa = STATUS_FA.get(change.get("status", ""), change.get("status", ""))
    price = change.get("price")
    price_txt = f" | قیمت {price}" if price is not None else ""
    side = f" {direction}" if direction else ""
    lines = [
        f"{FOREX_TAG} {emoji} {change.get('pair')}{side} → {status_fa}{price_txt}",
        f"شناسه: {change.get('signal_uid')}",
    ]
    if change.get("note"):
        lines.append(str(change["note"]))
    return "\n".join(lines)


def _direction_of(conn: sqlite3.Connection | None, signal_uid: str) -> str | None:
    if conn is None:
        return None
    try:
        row = conn.execute("SELECT direction FROM signals WHERE signal_uid = ?", (signal_uid,)).fetchone()
        return row["direction"] if row else None
    except Exception:  # noqa: BLE001
        return None


def notify_decisions(conn: sqlite3.Connection | None, decisions: dict, sender=None) -> dict:
    """Send Telegram messages for signals issued / closed by this decision run."""
    sender = sender or send_telegram
    if not telegram_enabled():
        return {"enabled": False, "sent": 0, "failed": 0}
    sent = failed = 0
    for res in decisions.get("results", []):
        sig = res.get("signal")
        if res.get("action") in ("BUY", "SELL") and sig:
            if sender(format_signal_message(sig)):
                sent += 1
            else:
                failed += 1
    for ch in decisions.get("lifecycle") or []:
        if sender(format_close_message(ch, _direction_of(conn, ch.get("signal_uid", "")))):
            sent += 1
        else:
            failed += 1
    return {"enabled": True, "sent": sent, "failed": failed}


def test_message() -> str:
    return (
        f"{FOREX_TAG} ✅ اتصال تلگرام برقرار شد.\n"
        "از این پس سیگنال‌های جدید و بسته‌شدن سیگنال‌ها (هدف/حد ضرر/انقضا) به همین‌جا فرستاده می‌شود.\n"
        "این پیام پیشنهاد تحلیلی است، نه دستور معامله."
    )
