import asyncio
import os
import traceback
from urllib.parse import quote_plus
from fastapi import APIRouter, Form, Request
from fastapi.responses import PlainTextResponse, RedirectResponse

from ai.setup_classifier import AFISShadowClassifier
from routes.shared import cloud, get_base_context, get_current_user, log_admin_action, templates
from utils.admin_mailer import list_license_users, send_license_email_batch
from utils.app_settings import get_billing_settings, save_plan_prices, save_plan_tags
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
async def settings_page(request: Request, msg: str = "", plan: str = "1", section: str = ""):
    try:
        user = _require_owner(request)
        if not user:
            return RedirectResponse("/", status_code=303)
        billing = get_billing_settings()
        plans = billing["plans"]
        sel = plan if plan in plans else "1"
        ctx = get_base_context(request, "AFISBot Settings", "Admin Settings", user)
        ctx.update({
            "license_status": "Unlimited [Lifetime]",
            "plans": plans,
            "selected_plan": sel,
            "prices": billing["prices"],
            "tags": billing["tags"],
            "recipients": list_license_users(),
            "flash": msg,
            "flash_section": section,
        })
        return templates.TemplateResponse("settings.html", ctx)
    except Exception:
        traceback.print_exc()
        return PlainTextResponse("Settings error — check web logs", status_code=500)


@router.post("/admin/settings/billing")
async def update_billing(
    request: Request,
    plan_key: str = Form("1"),
    price_usd: float = Form(...),
    admin_pin: str = Form(...),
):
    user = _require_owner(request)
    if not user:
        return RedirectResponse("/", status_code=303)
    if not _valid_pin(admin_pin):
        return RedirectResponse(f"/admin/settings?plan={plan_key}&section=billing&msg=Invalid+Admin+PIN#sec-billing", status_code=303)
    billing = get_billing_settings()
    key = plan_key if plan_key in billing["plans"] else "1"
    updated = dict(billing["prices"])
    updated[key] = max(1, int(round(price_usd)))
    save_plan_prices(updated)
    log_admin_action(user["username"], "UPDATED_PLAN_PRICE", "system", f"{key}m=${updated[key]}")
    return RedirectResponse(f"/admin/settings?plan={key}&section=billing&msg=Plan+price+saved#sec-billing", status_code=303)

@router.post("/admin/settings/writeup")
async def update_writeup(
    request: Request,
    plan_key: str = Form("1"),
    plan_tag: str = Form(""),
    admin_pin: str = Form(...),
):
    user = _require_owner(request)
    if not user:
        return RedirectResponse("/", status_code=303)
    if not _valid_pin(admin_pin):
        return RedirectResponse(f"/admin/settings?plan={plan_key}&section=writeup&msg=Invalid+Admin+PIN#sec-writeup", status_code=303)
    billing = get_billing_settings()
    key = plan_key if plan_key in billing["plans"] else "1"
    updated_tags = dict(billing["tags"])
    updated_tags[key] = plan_tag.strip()[:40]
    save_plan_tags(updated_tags)
    log_admin_action(user["username"], "UPDATED_PLAN_WRITEUP", "system", f"{key}m=[{updated_tags[key]}]")
    return RedirectResponse(f"/admin/settings?plan={key}&section=writeup&msg=Plan+write-up+saved#sec-writeup", status_code=303)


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
        return RedirectResponse("/admin/settings?section=email&msg=Invalid+Admin+PIN#sec-email", status_code=303)
    users = list_license_users()
    emails = (
        sorted({u["email"] for u in users if u["email"]})
        if target == "all"
        else ([target.strip()] if target.strip() else [])
    )
    if not emails:
        return RedirectResponse("/admin/settings?section=email&msg=Selected+user+has+no+email#sec-email", status_code=303)

    try:
        count, err = await asyncio.wait_for(
            asyncio.to_thread(send_license_email_batch, emails, subject.strip(), body.strip()),
            timeout=20.0,
        )
    except asyncio.TimeoutError:
        count, err = 0, "Mail request timed out"
    except Exception as exc:
        count, err = 0, str(exc)

    if count > 0:
        log_admin_action(user["username"], "SENT_ADMIN_EMAIL", target if target != "all" else "all_users", f"Sent={count} | {subject.strip()[:40]}")
        status_msg = f"✅ Sent to {count}/{len(emails)} user(s)"
    else:
        status_msg = f"⚠️ Mail failed: {err or 'Check email settings'}"
    return RedirectResponse(f"/admin/settings?section=email&msg={quote_plus(status_msg)}#sec-email", status_code=303)

@router.post("/admin/settings/reset-ai")
async def reset_ai_memory(
    request: Request,
    admin_pin: str = Form(...),
):
    user = _require_owner(request)
    if not user:
        return RedirectResponse("/", status_code=303)
    if not _valid_pin(admin_pin):
        return RedirectResponse("/admin/settings?section=ai&msg=Invalid+Admin+PIN#sec-ai", status_code=303)
    if not cloud.client:
        return RedirectResponse("/admin/settings?section=ai&msg=Database+unavailable#sec-ai", status_code=303)
    try:
        cloud.client.table("afis_trades").delete().eq("username", "__AI_SCAN_MEMORY__").execute()
        AFISShadowClassifier._SHARED_SCAN_MEMORY.clear()
        AFISShadowClassifier._LAST_CLOUD_SYNC_TS = 0.0
        backup_path = "/tmp/afis_ai_memory_backup.json"
        if os.path.exists(backup_path):
            os.remove(backup_path)
        log_admin_action(user["username"], "RESET_AI_MEMORY", "system", "Cleared AI scan memory from Supabase, RAM, and local backup")
        return RedirectResponse("/admin/settings?section=ai&msg=✅+AI+memory+wiped+—+learning+fresh+from+zero#sec-ai", status_code=303)
    except Exception as exc:
        return RedirectResponse(f"/admin/settings?section=ai&msg={quote_plus('⚠️ AI reset failed: ' + str(exc))}#sec-ai", status_code=303)


@router.post("/admin/settings/clear-chat")
async def clear_all_chat(
    request: Request,
    admin_pin: str = Form(...),
):
    user = _require_owner(request)
    if not user:
        return RedirectResponse("/", status_code=303)
    if not _valid_pin(admin_pin):
        return RedirectResponse("/admin/settings?section=chat&msg=Invalid+Admin+PIN#sec-chat", status_code=303)
    if not cloud.client:
        return RedirectResponse("/admin/settings?section=chat&msg=Database+unavailable#sec-chat", status_code=303)
    try:
        cloud.client.table("afis_support_chat").delete().gte("id", 0).execute()
        log_admin_action(user["username"], "CLEARED_ALL_CHAT", "system", "Deleted all support chat messages")
        return RedirectResponse("/admin/settings?section=chat&msg=✅+All+chat+messages+cleared#sec-chat", status_code=303)
    except Exception as exc:
        return RedirectResponse(f"/admin/settings?section=chat&msg={quote_plus('⚠️ Clear failed: ' + str(exc))}#sec-chat", status_code=303)
