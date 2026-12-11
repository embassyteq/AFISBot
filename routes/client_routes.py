import asyncio
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus
import pandas as pd
import yfinance as yf
from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse

from routes.shared import (
    templates,
    cloud,
    get_current_user,
    get_home_win_rate,
    get_base_context,
)
from utils.time_zone import format_local_dt, get_user_timezone
from core.alms_engine import evaluate_alms_setup, run_mobile_backtest
from ai.setup_classifier import AFISShadowClassifier
from execution.ctrader_executor import CTraderOpenAPIExecutor
from execution.live_execution import LiveExecutionVerifier

router = APIRouter()

def _get_profile_and_status(user: dict) -> tuple[dict, bool, str, str]:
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

@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard_page(
    request: Request,
    all: str = "1",
    ok: str = "",
    warn: str = "",
    scan_data: dict | None = None,
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    profile, is_exp, lic_status, exp_warn = _get_profile_and_status(user)
    if is_exp:
        return RedirectResponse(url="/expired", status_code=303)

    is_own = bool(user.get("is_owner", False))
    show_all = is_own and (all == "1")
    df = cloud.fetch_trades(
        limit=50 if show_all else 25,
        username=None if show_all else user["username"],
    )
    trades = df.to_dict(orient="records") if not df.empty else []

    raw_scan = profile.get("ctrader_last_scan")
    last_scan_local = (
        format_local_dt(raw_scan) if raw_scan else "Waiting for first scan..."
    )
    raw_tok_exp = profile.get("ctrader_token_expires_at")
    tok_exp_local = format_local_dt(raw_tok_exp) if raw_tok_exp else ""
    raw_status = str(profile.get("ctrader_status") or "").upper()
    if profile.get("ctrader_account_id") and not profile.get("ctrader_access_token"):
        raw_status = "REJECTED"
    elif not profile.get("ctrader_account_id"):
        raw_status = "UNCONFIGURED"
    elif raw_status not in ("CONNECTED", "REJECTED"):
        raw_status = "PENDING"

    ctx = get_base_context(request, "AFISBot Client", "AFISBot Client", user)
    ctx.update(
        {
            "win_rate_label": get_home_win_rate(),
            "cfg": cloud.get_user_settings(user["username"]),
            "profile": profile,
            "license_status": lic_status,
            "telegram_chat_id": profile.get("telegram_chat_id", ""),
            "expiry_warning": exp_warn,
            "db_connected": cloud.is_connected(),
            "trades": trades,
            "show_all": show_all,
            "flash_ok": ok,
            "flash_warn": warn,
            "scan_data": scan_data,
            "ctrader_status": raw_status,
            "ctrader_status_msg": profile.get("ctrader_status_msg") or "",
            "ctrader_equity": float(profile.get("ctrader_equity") or 0.0),
            "ctrader_last_scan": last_scan_local,
            "ctrader_token_expiry": tok_exp_local,
            "ctrader_auto_renew": bool(
                (profile.get("ctrader_refresh_token") or "").strip()
            ),
        }
    )
    return templates.TemplateResponse("dashboard.html", ctx)

@router.get("/expired", response_class=HTMLResponse)
async def expired_page(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    profile, _, lic_status, _ = _get_profile_and_status(user)
    exp_str = (
        format_local_dt(profile["expires_at"])
        if profile.get("expires_at")
        else ""
    )
    ctx = get_base_context(request, "AFISBot Client", "AFISBot Client", user)
    ctx.update(
        {
            "win_rate_label": get_home_win_rate(),
            "exp_str": exp_str,
            "license_status": lic_status,
        }
    )
    return templates.TemplateResponse("expired.html", ctx)

@router.post("/dashboard/engine")
async def toggle_engine(request: Request, bot_running: str = Form("1")):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    running = bot_running == "1"
    is_own = bool(user.get("is_owner", False))
    cfg = cloud.get_user_settings(user["username"])
    cloud.update_user_settings(
        user["username"], {"bot_running": running}, is_owner=is_own
    )
    if is_own:
        cloud.update_control_state(
            running, cfg.get("risk_per_trade_pct", 0.0)
        )
    return RedirectResponse(url="/dashboard", status_code=303)

@router.post("/dashboard/risk")
async def save_risk(
    request: Request,
    risk_per_trade_pct: float = Form(0.0),
    min_rr: float = Form(2.0),
    max_daily_trades: int = Form(0),
    max_open_trades: int = Form(0),
    daily_loss_limit_pct: float = Form(0.0),
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    is_own = bool(user.get("is_owner", False))
    cfg = cloud.get_user_settings(user["username"])
    new_cfg = {
        "bot_running": cfg.get("bot_running", True),
        "risk_per_trade_pct": max(0.0, min(50.0, float(risk_per_trade_pct))),
        "min_rr": max(0.0, min(5.0, float(min_rr))),
        "max_daily_trades": max(0, min(5, int(max_daily_trades))),
        "max_open_trades": max(0, min(5, int(max_open_trades))),
        "daily_loss_limit_pct": max(
            0.0, min(100.0, float(daily_loss_limit_pct))
        ),
    }
    cloud.update_user_settings(user["username"], new_cfg, is_owner=is_own)
    if is_own:
        cloud.update_control_state(
            new_cfg["bot_running"], new_cfg["risk_per_trade_pct"]
        )
    return RedirectResponse(url="/dashboard?ok=Settings+Updated", status_code=303)

@router.post("/dashboard/broker")
async def save_broker(
    request: Request,
    ctrader_client_id: str = Form(""),
    ctrader_client_secret: str = Form(""),
    ctrader_access_token: str = Form(""),
    ctrader_refresh_token: str = Form(""),
    ctrader_account_id: str = Form(""),
    ctrader_is_live: str = Form("0"),
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)

    cid = ctrader_client_id.replace(" ", "").strip()
    csec = ctrader_client_secret.replace(" ", "").strip()
    tok = ctrader_access_token.replace(" ", "").strip()
    rtok = ctrader_refresh_token.replace(" ", "").strip()
    acc_clean = ctrader_account_id.replace(" ", "").strip()
    is_live = ctrader_is_live == "1"

    if not cid or not csec or not tok or not acc_clean:
        return RedirectResponse(
            url="/dashboard?warn=Fill+in+all+cTrader+fields",
            status_code=303,
        )
    if not acc_clean.isdigit():
        return RedirectResponse(
            url="/dashboard?warn=Account+ID+must+be+numeric",
            status_code=303,
        )

    exp_iso = (
        datetime.now(timezone.utc) + timedelta(seconds=2628000)
    ).isoformat()
    payload = {
        "ctrader_client_id": cid,
        "ctrader_client_secret": csec,
        "ctrader_access_token": tok,
        "ctrader_token_expires_at": exp_iso,
        "ctrader_account_id": acc_clean,
        "ctrader_is_live": is_live,
        "ctrader_status": "PENDING",
        "ctrader_status_msg": "Verifying credentials with cTrader...",
    }
    if rtok:
        payload["ctrader_refresh_token"] = rtok

    cloud.update_user_settings(
        user["username"],
        payload,
        is_owner=bool(user.get("is_owner", False)),
    )
    return RedirectResponse(
        url="/dashboard?ok=Keys+saved+for+worker+check",
        status_code=303,
    )

def _run_demo_order_check(profile: dict, symbol: str) -> dict:
    ex = CTraderOpenAPIExecutor(
        client_id=str(profile.get("ctrader_client_id") or "").strip(),
        client_secret=str(profile.get("ctrader_client_secret") or "").strip(),
        access_token=str(profile.get("ctrader_access_token") or "").strip(),
        account_id=int(str(profile.get("ctrader_account_id") or "0").strip()),
        is_live=False,
    )
    try:
        val = ex.validate_credentials(timeout=20.0)
        if not val.get("ok"):
            return {"ok": False, "error": val.get("error", "Auth failed")}
        if not ex.start():
            return {"ok": False, "error": ex.last_error or "Symbol sync timeout"}
        time.sleep(1.2)
        verifier = LiveExecutionVerifier(executor=ex)
        return verifier.run_demo_roundtrip_test(symbol=symbol)
    finally:
        ex.disconnect()

@router.post("/dashboard/test-demo-order")
async def test_demo_order(request: Request, symbol: str = Form("GBPUSD")):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    profile, _, _, _ = _get_profile_and_status(user)
    if bool(profile.get("ctrader_is_live", False)):
        return RedirectResponse(
            url="/dashboard?warn=Demo+test+order+blocked+on+Live+account",
            status_code=303,
        )
    if not (
        profile.get("ctrader_client_id")
        and profile.get("ctrader_client_secret")
        and profile.get("ctrader_access_token")
        and str(profile.get("ctrader_account_id", "")).strip().isdigit()
    ):
        return RedirectResponse(
            url="/dashboard?warn=Configure+cTrader+Demo+keys+first",
            status_code=303,
        )

    sym = symbol.upper() if symbol.upper() in ("GBPUSD", "XAUUSD") else "GBPUSD"
    res = await asyncio.to_thread(_run_demo_order_check, profile, sym)
    if not res.get("ok"):
        msg = quote_plus(f"Demo Order Check Failed: {res.get('error', 'Unknown error')}")
        return RedirectResponse(url=f"/dashboard?warn={msg}", status_code=303)

    ok_msg = quote_plus(
        f"Demo Order Verified ({res['broker_symbol']}): "
        f"Ticket #{res['ticket']} • {res['lots']} lots @ {res['entry']} "
        f"(SL {res['sl']} / TP {res['tp']}) — Closed cleanly"
    )
    return RedirectResponse(url=f"/dashboard?ok={ok_msg}", status_code=303)

@router.post("/dashboard/telegram")
async def save_telegram(request: Request, telegram_chat_id: str = Form("")):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    cloud.update_user_settings(
        user["username"],
        {"telegram_chat_id": telegram_chat_id.replace(" ", "").strip()},
        is_owner=bool(user.get("is_owner", False)),
    )
    return RedirectResponse(
        url="/dashboard?ok=Telegram+Chat+ID+saved", status_code=303
    )

@router.post("/dashboard/scan", response_class=HTMLResponse)
async def run_scanner(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    cfg = cloud.get_user_settings(user["username"])
    raw_rr = float(cfg.get("min_rr") or 0)
    raw_risk = float(cfg.get("risk_per_trade_pct") or 0)
    scan_rr = raw_rr if raw_rr >= 2.0 else 2.0
    scan_risk = raw_risk if raw_risk > 0 else 1.0

    user_zi = get_user_timezone()
    ai_shadow = AFISShadowClassifier()
    agg = {"open": "first", "high": "max", "low": "min", "close": "last"}
    pairs_out, qualified = [], []

    for sym, (tick, d) in {
        "GBPUSD": ("GBPUSD=X", 5),
        "XAUUSD": ("GC=F", 2),
    }.items():
        r5 = yf.download(
            tick, period="59d", interval="5m", auto_adjust=True, progress=False
        )
        r1 = yf.download(
            tick, period="730d", interval="1h", auto_adjust=True, progress=False
        )
        if isinstance(r5.columns, pd.MultiIndex):
            r5.columns = r5.columns.get_level_values(0)
        if isinstance(r1.columns, pd.MultiIndex):
            r1.columns = r1.columns.get_level_values(0)
        cols = ["open", "high", "low", "close"]
        ren = {"Open": "open", "High": "high", "Low": "low", "Close": "close"}
        m5 = r5.rename(columns=ren)[cols].dropna()
        h1 = r1.rename(columns=ren)[cols].dropna()
        m15 = m5.resample("15min").agg(agg).dropna()
        h4 = h1.resample("4h").agg(agg).dropna()

        ev = evaluate_alms_setup(m5, m15, h1, h4, scan_rr)
        rr_in = ev["signal"]["rr"] if ev["signal"] else scan_rr
        ai_p = ai_shadow.score_setup(m15, h1, h4, rr_in)["ai_win_prob"]
        t_df, bal = run_mobile_backtest(m5, m15, h1, h4, scan_risk, scan_rr)
        net = round(bal - 10000.0, 2)
        wr = (
            round((len(t_df[t_df["pnl"] > 0]) / len(t_df) * 100.0), 1)
            if not t_df.empty
            else 0.0
        )

        bt_rows = []
        if not t_df.empty:
            df_fmt = t_df.copy()
            if "entry_time" in df_fmt.columns:
                et = pd.to_datetime(
                    df_fmt["entry_time"], utc=True, errors="coerce"
                )
                df_fmt["entry_time"] = (
                    et.dt.tz_convert(user_zi)
                    .dt.strftime("%Y-%m-%d %H:%M %Z")
                    .fillna(df_fmt["entry_time"].astype(str))
                )
            for _, row in df_fmt.iterrows():
                pnl_val = float(row.get("pnl", 0))
                bt_rows.append(
                    {
                        "entry_time": str(row.get("entry_time", "")),
                        "direction": str(row.get("direction", "")),
                        "entry": f"{float(row.get('entry', 0)):.{d}f}",
                        "sl": f"{float(row.get('sl', 0)):.{d}f}",
                        "tp": f"{float(row.get('tp', 0)):.{d}f}",
                        "rr": str(row.get("rr", "")),
                        "result": str(row.get("result", "")),
                        "pnl": f"{pnl_val:+,.2f}",
                        "is_win": pnl_val > 0,
                        "is_loss": pnl_val < 0,
                    }
                )

        pairs_out.append(
            {
                "sym": sym,
                "price": f"{m5['close'].iloc[-1]:.{d}f}",
                "h4": ev["h4"],
                "h1": ev["h1"],
                "stage": ev["stage"],
                "ai_prob": ai_p,
                "bt_count": len(t_df),
                "bt_net": f"{net:,.2f}",
                "bt_wr": wr,
                "bt_rows": bt_rows,
            }
        )
        if ev["signal"]:
            s = ev["signal"]
            qualified.append(
                {
                    "sym": sym,
                    "direction": s["direction"],
                    "rr": s["rr"],
                    "ai_prob": ai_p,
                    "entry": f"{s['entry']:.{d}f}",
                    "sl": f"{s['sl']:.{d}f}",
                    "tp": f"{s['tp']:.{d}f}",
                }
            )

    best = max(qualified, key=lambda x: x["rr"]) if qualified else None
    return await dashboard_page(
        request, scan_data={"best": best, "pairs": pairs_out}
    )
