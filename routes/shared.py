import io
import base64
from datetime import datetime, timezone
import qrcode
from fastapi import Request
from fastapi.templating import Jinja2Templates

from data.cloud_sync import AFISCloudSync
from utils.sec_pay_sms import get_secret
from utils.session_auth import verify_auth_cookie_token

templates = Jinja2Templates(directory="templates")
_orig_template_response = templates.TemplateResponse


def _compat_template_response(*args, **kwargs):
    if args and isinstance(args[0], str):
        name = args[0]
        context = args[1] if len(args) > 1 else kwargs.get("context", {})
        request = context.get("request") if isinstance(context, dict) else None
        if request is not None:
            rest = args[2:]
            return _orig_template_response(request, name, context, *rest, **kwargs)
    return _orig_template_response(*args, **kwargs)


templates.TemplateResponse = _compat_template_response
cloud = AFISCloudSync(url=get_secret("SUPABASE_URL"), key=get_secret("SUPABASE_KEY"))

PLANS = {
    "1": ("1 Month — $15 [Launch Price]", 1, 15),
    "3": ("3 Months — $40 [Save 11%]", 3, 40),
    "6": ("6 Months — $70 [Save 22%]", 6, 70),
    "12": ("12 Months — $120 [Save 33%]", 12, 120),
}

NETWORKS = [
    "USDT — TRC20 [Tron Network]",
    "USDT — BEP20 [BNB Smart Chain]",
    "USDT — ERC20 [Ethereum Network]",
    "USDT — Polygon Network",
    "USDT — Arbitrum One",
    "USDC — ERC20 [Ethereum Network]",
    "USDC — BEP20 [BNB Smart Chain]",
    "USDC — Polygon Network",
    "USDC — Arbitrum One",
    "USDC — Base Network",
]


def get_current_user(request: Request) -> dict | None:
    tok = request.cookies.get("afis_auth", "")
    return verify_auth_cookie_token(tok) if tok else None


def make_qr_b64(wallet: str) -> str:
    if not wallet:
        return ""
    qr = qrcode.QRCode(box_size=8, border=2)
    qr.add_data(wallet)
    qr.make(fit=True)
    buf = io.BytesIO()
    qr.make_image(fill_color="black", back_color="white").save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def get_home_win_rate() -> str:
    df = cloud.fetch_trades(limit=5000)
    if not df.empty and "status" in df.columns:
        closed = df[df["status"].isin(["WIN", "LOSS", "CLOSED"])]
        if len(closed) > 0:
            wins = closed[(closed["status"] == "WIN") | (closed["pnl"] > 0)]
            return f"{(len(wins) / len(closed) * 100.0):.1f}%"
    return "Tracking..."


def get_base_context(request: Request, title: str, header_title: str, user: dict | None = None) -> dict:
    support_email = (get_secret("SUPPORT_EMAIL") or get_secret("SMTP_EMAIL")).strip()
    raw_wa = get_secret("WHATSAPP_URL").strip()
    raw_tg = get_secret("TELEGRAM_URL").strip()
    wa_url = raw_wa if raw_wa.startswith("http") else (f"https://wa.me{raw_wa.lstrip('+')}" if raw_wa else "")
    tg_url = raw_tg if raw_tg.startswith("http") else (f"https://t.me{raw_tg.lstrip('@')}" if raw_tg else "")
    return {
        "request": request,
        "title": title,
        "header_title": header_title,
        "user": user,
        "support_email": support_email,
        "whatsapp_url": wa_url,
        "telegram_url": tg_url,
    }


def log_admin_action(admin_user: str, action_type: str, target_user: str, details: str) -> None:
    if not cloud.client:
        return
    try:
        cloud.client.table("afis_admin_history").insert({
            "created_at": datetime.now(timezone.utc).isoformat(),
            "admin_user": admin_user.strip().lower(),
            "action_type": action_type.strip(),
            "target_user": target_user.strip().lower(),
            "details": details.strip(),
        }).execute()
    except Exception:
        pass
