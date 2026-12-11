import json
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus
from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse

from routes.shared import templates, cloud, get_current_user, get_base_context, log_admin_action
from utils.sec_pay_sms import get_secret, hash_pw, generate_strong_password, send_afis_email
from utils.time_zone import format_local_dt

router = APIRouter()

def _require_owner(request: Request) -> dict | None:
    user = get_current_user(request)
    if not user or not user.get("is_owner"):
        return None
    return user

def _admin_redirect(
    path: str = "/admin",
    section: str = "",
    ok: str = "",
    warn: str = "",
    err: str = "",
    copy_u: str = "",
    copy_pw: str = "",
) -> RedirectResponse:
    params = []
    if section:
        params.append(f"section={quote_plus(section)}")
    if ok:
        params.append(f"ok={quote_plus(ok)}")
    if warn:
        params.append(f"warn={quote_plus(warn)}")
    if err:
        params.append(f"err={quote_plus(err)}")
    if copy_u:
        params.append(f"copy_u={quote_plus(copy_u)}")
    if copy_pw:
        params.append(f"copy_pw={quote_plus(copy_pw)}")
    qs = f"?{'&'.join(params)}" if params else ""
    anchor = f"#sec-{section}" if (section and path == "/admin") else ""
    return RedirectResponse(url=f"{path}{qs}{anchor}", status_code=303)

def _build_cluster_stats(users_all: list[dict]) -> dict:
    now_utc = datetime.now(timezone.utc)
    cutoff = (now_utc - timedelta(seconds=60)).isoformat()
    shards = []
    if cloud.client:
        try:
            w_rows = (
                cloud.client.table("afis_workers")
                .select("worker_id, last_seen, active_accounts")
                .gte("last_seen", cutoff)
                .order("worker_id")
                .execute()
                .data
                or []
            )
            for idx, r in enumerate(w_rows, start=1):
                ls_raw = str(r.get("last_seen") or "")
                age_s = 0
                if ls_raw:
                    dt = datetime.fromisoformat(ls_raw.replace("Z", "+00:00"))
                    age_s = max(0, int((now_utc - dt).total_seconds()))
                shards.append({
                    "index": idx,
                    "worker_id": str(r.get("worker_id") or "worker"),
                    "accounts": int(r.get("active_accounts") or 0),
                    "age_s": age_s,
                })
        except Exception:
            pass

    connected_users = [
        u for u in users_all
        if str(u.get("ctrader_status") or "").upper() == "CONNECTED"
    ]
    total_equity = sum(float(u.get("ctrader_equity") or 0.0) for u in connected_users)
    demo_count = sum(1 for u in connected_users if not bool(u.get("ctrader_is_live", False)))
    live_count = sum(1 for u in connected_users if bool(u.get("ctrader_is_live", False)))

    return {
        "shard_count": len(shards),
        "shards": shards,
        "connected_count": len(connected_users),
        "live_count": live_count,
        "demo_count": demo_count,
        "total_equity": round(total_equity, 2),
    }

@router.get("/admin", response_class=HTMLResponse)
async def admin_page(
    request: Request,
    section: str = "",
    ok: str = "",
    warn: str = "",
    err: str = "",
    copy_u: str = "",
    copy_pw: str = "",
):
    user = _require_owner(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    pending = cloud.client.table("afis_payments").select("*").eq("status", "PENDING").execute().data or []
    users_all = (
        cloud.client.table("afis_users")
        .select("username, email, is_owner, license_active, expires_at, ctrader_status, ctrader_equity, ctrader_is_live")
        .execute()
        .data
        or []
    )
    users = [u for u in users_all if not u.get("is_owner")]
    cluster = _build_cluster_stats(users_all)
    ctx = get_base_context(request, "AFISBot Admin", "AFISBot Admin", user)
    ctx.update({
        "license_status": "Unlimited [Lifetime]",
        "pending": pending,
        "users": users,
        "cluster": cluster,
        "flash_section": section,
        "flash_ok": ok,
        "flash_warn": warn,
        "flash_err": err,
        "copy_user": copy_u,
        "copy_pw": copy_pw,
    })
    return templates.TemplateResponse("admin.html", ctx)

@router.get("/admin/pending", response_class=HTMLResponse)
async def admin_pending_page(
    request: Request,
    ok: str = "",
    warn: str = "",
    err: str = "",
    copy_u: str = "",
    copy_pw: str = "",
):
    user = _require_owner(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    pending = cloud.client.table("afis_payments").select("*").eq("status", "PENDING").order("id", desc=True).execute().data or []
    ctx = get_base_context(request, "Pending Payments", "Pending Payments", user)
    ctx.update({
        "license_status": "Unlimited [Lifetime]",
        "pending": pending,
        "flash_ok": ok,
        "flash_warn": warn,
        "flash_err": err,
        "copy_user": copy_u,
        "copy_pw": copy_pw,
    })
    return templates.TemplateResponse("pending_payment.html", ctx)

@router.get("/admin/users", response_class=HTMLResponse)
async def admin_users_page(request: Request, ok: str = "", err: str = ""):
    user = _require_owner(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    now_dt = datetime.now(timezone.utc)
    raw_users = cloud.client.table("afis_users").select("username, email, is_owner, license_active, expires_at").execute().data or []
    users = []
    for u in raw_users:
        if u.get("is_owner"):
            continue
        exp_str = u.get("expires_at") or ""
        days_left, is_exp, exp_dmy = 0, False, "N/A"
        if exp_str:
            exp_dt = datetime.fromisoformat(exp_str.replace("Z", "+00:00"))
            secs = (exp_dt - now_dt).total_seconds()
            is_exp = secs <= 0
            days_left = max(0, int((secs + 86399) // 86400))
            exp_dmy = exp_dt.strftime("%d/%m/%Y")
        u["uptime_label"] = f"{days_left} {'day' if days_left == 1 else 'days'}"
        u["exp_dmy"] = exp_dmy
        u["is_effectively_active"] = bool(u.get("license_active")) and not is_exp
        users.append(u)
    ctx = get_base_context(request, "Licensed Users", "Licensed Users", user)
    ctx.update({"license_status": "Unlimited [Lifetime]", "users": users, "flash_ok": ok, "flash_err": err})
    return templates.TemplateResponse("user_licence.html", ctx)

@router.get("/admin/history", response_class=HTMLResponse)
async def admin_history_page(request: Request, ok: str = "", err: str = ""):
    user = _require_owner(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    rows = cloud.client.table("afis_admin_history").select("*").order("id", desc=True).limit(300).execute().data or []
    records = []
    for r in rows:
        ts = str(r.get("created_at") or "")
        records.append({
            "id": r.get("id"),
            "action_label": str(r.get("action_type") or "").replace("_", " ").title(),
            "target_user": str(r.get("target_user") or "N/A"),
            "date_short": format_local_dt(ts, fmt="%d/%m/%y", include_tz=False),
            "date_full": format_local_dt(ts, fmt="%d/%m/%Y", include_tz=False),
            "time_hms": format_local_dt(ts, fmt="%H:%M:%S", include_tz=True),
            "details": str(r.get("details") or "").replace("'", ""),
        })
    ctx = get_base_context(request, "AFISBot History", "AFISBot History", user)
    ctx.update({"license_status": "Unlimited [Lifetime]", "records": records, "flash_ok": ok, "flash_err": err})
    return templates.TemplateResponse("history_admin.html", ctx)

@router.post("/admin/action")
async def admin_action_execute(
    request: Request,
    action_type: str = Form(...),
    payload_json: str = Form("{}"),
    admin_pin: str = Form(...),
):
    user = _require_owner(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)

    section_map = {
        "create_user_manual": "create",
        "adjust_days": "adjust",
        "retrieve_password": "password",
        "delete_user": "delete",
    }
    sec = section_map.get(action_type, "")
    is_payment_act = action_type in ("approve_new", "approve_renewal", "decline_payment")

    real_pin = get_secret("ADMIN_PIN").replace(" ", "")
    if not real_pin or admin_pin.replace(" ", "") != real_pin:
        if is_payment_act:
            return _admin_redirect(path="/admin/pending", err="Invalid Admin PIN")
        if action_type in ("pause_user", "activate_user"):
            return RedirectResponse(url="/admin/users?err=Invalid+Admin+PIN", status_code=303)
        if "histor" in action_type:
            return RedirectResponse(url="/admin/history?err=Invalid+Admin+PIN", status_code=303)
        return _admin_redirect(section=sec, err="Invalid Admin PIN")

    data = json.loads(payload_json or "{}")
    now_utc = datetime.now(timezone.utc)
    actor = user["username"]

    if action_type in ("approve_new", "approve_renewal"):
        pay = next(iter(cloud.client.table("afis_payments").select("*").eq("id", data["id"]).execute().data or []), {})
        uname, uemail, months = pay["desired_username"], pay.get("email", ""), int(pay.get("plan_months") or 1)
        days = 30 * months
        cloud.client.table("afis_payments").update({"status": "APPROVED"}).eq("id", pay["id"]).execute()

        if action_type == "approve_new":
            raw_pw = generate_strong_password(9)
            exp = (now_utc + timedelta(days=days)).isoformat()
            cloud.client.table("afis_users").upsert({
                "username": uname, "email": uemail, "password_hash": hash_pw(raw_pw),
                "plain_password": raw_pw, "is_owner": False, "license_active": True, "expires_at": exp,
            }).execute()
            log_admin_action(actor, "ACCOUNT_CREATED_AND_APPROVED", uname, f"Approved {days}d | Email: {uemail}")
            if uemail:
                send_afis_email(uemail, "Your AFISBot License Credentials", f"Username: {uname}\nPassword: {raw_pw}\nExpires: {exp[:16]} UTC")
            return _admin_redirect(path="/admin/pending", ok=f"Approved {uname} (+{days} days)", copy_u=uname, copy_pw=raw_pw)
        else:
            u_row = next(iter(cloud.client.table("afis_users").select("expires_at").eq("username", uname).execute().data or []), {})
            base = now_utc
            if u_row.get("expires_at"):
                ce = datetime.fromisoformat(u_row["expires_at"].replace("Z", "+00:00"))
                if ce > now_utc:
                    base = ce
            new_exp = (base + timedelta(days=days)).isoformat()
            cloud.client.table("afis_users").update({"license_active": True, "expires_at": new_exp}).eq("username", uname).execute()
            log_admin_action(actor, "PAYMENT_APPROVED_RENEWAL", uname, f"Added +{days}d | New Exp: {new_exp[:16]} UTC")
            if uemail:
                send_afis_email(uemail, f"AFISBot Renewed (+{days} Days)", f"New Expiration: {new_exp[:16]} UTC")
            return _admin_redirect(path="/admin/pending", ok=f"Renewed {uname} (+{days} days)")

    elif action_type == "decline_payment":
        pay = next(iter(cloud.client.table("afis_payments").select("*").eq("id", data["id"]).execute().data or []), {})
        cloud.client.table("afis_payments").update({"status": "REJECTED"}).eq("id", pay["id"]).execute()
        log_admin_action(actor, "PAYMENT_DECLINED", pay.get("desired_username", ""), "Declined payment")
        return _admin_redirect(path="/admin/pending", warn="Payment declined")

    elif action_type == "create_user_manual":
        uname, uemail, days = data["username"].strip().lower(), data["email"].strip().lower(), int(data.get("days") or 30)
        email_taken = (
            cloud.client.table("afis_users").select("username").eq("email", uemail).execute().data
            if cloud.client and uemail else []
        )
        if email_taken:
            return _admin_redirect(section="create", err="Email already registered")
        raw_pw = generate_strong_password(9)
        exp = (now_utc + timedelta(days=days)).isoformat()
        cloud.client.table("afis_users").upsert({
            "username": uname, "email": uemail, "password_hash": hash_pw(raw_pw),
            "plain_password": raw_pw, "is_owner": False, "license_active": True, "expires_at": exp,
        }).execute()
        log_admin_action(actor, "ACCOUNT_CREATED", uname, f"Manual {days}d | Email: {uemail}")
        if data.get("send_mail") and uemail:
            send_afis_email(uemail, "Your AFISBot Login Credentials", f"Username: {uname}\nPassword: {raw_pw}\nExpires: {exp[:16]} UTC")
        return _admin_redirect(section="create", ok=f"Created account for {uname} ({days} days)", copy_u=uname, copy_pw=raw_pw)

    elif action_type == "adjust_days":
        uname, delta = data["username"], int(data["days"]) * (1 if data["mode"] == "add" else -1)
        u_row = next(iter(cloud.client.table("afis_users").select("expires_at").eq("username", uname).execute().data or []), {})
        base = datetime.fromisoformat(u_row["expires_at"].replace("Z", "+00:00")) if u_row.get("expires_at") else now_utc
        new_dt = base + timedelta(days=delta)
        cloud.client.table("afis_users").update({"expires_at": new_dt.isoformat(), "license_active": new_dt > now_utc}).eq("username", uname).execute()
        log_admin_action(actor, "INCREASE_LICENSE_DAYS" if delta > 0 else "DECREASE_LICENSE_DAYS", uname, f"Adjusted {delta} days")
        verb = f"Added {abs(delta)}" if delta > 0 else f"Reduced {abs(delta)}"
        return _admin_redirect(section="adjust", ok=f"{verb} days for {uname}")

    elif action_type == "retrieve_password":
        uname = data["username"]
        u_row = next(iter(cloud.client.table("afis_users").select("email, plain_password").eq("username", uname).execute().data or []), {})
        pw = u_row.get("plain_password") if (u_row.get("plain_password") and not data.get("force_reset")) else generate_strong_password(9)
        cloud.client.table("afis_users").update({"password_hash": hash_pw(pw), "plain_password": pw}).eq("username", uname).execute()
        log_admin_action(actor, "RETRIEVE_PASSWORD", uname, "Retrieved/Reset password")
        if data.get("send_mail") and u_row.get("email"):
            send_afis_email(u_row["email"], "Your AFISBot Password", f"Username: {uname}\nPassword: {pw}")
        return _admin_redirect(section="password", ok=f"Password ready for {uname}", copy_u=uname, copy_pw=pw)

    elif action_type == "delete_user":
        uname = data["username"]
        cloud.client.table("afis_users").delete().eq("username", uname).execute()
        log_admin_action(actor, "DELETED_USER", uname, f"Deleted {uname}")
        return _admin_redirect(section="delete", ok=f"Deleted user {uname}")

    elif action_type in ("pause_user", "activate_user"):
        uname, active = data["username"], (action_type == "activate_user")
        cloud.client.table("afis_users").update({"license_active": active}).eq("username", uname).execute()
        log_admin_action(actor, "ACTIVATED_LICENSE" if active else "PAUSED_LICENSE", uname, f"Active={active}")
        return RedirectResponse(url=f"/admin/users?ok=Updated+{uname}", status_code=303)

    elif action_type == "delete_history_one":
        cloud.client.table("afis_admin_history").delete().eq("id", int(data["id"])).execute()
        return RedirectResponse(url="/admin/history?ok=Deleted+record", status_code=303)

    elif action_type == "burn_histories":
        cloud.client.table("afis_admin_history").delete().gte("id", 0).execute()
        return RedirectResponse(url="/admin/history?ok=All+histories+burned", status_code=303)

    return RedirectResponse(url="/admin", status_code=303)

