import asyncio
import json
from typing import Any, Dict, List

import pandas as pd
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from execution.runner_registry import get_active_runner
from routes.dash_render import (
    _compute_trade_rr_display,
    _extract_trade_date,
    _format_journal_result,
)
from routes.shared import cloud, get_current_user
from utils.time_zone import get_user_timezone

router = APIRouter()


def _compute_stage_and_r(
    direction: str,
    entry: float,
    sl: float,
    spot: float,
    init_r: float,
) -> tuple[float, str, str]:
    risk_d = init_r if init_r > 0 else abs(entry - sl)
    if risk_d <= 0 or entry <= 0:
        return 0.0, "INITIAL", "tag-be"

    if direction == "BUY":
        live_r = (spot - entry) / risk_d if spot > 0 else 0.0
        if sl >= entry + (0.45 * risk_d):
            return round(live_r, 2), "+1.0R LOCK", "tag-win"
        if sl >= entry:
            return round(live_r, 2), "BE LOCKED", "tag-win"
    else:
        live_r = (entry - spot) / risk_d if spot > 0 else 0.0
        if sl <= entry - (0.45 * risk_d):
            return round(live_r, 2), "+1.0R LOCK", "tag-win"
        if sl <= entry:
            return round(live_r, 2), "BE LOCKED", "tag-win"

    return round(live_r, 2), "INITIAL", "tag-be"


def _format_price(symbol: str, val: float) -> str:
    if not val or val <= 0:
        return "-"
    decimals = 2 if symbol == "XAUUSD" else 5
    return f"{val:.{decimals}f}"


def _build_journal_rows(username: str, show_all: bool) -> List[Dict[str, Any]]:
    df = cloud.fetch_trades(
        limit=50 if show_all else 25,
        username=None if show_all else username,
    )
    if df.empty:
        return []

    user_zi = get_user_timezone()
    rows_out: List[Dict[str, Any]] = []
    for row in df.to_dict(orient="records"):
        status_up = str(row.get("status") or "").upper()
        pnl_raw = row.get("pnl")
        pnl_val = (
            float(pnl_raw)
            if pnl_raw is not None
            and str(pnl_raw).strip() != ""
            and not pd.isna(pnl_raw)
            else None
        )
        res_label, is_win, is_loss = _format_journal_result(status_up, pnl_val)
        ai_raw = row.get("ai_win_prob")
        ai_str = (
            f"{ai_raw}%"
            if ai_raw is not None
            and str(ai_raw).strip() != ""
            and not pd.isna(ai_raw)
            else "0%"
        )
        rows_out.append(
            {
                "date_str": _extract_trade_date(row, user_zi),
                "username": str(row.get("username") or "-"),
                "symbol": str(row.get("symbol") or "-"),
                "direction": str(row.get("direction") or "-"),
                "entry_price": (
                    str(row.get("entry_price"))
                    if row.get("entry_price") is not None
                    else "-"
                ),
                "stop_loss": (
                    str(row.get("stop_loss"))
                    if row.get("stop_loss") is not None
                    else "-"
                ),
                "take_profit": (
                    str(row.get("take_profit"))
                    if row.get("take_profit") is not None
                    else "-"
                ),
                "rr_display": _compute_trade_rr_display(row),
                "ai_str": ai_str,
                "status": res_label,
                "pnl_fmt": f"${pnl_val:+,.2f}" if pnl_val is not None else "-",
                "is_win": is_win,
                "is_loss": is_loss,
            }
        )
    return rows_out

def _build_live_snapshot(
    username: str,
    journal_rows: List[Dict[str, Any]],
) -> Dict[str, Any]:
    runner = get_active_runner()
    ex = None
    if runner is not None:
        with runner._pool_lock:
            ex = runner.executors.get(username)

    if ex is not None:
        with ex._lock:
            raw_positions = [dict(p) for p in ex.open_positions]
            bids = dict(ex._latest_bid)
            asks = dict(ex._latest_ask)
            init_risks = dict(ex._initial_risk_by_pos)
            equity = round(float(ex.equity or 0.0), 2)
            connected = bool(ex.account_authed and ex.authenticated)

        live_rows: List[Dict[str, Any]] = []
        for p in raw_positions:
            sym = str(p.get("symbol") or "-")
            direction = str(p.get("direction") or "-")
            entry = float(p.get("entry") or 0.0)
            sl = float(p.get("sl") or 0.0)
            tp = float(p.get("tp") or 0.0)
            ticket = int(p.get("ticket") or 0)
            spot = (
                float(bids.get(sym) or 0.0)
                if direction == "BUY"
                else float(asks.get(sym) or 0.0)
            )
            init_r = float(init_risks.get(ticket) or abs(entry - sl))
            rr_val = (
                round(abs(tp - entry) / init_r, 1)
                if init_r > 0 and tp > 0
                else 0.0
            )
            live_r, stage_lbl, stage_cls = _compute_stage_and_r(
                direction, entry, sl, spot, init_r
            )
            live_rows.append(
                {
                    "ticket": ticket,
                    "symbol": sym,
                    "direction": direction,
                    "entry": _format_price(sym, entry),
                    "spot": _format_price(sym, spot),
                    "sl": _format_price(sym, sl),
                    "tp": _format_price(sym, tp),
                    "rr": f"1:{rr_val:g}" if rr_val > 0 else "-",
                    "live_r": f"{live_r:+.2f}R" if spot > 0 else "0.00R",
                    "is_pos_r": live_r > 0,
                    "is_neg_r": live_r < 0,
                    "stage": stage_lbl,
                    "stage_cls": stage_cls,
                }
            )
        return {
            "source": "broker_live",
            "connected": connected,
            "equity": equity,
            "open_trades": live_rows,
            "journal_trades": journal_rows,
        }

    fallback_rows: List[Dict[str, Any]] = []
    for row in journal_rows:
        if str(row.get("status") or "").upper() != "OPEN":
            continue
        fallback_rows.append(
            {
                "ticket": 0,
                "symbol": row["symbol"],
                "direction": row["direction"],
                "entry": row["entry_price"],
                "spot": "-",
                "sl": row["stop_loss"],
                "tp": row["take_profit"],
                "rr": row["rr_display"],
                "live_r": "SYNCING",
                "is_pos_r": False,
                "is_neg_r": False,
                "stage": "ACTIVE",
                "stage_cls": "tag-be",
            }
        )
    return {
        "source": "cloud_sync",
        "connected": False,
        "equity": None,
        "open_trades": fallback_rows,
        "journal_trades": journal_rows,
    }


@router.get("/api/live-trades-stream")
async def stream_live_trades(request: Request, all: str = "0"):
    user = get_current_user(request)
    if not user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    username = str(user["username"])
    is_own = bool(user.get("is_owner", False))
    show_all = is_own and (all == "1")

    async def event_generator():
        last_payload = ""
        heartbeat_ticks = 0
        journal_ticks = 0
        cached_journal: List[Dict[str, Any]] = []
        try:
            while True:
                if await request.is_disconnected():
                    break

                if journal_ticks == 0:
                    cached_journal = await asyncio.to_thread(
                        _build_journal_rows, username, show_all
                    )
                journal_ticks = (journal_ticks + 1) % 4

                snapshot = _build_live_snapshot(username, cached_journal)
                encoded = json.dumps(snapshot, separators=(",", ":"))

                if encoded != last_payload:
                    last_payload = encoded
                    heartbeat_ticks = 0
                    yield f"data: {encoded}\n\n"
                else:
                    heartbeat_ticks += 1
                    if heartbeat_ticks >= 10:
                        heartbeat_ticks = 0
                        yield ": keepalive\n\n"

                await asyncio.sleep(1.5)
        except asyncio.CancelledError:
            return

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
