import asyncio
from concurrent.futures import ThreadPoolExecutor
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

router = APIRouter()


def _dash_redirect(section: str = "", ok: str = "", warn: str = "") -> RedirectResponse:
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

def _extract_trade_date(row: dict, user_zi) -> str:
    candidate_keys = [
        "created_at",
        "opened_at",
        "closed_at",
        "trade_time",
        "entry_time",
        "timestamp",
        "updated_at",
        "date",
        "time",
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


def _compute_trade_rr_display(row: dict) -> str:
    try:
        entry = float(row.get("entry_price") or 0.0)
        sl = float(row.get("stop_loss") or 0.0)
        tp = float(row.get("take_profit") or 0.0)
        stop_dist = abs(entry - sl)
        reward_dist = abs(tp - entry)
        if stop_dist > 0 and reward_dist > 0:
            exact_rr = round(reward_dist / stop_dist, 1)
            return f"1:{exact_rr:g}"
    except Exception:
        pass
    raw_rr = row.get("rr_ratio")
    if raw_rr is not None and str(raw_rr).strip() != "":
        try:
            rr_num = float(raw_rr)
            return f"1:{rr_num:g}"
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
    if status_up in ("BE", "CLOSED") or (pnl_val is not None and pnl_val == 0):
        return "BE", False, False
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
    profile, is_exp, lic_status, exp_warn = _get_profile_and_status(user)
    if is_exp:
        return RedirectResponse(url="/expired", status_code=303)

    is_own = bool(user.get("is_owner", False))
    show_all = is_own and (all == "1")
    df = cloud.fetch_trades(
        limit=50 if show_all else 25,
        username=None if show_all else user["username"],
    )
    user_zi = get_user_timezone()
    trades = []
    open_trades = []
    if not df.empty:
        for row in df.to_dict(orient="records"):
            date_str = _extract_trade_date(row, user_zi)
            status_up = str(row.get("status") or "").upper()
            pnl_raw = row.get("pnl")
            pnl_val = float(pnl_raw) if pnl_raw is not None and str(pnl_raw).strip() != "" and not pd.isna(pnl_raw) else None
            res_label, is_win, is_loss = _format_journal_result(status_up, pnl_val)
            ai_raw = row.get("ai_win_prob")
            ai_str = f"{ai_raw}%" if ai_raw is not None and str(ai_raw).strip() != "" and not pd.isna(ai_raw) else "0%"
            t_item = {
                "date_str": date_str,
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

    cfg = cloud.get_user_settings(user["username"])
    status_msg = profile.get("ctrader_status_msg") or ""
    exec_notice = _build_execution_notice(cfg, raw_status, status_msg)

    ctx = get_base_context(request, "AFISBot Client", "AFISBot Client", user)
    ctx.update(
        {
            "win_rate_label": get_home_win_rate(),
            "cfg": cfg,
            "profile": profile,
            "license_status": lic_status,
            "telegram_chat_id": profile.get("telegram_chat_id", ""),
            "expiry_warning": exp_warn,
            "db_connected": cloud.is_connected(),
            "trades": trades,
            "open_trades": open_trades,
            "exec_notice": exec_notice,
            "show_all": show_all,
            "flash_section": section,
            "flash_ok": ok,
            "flash_warn": warn,
            "scan_data": scan_data,
            "ctrader_status": raw_status,
            "ctrader_status_msg": status_msg,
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
    return _dash_redirect(
        section="engine",
        ok="Engine started" if running else "Engine paused",
    )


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
    return _dash_redirect(section="risk", ok="Risk settings updated")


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
        return _dash_redirect(section="broker", warn="Fill in all cTrader fields")
    if not acc_clean.isdigit():
        return _dash_redirect(section="broker", warn="Account ID must be numeric")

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
    return _dash_redirect(section="broker", ok="Keys saved for worker check")

@router.post("/dashboard/demo-test")
async def trigger_demo_test(request: Request, symbol: str = Form("GBPUSD")):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    profile, _, _, _ = _get_profile_and_status(user)
    if profile.get("ctrader_is_live"):
        return _dash_redirect(section="broker", warn="Demo test is blocked on Live accounts")
    sym_clean = "XAUUSD" if str(symbol).strip().upper() == "XAUUSD" else "GBPUSD"
    cloud.update_user_settings(
        user["username"],
        {"ctrader_status_msg": f"DEMO_TEST:{sym_clean}"},
        is_owner=bool(user.get("is_owner", False)),
    )
    return _dash_redirect(
        section="broker",
        ok=f"Queued {sym_clean} demo roundtrip test — worker will execute & close within 60s",
    )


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
    return _dash_redirect(section="engine", ok="Telegram Chat ID saved")


@router.get("/dashboard/scan")
async def scan_page_get():
    return _dash_redirect(section="scan")


def _scan_single_pair_sync(
    sym: str,
    tick: str,
    digits: int,
    scan_risk: float,
    scan_rr: float,
    scan_daily_cap: int,
    scan_open_cap: int,
    scan_daily_loss: float,
    ai_shadow: AFISShadowClassifier,
    user_zi,
) -> tuple[dict, dict | None]:
    agg = {"open": "first", "high": "max", "low": "min", "close": "last"}
    cols = ["open", "high", "low", "close"]
    ren = {"Open": "open", "High": "high", "Low": "low", "Close": "close"}

    r5 = yf.download(
        tick, period="59d", interval="5m", auto_adjust=True, progress=False, timeout=20
    )
    r1 = yf.download(
        tick, period="120d", interval="1h", auto_adjust=True, progress=False, timeout=20
    )
    if r5 is None or r5.empty or r1 is None or r1.empty:
        return (
            {
                "sym": sym,
                "price": "-",
                "h4": "N/A",
                "h1": "N/A",
                "stage": "Market feed unavailable",
                "ai_prob": 0.0,
                "bt_count": 0,
                "bt_net": "0.00",
                "bt_wr": 0.0,
                "bt_rows": [],
            },
            None,
        )

    if isinstance(r5.columns, pd.MultiIndex):
        r5.columns = r5.columns.get_level_values(0)
    if isinstance(r1.columns, pd.MultiIndex):
        r1.columns = r1.columns.get_level_values(0)

    m5 = r5.rename(columns=ren)[cols].dropna()
    h1 = r1.rename(columns=ren)[cols].dropna()
    m15 = m5.resample("15min").agg(agg).dropna()
    h4 = h1.resample("4h").agg(agg).dropna()

    ev = evaluate_alms_setup(m5, m15, h1, h4, scan_rr, symbol=sym)
    rr_in = ev["signal"]["rr"] if ev["signal"] else scan_rr
    ai_p = ai_shadow.score_setup(m15, h1, h4, rr_in)["ai_win_prob"]
    t_df, bal = run_mobile_backtest(
        m5,
        m15,
        h1,
        h4,
        scan_risk,
        scan_rr,
        max_daily_trades=scan_daily_cap,
        max_open_trades=scan_open_cap,
        daily_loss_limit_pct=scan_daily_loss,
        symbol=sym,
        ai_classifier=ai_shadow,
    )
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
            et = pd.to_datetime(df_fmt["entry_time"], utc=True, errors="coerce")
            df_fmt["entry_time"] = (
                et.dt.tz_convert(user_zi)
                .dt.strftime("%Y-%m-%d %H:%M %Z")
                .fillna(df_fmt["entry_time"].astype(str))
            )
        for _, row in df_fmt.iterrows():
            pnl_val = float(row.get("pnl", 0))
            rr_fmt = f"{float(row.get('rr', 2.0)):g}"
            bt_rows.append(
                {
                    "entry_time": str(row.get("entry_time", "")),
                    "direction": str(row.get("direction", "")),
                    "entry": f"{float(row.get('entry', 0)):.{digits}f}",
                    "sl": f"{float(row.get('sl', 0)):.{digits}f}",
                    "tp": f"{float(row.get('tp', 0)):.{digits}f}",
                    "rr": rr_fmt,
                    "result": str(row.get("result", "")),
                    "pnl": f"{pnl_val:+,.2f}",
                    "is_win": pnl_val > 0,
                    "is_loss": pnl_val < 0,
                }
            )

    pair_card = {
        "sym": sym,
        "price": f"{m5['close'].iloc[-1]:.{digits}f}",
        "h4": ev.get("h4", "N/A"),
        "h1": ev.get("h1", "N/A"),
        "stage": ev.get("stage", "Scanning"),
        "ai_prob": ai_p,
        "bt_count": len(t_df),
        "bt_net": f"{net:,.2f}",
        "bt_wr": wr,
        "bt_rows": bt_rows,
    }
    qual = None
    if ev.get("signal"):
        s = ev["signal"]
        qual = {
            "sym": sym,
            "direction": s["direction"],
            "rr": f"{float(s['rr']):g}",
            "ai_prob": ai_p,
            "entry": f"{s['entry']:.{digits}f}",
            "sl": f"{s['sl']:.{digits}f}",
            "tp": f"{s['tp']:.{digits}f}",
        }
    return pair_card, qual


@router.post("/dashboard/scan", response_class=HTMLResponse)
async def run_scanner(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    cfg = cloud.get_user_settings(user["username"])
    raw_rr = float(cfg.get("min_rr") or 0)
    raw_risk = float(cfg.get("risk_per_trade_pct") or 0)
    scan_rr = max(2.0, min(5.0, float(int(raw_rr)))) if raw_rr >= 2.0 else 2.0
    scan_risk = raw_risk if raw_risk > 0 else 1.0
    scan_daily_cap = int(cfg.get("max_daily_trades") or 5)
    scan_open_cap = int(cfg.get("max_open_trades") or 5)
    scan_daily_loss = float(cfg.get("daily_loss_limit_pct") or 100.0)

    user_zi = get_user_timezone()
    ai_shadow = AFISShadowClassifier()
    await asyncio.to_thread(ai_shadow.train_from_history, cloud, True)

    def _run_both_pairs():
        specs = [("GBPUSD", "GBPUSD=X", 5), ("XAUUSD", "GC=F", 2)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = [
                pool.submit(
                    _scan_single_pair_sync,
                    sym,
                    tick,
                    d,
                    scan_risk,
                    scan_rr,
                    scan_daily_cap,
                    scan_open_cap,
                    scan_daily_loss,
                    ai_shadow,
                    user_zi,
                )
                for sym, tick, d in specs
            ]
            return [f.result() for f in futs]

    results = await asyncio.to_thread(_run_both_pairs)
    pairs_out = [r[0] for r in results]
    qualified = [r[1] for r in results if r[1] is not None]

    best = max(qualified, key=lambda x: float(x["rr"])) if qualified else None
    return await dashboard_page(
        request, section="scan", scan_data={"best": best, "pairs": pairs_out}
    )
