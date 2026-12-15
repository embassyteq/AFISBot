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


def _format_price(symbol: str, val: float) -> str:
    if not val or val <= 0:
        return "-"
    decimals = 2 if symbol == "XAUUSD" else 5
    return f"{val:.{decimals}f}"


def _calc_floating_pnl(
    symbol: str,
    direction: str,
    entry: float,
    spot: float,
    vol_cents: int,
    fallback_lots: float,
    usd_to_acct: float,
) -> float | None:
    if entry <= 0 or spot <= 0:
        return None
    diff = (spot - entry) if direction == "BUY" else (entry - spot)
    if vol_cents > 0:
        units = vol_cents / 100.0
    elif fallback_lots > 0:
        contract = 100.0 if symbol == "XAUUSD" else 100000.0
        units = fallback_lots * contract
    else:
        return None
    return round(diff * units * usd_to_acct, 2)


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
                "ticket": int(row.get("ticket") or 0),
                "date_str": _extract_trade_date(row, user_zi),
                "username": str(row.get("username") or "-"),
                "symbol": str(row.get("symbol") or "-"),
                "direction": str(row.get("direction") or "-"),
                "lots": float(row.get("lots") or 0.0),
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

    lots_by_ticket = {
        int(r.get("ticket") or 0): float(r.get("lots") or 0.0)
        for r in journal_rows
        if int(r.get("ticket") or 0) > 0
    }

    if ex is not None:
        with ex._lock:
            raw_positions = [dict(p) for p in ex.open_positions]
            bids = dict(ex._latest_bid)
            asks = dict(ex._latest_ask)
            init_risks = dict(ex._initial_risk_by_pos)
            equity = round(float(ex.equity or 0.0), 2)
            connected = bool(ex.account_authed and ex.authenticated)
            usd_rate = float(ex._usd_to_account_rate() or 1.0)

        live_rows: List[Dict[str, Any]] = []
        for p in raw_positions:
            sym = str(p.get("symbol") or "-")
            direction = str(p.get("direction") or "-")
            entry = float(p.get("entry") or 0.0)
            sl = float(p.get("sl") or 0.0)
            tp = float(p.get("tp") or 0.0)
            ticket = int(p.get("ticket") or 0)
            vol_cents = int(p.get("volume") or 0)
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
            pnl_val = _calc_floating_pnl(
                symbol=sym,
                direction=direction,
                entry=entry,
                spot=spot,
                vol_cents=vol_cents,
                fallback_lots=lots_by_ticket.get(ticket, 0.0),
                usd_to_acct=usd_rate,
            )
            if pnl_val is None:
                pnl_fmt = "$0.00"
                pnl_cls = ""
            else:
                pnl_fmt = f"${pnl_val:+,.2f}"
                pnl_cls = "tag-win" if pnl_val > 0 else ("tag-loss" if pnl_val < 0 else "")

            live_rows.append(
                {
                    "ticket": ticket,
                    "symbol": sym,
                    "direction": direction,
                    "entry": _format_price(sym, entry),
                    "sl": _format_price(sym, sl),
                    "tp": _format_price(sym, tp),
                    "rr": f"1:{rr_val:g}" if rr_val > 0 else "-",
                    "pnl_fmt": pnl_fmt,
                    "pnl_cls": pnl_cls,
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
                "ticket": int(row.get("ticket") or 0),
                "symbol": row["symbol"],
                "direction": row["direction"],
                "entry": row["entry_price"],
                "sl": row["stop_loss"],
                "tp": row["take_profit"],
                "rr": row["rr_display"],
                "pnl_fmt": row["pnl_fmt"] if row["pnl_fmt"] != "-" else "$0.00",
                "pnl_cls": "tag-win" if row["is_win"] else ("tag-loss" if row["is_loss"] else ""),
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
                journal_ticks = (journal_ticks + 1) % 12

                snapshot = _build_live_snapshot(username, cached_journal)
                encoded = json.dumps(snapshot, separators=(",", ":"))

                if encoded != last_payload:
                    last_payload = encoded
                    heartbeat_ticks = 0
                    yield f"data: {encoded}\n\n"
                else:
                    heartbeat_ticks += 1
                    if heartbeat_ticks >= 30:
                        heartbeat_ticks = 0
                        yield ": keepalive\n\n"

                await asyncio.sleep(0.5)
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
