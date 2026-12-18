import asyncio
import json
from datetime import datetime, timedelta, timezone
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
from routes.shared import cloud, get_current_user, get_home_win_rate
from utils.time_zone import format_local_dt, get_user_timezone

router = APIRouter()


def _normalize_trade_pair(value: object) -> str:
    cleaned = str(value or "All Pairs").strip().upper()
    if cleaned in ("ALL PAIRS", "TRADE ALL"):
        return "All Pairs"
    if cleaned in ("GBPUSD", "XAUUSD"):
        return cleaned
    return "All Pairs"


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

def _build_cloud_meta(username: str, show_all: bool) -> Dict[str, Any]:
    journal_rows = _build_journal_rows(username, show_all)
    win_rate_label = get_home_win_rate() or "Tracking..."
    db_connected = cloud.is_connected()
    cfg = cloud.get_user_settings(username)

    profile: Dict[str, Any] = {}
    if cloud.client:
        try:
            res = (
                cloud.client.table("afis_users")
                .select("*")
                .eq("username", username)
                .execute()
            )
            profile = next(iter(res.data or []), {})
        except Exception:
            profile = {}

    raw_status = str(profile.get("ctrader_status") or "").upper()
    if profile.get("ctrader_account_id") and not profile.get("ctrader_access_token"):
        raw_status = "REJECTED"
    elif not profile.get("ctrader_account_id"):
        raw_status = "UNCONFIGURED"
    elif raw_status not in ("CONNECTED", "REJECTED"):
        raw_status = "PENDING"

    raw_scan = profile.get("ctrader_last_scan")
    last_scan_local = (
        format_local_dt(raw_scan) if raw_scan else "Waiting for first scan..."
    )
    trade_pair = _normalize_trade_pair(cfg.get("trade_pair"))

    return {
        "journal_trades": journal_rows,
        "win_rate_label": win_rate_label,
        "db_connected": db_connected,
        "bot_running": bool(cfg.get("bot_running", True)),
        "trade_pair": trade_pair,
        "risk_summary": (
            f"{trade_pair} | "
            f"{cfg.get('risk_per_trade_pct')}% Risk | "
            f"1:{cfg.get('min_rr')} R:R | "
            f"{cfg.get('max_daily_trades')} Daily | "
            f"{cfg.get('max_open_trades')} Open | "
            f"{cfg.get('daily_loss_limit_pct')}% Daily Loss"
        ),
        "ctrader_account_id": str(profile.get("ctrader_account_id") or "Not Configured"),
        "ctrader_mode": "Live" if profile.get("ctrader_is_live") else "Demo",
        "ctrader_status": raw_status,
        "ctrader_status_msg": str(profile.get("ctrader_status_msg") or ""),
        "ctrader_equity": round(float(profile.get("ctrader_equity") or 0.0), 2),
        "ctrader_last_scan": last_scan_local,
        "ctrader_auto_renew": bool((profile.get("ctrader_refresh_token") or "").strip()),
    }

def _build_live_snapshot(
    username: str,
    meta: Dict[str, Any],
) -> Dict[str, Any]:
    journal_rows = meta.get("journal_trades") or []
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
            live_eq = round(float(ex.equity or 0.0), 2)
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
            pnl_fmt = f"${pnl_val:+,.2f}" if pnl_val is not None else "$0.00"
            pnl_cls = (
                "tag-win"
                if (pnl_val is not None and pnl_val > 0)
                else ("tag-loss" if (pnl_val is not None and pnl_val < 0) else "")
            )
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
        final_eq = live_eq if live_eq > 0 else float(meta.get("ctrader_equity") or 0.0)
        return {
            **meta,
            "source": "broker_live",
            "connected": connected,
            "equity": final_eq,
            "open_trades": live_rows,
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
        **meta,
        "source": "cloud_sync",
        "connected": False,
        "equity": float(meta.get("ctrader_equity") or 0.0),
        "open_trades": fallback_rows,
    }


def _build_admin_cluster_snapshot() -> Dict[str, Any]:
    now_utc = datetime.now(timezone.utc)
    cutoff = (now_utc - timedelta(seconds=60)).isoformat()
    shards: List[Dict[str, Any]] = []
    users_all: List[Dict[str, Any]] = []
    pending_count = 0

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
                shards.append(
                    {
                        "index": idx,
                        "worker_id": str(r.get("worker_id") or "worker"),
                        "accounts": int(r.get("active_accounts") or 0),
                        "age_s": age_s,
                    }
                )
        except Exception:
            pass

        try:
            p_rows = (
                cloud.client.table("afis_payments")
                .select("id")
                .eq("status", "PENDING")
                .execute()
                .data
                or []
            )
            pending_count = len(p_rows)
        except Exception:
            pass

        try:
            users_all = (
                cloud.client.table("afis_users")
                .select("username, is_owner, license_active, ctrader_status, ctrader_is_live, ctrader_equity")
                .execute()
                .data
                or []
            )
        except Exception:
            users_all = []

    licensed_count = sum(1 for u in users_all if not u.get("is_owner"))
    connected_users = [
        u for u in users_all
        if str(u.get("ctrader_status") or "").upper() == "CONNECTED"
    ]
    total_equity = sum(float(u.get("ctrader_equity") or 0.0) for u in connected_users)
    demo_count = sum(1 for u in connected_users if not bool(u.get("ctrader_is_live", False)))
    live_count = sum(1 for u in connected_users if bool(u.get("ctrader_is_live", False)))
    connected_count = len(connected_users)

    runner = get_active_runner()
    if runner is not None:
        with runner._pool_lock:
            local_execs = list(runner.executors.values())
        if local_execs and connected_count == 0:
            for ex in local_execs:
                if ex.account_authed and ex.authenticated:
                    connected_count += 1
                    if ex.is_live:
                        live_count += 1
                    else:
                        demo_count += 1
                    total_equity += float(ex.equity or 0.0)

    return {
        "shard_count": len(shards),
        "shards": shards,
        "connected_count": connected_count,
        "live_count": live_count,
        "demo_count": demo_count,
        "total_equity": round(total_equity, 2),
        "pending_count": pending_count,
        "licensed_count": licensed_count,
    }


@router.get("/api/live-snapshot")
async def get_live_snapshot_once(request: Request, all: str = "0"):
    user = get_current_user(request)
    if not user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    username = str(user["username"])
    is_own = bool(user.get("is_owner", False))
    show_all = is_own and (all == "1")
    meta = await asyncio.to_thread(_build_cloud_meta, username, show_all)
    snap = _build_live_snapshot(username, meta)
    return JSONResponse(snap, headers={"Cache-Control": "no-store"})

@router.get("/api/public-live-stream")
async def stream_public_live(request: Request):
    async def event_generator():
        last_payload = ""
        heartbeat_ticks = 0
        try:
            while True:
                if await request.is_disconnected():
                    break
                wr = await asyncio.to_thread(get_home_win_rate)
                encoded = json.dumps(
                    {"win_rate_label": wr or "Tracking..."},
                    separators=(",", ":"),
                )
                if encoded != last_payload:
                    last_payload = encoded
                    heartbeat_ticks = 0
                    yield f"data: {encoded}\n\n"
                else:
                    heartbeat_ticks += 1
                    if heartbeat_ticks >= 3:
                        heartbeat_ticks = 0
                        yield ": keepalive\n\n"
                await asyncio.sleep(4.0)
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


@router.get("/api/admin-live-stream")
async def stream_admin_live(request: Request):
    user = get_current_user(request)
    if not user or not user.get("is_owner"):
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    async def event_generator():
        last_payload = ""
        heartbeat_ticks = 0
        try:
            while True:
                if await request.is_disconnected():
                    break
                snap = await asyncio.to_thread(_build_admin_cluster_snapshot)
                encoded = json.dumps(snap, separators=(",", ":"))
                if encoded != last_payload:
                    last_payload = encoded
                    heartbeat_ticks = 0
                    yield f"data: {encoded}\n\n"
                else:
                    heartbeat_ticks += 1
                    if heartbeat_ticks >= 5:
                        heartbeat_ticks = 0
                        yield ": keepalive\n\n"
                await asyncio.sleep(2.0)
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
        meta_ticks = 0
        cached_meta: Dict[str, Any] = {}
        try:
            while True:
                if await request.is_disconnected():
                    break
                if meta_ticks == 0:
                    cached_meta = await asyncio.to_thread(
                        _build_cloud_meta, username, show_all
                    )
                meta_ticks = (meta_ticks + 1) % 5
                snapshot = _build_live_snapshot(username, cached_meta)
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
                await asyncio.sleep(1.0)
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

