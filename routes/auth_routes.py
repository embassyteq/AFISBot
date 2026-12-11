import re
from datetime import datetime, timezone
from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse

from routes.shared import (
    templates, cloud, PLANS, NETWORKS, get_current_user,
    make_qr_b64, get_home_win_rate, get_base_context, log_admin_action,
)
from utils.sec_pay_sms import get_secret, hash_pw
from utils.session_auth import make_auth_cookie_token
from utils.input_sync import validate_strict_username
from utils.time_zone import format_local_dt
from utils.app_settings import get_live_plans

router = APIRouter()

@router.get("/", response_class=HTMLResponse)
async def home_page(request: Request):
    user = get_current_user(request)
    if user:
        return RedirectResponse(url="/dashboard", status_code=303)
    wr = get_home_win_rate()
    ctx = get_base_context(request, "AFISBot", "AFISBot Home", None)
    ctx.update({"win_rate": wr, "win_rate_label": wr, "error": None, "expiry_notice": None})
    return templates.TemplateResponse("login.html", ctx)

@router.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request, username: str = Form(...), password: str = Form(...)):
    u_in = username.replace(" ", "").strip().lower()
    p_in = password.replace(" ", "").strip()
    adm_u = get_secret("ADMIN_USER").replace(" ", "").lower()
    adm_p = get_secret("ADMIN_PASS").replace(" ", "")

    if adm_u and adm_p and u_in == adm_u and p_in == adm_p:
        tok = make_auth_cookie_token(adm_u, True, days=30)
        resp = RedirectResponse(url="/dashboard", status_code=303)
        resp.set_cookie("afis_auth", tok, max_age=30 * 86400, httponly=True, samesite="lax")
        return resp

    expiry_notice = None
    if cloud.client and u_in and p_in:
        res = cloud.client.table("afis_users").select("*").eq("username", u_in).execute()
        rec = next(iter(res.data or []), {})
        if rec and not rec.get("is_owner") and rec.get("expires_at"):
            exp_dt = datetime.fromisoformat(rec["expires_at"].replace("Z", "+00:00"))
            secs = (exp_dt - datetime.now(timezone.utc)).total_seconds()
            if secs <= 0 or not rec.get("license_active", False):
                expiry_notice = "🚨 Your AFISBot license has expired! Sign in or renew to resume."

        if rec.get("password_hash") == hash_pw(p_in):
            is_own = bool(rec.get("is_owner", False))
            tok = make_auth_cookie_token(u_in, is_own, days=30)
            resp = RedirectResponse(url="/dashboard", status_code=303)
            resp.set_cookie("afis_auth", tok, max_age=30 * 86400, httponly=True, samesite="lax")
            return resp

    wr = get_home_win_rate()
    ctx = get_base_context(request, "AFISBot", "AFISBot Home", None)
    ctx.update({
        "win_rate": wr,
        "win_rate_label": wr,
        "error": "Invalid username or password.",
        "expiry_notice": expiry_notice,
    })
    return templates.TemplateResponse("login.html", ctx)

@router.get("/logout")
async def logout():
    resp = RedirectResponse(url="/", status_code=303)
    resp.delete_cookie("afis_auth")
    return resp

def _payment_ctx(
    request: Request,
    plan: str,
    network: str,
    flash_ok: str = "",
    flash_err: str = "",
    title: str = "AFISBot License",
    header_title: str = "AFISBot License",
    user: dict | None = None,
) -> dict:
    live_plans = get_live_plans()
    p_key = plan if plan in live_plans else "1"
    net = network if network in NETWORKS else NETWORKS[0]
    _, _, price_usd = live_plans[p_key]
    wallet = get_secret("TRON_WALLET_ADDRESS" if "TRC20" in net else "EVM_WALLET_ADDRESS").strip()
    ctx = get_base_context(request, title, header_title, user)
    ctx.update({
        "plan_options": {k: v[0] for k, v in live_plans.items()},
        "selected_plan": p_key,
        "networks": NETWORKS,
        "selected_network": net,
        "price_usd": price_usd,
        "chosen_wallet": wallet,
        "qr_b64": make_qr_b64(wallet),
        "flash_ok": flash_ok,
        "flash_err": flash_err,
    })
    return ctx

@router.get("/payment", response_class=HTMLResponse)
async def payment_page(request: Request, plan: str = "1", network: str = NETWORKS[0]):
    return templates.TemplateResponse("payment.html", _payment_ctx(request, plan, network))

@router.post("/payment/submit", response_class=HTMLResponse)
async def payment_submit(
    request: Request,
    plan: str = Form("1"),
    network: str = Form(NETWORKS[0]),
    username: str = Form(...),
    email: str = Form(...),
    txid: str = Form(...),
):
    u_clean = username.strip().lower()
    e_clean = email.strip().lower()
    tx_clean = txid.strip().lower()
    live_plans = get_live_plans()
    _, months, price_usd = live_plans.get(plan, live_plans["1"])

    if not re.match(r"^[a-z0-9_.+-]+@[a-z0-9-]+\.[a-z0-9-.]+$", e_clean):
        return templates.TemplateResponse("payment.html", _payment_ctx(request, plan, network, flash_err="Please enter a valid email."))
    if len(tx_clean) < 10:
        return templates.TemplateResponse("payment.html", _payment_ctx(request, plan, network, flash_err="Please enter a valid TXID."))

    u_exists = cloud.client.table("afis_users").select("username").eq("username", u_clean).execute().data if cloud.client else []
    p_exists = cloud.client.table("afis_payments").select("desired_username").eq("desired_username", u_clean).eq("status", "PENDING").execute().data if cloud.client else []
    ok_u, valid_u, err_u = validate_strict_username(u_clean, bool(u_exists or p_exists))
    if not ok_u:
        return templates.TemplateResponse("payment.html", _payment_ctx(request, plan, network, flash_err=err_u))

    e_exists = (
        cloud.client.table("afis_users").select("email").eq("email", e_clean).execute().data
        if cloud.client else []
    )
    ep_exists = (
        cloud.client.table("afis_payments").select("email").eq("email", e_clean).eq("status", "PENDING").execute().data
        if cloud.client else []
    )
    if e_exists or ep_exists:
        return templates.TemplateResponse(
            "payment.html",
            _payment_ctx(request, plan, network, flash_err="That email is already registered or has a pending payment. Sign in to renew."),
        )

    cloud.client.table("afis_payments").insert({
        "email": e_clean, "desired_username": valid_u, "plan_months": months,
        "amount_usd": price_usd, "network": network, "txid": tx_clean,
    }).execute()
    log_admin_action(valid_u, "SELF_PAYMENT_SUBMITTED", valid_u, f"Submitted {30*months}-day payment | TXID: {tx_clean} | By Who: User")
    return templates.TemplateResponse("payment.html", _payment_ctx(request, plan, network, flash_ok="✅ Payment submitted! Credentials will be emailed once verified."))

@router.get("/renew", response_class=HTMLResponse)
async def renew_page(request: Request, plan: str = "1", network: str = NETWORKS[0], ok: str = "", err: str = ""):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    ctx = _payment_ctx(
        request,
        plan,
        network,
        flash_ok=ok,
        flash_err=err,
        title="Renew License",
        header_title="Renew License",
        user=user,
    )
    profile = ctx.get("profile") or {}
    exp_disp = format_local_dt(profile["expires_at"]) if profile.get("expires_at") else "Not Set"
    ctx["exp_display"] = exp_disp
    return templates.TemplateResponse("renew.html", ctx)

@router.post("/renew")
@router.post("/renew/submit")
async def renew_submit(request: Request, plan: str = Form("1"), network: str = Form(NETWORKS[0]), txid: str = Form(...)):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    tx_clean = txid.strip().lower()
    if len(tx_clean) < 10:
        return RedirectResponse(url=f"/renew?plan={plan}&err=Invalid+TXID", status_code=303)
    live_plans = get_live_plans()
    _, months, price_usd = live_plans.get(plan, live_plans["1"])
    u_row = next(iter(cloud.client.table("afis_users").select("email").eq("username", user["username"]).execute().data or []), {})
    u_email = u_row.get("email", "")
    cloud.client.table("afis_payments").insert({
        "email": u_email, "desired_username": user["username"], "plan_months": months,
        "amount_usd": price_usd, "network": network, "txid": tx_clean, "payment_type": "RENEWAL",
    }).execute()
    log_admin_action(user["username"], "SELF_RENEWAL_SUBMITTED", user["username"], f"Submitted {30*months}-day renewal | TXID: {tx_clean} | By Who: User")
    return RedirectResponse(url="/renew?ok=Renewal+submitted+for+verification", status_code=303)
