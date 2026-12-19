import asyncio
import time
from datetime import datetime, timedelta, timezone
import pandas as pd
from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
    ProtoOATrendbarPeriod,
)

import execution.runner_registry as runner_registry
from routes.shared import cloud, get_current_user
from routes.dash_render import dash_redirect, dashboard_page
from routes.risk_set import load_user_risk_policy
from utils.time_zone import get_user_timezone
from core.alms_engine import evaluate_alms_setup, run_mobile_backtest
from ai.setup_classifier import AFISShadowClassifier
from execution.ctrader_executor import CTraderOpenAPIExecutor

router = APIRouter()
_BROKER_CACHE: dict[
    tuple[str, str],
    tuple[float, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame],
] = {}

@router.get("/dashboard/scan")
async def scan_page_get():
    return dash_redirect(section="scan")

def _fetch_user_broker_row(username: str) -> dict:
    if not cloud or not getattr(cloud, "client", None) or not username:
        return {}
    res = (
        cloud.client.table("afis_users")
        .select(
            "username,ctrader_client_id,ctrader_client_secret,"
            "ctrader_access_token,ctrader_refresh_token,"
            "ctrader_account_id,ctrader_is_live,ctrader_token_expires_at"
        )
        .eq("username", username)
        .limit(1)
        .execute()
    )
    rows = res.data or []
    return dict(rows[0]) if rows else {}

def _find_existing_executor(username: str) -> CTraderOpenAPIExecutor | None:
    for fn_name in ("get_runner", "get_active_runner"):
        fn = getattr(runner_registry, fn_name, None)
        if callable(fn):
            runner = fn()
            executors = getattr(runner, "executors", None) or {}
            ex = executors.get(username)
            if ex is not None:
                return ex
    return None
def _load_broker_ohlcv(
    username: str, sym: str
) -> tuple[pd.DataFrame | None, pd.DataFrame | None, pd.DataFrame | None, pd.DataFrame | None, str]:
    now_ts = time.time()
    cache_key = (username, sym)
    cached = _BROKER_CACHE.get(cache_key)
    if cached and (now_ts - cached[0]) < 120:
        return cached[1], cached[2], cached[3], cached[4], ""

    existing_ex = _find_existing_executor(username)
    temp_ex: CTraderOpenAPIExecutor | None = None
    ex = existing_ex

    try:
        if ex is None:
            row = _fetch_user_broker_row(username)
            cid = str(row.get("ctrader_client_id") or "").strip()
            csec = str(row.get("ctrader_client_secret") or "").strip()
            tok = str(row.get("ctrader_access_token") or "").strip()
            rt = str(row.get("ctrader_refresh_token") or "").strip()
            raw_acc = str(row.get("ctrader_account_id") or "").strip()
            is_live = bool(row.get("ctrader_is_live", False))
            if not cid or not csec or not raw_acc or (not tok and not rt):
                return None, None, None, None, "Connect your cTrader broker account first to scan broker candles"

            temp_ex = CTraderOpenAPIExecutor(
                client_id=cid,
                client_secret=csec,
                access_token=tok,
                account_id=int(raw_acc),
                is_live=is_live,
            )
            if not tok and rt:
                ref = temp_ex.refresh_access_token(rt, timeout=20.0)
                if not ref.get("ok"):
                    return None, None, None, None, f"Broker token refresh failed: {ref.get('error', 'unknown')}"
                new_exp = (
                    datetime.now(timezone.utc)
                    + timedelta(seconds=int(ref.get("expires_in") or 2628000))
                ).isoformat()
                cloud.update_user_settings(
                    username,
                    {
                        "ctrader_access_token": ref["access_token"].strip(),
                        "ctrader_refresh_token": (ref.get("refresh_token") or rt).strip(),
                        "ctrader_token_expires_at": new_exp,
                    },
                )
            ex = temp_ex

        if not ex.ensure_connected():
            err = getattr(ex, "last_error", None) or "Broker connection failed"
            return None, None, None, None, f"cTrader broker unavailable: {err}"

        m5 = ex.get_ohlcv(sym, ProtoOATrendbarPeriod.M5, 1200)
        m15 = ex.get_ohlcv(sym, ProtoOATrendbarPeriod.M15, 600)
        h1 = ex.get_ohlcv(sym, ProtoOATrendbarPeriod.H1, 400)
        h4 = ex.get_ohlcv(sym, ProtoOATrendbarPeriod.H4, 300)
        if any(df is None or df.empty for df in (m5, m15, h1, h4)):
            return None, None, None, None, f"Connected broker returned incomplete {sym} candles"

        _BROKER_CACHE[cache_key] = (now_ts, m5, m15, h1, h4)
        return m5, m15, h1, h4, ""
    finally:
        if temp_ex is not None:
            try:
                temp_ex.disconnect()
            except Exception:
                pass
def _scan_single_pair_sync(
    username: str,
    sym: str,
    policy: dict,
    ai_shadow: AFISShadowClassifier,
    user_zi,
) -> tuple[dict, dict | None]:
    digits = 2 if sym == "XAUUSD" else 5
    m5, m15, h1, h4, err_msg = _load_broker_ohlcv(username, sym)
    if m5 is None or m5.empty:
        return (
            {
                "sym": sym, "price": "-", "h4": "N/A", "h1": "N/A",
                "stage": err_msg or "Connected broker candles unavailable",
                "ai_prob": 0.0, "bt_count": 0, "bt_net": "0.00",
                "bt_wr": 0.0, "bt_rows": [],
            },
            None,
        )

    ev = evaluate_alms_setup(m5, m15, h1, h4, symbol=sym, risk_policy=policy)
    rr_in = float(ev["signal"]["rr"]) if ev.get("signal") else float(policy.get("min_rr") or 0.0)
    ai_p = (
        ai_shadow.score_setup(
            m15, h1, h4, rr_in, symbol=sym,
            direction=ev["signal"]["direction"],
            setup_context=ev["signal"],
        )["ai_win_prob"]
        if ev.get("signal") else 0.0
    )
    t_df, bal = run_mobile_backtest(
        m5, m15, h1, h4,
        symbol=sym,
        ai_classifier=ai_shadow,
        cloud=cloud,
        risk_policy=policy,
    )
    net = round(bal - 10000.0, 2)
    wr = round((len(t_df[t_df["pnl"] > 0]) / len(t_df) * 100.0), 1) if not t_df.empty else 0.0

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
            bt_rows.append({
                "entry_time": str(row.get("entry_time", "")),
                "direction": str(row.get("direction", "")),
                "entry": f"{float(row.get('entry', 0)):.{digits}f}",
                "sl": f"{float(row.get('sl', 0)):.{digits}f}",
                "tp": f"{float(row.get('tp', 0)):.{digits}f}",
                "rr": f"{float(row.get('rr', 0)):g}",
                "result": str(row.get("result", "")),
                "pnl": f"{pnl_val:+,.2f}",
                "is_win": pnl_val > 0,
                "is_loss": pnl_val < 0,
            })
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
async def run_scanner(request: Request, symbol: str = Form("GBPUSD")):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    username = str(user["username"])
    sym_clean = "XAUUSD" if str(symbol).strip().upper() == "XAUUSD" else "GBPUSD"
    policy = load_user_risk_policy(cloud, username)

    user_zi = get_user_timezone()
    ai_shadow = AFISShadowClassifier()
    await asyncio.to_thread(ai_shadow.train_from_history, cloud, False)

    pair_card, qual = await asyncio.to_thread(
        _scan_single_pair_sync,
        username,
        sym_clean,
        policy,
        ai_shadow,
        user_zi,
    )
    return await dashboard_page(
        request,
        section="scan",
        scan_data={"scanned_sym": sym_clean, "best": qual, "pairs": [pair_card]},
    )
