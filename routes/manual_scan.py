import asyncio
import time
import pandas as pd
import yfinance as yf
from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse

from routes.shared import cloud, get_current_user
from routes.dash_render import dash_redirect, dashboard_page
from utils.time_zone import get_user_timezone
from core.alms_engine import evaluate_alms_setup, run_mobile_backtest
from ai.setup_classifier import AFISShadowClassifier

router = APIRouter()
_FEED_CACHE: dict[str, tuple[float, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]] = {}

@router.get("/dashboard/scan")
async def scan_page_get():
    return dash_redirect(section="scan")

def _load_cached_ohlcv(sym: str, tick: str):
    now_ts = time.time()
    cached = _FEED_CACHE.get(sym)
    if cached and (now_ts - cached[0]) < 900:
        return cached[1], cached[2], cached[3], cached[4]

    agg = {"open": "first", "high": "max", "low": "min", "close": "last"}
    cols = ["open", "high", "low", "close"]
    ren = {"Open": "open", "High": "high", "Low": "low", "Close": "close"}

    r5 = yf.download(
        tick, period="59d", interval="5m", auto_adjust=True, progress=False, timeout=15
    )
    r1 = yf.download(
        tick, period="90d", interval="1h", auto_adjust=True, progress=False, timeout=15
    )
    if r5 is None or r5.empty or r1 is None or r1.empty:
        return None, None, None, None

    if isinstance(r5.columns, pd.MultiIndex):
        r5.columns = r5.columns.get_level_values(0)
    if isinstance(r1.columns, pd.MultiIndex):
        r1.columns = r1.columns.get_level_values(0)

    m5 = r5.rename(columns=ren)[cols].dropna()
    h1 = r1.rename(columns=ren)[cols].dropna()
    m15 = m5.resample("15min").agg(agg).dropna()
    h4 = h1.resample("4h").agg(agg).dropna()
    _FEED_CACHE[sym] = (now_ts, m5, m15, h1, h4)
    return m5, m15, h1, h4

def _scan_single_pair_sync(
    sym: str,
    scan_risk: float,
    scan_rr: float,
    scan_daily_cap: int,
    scan_open_cap: int,
    scan_daily_loss: float,
    ai_shadow: AFISShadowClassifier,
    user_zi,
) -> tuple[dict, dict | None]:
    tick, digits = ("GC=F", 2) if sym == "XAUUSD" else ("GBPUSD=X", 5)
    m5, m15, h1, h4 = _load_cached_ohlcv(sym, tick)
    if m5 is None or m5.empty:
        return (
            {
                "sym": sym, "price": "-", "h4": "N/A", "h1": "N/A",
                "stage": "Market feed unavailable", "ai_prob": 0.0,
                "bt_count": 0, "bt_net": "0.00", "bt_wr": 0.0, "bt_rows": [],
            },
            None,
        )

    ev = evaluate_alms_setup(m5, m15, h1, h4, scan_rr, symbol=sym)
    rr_in = ev["signal"]["rr"] if ev["signal"] else scan_rr
    ai_p = (
        ai_shadow.score_setup(
            m15, h1, h4, rr_in, symbol=sym,
            direction=ev["signal"]["direction"],
            setup_context=ev["signal"],
        )["ai_win_prob"]
        if ev.get("signal") else 0.0
    )
    t_df, bal = run_mobile_backtest(
        m5, m15, h1, h4, scan_risk, scan_rr,
        max_daily_trades=scan_daily_cap,
        max_open_trades=scan_open_cap,
        daily_loss_limit_pct=scan_daily_loss,
        symbol=sym,
        ai_classifier=ai_shadow,
        cloud=cloud,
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
                "rr": f"{float(row.get('rr', 2.0)):g}",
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
    sym_clean = "XAUUSD" if str(symbol).strip().upper() == "XAUUSD" else "GBPUSD"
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
    await asyncio.to_thread(ai_shadow.train_from_history, cloud, False)

    pair_card, qual = await asyncio.to_thread(
        _scan_single_pair_sync,
        sym_clean, scan_risk, scan_rr,
        scan_daily_cap, scan_open_cap, scan_daily_loss,
        ai_shadow, user_zi,
    )
    return await dashboard_page(
        request,
        section="scan",
        scan_data={"scanned_sym": sym_clean, "best": qual, "pairs": [pair_card]},
    )
