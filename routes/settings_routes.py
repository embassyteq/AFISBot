import os
import traceback
from fastapi import APIRouter, Form, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from routes.shared import templates
from utils.admin_mailer import list_license_users, send_license_email
from utils.app_settings import get_billing_settings, save_billing_settings
from utils.session_auth import verify_auth_cookie_token

router = APIRouter()

def _require_owner(request: Request):
    for raw_val in request.cookies.values():
        parsed = verify_auth_cookie_token(raw_val)
        if parsed and parsed.get("is_owner"):
            return parsed
    return None

def _support_email() -> str:
    return (
        os.getenv("SUPPORT_EMAIL")
        or os.getenv("SMTP_EMAIL")
        or os.getenv("GMAIL_USER")
        or ""
    ).strip()

def _render(request: Request, name: str, ctx: dict):
    try:
        return templates.TemplateResponse(request, name, ctx)
    except TypeError:
        return templates.TemplateResponse(name, {"request": request, **ctx})

@router.get("/admin/settings")
async def settings_page(request: Request, msg: str = ""):
    try:
        user = _require_owner(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        support_email = _support_email()
        return _render(
            request,
            "settings.html",
            {
                "title": "AFISBot Settings",
                "header_title": "Admin Settings",
                "user": user,
                "profile": {"email": support_email} if support_email else None,
                "license_status": "Unlimited [Lifetime]",
                "support_email": support_email,
                "cfg": get_billing_settings(),

                "recipients": list_license_users(),
                "flash": msg,
            },
        )
    except Exception:
        traceback.print_exc()
        return PlainTextResponse("Settings error — check web logs", status_code=500)

@router.post("/admin/settings/billing")
async def update_billing(
    request: Request,
    license_price_usd: float = Form(...),
    renew_price_usd: float = Form(...),
    wallet_address: str = Form(...),
    wallet_network: str = Form("TRC20"),
):
    if not _require_owner(request):
        return RedirectResponse("/login", status_code=303)
    save_billing_settings(
        {
            "license_price_usd": round(max(license_price_usd, 1.0), 2),
            "renew_price_usd": round(max(renew_price_usd, 1.0), 2),
            "wallet_address": wallet_address.strip(),
            "wallet_network": wallet_network.strip() or "TRC20",
        }
    )
    return RedirectResponse("/admin/settings?msg=Billing+saved", status_code=303)

@router.post("/admin/settings/email")
async def email_users(
    request: Request,
    target: str = Form("all"),
    subject: str = Form(...),
    body: str = Form(...),
):
    if not _require_owner(request):
        return RedirectResponse("/login", status_code=303)
    users = list_license_users()
    emails = (
        sorted({u["email"] for u in users})
        if target == "all"
        else ([target.strip()] if target.strip() else [])
    )
    count = send_license_email(emails, subject.strip(), body.strip())
    return RedirectResponse(f"/admin/settings?msg=Sent+to+{count}+user(s)", status_code=303)
