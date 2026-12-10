import traceback
from fastapi import APIRouter, Form, Request
from fastapi.responses import PlainTextResponse, RedirectResponse

from routes.shared import get_base_context, get_current_user, log_admin_action, templates
from utils.admin_mailer import list_license_users, send_license_email
from utils.app_settings import get_billing_settings, save_billing_settings
from utils.sec_pay_sms import get_secret

router = APIRouter()


def _require_owner(request: Request) -> dict | None:
    user = get_current_user(request)
    if not user or not user.get("is_owner"):
        return None
    return user


def _valid_pin(admin_pin: str) -> bool:
    real_pin = get_secret("ADMIN_PIN").replace(" ", "")
    return bool(real_pin and admin_pin.replace(" ", "") == real_pin)


@router.get("/admin/settings")
async def settings_page(request: Request, msg: str = ""):
    try:
        user = _require_owner(request)
        if not user:
            return RedirectResponse("/", status_code=303)
        ctx = get_base_context(request, "AFISBot Settings", "Admin Settings", user)
        ctx.update({
            "license_status": "Unlimited [Lifetime]",
            "cfg": get_billing_settings(),
            "recipients": list_license_users(),
            "flash": msg,
        })
        return templates.TemplateResponse("settings.html", ctx)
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
    admin_pin: str = Form(...),
):
    user = _require_owner(request)
    if not user:
        return RedirectResponse("/", status_code=303)
    if not _valid_pin(admin_pin):
        return RedirectResponse("/admin/settings?msg=Invalid+Admin+PIN", status_code=303)
    save_billing_settings({
        "license_price_usd": round(max(license_price_usd, 1.0), 2),
        "renew_price_usd": round(max(renew_price_usd, 1.0), 2),
        "wallet_address": wallet_address.strip(),
        "wallet_network": wallet_network.strip() or "TRC20",
    })
    log_admin_action(user["username"], "UPDATED_BILLING_SETTINGS", "system", f"New=${license_price_usd:.2f} Renew=${renew_price_usd:.2f}")
    return RedirectResponse("/admin/settings?msg=Billing+saved", status_code=303)


@router.post("/admin/settings/email")
async def email_users(
    request: Request,
    target: str = Form("all"),
    subject: str = Form(...),
    body: str = Form(...),
    admin_pin: str = Form(...),
):
    user = _require_owner(request)
    if not user:
        return RedirectResponse("/", status_code=303)
    if not _valid_pin(admin_pin):
        return RedirectResponse("/admin/settings?msg=Invalid+Admin+PIN", status_code=303)
    users = list_license_users()
    emails = (
        sorted({u["email"] for u in users if u["email"]})
        if target == "all"
        else ([target.strip()] if target.strip() else [])
    )
    if not emails:
        return RedirectResponse("/admin/settings?msg=Selected+user+has+no+email", status_code=303)
    count = send_license_email(emails, subject.strip(), body.strip())
    log_admin_action(user["username"], "SENT_ADMIN_EMAIL", target if target != "all" else "all_users", f"Sent={count} | {subject.strip()[:40]}")
    return RedirectResponse(f"/admin/settings?msg=Sent+to+{count}+user(s)", status_code=303)
