import os
import sys
import time
import logging
from datetime import datetime, timezone
import pandas as pd
import yfinance as yf

from core.alms_engine import evaluate_alms_setup
from ai.setup_classifier import AFISShadowClassifier
from execution.multi_user_runner import MultiUserCTraderRunner
from execution.runner_registry import register_runner
from execution.worker_sharding import WorkerShardCoordinator
from data.cloud_sync import AFISCloudSync
from utils.telegram_alert import (
    send_closed_trade_telegram,
    send_telegram_signal,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
    force=True,
)

ALLOWED_TRADE_PAIRS = ("TRADE ALL", "GBPUSD", "XAUUSD")


def _normalize_trade_pair(value: object) -> str:
    cleaned = str(value or "TRADE ALL").strip().upper()
    return cleaned if cleaned in ALLOWED_TRADE_PAIRS else "TRADE ALL"


def _pair_allowed_for_mode(symbol: str, trade_pair: str) -> bool:
    mode = _normalize_trade_pair(trade_pair)
    return mode == "TRADE ALL" or mode == str(symbol or "").strip().upper()


def _is_market_weekend(now_utc: datetime) -> bool:
    return (
        (now_utc.weekday() == 4 and now_utc.hour >= 21)
        or now_utc.weekday() == 5
        or (now_utc.weekday() == 6 and now_utc.hour < 21)
    )


def scan_public_market_signals(
    cloud: AFISCloudSync,
    shard: WorkerShardCoordinator,
    ai_shadow: AFISShadowClassifier,
    sent_cache: dict,
) -> dict:
    """
    Evaluates GBPUSD & XAUUSD market setups, sends public Telegram scanner alerts
    (as Account: AFISBot), and returns qualified setups so all worker shards
    can execute them on active cTrader accounts without feed-mismatch misses.
    """
    qualified_signals: dict = {}
    recipients = (
        shard.fetch_paginated_telegram_recipients(cloud)
        if shard.is_leader
        else []
    )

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

            ev = evaluate_alms_setup(m5, m15, h1, h4, min_rr=5.0, symbol=sym)
            sig = ev.get("signal")
            if not sig:
                continue

            ai_prob = float(
                ai_shadow.score_setup(m15, h1, h4, sig["rr"]).get(
                    "ai_win_prob", 0.0
                )
            )
            qualified_signals[sym] = {
                **sig,
                "ai_prob": ai_prob,
                "stage": ev.get("stage", ""),
            }

            if not shard.is_leader or not recipients:
                continue

            for rec in recipients:
                if not _pair_allowed_for_mode(sym, rec.get("trade_pair")):
                    continue
                max_user_rr = max(2.0, min(5.0, float(rec.get("min_rr") or 2.0)))
                capped_rr = min(sig["rr"], max_user_rr)
                risk_d = abs(sig["entry"] - sig["sl"])
                capped_tp = (
                    (sig["entry"] + capped_rr * risk_d)
                    if sig["direction"] == "BUY"
                    else (sig["entry"] - capped_rr * risk_d)
                )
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
                    tp=capped_tp,
                    rr=capped_rr,
                    lots=0.0,
                    ai_prob=ai_prob,
                    username="AFISBot",
                    is_live=False,
                    chat_id=rec["chat_id"],
                ):
                    sent_cache[key] = now_ts
        except Exception as e:
            logging.warning(f"Public scanner warning ({sym}): {e}")

    return qualified_signals

def sync_closed_ctrader_trades(
    cloud: AFISCloudSync,
    shard: WorkerShardCoordinator,
    active_tickets: set,
    pnl_map: dict,
    chat_by_user: dict,
) -> None:
    if not cloud.client:
        return
    try:
        res = (
            cloud.client.table("afis_trades")
            .select("id,ticket,username,symbol,direction,lots,entry_price,stop_loss,take_profit,rr_ratio")
            .eq("status", "OPEN")
            .execute()
        )

        for row in res.data or []:
            uname = str(row.get("username") or "").strip()
            if uname and not shard.owns_username(uname):
                continue
            ticket = row.get("ticket")
            if ticket and int(ticket) not in active_tickets:
                t_int = int(ticket)
                if t_int in pnl_map:
                    net_pnl = round(float(pnl_map.pop(t_int)), 2)
                    status = "WIN" if net_pnl > 0 else ("LOSS" if net_pnl < 0 else "BE")
                    upd = {"status": status, "pnl": net_pnl}
                else:
                    net_pnl = None
                    status = "CLOSED"
                    upd = {"status": status}

                cloud.client.table("afis_trades").update(upd).eq(
                    "id", row["id"]
                ).execute()

                cid = chat_by_user.get(uname, "")
                if cid:
                    send_closed_trade_telegram(
                        chat_id=cid,
                        username=uname,
                        symbol=str(row.get("symbol") or ""),
                        direction=str(row.get("direction") or ""),
                        ticket=t_int,
                        status=status,
                        net_pnl=net_pnl,
                    )
    except Exception as e:
        logging.warning(f"Closed trade sync warning: {e}")


def run_ctrader_cloud_loop():
    cloud = AFISCloudSync()
    ai_shadow = AFISShadowClassifier()
    shard = WorkerShardCoordinator()
    runner = MultiUserCTraderRunner()
    register_runner(runner)
    telegram_sent_cache = {}
    admin_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    idx, total = shard.heartbeat_and_resolve_shard(cloud, active_count=0)
    logging.info(
        "Starting AFIS Sharded Worker [%s] (Shard %d/%d)...",
        shard.worker_id,
        idx + 1,
        total,
    )

    while True:
        try:
            now = datetime.now(timezone.utc)
            weekend = _is_market_weekend(now)

            if not cloud.is_connected():
                cloud = AFISCloudSync()

            idx, total = shard.heartbeat_and_resolve_shard(
                cloud, active_count=len(runner.executors)
            )
            active_users = shard.fetch_shard_ctrader_accounts(cloud)
            logging.info(
                "[Shard %d/%d] Processing %d active accounts",
                idx + 1,
                total,
                len(active_users),
            )

            chat_by_user = {}
            for u in active_users:
                uname = str(u.get("username") or "").strip()
                is_own = bool(u.get("is_owner", False))
                cid = str(
                    u.get("telegram_chat_id") or (admin_chat if is_own else "")
                ).strip()
                if uname and cid:
                    chat_by_user[uname] = cid

            shared_signals = (
                {}
                if weekend
                else scan_public_market_signals(
                    cloud, shard, ai_shadow, telegram_sent_cache
                )
            )

            all_open_tickets: set = set()
            merged_pnl_map: dict = {}
            for u in active_users:
                uname = str(u.get("username") or "").strip()
                user_cfg = cloud.get_user_settings(uname) if uname else {}
                mode = _normalize_trade_pair(
                    u.get("trade_pair") or user_cfg.get("trade_pair")
                )
                user_signals = {
                    sym: sig
                    for sym, sig in shared_signals.items()
                    if _pair_allowed_for_mode(sym, mode)
                }
                u_tickets, u_pnl = runner.run_cycle(
                    cloud=cloud,
                    ai_shadow=ai_shadow,
                    active_users=[u],
                    weekend=weekend,
                    admin_chat=admin_chat,
                    shared_signals=user_signals,
                )
                all_open_tickets.update(u_tickets)
                merged_pnl_map.update(u_pnl)

            if weekend:
                time.sleep(300)
                continue

            sync_closed_ctrader_trades(
                cloud, shard, all_open_tickets, merged_pnl_map, chat_by_user
            )
            time.sleep(60)
        except Exception as loop_err:
            logging.error(f"Worker cycle error: {loop_err}")
            time.sleep(15)


if __name__ == "__main__":
    run_ctrader_cloud_loop()
