import hmac
import hashlib
import json
import re
import secrets
import time
import urllib.request
from datetime import datetime, timezone
from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse

from routes.shared import (
    templates, cloud, PLANS, NETWORKS, get_current_user,
    make_qr_b64, get_home_win_rate, get_base_context, log_admin_action,
)
from utils.sec_pay_sms import get_secret, hash_pw, send_afis_email
from utils.session_auth import make_auth_cookie_token
from utils.input_sync import validate_strict_username
from utils.time_zone import format_local_dt
from utils.app_settings import get_live_plans

router = APIRouter()

def _otp_secret() -> bytes:
    raw = (
        get_secret("SECRET_KEY")
        or get_secret("SESSION_SECRET")
        or get_secret("ADMIN_PIN")
        or "afisbot-otp-fallback"
    )
    return raw.encode("utf-8")

def _make_reset_token(username: str, code: str, ttl_sec: int = 900) -> str:
    exp = int(time.time()) + ttl_sec
    msg = f"{username}|{code}|{exp}".encode("utf-8")
    sig = hmac.new(_otp_secret(), msg, hashlib.sha256).hexdigest()
    return f"{username}:{exp}:{sig}"

def _verify_reset_token(token: str, code_input: str) -> tuple[bool, str]:
    parts = (token or "").split(":")
    if len(parts) != 3:
        return False, "Invalid reset session. Please request a new code."
    uname, exp_s, sig = parts
    try:
        exp = int(exp_s)
    except ValueError:
        return False, "Invalid reset session."
    if time.time() > exp:
        return False, "Reset code expired. Please request a new 6-digit code."
    clean_code = (code_input or "").strip()
    expected = hmac.new(
        _otp_secret(), f"{uname}|{clean_code}|{exp}".encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return False, "Incorrect 6-digit reset code."
    return True, uname

def _send_telegram_otp(chat_id: str, username: str, code: str) -> bool:
    bot_token = get_secret("TELEGRAM_BOT_TOKEN").strip()
    cid = (chat_id or "").strip()
    if not bot_token or not cid:
        return False
    text = (
        f"🔐 AFISBot Password Reset Code\n"
        f"• Username: {username}\n"
        f"• Code: {code}\n"
        f"• Expires in 15 minutes."
    )
    try:
        tg_host = ".".join(("api", "telegram", "org"))
        url = f"https://{tg_host}/bot{bot_token}/sendMessage"
        payload = json.dumps({"chat_id": cid, "text": text}).encode("utf-8")
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=6.0) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False

@router.get("/", response_class=HTMLResponse)
async def home_page(request: Request, ok: str = ""):
    user = get_current_user(request)
    if user:
        return RedirectResponse(url="/dashboard", status_code=303)
    wr = get_home_win_rate()
    ctx = get_base_context(request, "AFISBot", "AFISBot Home", None)
    ctx.update({"win_rate": wr, "win_rate_label": wr, "error": None, "expiry_notice": None, "flash_ok": ok})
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
        "flash_ok": "",
    })
    return templates.TemplateResponse("login.html", ctx)

@router.get("/logout")
async def logout():
    resp = RedirectResponse(url="/", status_code=303)
    resp.delete_cookie("afis_auth")
    return resp

@router.get("/forgot-password", response_class=HTMLResponse)
async def forgot_password_page(request: Request):
    ctx = get_base_context(request, "Reset Password", "Reset Password", None)
    ctx.update({"step": "request", "flash_ok": "", "flash_err": ""})
    return templates.TemplateResponse("forgot_password.html", ctx)

@router.post("/forgot-password/send", response_class=HTMLResponse)
async def forgot_password_send(request: Request, identifier: str = Form(...)):
    ident = identifier.strip().lower()
    ctx = get_base_context(request, "Reset Password", "Reset Password", None)
    if not ident or not cloud.client:
        ctx.update({"step": "request", "flash_ok": "", "flash_err": "Enter your username or registered email."})
        return templates.TemplateResponse("forgot_password.html", ctx)

    col = "email" if "@" in ident else "username"
    rows = cloud.client.table("afis_users").select("username, email, is_owner, telegram_chat_id").eq(col, ident).execute().data or []
    rec = next(iter(rows), None)
    if not rec:
        ctx.update({"step": "request", "flash_ok": "", "flash_err": "No account found with that username or email."})
        return templates.TemplateResponse("forgot_password.html", ctx)
    if rec.get("is_owner"):
        ctx.update({"step": "request", "flash_ok": "", "flash_err": "Owner password is managed in Railway Variables (ADMIN_PASS)."})
        return templates.TemplateResponse("forgot_password.html", ctx)

    uname = str(rec["username"]).strip().lower()
    uemail = str(rec.get("email") or "").strip()
    tg_id = str(rec.get("telegram_chat_id") or "").strip()
    code = f"{secrets.randbelow(900000) + 100000}"

    channels = []
    if uemail:
        ok_mail, _ = send_afis_email(
            uemail,
            "AFISBot Password Reset Code",
            f"Hello {uname},\n\nYour 6-digit password reset code is: {code}\n\nThis code expires in 15 minutes.",
        )
        if ok_mail:
            channels.append("Email")
    if tg_id and _send_telegram_otp(tg_id, uname, code):
        channels.append("Telegram")

    if not channels:
        ctx.update({
            "step": "request",
            "flash_ok": "",
            "flash_err": "Could not deliver reset code right now (check email setup or contact support).",
        })
        return templates.TemplateResponse("forgot_password.html", ctx)

    reset_tok = _make_reset_token(uname, code, ttl_sec=900)
    ctx.update({
        "step": "verify",
        "target_username": uname,
        "reset_token": reset_tok,
        "flash_ok": f"✅ 6-digit reset code sent via {' & '.join(channels)}.",
        "flash_err": "",
    })
    return templates.TemplateResponse("forgot_password.html", ctx)

@router.post("/forgot-password/confirm", response_class=HTMLResponse)
async def forgot_password_confirm(
    request: Request,
    reset_token: str = Form(...),
    code: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
):
    ctx = get_base_context(request, "Reset Password", "Reset Password", None)
    ok_tok, info = _verify_reset_token(reset_token, code)
    uname_guess = (reset_token.split(":")[0] if ":" in reset_token else "")
    if not ok_tok:
        ctx.update({
            "step": "verify",
            "target_username": uname_guess,
            "reset_token": reset_token,
            "flash_ok": "",
            "flash_err": info,
        })
        return templates.TemplateResponse("forgot_password.html", ctx)

    pw1 = new_password.replace(" ", "").strip()
    pw2 = confirm_password.replace(" ", "").strip()
    if len(pw1) < 6:
        ctx.update({
            "step": "verify",
            "target_username": info,
            "reset_token": reset_token,
            "flash_ok": "",
            "flash_err": "Password must be at least 6 characters.",
        })
        return templates.TemplateResponse("forgot_password.html", ctx)
    if pw1 != pw2:
        ctx.update({
            "step": "verify",
            "target_username": info,
            "reset_token": reset_token,
            "flash_ok": "",
            "flash_err": "Passwords do not match.",
        })
        return templates.TemplateResponse("forgot_password.html", ctx)

    cloud.client.table("afis_users").update(
        {"password_hash": hash_pw(pw1), "plain_password": pw1}
    ).eq("username", info).execute()
    log_admin_action(info, "SELF_PASSWORD_RESET", info, "User reset password via 6-digit code")
    return RedirectResponse(url="/?ok=Password+updated!+Sign+in+with+your+new+password.", status_code=303)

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

    tx_used = cloud.client.table("afis_payments").select("id").eq("txid", tx_clean).execute().data if cloud.client else []
    if tx_used:
        return templates.TemplateResponse("payment.html", _payment_ctx(request, plan, network, flash_err="This TXID has already been submitted."))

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
    tx_used = cloud.client.table("afis_payments").select("id").eq("txid", tx_clean).execute().data if cloud.client else []
    if tx_used:
        return RedirectResponse(url=f"/renew?plan={plan}&err=This+TXID+has+already+been+submitted", status_code=303)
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
