import json
import logging
import os
import urllib.error
import urllib.request
from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse

from routes.dash_render import dash_redirect
from routes.shared import cloud, get_current_user

router = APIRouter()
TELEGRAM_API_BASE = "https://" + ".".join(("api", "telegram", "org"))

def _post_telegram_message(
    chat_id: str,
    text: str,
    parse_mode: str | None = None,
) -> tuple[bool, str]:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    target_chat = str(chat_id or "").strip()
    if not token:
        logging.warning("[Telegram Alert Error] TELEGRAM_BOT_TOKEN is missing")
        return False, "Missing TELEGRAM_BOT_TOKEN"
    if not target_chat:
        return False, "Missing Telegram Chat ID"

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
            return (resp.status == 200), "OK"
    except urllib.error.HTTPError as he:
        detail = he.read().decode("utf-8", errors="ignore")[:160]
        logging.warning("[Telegram HTTP %s] %s", he.code, detail)
        return False, f"Telegram HTTP {he.code}: {detail}"
    except Exception as exc:
        logging.warning("[Telegram Alert Error] %s", exc)
        return False, str(exc)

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
    ok, _ = _post_telegram_message(chat_id=chat_id, text=text, parse_mode="Markdown")
    return ok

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
    is_win = status in ("WIN", "TP") or (net_pnl is not None and net_pnl >= 0)
    badge = "✅ WIN" if is_win else "❌ LOSS"
    pnl_line = f"\n• Net P&L: ${net_pnl:+,.2f}" if net_pnl is not None else ""
    text = (
        f"🔔 AFISBot Trade Settled [{badge}]\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"• Pair: {symbol} ({direction})\n"
        f"• Ticket: #{ticket}\n"
        f"• Account: {username}{pnl_line}"
    )
    ok, _ = _post_telegram_message(chat_id=chat_id, text=text)
    return ok

@router.post("/dashboard/telegram")
async def save_telegram(request: Request, telegram_chat_id: str = Form("")):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    cid = telegram_chat_id.replace(" ", "").strip()
    cloud.update_user_settings(
        user["username"],
        {"telegram_chat_id": cid},
        is_owner=bool(user.get("is_owner", False)),
    )
    if not cid:
        return dash_redirect(section="engine", ok="Telegram Chat ID cleared")

    sent, err = _post_telegram_message(
        chat_id=cid,
        text=f"✅ AFISBot Telegram Alerts Connected!\n• Account: {user['username']}\n• Chat ID: {cid}",
    )
    if sent:
        return dash_redirect(
            section="engine",
            ok="Telegram Chat ID saved & test alert sent to your Telegram!",
        )
    return dash_redirect(
        section="engine",
        warn=f"Chat ID saved, but test message failed ({err}) — open the bot and press Start first",
    )
