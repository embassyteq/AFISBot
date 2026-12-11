import os
import sys
import time
import logging
from datetime import datetime, timezone, timedelta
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
from data.cloud_sync import AFISCloudSync
from utils.telegram_alert import send_telegram_signal

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
    force=True,
)

REFRESH_BUFFER_SEC = 5 * 24 * 3600  # Renew 5 days before 30-day expiry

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

def _needs_ctrader_token_refresh(u: dict) -> bool:
    rt = str(u.get("ctrader_refresh_token") or "").strip()
    if not rt:
        return False
    raw_exp = u.get("ctrader_token_expires_at")
    if not raw_exp:
        return True
    try:
        exp = datetime.fromisoformat(str(raw_exp).replace("Z", "+00:00"))
        return (exp - datetime.now(timezone.utc)).total_seconds() <= REFRESH_BUFFER_SEC
    except Exception:
        return True

def _maybe_rotate_ctrader_token(
    cloud: AFISCloudSync, u: dict, ex: CTraderOpenAPIExecutor
) -> str:
    uname = u["username"]
    token = str(u.get("ctrader_access_token") or "").strip()
    rt = str(u.get("ctrader_refresh_token") or "").strip()
    if not _needs_ctrader_token_refresh(u):
        return token

    logging.info("Rotating 30-day cTrader token for [%s]...", uname)
    res = ex.refresh_access_token(rt, timeout=20.0)
    if res.get("ok"):
        new_access = res["access_token"]
        new_refresh = res["refresh_token"]
        expires_in = int(res.get("expires_in", 2628000))
        new_exp = (
            datetime.now(timezone.utc) + timedelta(seconds=expires_in)
        ).isoformat()

        # Persist immediately because old refresh_token is single-use
        _update_broker_telemetry(
            cloud,
            uname,
            {
                "ctrader_access_token": new_access,
                "ctrader_refresh_token": new_refresh,
                "ctrader_token_expires_at": new_exp,
            },
        )
        u["ctrader_access_token"] = new_access
        u["ctrader_refresh_token"] = new_refresh
        u["ctrader_token_expires_at"] = new_exp
        ex.access_token = new_access
        logging.info(
            "cTrader token auto-renewed for [%s] (expires %s)", uname, new_exp
        )
        return new_access

    logging.warning(
        "cTrader token rotation failed for [%s]: %s", uname, res.get("error")
    )
    return token

def load_active_ctrader_accounts(cloud: AFISCloudSync) -> list:
    accounts = []
    now_utc = datetime.now(timezone.utc)
    if not cloud.client:
        return accounts
    res = (
        cloud.client.table("afis_users")
        .select("*")
        .execute()
    )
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
            str(row.get("ctrader_access_token") or "").strip()
            or str(row.get("ctrader_refresh_token") or "").strip()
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

    old_ex = executors.get(raw_acc_key)
    if old_ex and (
        old_ex.client_id != cid
        or old_ex.client_secret != csec
        or old_ex.is_live != is_live
    ):
        old_ex.disconnect()
        executors.pop(raw_acc_key, None)
        guards.pop(raw_acc_key, None)

    if raw_acc_key in executors:
        ex = executors[raw_acc_key]
        fresh_token = _maybe_rotate_ctrader_token(cloud, u, ex)
        if not fresh_token:
            return None
        if getattr(ex, "_cred_sig", None) != (cid, csec, fresh_token, is_live):
            ex.disconnect()
            executors.pop(raw_acc_key, None)
            guards.pop(raw_acc_key, None)
        else:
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

    initial_token = str(u.get("ctrader_access_token") or "").strip()
    ex = CTraderOpenAPIExecutor(
        client_id=cid,
        client_secret=csec,
        access_token=initial_token,
        account_id=int(raw_acc_key),
        is_live=is_live,
    )

    fresh_token = _maybe_rotate_ctrader_token(cloud, u, ex)
    if not fresh_token:
        ex.disconnect()
        return None
    ex.access_token = fresh_token
    cred_sig = (cid, csec, fresh_token, is_live)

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
            upd["ctrader_token_expires_at"] = None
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

    ex._cred_sig = cred_sig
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
    logging.info("Connected ctid=%s [%s] (%s)", resolved_key, uname, val.get("id_note"))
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
                guard.update_equity(ex.equity)
                _update_broker_telemetry(
                    cloud,
                    uname,
                    {
                        "ctrader_status": "CONNECTED",
                        "ctrader_status_msg": f"Connected • cTID {acc_key}",
                        "ctrader_equity": round(float(ex.equity), 2),
                        "ctrader_last_scan": datetime.now(timezone.utc).isoformat(),
                    },
                )

                open_tickets, pnl_map = ex.get_open_positions_and_pnl()
                all_open_tickets.update(open_tickets)
                merged_pnl_map.update(pnl_map)
                ex.trail_breakeven_positions(trigger_r=1.0)

                for sym in ("GBPUSD", "XAUUSD"):
                    df_m5 = ex.get_bars(sym, "M5", count=180)
                    df_m15 = ex.get_bars(sym, "M15", count=180)
                    df_h1 = ex.get_bars(sym, "H1", count=180)
                    df_h4 = ex.get_bars(sym, "H4", count=180)
                    if any(
                        df is None or len(df) < 50
                        for df in (df_m5, df_m15, df_h1, df_h4)
                    ):
                        continue

                    min_rr = float(user_cfg.get("min_rr", 2.0) or 2.0)
                    sig = evaluate_alms_setup(
                        df_m5, df_m15, df_h1, df_h4, min_rr=min_rr
                    ).get("signal")
                    if not sig:
                        continue

                    ai_prob = float(
                        ai_shadow.score_setup(
                            df_m15, df_h1, df_h4, sig["rr"]
                        ).get("ai_win_prob", 0.0)
                    )
                    lots = guard.calculate_lot_size(
                        sym, sig["entry"], sig["sl"]
                    )
                    if lots <= 0 or not guard.can_open_trade(
                        len(open_tickets)
                    ):
                        continue

                    res = ex.place_market_order(
                        symbol=sym,
                        direction=sig["direction"],
                        volume_lots=lots,
                        sl=sig["sl"],
                        tp=sig["tp"],
                    )
                    if res.get("ok"):
                        ticket = res.get("ticket")
                        all_open_tickets.add(ticket)
                        cloud.log_trade(
                            username=uname,
                            symbol=sym,
                            direction=sig["direction"],
                            entry=sig["entry"],
                            sl=sig["sl"],
                            tp=sig["tp"],
                            lots=lots,
                            ticket=ticket,
                            is_live=is_live,
                        )
                        if chat_id:
                            send_telegram_signal(
                                symbol=sym,
                                direction=sig["direction"],
                                entry=sig["entry"],
                                sl=sig["sl"],
                                tp=sig["tp"],
                                rr=sig["rr"],
                                lots=lots,
                                ai_prob=ai_prob,
                                username=uname,
                                is_live=is_live,
                                chat_id=chat_id,
                            )

            sync_closed_ctrader_trades(cloud, all_open_tickets, merged_pnl_map)
            if not weekend:
                scan_public_market_signals(cloud, ai_shadow, telegram_sent_cache)

        except Exception as e:
            logging.error(f"Worker loop error: {e}", exc_info=True)

        time.sleep(60)


if __name__ == "__main__":
    run_ctrader_cloud_loop()
