import logging
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
    ProtoOATrendbarPeriod,
)

from ai.setup_classifier import AFISShadowClassifier
from core.alms_engine import evaluate_alms_setup
from data.cloud_sync import AFISCloudSync
from execution.ctrader_executor import CTraderOpenAPIExecutor
from execution.live_execution import LiveExecutionVerifier
from execution.worker_sharding import extract_inline_user_settings
from risk.safety_guard import AFISSafetyGuard
from utils.telegram_alert import send_telegram_signal

RENEW_WINDOW_SECONDS = 5 * 86400
MAX_CONCURRENT_USERS = int(os.getenv("MAX_CONCURRENT_USERS", "12"))
CONNECT_STAGGER_SECONDS = 0.15


class MultiUserCTraderRunner:
    """
    Concurrent, isolated multi-tenant execution manager for AFISBot.
    Manages per-user CTraderOpenAPIExecutor instances, duplicate-account
    guards, rate-limited handshakes, and automatic session cleanup.
    """

    def __init__(self, max_workers: int = MAX_CONCURRENT_USERS):
        self.max_workers = max(1, int(max_workers))
        self._pool_lock = threading.RLock()
        self._connect_pace_lock = threading.Lock()
        self._last_connect_ts = 0.0

        self.executors: Dict[str, CTraderOpenAPIExecutor] = {}
        self.guards: Dict[str, AFISSafetyGuard] = {}
        self.user_locks: Dict[str, threading.Lock] = {}
        self.ctid_owner: Dict[str, str] = {}
        self._live_ticket_meta: Dict[int, dict] = {}
        self._learned_live_tickets: set = set()

    def _get_user_lock(self, username: str) -> threading.Lock:
        with self._pool_lock:
            if username not in self.user_locks:
                self.user_locks[username] = threading.Lock()
            return self.user_locks[username]

    def _pace_connection(self) -> None:
        with self._connect_pace_lock:
            now = time.monotonic()
            wait = CONNECT_STAGGER_SECONDS - (now - self._last_connect_ts)
            if wait > 0:
                time.sleep(wait)
            self._last_connect_ts = time.monotonic()

    @staticmethod
    def _update_telemetry(
        cloud: AFISCloudSync, username: str, fields: dict
    ) -> None:
        if not cloud.client:
            return
        try:
            cloud.client.table("afis_users").update(fields).eq(
                "username", username
            ).execute()
        except Exception as e:
            logging.warning("Telemetry update warning [%s]: %s", username, e)

    def prune_inactive_users(self, active_usernames: set) -> None:
        with self._pool_lock:
            stale_users = [
                uname for uname in self.executors if uname not in active_usernames
            ]
            for uname in stale_users:
                ex = self.executors.pop(uname, None)
                self.guards.pop(uname, None)
                self.user_locks.pop(uname, None)
                for ctid, owner in list(self.ctid_owner.items()):
                    if owner == uname:
                        self.ctid_owner.pop(ctid, None)
                if ex is not None:
                    try:
                        ex.disconnect()
                    except Exception:
                        pass
                logging.info("Pruned inactive/re-sharded session [%s]", uname)

    @staticmethod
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
        self,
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

        self._update_telemetry(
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

    def _ensure_user_executor(
        self,
        cloud: AFISCloudSync,
        u: dict,
        user_cfg: dict,
    ) -> Optional[CTraderOpenAPIExecutor]:
        uname = u["username"]
        raw_acc_key = str(u["ctrader_account_id"]).strip()
        is_live = bool(u.get("ctrader_is_live", False))
        cid = u["ctrader_client_id"].strip()
        csec = u["ctrader_client_secret"].strip()
        tok = (u.get("ctrader_access_token") or "").strip()
        cred_sig = (cid, csec, tok, is_live)

        with self._pool_lock:
            existing_owner = self.ctid_owner.get(raw_acc_key)
            if existing_owner and existing_owner != uname:
                self._update_telemetry(
                    cloud,
                    uname,
                    {
                        "ctrader_status": "REJECTED",
                        "ctrader_status_msg": "Rejected (Account ID already active on another user)",
                        "ctrader_last_scan": datetime.now(timezone.utc).isoformat(),
                    },
                )
                return None
            old_ex = self.executors.get(uname)

        if old_ex and getattr(old_ex, "_cred_sig", None) != cred_sig:
            old_ex.disconnect()
            with self._pool_lock:
                self.executors.pop(uname, None)
                self.guards.pop(uname, None)
            old_ex = None

        if old_ex is not None:
            if self._token_needs_renewal(u):
                if self._attempt_token_renewal(cloud, u, old_ex):
                    old_ex.disconnect()
                    old_ex.start()
            if not old_ex.authenticated and not old_ex.start():
                self._update_telemetry(
                    cloud,
                    uname,
                    {
                        "ctrader_status": "REJECTED",
                        "ctrader_status_msg": f"Symbol sync failed ({old_ex.last_error or 'timeout'})",
                        "ctrader_last_scan": datetime.now(timezone.utc).isoformat(),
                    },
                )
                return None
            return old_ex

        self._pace_connection()
        ex = CTraderOpenAPIExecutor(
            client_id=cid,
            client_secret=csec,
            access_token=tok,
            account_id=int(raw_acc_key),
            is_live=is_live,
        )
        if not tok or self._token_needs_renewal(u):
            self._attempt_token_renewal(cloud, u, ex)

        val = ex.validate_credentials(timeout=25.0)
        if not val.get("ok") and val.get("wipe_token"):
            if self._attempt_token_renewal(cloud, u, ex):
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
            self._update_telemetry(cloud, uname, upd)
            return None

        resolved_key = str(val.get("resolved_ctid") or raw_acc_key)
        with self._pool_lock:
            owner_check = self.ctid_owner.get(resolved_key)
            if owner_check and owner_check != uname:
                ex.disconnect()
                self._update_telemetry(
                    cloud,
                    uname,
                    {
                        "ctrader_status": "REJECTED",
                        "ctrader_status_msg": "Rejected (Account ID already active on another user)",
                        "ctrader_last_scan": datetime.now(timezone.utc).isoformat(),
                    },
                )
                return None
            self.ctid_owner[resolved_key] = uname

        if val.get("id_note") == "broker_login_given":
            self._update_telemetry(
                cloud, uname, {"ctrader_account_id": resolved_key}
            )

        ex._cred_sig = (cid, csec, ex.access_token.strip(), is_live)
        with self._pool_lock:
            self.executors[uname] = ex
            self.guards[uname] = AFISSafetyGuard(
                risk_per_trade_pct=float(user_cfg["risk_per_trade_pct"])
            )

        if not ex.start():
            self._update_telemetry(
                cloud,
                uname,
                {
                    "ctrader_status": "REJECTED",
                    "ctrader_status_msg": f"Symbol sync failed ({ex.last_error or 'timeout'})",
                    "ctrader_last_scan": datetime.now(timezone.utc).isoformat(),
                },
            )
            return None

        self._update_telemetry(
            cloud,
            uname,
            {
                "ctrader_status": "CONNECTED",
                "ctrader_status_msg": f"Connected • cTID {resolved_key}",
                "ctrader_equity": round(float(ex.equity), 2),
                "ctrader_last_scan": datetime.now(timezone.utc).isoformat(),
            },
        )
        logging.info("Connected ctid=%s [%s]", resolved_key, uname)
        return ex

    @staticmethod
    def _sync_user_deal_timestamps(
        cloud: AFISCloudSync, uname: str, ex: CTraderOpenAPIExecutor
    ) -> None:
        if not cloud.client:
            return
        try:
            recent_rows = (
                cloud.client.table("afis_trades")
                .select("id,ticket,created_at,status,pnl")
                .eq("username", uname)
                .order("id", desc=True)
                .limit(25)
                .execute()
                .data
                or []
            )
            if not any(r.get("ticket") for r in recent_rows):
                return
            deals = ex.fetch_historical_deals(days=14, timeout=8.0)
            if not deals:
                return
            for r in recent_rows:
                t_id = int(r.get("ticket") or 0)
                d_info = deals.get(t_id)
                if not d_info:
                    continue
                real_iso = d_info.get("close_iso") or d_info.get("open_iso")
                upd_fields = {}
                if real_iso and str(r.get("created_at") or "")[:19] != real_iso[:19]:
                    upd_fields["created_at"] = real_iso
                if d_info.get("pnl") is not None and r.get("pnl") is None:
                    net_p = float(d_info["pnl"])
                    upd_fields["pnl"] = net_p
                    upd_fields["status"] = (
                        "WIN" if net_p > 0 else ("LOSS" if net_p < 0 else "BE")
                    )
                if upd_fields:
                    cloud.client.table("afis_trades").update(upd_fields).eq(
                        "id", r["id"]
                    ).execute()
        except Exception as sync_ts_err:
            logging.warning(
                "Deal timestamp sync warning [%s]: %s", uname, sync_ts_err
            )

    def _record_closed_live_trades(
        self, ai_shadow: AFISShadowClassifier, pnl_map: dict
    ) -> None:
        """Feeds real entry features of newly closed live cTrader positions into AI memory."""
        if not pnl_map or not hasattr(ai_shadow, "observe_closed_trade"):
            return
        updated = False
        with self._pool_lock:
            for raw_tid, net_pnl in pnl_map.items():
                tid = int(raw_tid)
                if tid in self._learned_live_tickets or tid not in self._live_ticket_meta:
                    continue
                meta = self._live_ticket_meta.pop(tid)
                self._learned_live_tickets.add(tid)
                res_lbl = "TP" if float(net_pnl) > 0 else ("SL" if float(net_pnl) < 0 else "BE")
                ai_shadow.observe_closed_trade(
                    symbol=meta["symbol"],
                    direction=meta["direction"],
                    entry_time=meta["entry_time"],
                    entry=meta["entry"],
                    sl=meta["sl"],
                    tp=meta["tp"],
                    rr=meta["rr"],
                    pnl=float(net_pnl),
                    result=res_lbl,
                    features=meta.get("features"),
                    setup_model=meta.get("setup_model", ""),
                )
                updated = True
        if updated and hasattr(ai_shadow, "_fit_from_records"):
            ai_shadow._fit_from_records(list(AFISShadowClassifier._SHARED_SCAN_MEMORY.values()))
            ai_shadow._save_local_backup()

    def _process_single_user(
        self,
        cloud: AFISCloudSync,
        ai_shadow: AFISShadowClassifier,
        u: dict,
        weekend: bool,
        admin_chat: str,
        shared_signals: dict,
    ) -> Tuple[set, dict]:
        uname = u["username"]
        lock = self._get_user_lock(uname)
        if not lock.acquire(blocking=False):
            logging.info("Skipping overlapping cycle [%s]", uname)
            return set(), {}

        open_tickets: set = set()
        pnl_map: dict = {}
        try:
            is_own = bool(u.get("is_owner", False))
            user_cfg = extract_inline_user_settings(u)
            chat_id = str(
                u.get("telegram_chat_id") or (admin_chat if is_own else "")
            ).strip()
            is_live = bool(u.get("ctrader_is_live", False))

            ex = self._ensure_user_executor(cloud, u, user_cfg)
            if not ex:
                return open_tickets, pnl_map

            self._sync_user_deal_timestamps(cloud, uname, ex)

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
                self._update_telemetry(
                    cloud,
                    uname,
                    {
                        "ctrader_status": "CONNECTED",
                        "ctrader_status_msg": done_msg,
                        "ctrader_equity": round(float(ex.equity), 2),
                        "ctrader_last_scan": datetime.now(timezone.utc).isoformat(),
                    },
                )
                return open_tickets, pnl_map

            if weekend:
                self._update_telemetry(
                    cloud,
                    uname,
                    {
                        "ctrader_status": "CONNECTED",
                        "ctrader_status_msg": "Market Closed (Weekend) — no trades placed until Sunday 21:00 UTC",
                        "ctrader_equity": round(float(ex.equity), 2),
                        "ctrader_last_scan": datetime.now(timezone.utc).isoformat(),
                    },
                )
                return open_tickets, pnl_map

            if not user_cfg.get("bot_running", True):
                self._update_telemetry(
                    cloud,
                    uname,
                    {
                        "ctrader_status": "CONNECTED",
                        "ctrader_status_msg": "Engine Paused — tap Start Engine to resume trade execution",
                        "ctrader_equity": round(float(ex.equity), 2),
                        "ctrader_last_scan": datetime.now(timezone.utc).isoformat(),
                    },
                )
                return open_tickets, pnl_map

            if not ex.ensure_connected():
                return open_tickets, pnl_map

            guard = self.guards[uname]
            guard.risk_per_trade_pct = float(user_cfg["risk_per_trade_pct"])
            guard.max_daily_trades = int(user_cfg["max_daily_trades"])
            guard.max_open_trades = int(user_cfg["max_open_trades"])
            guard.daily_loss_limit_pct = float(
                user_cfg["daily_loss_limit_pct"]
            )
            min_rr_val = float(user_cfg["min_rr"]) or 2.0
            max_tier_rr = max(2, min(5, int(math.floor(min_rr_val + 1e-9))))

            ex.refresh_account_and_positions()
            time.sleep(1.0)
            pnl_map.update(ex.closed_pnl_by_position)
            self._record_closed_live_trades(ai_shadow, pnl_map)
            for pos in ex.open_positions:
                if pos.get("ticket"):
                    open_tickets.add(int(pos["ticket"]))

            verifier = LiveExecutionVerifier(
                executor=ex, guard=guard, cloud=cloud
            )
            latest_prices = {}
            pair_notes = []
            for symbol in ("GBPUSD", "XAUUSD"):
                m5 = ex.get_ohlcv(symbol, ProtoOATrendbarPeriod.M5, 250)
                m15 = ex.get_ohlcv(symbol, ProtoOATrendbarPeriod.M15, 250)
                h1 = ex.get_ohlcv(symbol, ProtoOATrendbarPeriod.H1, 250)
                h4 = ex.get_ohlcv(symbol, ProtoOATrendbarPeriod.H4, 250)
                if m5 is not None and not m5.empty:
                    latest_prices[symbol] = float(m5["close"].iloc[-1])

                sig = None
                ai_prob = 0.0
                feat_arr = None
                stage_txt = "Syncing broker candles"
                has_full_bars = all(df is not None and len(df) >= 210 for df in (m5, m15, h1, h4))
                if has_full_bars:
                    ev = evaluate_alms_setup(
                        m5, m15, h1, h4, min_rr=min_rr_val, symbol=symbol
                    )
                    sig = ev.get("signal")
                    stage_txt = ev.get("stage", "Scanning")
                    if sig:
                        feat_arr = ai_shadow.extract_features(
                            m15, h1, h4, sig["rr"], direction=sig["direction"]
                        )
                        ai_prob = float(
                            ai_shadow.score_setup(
                                m15, h1, h4, sig["rr"],
                                symbol=symbol, direction=sig["direction"]
                            ).get("ai_win_prob", 0.0)
                        )

                if not sig and symbol in shared_signals:
                    sh = shared_signals[symbol]
                    capped_rr = float(min(max_tier_rr, max(2, int(round(sh["rr"])))))
                    risk_d = abs(float(sh["entry"]) - float(sh["sl"]))
                    with ex._lock:
                        b_bid = ex._latest_bid.get(symbol)
                        b_ask = ex._latest_ask.get(symbol)
                    broker_spot = (
                        (b_ask if sh["direction"] == "BUY" else b_bid)
                        or latest_prices.get(symbol)
                        or float(sh["entry"])
                    )
                    if risk_d > 0 and broker_spot > 0:
                        adj_sl = (
                            (broker_spot - risk_d)
                            if sh["direction"] == "BUY"
                            else (broker_spot + risk_d)
                        )
                        adj_tp = (
                            (broker_spot + capped_rr * risk_d)
                            if sh["direction"] == "BUY"
                            else (broker_spot - capped_rr * risk_d)
                        )
                        sig = {
                            "direction": sh["direction"],
                            "entry": float(broker_spot),
                            "sl": float(adj_sl),
                            "tp": float(adj_tp),
                            "rr": capped_rr,
                            "setup_model": sh.get("setup_model", "SHARED"),
                        }
                        if has_full_bars:
                            feat_arr = ai_shadow.extract_features(
                                m15, h1, h4, capped_rr, direction=sh["direction"]
                            )
                        ai_prob = float(sh.get("ai_prob", 0.0))

                if not sig:
                    pair_notes.append(f"{symbol}: {stage_txt}")
                    continue

                ai_ok, ai_reason = ai_shadow.evaluate_trade_filter(
                    symbol=symbol,
                    direction=sig["direction"],
                    rr_ratio=sig["rr"],
                    ai_win_prob=ai_prob,
                    sl=sig["sl"],
                    tp=sig["tp"],
                    is_backtest=False,
                    features=feat_arr,
                )
                if not ai_ok:
                    pair_notes.append(f"{symbol} skipped: {ai_reason}")
                    logging.warning("AI blocked [%s] %s: %s", uname, symbol, ai_reason)
                    continue

                exec_res = verifier.execute_verified_order(
                    symbol=symbol,
                    direction=sig["direction"],
                    stop_loss=sig["sl"],
                    take_profit=sig["tp"],
                    risk_pct=guard.risk_per_trade_pct,
                    username=uname,
                    rr_ratio=sig["rr"],
                    ai_win_prob=ai_prob,
                )
                if not exec_res.get("ok"):
                    err_reason = exec_res.get("error", "Rejected")
                    pair_notes.append(f"{symbol} skipped: {err_reason}")
                    logging.warning(
                        "Order skipped [%s] %s (%s): %s",
                        uname,
                        symbol,
                        exec_res.get("stage"),
                        err_reason,
                    )
                    continue

                tid = int(exec_res["ticket"])
                with self._pool_lock:
                    self._live_ticket_meta[tid] = {
                        "symbol": symbol,
                        "direction": sig["direction"],
                        "entry_time": exec_res.get("open_iso") or datetime.now(timezone.utc).isoformat(),
                        "entry": exec_res["entry"],
                        "sl": exec_res["sl"],
                        "tp": exec_res["tp"],
                        "rr": sig["rr"],
                        "setup_model": sig.get("setup_model", ""),
                        "features": [float(v) for v in feat_arr.flatten()] if feat_arr is not None else None,
                    }

                pair_notes.append(f"{symbol}: Placed #{tid} (1:{int(sig['rr'])})")
                open_tickets.add(tid)
                if chat_id:
                    send_telegram_signal(
                        symbol=symbol,
                        direction=sig["direction"],
                        entry=exec_res["entry"],
                        sl=exec_res["sl"],
                        tp=exec_res["tp"],
                        rr=sig["rr"],
                        lots=exec_res["lots"],
                        ai_prob=ai_prob,
                        username=uname,
                        is_live=is_live,
                        chat_id=chat_id,
                    )

            if latest_prices and ex.open_positions:
                ex.trail_breakeven_positions(latest_prices)

            status_line = " | ".join(pair_notes) if pair_notes else "Connected • Scanning GBPUSD & XAUUSD"
            self._update_telemetry(
                cloud,
                uname,
                {
                    "ctrader_status": "CONNECTED",
                    "ctrader_status_msg": status_line,
                    "ctrader_equity": round(float(ex.equity), 2),
                    "ctrader_last_scan": datetime.now(timezone.utc).isoformat(),
                },
            )
        except Exception as user_err:
            logging.error("User worker error [%s]: %s", uname, user_err)
        finally:
            lock.release()

        return open_tickets, pnl_map

    def run_cycle(
        self,
        cloud: AFISCloudSync,
        ai_shadow: AFISShadowClassifier,
        active_users: List[dict],
        weekend: bool,
        admin_chat: str,
        shared_signals: Optional[dict] = None,
    ) -> Tuple[set, dict]:
        ai_shadow.train_from_history(cloud)
        active_names = {u["username"] for u in active_users}
        self.prune_inactive_users(active_names)

        all_open_tickets: set = set()
        merged_pnl_map: dict = {}
        if not active_users:
            return all_open_tickets, merged_pnl_map

        worker_count = min(self.max_workers, len(active_users))
        with ThreadPoolExecutor(
            max_workers=worker_count, thread_name_prefix="afis-user"
        ) as pool:
            futures = {
                pool.submit(
                    self._process_single_user,
                    cloud,
                    ai_shadow,
                    u,
                    weekend,
                    admin_chat,
                    shared_signals or {},
                ): u["username"]
                for u in active_users
            }
            for fut in as_completed(futures):
                uname = futures[fut]
                try:
                    tickets, pnl = fut.result()
                    all_open_tickets.update(tickets)
                    merged_pnl_map.update(pnl)
                except Exception as exc:
                    logging.error(
                        "Concurrent worker exception [%s]: %s", uname, exc
                    )

        return all_open_tickets, merged_pnl_map
