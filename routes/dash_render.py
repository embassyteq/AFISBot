from datetime import datetime, timezone
from urllib.parse import quote_plus
import pandas as pd
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from routes.shared import (
    templates,
    cloud,
    get_current_user,
    get_home_win_rate,
    get_base_context,
)
from utils.time_zone import format_local_dt, get_user_timezone

router = APIRouter()

def dash_redirect(section: str = "", ok: str = "", warn: str = "") -> RedirectResponse:
    params = []
    if section:
        params.append(f"section={quote_plus(section)}")
    if ok:
        params.append(f"ok={quote_plus(ok)}")
    if warn:
        params.append(f"warn={quote_plus(warn)}")
    qs = f"?{'&'.join(params)}" if params else ""
    anchor = f"#sec-{section}" if section else ""
    return RedirectResponse(url=f"/dashboard{qs}{anchor}", status_code=303)

def get_profile_and_status(user: dict) -> tuple[dict, bool, str, str]:
    uname = user["username"]
    is_own = bool(user.get("is_owner", False))
    rec = (
        next(
            iter(
                cloud.client.table("afis_users")
                .select("*")
                .eq("username", uname)
                .execute()
                .data
                or []
            ),
            {},
        )
        if cloud.client
        else {}
    )
    if is_own:
        return rec, False, "Unlimited [Lifetime]", ""

    exp_str = rec.get("expires_at") or ""
    if exp_str:
        exp_dt = datetime.fromisoformat(exp_str.replace("Z", "+00:00"))
        secs = (exp_dt - datetime.now(timezone.utc)).total_seconds()
        days = max(0, int((secs + 86399) // 86400))
        if secs <= 0 or not rec.get("license_active", False):
            return rec, True, "Expired [0 days remaining]", ""
        unit = "day" if days == 1 else "days"
        warn = (
            f"⏳ License Expiration Notice: You have {days} {unit} left "
            f"[{format_local_dt(exp_dt)}]."
            if days <= 11
            else ""
        )
        return rec, False, f"Active [{days} {unit} remaining]", warn
    if not rec.get("license_active", False):
        return rec, True, "Expired [0 days remaining]", ""
    return rec, False, "Active", ""

def _extract_trade_date(row: dict, user_zi) -> str:
    candidate_keys = [
        "created_at", "opened_at", "closed_at", "trade_time",
        "entry_time", "timestamp", "updated_at", "date", "time",
    ]
    for k in row.keys():
        kl = str(k).lower()
        if any(tok in kl for tok in ("time", "date", "_at")) and k not in candidate_keys:
            candidate_keys.append(k)

    for key in candidate_keys:
        val = row.get(key)
        if val is None or (isinstance(val, float) and pd.isna(val)):
            continue
        sval = str(val).strip()
        if not sval or sval.lower() in ("none", "nat", "null", "nan"):
            continue
        if sval.isdigit():
            num = int(sval)
            unit = "ms" if num > 10**11 else "s"
            ts_parsed = pd.to_datetime(num, unit=unit, utc=True, errors="coerce")
        else:
            ts_parsed = pd.to_datetime(sval, utc=True, errors="coerce")
        if pd.notna(ts_parsed):
            return ts_parsed.tz_convert(user_zi).strftime("%Y-%m-%d %H:%M %Z")
        return sval
    return "-"

def _filter_status_msg_by_pair(status_msg: str, trade_pair: str) -> str:
    msg = str(status_msg or "").strip()
    mode = str(trade_pair or "All Pairs").strip().upper()
    if not msg or mode not in ("GBPUSD", "XAUUSD"):
        return msg
    parts = [p.strip() for p in msg.split("|") if p.strip()]
    matched = [p for p in parts if p.upper().startswith(f"{mode}:")]
    if matched:
        return " | ".join(matched)
    other = "XAUUSD" if mode == "GBPUSD" else "GBPUSD"
    if any(p.upper().startswith(f"{other}:") for p in parts):
        return f"{mode}: Scanning {mode}..."
    return msg

def _compute_trade_rr_display(row: dict) -> str:
    try:
        entry = float(row.get("entry_price") or 0.0)
        sl = float(row.get("stop_loss") or 0.0)
        tp = float(row.get("take_profit") or 0.0)
        stop_dist = abs(entry - sl)
        reward_dist = abs(tp - entry)
        if stop_dist > 0 and reward_dist > 0:
            exact_rr = round(reward_dist / stop_dist, 2)
            return f"1:{exact_rr:g}"
    except Exception:
        pass
    raw_rr = row.get("rr_ratio")
    if raw_rr is not None and str(raw_rr).strip() != "":
        try:
            return f"1:{round(float(raw_rr), 2):g}"
        except Exception:
            return f"1:{raw_rr}"
    return "-"

def _format_journal_result(status_up: str, pnl_val: float | None) -> tuple[str, bool, bool]:
    if status_up == "OPEN":
        return "OPEN", False, False
    if status_up in ("WIN", "TP") or (pnl_val is not None and pnl_val > 0):
        return "TP", True, False
    if status_up in ("LOSS", "SL") or (pnl_val is not None and pnl_val < 0):
        return "SL", False, True
    if status_up == "CLOSED":
        return ("TP", True, False) if (pnl_val or 0.0) >= 0 else ("SL", False, True)
    return status_up or "-", False, False

def _build_execution_notice(cfg: dict, raw_status: str, status_msg: str) -> str:
    if not cfg.get("bot_running", True):
        return "Engine is paused — tap Start Engine to allow trade placement."
    if raw_status == "UNCONFIGURED":
        return "Broker not connected — add your cTrader API keys below so the bot can place trades."
    if raw_status == "REJECTED":
        return f"Broker connection rejected — {status_msg or 'check cTrader credentials.'}"
    if raw_status == "PENDING":
        return "Verifying cTrader credentials with broker..."
    if (
        float(cfg.get("risk_per_trade_pct") or 0) <= 0
        or int(cfg.get("max_daily_trades") or 0) <= 0
        or int(cfg.get("max_open_trades") or 0) <= 0
        or float(cfg.get("daily_loss_limit_pct") or 0) <= 0
    ):
        return "No trades placed: one or more Risk & Execution Settings are set to 0."
    if status_msg:
        return status_msg
    return "Connected and scanning GBPUSD & XAUUSD — waiting for all 4 ALMS steps to align."

@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard_page(
    request: Request,
    all: str = "1",
    section: str = "",
    ok: str = "",
    warn: str = "",
    scan_data: dict | None = None,
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    profile, is_exp, lic_status, exp_warn = get_profile_and_status(user)
    if is_exp:
        return RedirectResponse(url="/expired", status_code=303)

    is_own = bool(user.get("is_owner", False))
    show_all = is_own and (all == "1")
    df = cloud.fetch_trades(
        limit=50 if show_all else 25,
        username=None if show_all else user["username"],
    )
    user_zi = get_user_timezone()
    trades, open_trades = [], []

    if not df.empty:
        for row in df.to_dict(orient="records"):
            status_up = str(row.get("status") or "").upper()
            pnl_raw = row.get("pnl")
            pnl_val = float(pnl_raw) if pnl_raw is not None and str(pnl_raw).strip() != "" and not pd.isna(pnl_raw) else None
            res_label, is_win, is_loss = _format_journal_result(status_up, pnl_val)
            ai_raw = row.get("ai_win_prob")
            ai_str = f"{ai_raw}%" if ai_raw is not None and str(ai_raw).strip() != "" and not pd.isna(ai_raw) else "0%"
            t_item = {
                "date_str": _extract_trade_date(row, user_zi),
                "username": str(row.get("username") or "-"),
                "symbol": str(row.get("symbol") or "-"),
                "direction": str(row.get("direction") or "-"),
                "lots": row.get("lots") if row.get("lots") is not None else "-",
                "entry_price": row.get("entry_price") if row.get("entry_price") is not None else "-",
                "stop_loss": row.get("stop_loss") if row.get("stop_loss") is not None else "-",
                "take_profit": row.get("take_profit") if row.get("take_profit") is not None else "-",
                "rr_display": _compute_trade_rr_display(row),
                "ai_str": ai_str,
                "status": res_label,
                "pnl_fmt": f"${pnl_val:+,.2f}" if pnl_val is not None else "-",
                "is_win": is_win,
                "is_loss": is_loss,
            }
            trades.append(t_item)
            if status_up == "OPEN" and str(row.get("username") or "").strip() == user["username"]:
                open_trades.append(t_item)

    raw_scan = profile.get("ctrader_last_scan")
    last_scan_local = format_local_dt(raw_scan) if raw_scan else "Waiting for first scan..."
    raw_tok_exp = profile.get("ctrader_token_expires_at")
    tok_exp_local = format_local_dt(raw_tok_exp) if raw_tok_exp else ""
    raw_status = str(profile.get("ctrader_status") or "").upper()
    if profile.get("ctrader_account_id") and not profile.get("ctrader_access_token"):
        raw_status = "REJECTED"
    elif not profile.get("ctrader_account_id"):
        raw_status = "UNCONFIGURED"
    elif raw_status not in ("CONNECTED", "REJECTED"):
        raw_status = "PENDING"

    cfg = cloud.get_user_settings(user["username"])
    raw_msg = profile.get("ctrader_status_msg") or ""
    status_msg = _filter_status_msg_by_pair(raw_msg, cfg.get("trade_pair") or "All Pairs")
    exec_notice = _build_execution_notice(cfg, raw_status, status_msg)

    ctx = get_base_context(request, "AFISBot Client", "AFISBot Client", user)
    ctx.update({
        "win_rate_label": get_home_win_rate(),
        "cfg": cfg, "profile": profile, "license_status": lic_status,
        "telegram_chat_id": profile.get("telegram_chat_id", ""),
        "expiry_warning": exp_warn, "db_connected": cloud.is_connected(),
        "trades": trades, "open_trades": open_trades,
        "exec_notice": exec_notice, "show_all": show_all,
        "flash_section": section, "flash_ok": ok, "flash_warn": warn,
        "scan_data": scan_data, "ctrader_status": raw_status,
        "ctrader_status_msg": status_msg,
        "ctrader_equity": float(profile.get("ctrader_equity") or 0.0),
        "ctrader_last_scan": last_scan_local,
        "ctrader_token_expiry": tok_exp_local,
        "ctrader_auto_renew": bool((profile.get("ctrader_refresh_token") or "").strip()),
    })
    return templates.TemplateResponse("dashboard.html", ctx)

@router.get("/expired", response_class=HTMLResponse)
async def expired_page(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    profile, _, lic_status, _ = get_profile_and_status(user)
    exp_str = format_local_dt(profile["expires_at"]) if profile.get("expires_at") else ""
    ctx = get_base_context(request, "AFISBot Client", "AFISBot Client", user)
    ctx.update({"win_rate_label": get_home_win_rate(), "exp_str": exp_str, "license_status": lic_status})
    return templates.TemplateResponse("expired.html", ctx)
