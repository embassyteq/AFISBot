import os
import sys
import time
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional
import pandas as pd
import yfinance as yf

from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
    ProtoOATrendbarPeriod,
)
from core.alms_engine import evaluate_alms_setup
from ai.setup_classifier import AFISShadowClassifier
from risk.safety_guard import AFISSafetyGuard
from execution.ctrader_executor import CTraderOpenAPIExecutor
from execution.live_execution import LiveExecutionVerifier
from data.cloud_sync import AFISCloudSync
from utils.telegram_alert import send_telegram_signal

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
    force=True,
)

RENEW_WINDOW_SECONDS = 5 * 86400

def _is_market_weekend(now_utc: datetime) -> bool:
    return (
        (now_utc.weekday() == 4 and now_utc.hour >= 21)
        or now_utc.weekday() == 5
        or (now_utc.weekday() == 6 and now_utc.hour < 21)
    )

def _update_broker_telemetry(
    cloud: AFISCloudSync, username: str, fields: dict
) -> None:
    if not cloud.client:
        return
    try:
        cloud.client.table("afis_users").update(fields).eq(
            "username", username
        ).execute()
    except Exception as e:
        logging.warning(f"Telemetry update warning [{username}]: {e}")

def _token_needs_renewal(u: dict) -> bool:
    rt = str(u.get("ctrader_refresh_token") or "").strip()
    if not rt:
        return False
    exp_raw = str(u.get("ctrader_token_expires_at") or "").strip()
    if not exp_raw:
        return True
    try:
        exp_dt = datetime.fromisoformat(exp_raw.replace("Z", "+00:00"))
        remaining = (exp_dt - datetime.now(timezone.utc)).total_seconds()
        return remaining <= RENEW_WINDOW_SECONDS
    except Exception:
        return True

def _attempt_token_renewal(
    cloud: AFISCloudSync,
    u: dict,
    ex: CTraderOpenAPIExecutor,
) -> bool:
    uname = u["username"]
    rt = str(u.get("ctrader_refresh_token") or "").strip()
    if not rt:
        return False

    res = ex.refresh_access_token(rt, timeout=20.0)
    if not res.get("ok"):
        logging.warning(
            "Token refresh failed [%s]: %s", uname, res.get("error")
        )
        return False

    new_at = res["access_token"].strip()
    new_rt = (res.get("refresh_token") or rt).strip()
    expires_in = int(res.get("expires_in") or 2628000)
    new_exp = (
        datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    ).isoformat()

    u["ctrader_access_token"] = new_at
    u["ctrader_refresh_token"] = new_rt
    u["ctrader_token_expires_at"] = new_exp
    ex.access_token = new_at

    if getattr(ex, "_cred_sig", None) is not None:
        cid, csec, _, is_live = ex._cred_sig
        ex._cred_sig = (cid, csec, new_at, is_live)

    _update_broker_telemetry(
        cloud,
        uname,
        {
            "ctrader_access_token": new_at,
            "ctrader_refresh_token": new_rt,
            "ctrader_token_expires_at": new_exp,
            "ctrader_status_msg": "Token auto-renewed (30-day cycle)",
        },
    )
    logging.info(
        "Auto-renewed cTrader token [%s], valid until %s", uname, new_exp
    )
    return True

def load_active_ctrader_accounts(cloud: AFISCloudSync) -> list:
    accounts = []
    now_utc = datetime.now(timezone.utc)
    if not cloud.client:
        return accounts
    res = cloud.client.table("afis_users").select("*").execute()
    for row in res.data or []:
        is_own = bool(row.get("is_owner", False))
        if not is_own:
            if not row.get("license_active", False):
                continue
            if row.get("expires_at"):
                exp = datetime.fromisoformat(
                    row["expires_at"].replace("Z", "+00:00")
                )
                if exp <= now_utc:
                    continue
        has_token = bool(
            row.get("ctrader_access_token") or row.get("ctrader_refresh_token")
        )
        if (
            row.get("ctrader_client_id")
            and row.get("ctrader_client_secret")
            and has_token
            and str(row.get("ctrader_account_id", "")).strip().isdigit()
        ):
            accounts.append(row)
    return accounts

def load_licensed_telegram_recipients(cloud: AFISCloudSync) -> list[dict]:
    recipients = []
    now_utc = datetime.now(timezone.utc)
    admin_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    admin_added = False

    if cloud.client:
        res = (
            cloud.client.table("afis_users")
            .select(
                "username, is_owner, license_active, expires_at, "
                "telegram_chat_id"
            )
            .execute()
        )
        for row in res.data or []:
            uname = row.get("username", "")
            is_own = bool(row.get("is_owner", False))
            if not is_own:
                if not row.get("license_active", False):
                    continue
                if row.get("expires_at"):
                    exp = datetime.fromisoformat(
                        row["expires_at"].replace("Z", "+00:00")
                    )
                    if exp <= now_utc:
                        continue

            user_cfg = cloud.get_user_settings(uname)
            if not user_cfg.get("bot_running", True):
                continue

            cid = str(
                row.get("telegram_chat_id") or (admin_chat if is_own else "")
            ).strip()
            if cid:
                recipients.append(
                    {
                        "username": uname,
                        "chat_id": cid,
                        "min_rr": float(user_cfg.get("min_rr", 2.0) or 2.0),
                    }
                )
                if cid == admin_chat:
                    admin_added = True

    if admin_chat and not admin_added:
        recipients.append(
            {"username": "admin", "chat_id": admin_chat, "min_rr": 2.0}
        )
    return recipients

def scan_public_market_signals(
    cloud: AFISCloudSync,
    ai_shadow: AFISShadowClassifier,
    sent_cache: dict,
) -> None:
    recipients = load_licensed_telegram_recipients(cloud)
    if not recipients:
        return

    pairs = {"GBPUSD": "GBPUSD=X", "XAUUSD": "GC=F"}
    agg = {"open": "first", "high": "max", "low": "min", "close": "last"}
    ren = {"Open": "open", "High": "high", "Low": "low", "Close": "close"}
    cols = ["open", "high", "low", "close"]
    now_ts = time.time()

    for sym, ticker in pairs.items():
        try:
            raw_m5 = yf.download(
                ticker, period="10d", interval="5m",
                auto_adjust=True, progress=False,
            )
            raw_1h = yf.download(
                ticker, period="60d", interval="1h",
                auto_adjust=True, progress=False,
            )
            if raw_m5 is None or raw_m5.empty or raw_1h is None or raw_1h.empty:
                continue
            if isinstance(raw_m5.columns, pd.MultiIndex):
                raw_m5.columns = raw_m5.columns.get_level_values(0)
            if isinstance(raw_1h.columns, pd.MultiIndex):
                raw_1h.columns = raw_1h.columns.get_level_values(0)

            m5 = raw_m5.rename(columns=ren)[cols].dropna()
            h1 = raw_1h.rename(columns=ren)[cols].dropna()
            m15 = m5.resample("15min").agg(agg).dropna()
            h4 = h1.resample("4h").agg(agg).dropna()
            if any(len(df) < 50 for df in (m5, m15, h1, h4)):
                continue

            sig = evaluate_alms_setup(m5, m15, h1, h4, min_rr=2.0).get("signal")
            if not sig:
                continue
            ai_prob = float(
                ai_shadow.score_setup(m15, h1, h4, sig["rr"]).get(
                    "ai_win_prob", 0.0
                )
            )
            for rec in recipients:
                if sig["rr"] < rec["min_rr"]:
                    continue
                key = (
                    f"{rec['chat_id']}_{sym}_{sig['direction']}_"
                    f"{round(sig['entry'], 4)}"
                )
                if now_ts - sent_cache.get(key, 0) < 900:
                    continue
                if send_telegram_signal(
                    symbol=sym,
                    direction=sig["direction"],
                    entry=sig["entry"],
                    sl=sig["sl"],
                    tp=sig["tp"],
                    rr=sig["rr"],
                    lots=0.0,
                    ai_prob=ai_prob,
                    username=rec["username"],
                    is_live=False,
                    chat_id=rec["chat_id"],
                ):
                    sent_cache[key] = now_ts
        except Exception as e:
            logging.warning(f"Public scanner warning ({sym}): {e}")

def sync_closed_ctrader_trades(
    cloud: AFISCloudSync, active_tickets: set, pnl_map: dict
) -> None:
    if not cloud.client:
        return
    try:
        res = (
            cloud.client.table("afis_trades")
            .select("id,ticket")
            .eq("status", "OPEN")
            .execute()
        )
        for row in res.data or []:
            ticket = row.get("ticket")
            if ticket and int(ticket) not in active_tickets:
                t_int = int(ticket)
                if t_int in pnl_map:
                    net_pnl = pnl_map.pop(t_int)
                    status = "WIN" if net_pnl > 0 else "LOSS"
                    upd = {"status": status, "pnl": round(net_pnl, 2)}
                else:
                    upd = {"status": "CLOSED"}
                cloud.client.table("afis_trades").update(upd).eq(
                    "id", row["id"]
                ).execute()
    except Exception as e:
        logging.warning(f"Closed trade sync warning: {e}")

def _connect_and_verify_user(
    cloud: AFISCloudSync,
    u: dict,
    user_cfg: dict,
    executors: dict,
    guards: dict,
) -> Optional[str]:
    uname = u["username"]
    raw_acc_key = str(u["ctrader_account_id"]).strip()
    is_live = bool(u.get("ctrader_is_live", False))
    cid = u["ctrader_client_id"].strip()
    csec = u["ctrader_client_secret"].strip()
    tok = (u.get("ctrader_access_token") or "").strip()
    cred_sig = (cid, csec, tok, is_live)

    old_ex = executors.get(raw_acc_key)
    if old_ex and getattr(old_ex, "_cred_sig", None) != cred_sig:
        old_ex.disconnect()
        executors.pop(raw_acc_key, None)
        guards.pop(raw_acc_key, None)

    if raw_acc_key in executors:
        ex = executors[raw_acc_key]
        if _token_needs_renewal(u):
            if _attempt_token_renewal(cloud, u, ex):
                ex.disconnect()
                ex.start()
        if not ex.authenticated:
            if not ex.start():
                _update_broker_telemetry(
                    cloud,
                    uname,
                    {
                        "ctrader_status": "REJECTED",
                        "ctrader_status_msg": f"Symbol sync failed ({ex.last_error or 'timeout'})",
                        "ctrader_last_scan": datetime.now(timezone.utc).isoformat(),
                    },
                )
                return None
        return raw_acc_key

    ex = CTraderOpenAPIExecutor(
        client_id=cid,
        client_secret=csec,
        access_token=tok,
        account_id=int(raw_acc_key),
        is_live=is_live,
    )
    if not tok or _token_needs_renewal(u):
        _attempt_token_renewal(cloud, u, ex)

    val = ex.validate_credentials(timeout=25.0)
    if not val.get("ok") and val.get("wipe_token"):
        if _attempt_token_renewal(cloud, u, ex):
            val = ex.validate_credentials(timeout=25.0)

    if not val.get("ok"):
        ex.disconnect()
        upd = {
            "ctrader_status": "REJECTED",
            "ctrader_status_msg": f"Rejected ({val.get('error')})",
            "ctrader_last_scan": datetime.now(timezone.utc).isoformat(),
        }
        if val.get("wipe_token"):
            upd["ctrader_access_token"] = ""
            upd["ctrader_refresh_token"] = ""
        _update_broker_telemetry(cloud, uname, upd)
        logging.warning(
            "Preflight rejected [%s] stage=%s reason=%s wipe_token=%s",
            uname,
            val.get("stage"),
            val.get("error"),
            val.get("wipe_token"),
        )
        return None

    resolved_key = str(val.get("resolved_ctid") or raw_acc_key)
    if val.get("id_note") == "broker_login_given":
        logging.info(
            "Demo ID for [%s] was broker login %s -> mapped to ctidTraderAccountId %s",
            uname,
            raw_acc_key,
            resolved_key,
        )
        _update_broker_telemetry(
            cloud, uname, {"ctrader_account_id": resolved_key}
        )

    ex._cred_sig = (cid, csec, ex.access_token.strip(), is_live)
    executors[resolved_key] = ex
    guards[resolved_key] = AFISSafetyGuard(
        risk_per_trade_pct=float(user_cfg["risk_per_trade_pct"])
    )

    if not ex.start():
        _update_broker_telemetry(
            cloud,
            uname,
            {
                "ctrader_status": "REJECTED",
                "ctrader_status_msg": f"Symbol sync failed ({ex.last_error or 'timeout'})",
                "ctrader_last_scan": datetime.now(timezone.utc).isoformat(),
            },
        )
        logging.warning(
            "Bootstrap pending [%s] ctid=%s reason=%s",
            uname,
            resolved_key,
            ex.last_error or "bootstrap_timeout",
        )
        return None

    _update_broker_telemetry(
        cloud,
        uname,
        {
            "ctrader_status": "CONNECTED",
            "ctrader_status_msg": f"Connected • cTID {resolved_key}",
            "ctrader_equity": round(float(ex.equity), 2),
            "ctrader_last_scan": datetime.now(timezone.utc).isoformat(),
        },
    )
    logging.info(
        "Connected ctid=%s [%s] (%s)", resolved_key, uname, val.get("id_note")
    )
    return resolved_key

def run_ctrader_cloud_loop():
    logging.info("Starting AFIS v1.0 cTrader & Telegram Worker...")
    cloud = AFISCloudSync()
    ai_shadow = AFISShadowClassifier()
    executors = {}
    guards = {}
    telegram_sent_cache = {}
    admin_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    while True:
        try:
            now = datetime.now(timezone.utc)
            weekend = _is_market_weekend(now)

            if not cloud.is_connected():
                cloud = AFISCloudSync()

            active_users = load_active_ctrader_accounts(cloud)
            all_open_tickets = set()
            merged_pnl_map = {}

            for u in active_users:
                uname = u["username"]
                is_own = bool(u.get("is_owner", False))
                user_cfg = cloud.get_user_settings(uname)
                chat_id = str(
                    u.get("telegram_chat_id") or (admin_chat if is_own else "")
                ).strip()
                is_live = bool(u.get("ctrader_is_live", False))

                acc_key = _connect_and_verify_user(
                    cloud, u, user_cfg, executors, guards
                )
                if not acc_key:
                    continue

                ex = executors[acc_key]
                raw_msg = str(u.get("ctrader_status_msg") or "")
                if raw_msg.startswith("DEMO_TEST:"):
                    test_sym = (
                        "XAUUSD" if "XAUUSD" in raw_msg.upper() else "GBPUSD"
                    )
                    rt = LiveExecutionVerifier(executor=ex).run_demo_roundtrip_test(
                        symbol=test_sym
                    )
                    if rt.get("ok"):
                        done_msg = (
                            f"✅ Demo Test Verified ({rt['broker_symbol']}): "
                            f"#{rt['ticket']} • {rt['lots']}L @ {rt['entry']} "
                            f"(SL {rt['sl']} / TP {rt['tp']}) — Closed cleanly"
                        )
                    else:
                        done_msg = f"❌ Demo Test Failed ({test_sym}): {rt.get('error')}"
                    logging.info("[%s] %s", uname, done_msg)
                    _update_broker_telemetry(
                        cloud,
                        uname,
                        {
                            "ctrader_status": "CONNECTED",
                            "ctrader_status_msg": done_msg,
                            "ctrader_equity": round(float(ex.equity), 2),
                            "ctrader_last_scan": datetime.now(timezone.utc).isoformat(),
                        },
                    )
                    continue

                if weekend:
                    _update_broker_telemetry(
                        cloud,
                        uname,
                        {
                            "ctrader_status": "CONNECTED",
                            "ctrader_status_msg": "Connected • Market Closed (Weekend)",
                            "ctrader_equity": round(float(ex.equity), 2),
                            "ctrader_last_scan": datetime.now(timezone.utc).isoformat(),
                        },
                    )
                    continue

                if not user_cfg.get("bot_running", True):
                    _update_broker_telemetry(
                        cloud,
                        uname,
                        {
                            "ctrader_status": "CONNECTED",
                            "ctrader_status_msg": "Connected • Engine Paused",
                            "ctrader_equity": round(float(ex.equity), 2),
                            "ctrader_last_scan": datetime.now(timezone.utc).isoformat(),
                        },
                    )
                    continue

                if not ex.ensure_connected():
                    continue

                guard = guards[acc_key]
                guard.risk_per_trade_pct = float(user_cfg["risk_per_trade_pct"])
                guard.max_daily_trades = int(user_cfg["max_daily_trades"])
                guard.max_open_trades = int(user_cfg["max_open_trades"])
                guard.daily_loss_limit_pct = float(
                    user_cfg["daily_loss_limit_pct"]
                )
                min_rr_val = float(user_cfg["min_rr"])

                ex.refresh_account_and_positions()
                time.sleep(1.0)
                merged_pnl_map.update(ex.closed_pnl_by_position)
                for pos in ex.open_positions:
                    if pos.get("ticket"):
                        all_open_tickets.add(int(pos["ticket"]))

                latest_prices = {}
                for symbol in ("GBPUSD", "XAUUSD"):
                    m5 = ex.get_ohlcv(symbol, ProtoOATrendbarPeriod.M5, 250)
                    m15 = ex.get_ohlcv(symbol, ProtoOATrendbarPeriod.M15, 250)
                    h1 = ex.get_ohlcv(symbol, ProtoOATrendbarPeriod.H1, 250)
                    h4 = ex.get_ohlcv(symbol, ProtoOATrendbarPeriod.H4, 250)
                    if m5 is not None and not m5.empty:
                        latest_prices[symbol] = float(m5["close"].iloc[-1])
                    if any(df is None or len(df) < 210 for df in (m5, m15, h1, h4)):
                        continue

                    sig = evaluate_alms_setup(
                        m5, m15, h1, h4, min_rr=min_rr_val
                    ).get("signal")
                    if not sig:
                        continue
                    ai_prob = float(
                        ai_shadow.score_setup(m15, h1, h4, sig["rr"]).get(
                            "ai_win_prob", 0.0
                        )
                    )
                    spread_pips = ex.get_spread_pips(symbol)
                    if spread_pips is None:
                        continue
                    max_pips = 3.5 if symbol == "GBPUSD" else 6.0
                    approved, _ = guard.can_open_trade(
                        symbol=symbol,
                        current_equity=ex.equity,
                        open_positions=ex.open_positions,
                        spread_points=spread_pips,
                        max_allowed_spread=max_pips,
                    )
                    if not approved:
                        continue

                    order_res = ex.place_market_order(
                        symbol=symbol,
                        direction=sig["direction"],
                        stop_loss=sig["sl"],
                        take_profit=sig["tp"],
                        risk_pct=guard.risk_per_trade_pct,
                    )
                    if not order_res["ok"]:
                        continue

                    guard.record_trade_opened(symbol)
                    all_open_tickets.add(int(order_res["ticket"]))
                    spec = ex.specs.get(symbol)
                    d = spec.digits if spec else (5 if symbol == "GBPUSD" else 2)
                    cloud.log_trade(
                        {
                            "username": uname,
                            "ticket": order_res["ticket"],
                            "symbol": symbol,
                            "direction": sig["direction"],
                            "lots": order_res["lots"],
                            "entry_price": round(order_res["entry"], d),
                            "stop_loss": round(sig["sl"], d),
                            "take_profit": round(sig["tp"], d),
                            "rr_ratio": sig["rr"],
                            "ai_win_prob": ai_prob,
                            "status": "OPEN",
                        }
                    )
                    if chat_id:
                        send_telegram_signal(
                            symbol=symbol,
                            direction=sig["direction"],
                            entry=order_res["entry"],
                            sl=sig["sl"],
                            tp=sig["tp"],
                            rr=sig["rr"],
                            lots=order_res["lots"],
                            ai_prob=ai_prob,
                            username=uname,
                            is_live=is_live,
                            chat_id=chat_id,
                        )

                if latest_prices and ex.open_positions:
                    ex.trail_breakeven_positions(latest_prices)

                _update_broker_telemetry(
                    cloud,
                    uname,
                    {
                        "ctrader_status": "CONNECTED",
                        "ctrader_status_msg": "Connected • Scanning GBPUSD & XAUUSD",
                        "ctrader_equity": round(float(ex.equity), 2),
                        "ctrader_last_scan": datetime.now(timezone.utc).isoformat(),
                    },
                )

            if weekend:
                time.sleep(300)
                continue

            scan_public_market_signals(cloud, ai_shadow, telegram_sent_cache)
            sync_closed_ctrader_trades(cloud, all_open_tickets, merged_pnl_map)
            time.sleep(60)
        except Exception as loop_err:
            logging.error(f"Worker cycle error: {loop_err}")
            time.sleep(15)

if __name__ == "__main__":
    run_ctrader_cloud_loop()

