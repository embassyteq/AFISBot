import asyncio
import json
from typing import Any, Dict, List

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from execution.runner_registry import get_active_runner
from routes.shared import cloud, get_current_user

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


def _build_live_snapshot(username: str) -> Dict[str, Any]:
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
            rr_val = round(abs(tp - entry) / init_r, 1) if init_r > 0 and tp > 0 else 0.0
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
        }

    # Fallback when executor is not in memory on this worker
    df = cloud.fetch_trades(limit=20, username=username)
    fallback_rows: List[Dict[str, Any]] = []
    if not df.empty:
        for row in df.to_dict(orient="records"):
            if str(row.get("status") or "").upper() != "OPEN":
                continue
            sym = str(row.get("symbol") or "-")
            entry = float(row.get("entry_price") or 0.0)
            sl = float(row.get("stop_loss") or 0.0)
            tp = float(row.get("take_profit") or 0.0)
            risk_d = abs(entry - sl)
            rr_val = round(abs(tp - entry) / risk_d, 1) if risk_d > 0 and tp > 0 else 0.0
            fallback_rows.append(
                {
                    "ticket": int(row.get("ticket") or 0),
                    "symbol": sym,
                    "direction": str(row.get("direction") or "-"),
                    "entry": _format_price(sym, entry),
                    "spot": "-",
                    "sl": _format_price(sym, sl),
                    "tp": _format_price(sym, tp),
                    "rr": f"1:{rr_val:g}" if rr_val > 0 else "-",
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
    }

@router.get("/api/live-trades-stream")
async def stream_live_trades(request: Request):
    user = get_current_user(request)
    if not user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    username = str(user["username"])

    async def event_generator():
        last_payload = ""
        heartbeat_ticks = 0
        try:
            while True:
                if await request.is_disconnected():
                    break

                snapshot = _build_live_snapshot(username)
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
