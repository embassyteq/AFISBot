import json
import logging
import os
import urllib.request

TELEGRAM_API_BASE = "https://telegram.org"

def _post_telegram_message(
    chat_id: str,
    text: str,
    parse_mode: str | None = None,
) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    target_chat = str(chat_id or "").strip()
    if not token or not target_chat:
        return False

    api_url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    body: dict = {"chat_id": target_chat, "text": text}
    if parse_mode:
        body["parse_mode"] = parse_mode

    payload = json.dumps(body).encode("utf-8")
    try:
        req = urllib.request.Request(
            api_url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status == 200
    except Exception as exc:
        logging.warning("[Telegram Alert Error] %s", exc)
        return False

def send_telegram_signal(
    symbol: str,
    direction: str,
    entry: float,
    sl: float,
    tp: float,
    rr: float,
    lots: float,
    ai_prob: float,
    username: str = "",
    is_live: bool = False,
    chat_id: str = "",
) -> bool:
    """Sends a formatted live trade signal alert to a specific licensed user's Telegram Chat ID."""
    digits = 5 if "GBP" in symbol.upper() else 2
    side_icon = "🟢 BUY" if direction.upper() == "BUY" else "🔴 SELL"
    mode_tag = "LIVE" if is_live else ("SCANNER" if lots <= 0 else "DEMO")
    display_account = (
        "AFISBot"
        if mode_tag == "SCANNER"
        else (str(username or "").strip() or "AFISBot")
    )

    text = (
        f"🚀 *AFISBot Signal Alert* [{mode_tag}]\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"• *Pair:* `{symbol}` ({side_icon})\n"
        f"• *Entry:* `{entry:.{digits}f}`\n"
        f"• *Stop Loss:* `{sl:.{digits}f}`\n"
        f"• *Take Profit:* `{tp:.{digits}f}`\n"
        f"• *Risk/Reward:* `1:{rr:.1f}`\n"
        f"• *Lot Size:* `{lots:.2f}`\n"
        f"• *AI Shadow:* `{ai_prob:.1f}%`\n"
        f"• *Account:* `{display_account}`"
    )
    return _post_telegram_message(chat_id=chat_id, text=text, parse_mode="Markdown")

def send_closed_trade_telegram(
    chat_id: str,
    username: str,
    symbol: str,
    direction: str,
    ticket: int,
    status: str,
    net_pnl: float | None,
) -> bool:
    """Sends a settled trade notification to a licensed user's Telegram Chat ID."""
    badge = (
        "✅ WIN"
        if status == "WIN"
        else ("❌ LOSS" if status == "LOSS" else "⚪ CLOSED")
    )
    pnl_line = f"\n• Net P&L: ${net_pnl:+,.2f}" if net_pnl is not None else ""
    text = (
        f"🔔 AFISBot Trade Settled [{badge}]\n"
        f"• Pair: {symbol} ({direction})\n"
        f"• Ticket: #{ticket}\n"
        f"• Account: {username}{pnl_line}"
    )
    return _post_telegram_message(chat_id=chat_id, text=text)
