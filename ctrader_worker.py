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
from execution.worker_sharding import WorkerShardCoordinator
from data.cloud_sync import AFISCloudSync
from utils.telegram_alert import send_telegram_signal

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
    force=True,
)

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
) -> None:
    if not shard.is_leader:
        return
    recipients = shard.fetch_paginated_telegram_recipients(cloud)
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
    cloud: AFISCloudSync,
    shard: WorkerShardCoordinator,
    active_tickets: set,
    pnl_map: dict,
) -> None:
    if not cloud.client:
        return
    try:
        res = (
            cloud.client.table("afis_trades")
            .select("id,ticket,username")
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

def run_ctrader_cloud_loop():
    cloud = AFISCloudSync()
    ai_shadow = AFISShadowClassifier()
    shard = WorkerShardCoordinator()
    runner = MultiUserCTraderRunner()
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

            all_open_tickets, merged_pnl_map = runner.run_cycle(
                cloud=cloud,
                ai_shadow=ai_shadow,
                active_users=active_users,
                weekend=weekend,
                admin_chat=admin_chat,
            )

            if weekend:
                time.sleep(300)
                continue

            scan_public_market_signals(
                cloud, shard, ai_shadow, telegram_sent_cache
            )
            sync_closed_ctrader_trades(
                cloud, shard, all_open_tickets, merged_pnl_map
            )
            time.sleep(60)
        except Exception as loop_err:
            logging.error(f"Worker cycle error: {loop_err}")
            time.sleep(15)

if __name__ == "__main__":
    run_ctrader_cloud_loop()

