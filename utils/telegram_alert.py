import os
import json
import urllib.request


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
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    target_chat = str(chat_id or "").strip()
    if not token or not target_chat:
        return False

    digits = 5 if "GBP" in symbol.upper() else 2
    side_icon = "🟢 BUY" if direction.upper() == "BUY" else "🔴 SELL"
    mode_tag = "LIVE" if is_live else ("SCANNER" if lots <= 0 else "DEMO")
    display_account = "AFISBot" if mode_tag == "SCANNER" else (str(username or "").strip() or "AFISBot")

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

    api_url = f"https://telegram.org{token}/sendMessage"
    payload = json.dumps({
        "chat_id": target_chat,
        "text": text,
        "parse_mode": "Markdown",
    }).encode("utf-8")

    try:
        req = urllib.request.Request(
            api_url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status == 200
    except Exception as e:
        print(f"[Telegram Alert Error] {e}")
        return False

