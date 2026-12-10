import os
import sys
import time
import logging
from datetime import datetime, timezone
import pandas as pd
import yfinance as yf

from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOATrendbarPeriod
from core.alms_engine import evaluate_alms_setup
from ai.setup_classifier import AFISShadowClassifier
from risk.safety_guard import AFISSafetyGuard
from execution.ctrader_executor import CTraderOpenAPIExecutor
from data.cloud_sync import AFISCloudSync
from utils.telegram_alert import send_telegram_signal
from routes.shared import templates as shared_templates
from utils.telegram_links import get_telegram_links

shared_templates.env.globals["get_telegram_links"] = get_telegram_links

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
    force=True,
)


def load_active_ctrader_accounts(cloud: AFISCloudSync) -> list:
    accounts = []
    now_utc = datetime.now(timezone.utc)
    if cloud.client:
        res = cloud.client.table("afis_users").select("*").eq("license_active", True).execute()
        for row in res.data or []:
            if not row.get("is_owner", False) and row.get("expires_at"):
                exp = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
                if exp <= now_utc:
                    continue
            if row.get("ctrader_client_id") and row.get("ctrader_access_token") and row.get("ctrader_account_id"):
                accounts.append(row)
    return accounts


def load_licensed_telegram_recipients(cloud: AFISCloudSync) -> list[dict]:
    """Returns only active, non-expired users (plus Admin) whose engine switch is ON."""
    recipients = []
    now_utc = datetime.now(timezone.utc)
    admin_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    admin_added = False

    if cloud.client:
        res = cloud.client.table("afis_users").select(
            "username, is_owner, license_active, expires_at, telegram_chat_id"
        ).execute()
        for row in res.data or []:
            uname = row.get("username", "")
            is_own = bool(row.get("is_owner", False))

            if not is_own:
                if not row.get("license_active", False):
                    continue
                if row.get("expires_at"):
                    exp = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
                    if exp <= now_utc:
                        continue

            user_cfg = cloud.get_user_settings(uname)
            if not user_cfg.get("bot_running", True):
                continue

            cid = str(row.get("telegram_chat_id") or (admin_chat if is_own else "")).strip()
            if cid:
                recipients.append({
                    "username": uname,
                    "chat_id": cid,
                    "min_rr": float(user_cfg.get("min_rr", 2.0) or 2.0),
                })
                if cid == admin_chat:
                    admin_added = True

    if admin_chat and not admin_added:
        recipients.append({"username": "admin", "chat_id": admin_chat, "min_rr": 2.0})
    return recipients

def scan_public_market_signals(
    cloud: AFISCloudSync,
    ai_shadow: AFISShadowClassifier,
    sent_cache: dict,
) -> None:
    """Scans GBPUSD & XAUUSD and sends Telegram alerts only to active, licensed recipients."""
    recipients = load_licensed_telegram_recipients(cloud)
    if not recipients:
        return

    pairs = {"GBPUSD": "GBPUSD=X", "XAUUSD": "GC=F"}
    agg = {"open": "first", "high": "max", "low": "min", "close": "last"}
    now_ts = time.time()

    for sym, ticker in pairs.items():
        try:
            raw_m5 = yf.download(ticker, period="10d", interval="5m", auto_adjust=True, progress=False)
            if raw_m5 is None or raw_m5.empty:
                continue
            if isinstance(raw_m5.columns, pd.MultiIndex):
                raw_m5.columns = raw_m5.columns.get_level_values(0)
            m5 = raw_m5.rename(columns={"Open": "open", "High": "high", "Low": "low", "Close": "close"})[["open", "high", "low", "close"]].dropna()

            raw_1h = yf.download(ticker, period="60d", interval="1h", auto_adjust=True, progress=False)
            if raw_1h is None or raw_1h.empty:
                continue
            if isinstance(raw_1h.columns, pd.MultiIndex):
                raw_1h.columns = raw_1h.columns.get_level_values(0)
            h1 = raw_1h.rename(columns={"Open": "open", "High": "high", "Low": "low", "Close": "close"})[["open", "high", "low", "close"]].dropna()

            m15 = m5.resample("15min").agg(agg).dropna()
            h4 = h1.resample("4h").agg(agg).dropna()
            if any(len(df) < 50 for df in [m5, m15, h1, h4]):
                continue

            res = evaluate_alms_setup(m5, m15, h1, h4, min_rr=2.0)
            sig = res.get("signal")
            if not sig:
                continue

            ai_eval = ai_shadow.score_setup(m15, h1, h4, sig["rr"])
            ai_prob = float(ai_eval.get("ai_win_prob", 0.0))

            for rec in recipients:
                if sig["rr"] < rec["min_rr"]:
                    continue
                cache_key = f"{rec['chat_id']}_{sym}_{sig['direction']}_{round(sig['entry'], 4)}"
                if now_ts - sent_cache.get(cache_key, 0) < 900:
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
                    sent_cache[cache_key] = now_ts
                    logging.info(f"[Telegram Scanner] Sent {sym} {sig['direction']} to {rec['username']}")
        except Exception as e:
            logging.warning(f"Public scanner warning ({sym}): {e}")


def sync_closed_ctrader_trades(cloud: AFISCloudSync, active_tickets: set, pnl_map: dict) -> None:
    if not cloud.client:
        return
    try:
        res = cloud.client.table("afis_trades").select("id,ticket").eq("status", "OPEN").execute()
        for row in res.data or []:
            ticket = row.get("ticket")
            if ticket and int(ticket) not in active_tickets:
                t_int = int(ticket)
                if t_int in pnl_map:
                    net_pnl = pnl_map.pop(t_int)
                    status = "WIN" if net_pnl > 0 else "LOSS"
                    cloud.client.table("afis_trades").update(
                        {"status": status, "pnl": round(net_pnl, 2)}
                    ).eq("id", row["id"]).execute()
                else:
                    cloud.client.table("afis_trades").update({"status": "CLOSED"}).eq("id", row["id"]).execute()
    except Exception as e:
        logging.warning(f"Closed trade sync warning: {e}")

def run_ctrader_cloud_loop():
    logging.info("Starting AFIS v1.0 Multi-Account cTrader & Telegram Signal Worker...")
    cloud = AFISCloudSync()
    ai_shadow = AFISShadowClassifier()
    executors = {}
    guards = {}
    telegram_sent_cache = {}
    admin_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    while True:
        try:
            now = datetime.now(timezone.utc)
            if (now.weekday() == 4 and now.hour >= 21) or now.weekday() == 5 or (now.weekday() == 6 and now.hour < 21):
                time.sleep(300)
                continue

            if not cloud.is_connected():
                cloud = AFISCloudSync()

            scan_public_market_signals(cloud, ai_shadow, telegram_sent_cache)

            active_users = load_active_ctrader_accounts(cloud)
            if not active_users:
                logging.info("Scanner active (license-gated Telegram alerts ON). Waiting 60s...")
                time.sleep(60)
                continue

            all_open_tickets = set()
            merged_pnl_map = {}

            for u in active_users:
                uname = u["username"]
                is_own = bool(u.get("is_owner", False))
                user_cfg = cloud.get_user_settings(uname)
                if not user_cfg.get("bot_running", True):
                    continue

                user_chat_id = str(u.get("telegram_chat_id") or (admin_chat if is_own else "")).strip()
                acc_key = str(u["ctrader_account_id"])
                is_live_acc = bool(u.get("ctrader_is_live", False))

                if acc_key not in executors:
                    ex = CTraderOpenAPIExecutor(
                        client_id=u["ctrader_client_id"],
                        client_secret=u["ctrader_client_secret"],
                        access_token=u["ctrader_access_token"],
                        account_id=int(u["ctrader_account_id"]),
                        is_live=is_live_acc,
                    )
                    if ex.start():
                        executors[acc_key] = ex
                        guards[acc_key] = AFISSafetyGuard(risk_per_trade_pct=float(user_cfg["risk_per_trade_pct"]))
                        logging.info(f"Connected to cTrader Account {acc_key} [{uname}]")
                    else:
                        logging.warning(f"cTrader authentication failed for account {acc_key} [{uname}].")
                        continue

                ex = executors[acc_key]
                if not ex.ensure_connected():
                    continue

                guard = guards[acc_key]
                guard.risk_per_trade_pct = float(user_cfg["risk_per_trade_pct"])
                guard.max_daily_trades = int(user_cfg["max_daily_trades"])
                guard.max_open_trades = int(user_cfg["max_open_trades"])
                guard.daily_loss_limit_pct = float(user_cfg["daily_loss_limit_pct"])
                min_rr_val = float(user_cfg["min_rr"])

                ex.refresh_account_and_positions()
                time.sleep(1.0)
                merged_pnl_map.update(ex.closed_pnl_by_position)

                for pos in ex.open_positions:
                    if pos.get("ticket"):
                        all_open_tickets.add(int(pos["ticket"]))

                latest_prices = {}
                for symbol in ["GBPUSD", "XAUUSD"]:
                    m5 = ex.get_ohlcv(symbol, ProtoOATrendbarPeriod.M5, 250)
                    m15 = ex.get_ohlcv(symbol, ProtoOATrendbarPeriod.M15, 250)
                    h1 = ex.get_ohlcv(symbol, ProtoOATrendbarPeriod.H1, 250)
                    h4 = ex.get_ohlcv(symbol, ProtoOATrendbarPeriod.H4, 250)

                    if m5 is not None and not m5.empty:
                        latest_prices[symbol] = float(m5["close"].iloc[-1])

                    if any(df is None or len(df) < 210 for df in [m5, m15, h1, h4]):
                        continue

                    result = evaluate_alms_setup(m5, m15, h1, h4, min_rr=min_rr_val)
                    signal = result.get("signal")
                    if not signal:
                        continue

                    ai_eval = ai_shadow.score_setup(m15, h1, h4, signal["rr"])
                    ai_prob = float(ai_eval.get("ai_win_prob", 0.0))

                    live_spread = ex.current_spread_points.get(symbol, 15)
                    max_spread = 35 if symbol == "GBPUSD" else 60
                    approved, reason = guard.can_open_trade(
                        symbol=symbol,
                        current_equity=ex.equity,
                        open_positions=ex.open_positions,
                        spread_points=live_spread,
                        max_allowed_spread=max_spread,
                    )
                    if not approved:
                        continue

                    order_res = ex.place_market_order(
                        symbol=symbol,
                        direction=signal["direction"],
                        entry_price=signal["entry"],
                        stop_loss=signal["sl"],
                        take_profit=signal["tp"],
                        risk_pct=guard.risk_per_trade_pct,
                    )

                    if order_res["ok"]:
                        guard.record_trade_opened(symbol)
                        all_open_tickets.add(int(order_res["ticket"]))
                        digits = 5 if symbol == "GBPUSD" else 2
                        cloud.log_trade({
                            "username": uname,
                            "ticket": order_res["ticket"],
                            "symbol": symbol,
                            "direction": signal["direction"],
                            "lots": order_res["lots"],
                            "entry_price": round(order_res["entry"], digits),
                            "stop_loss": round(signal["sl"], digits),
                            "take_profit": round(signal["tp"], digits),
                            "rr_ratio": signal["rr"],
                            "ai_win_prob": ai_prob,
                            "status": "OPEN",
                        })
                        if user_chat_id:
                            send_telegram_signal(
                                symbol=symbol,
                                direction=signal["direction"],
                                entry=order_res["entry"],
                                sl=signal["sl"],
                                tp=signal["tp"],
                                rr=signal["rr"],
                                lots=order_res["lots"],
                                ai_prob=ai_prob,
                                username=uname,
                                is_live=is_live_acc,
                                chat_id=user_chat_id,
                            )
                        logging.info(f"[{uname} | {symbol}] EXECUTED {signal['direction']} | Ticket: {order_res['ticket']}")

                if latest_prices and ex.open_positions:
                    ex.trail_breakeven_positions(latest_prices)

            sync_closed_ctrader_trades(cloud, all_open_tickets, merged_pnl_map)
            time.sleep(60)
        except Exception as loop_err:
            logging.error(f"Worker cycle error (recovering in 15s): {loop_err}")
            time.sleep(15)


if __name__ == "__main__":
    run_ctrader_cloud_loop()
