from __future__ import annotations
import hashlib
import json
import logging
import os
import threading
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
from sklearn.ensemble import GradientBoostingClassifier, RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from core.alms_engine import compute_indicators

AI_MEMORY_USER = "__AI_SCAN_MEMORY__"
NY_TZ = ZoneInfo("America/New_York")
BACKUP_PATH = "/tmp/afis_ai_memory_backup.json"

class AFISShadowClassifier:
    """
    Evidence-Based Self-Learning AI Setup Evaluator.
    - Learns exclusively from real recorded entry features (zero synthetic/proxy fabrication).
    - Maintains separate per-symbol ensembles (GBPUSD vs XAUUSD).
    - Validates updates chronologically (80/20 walk-forward) with automatic rollback on degradation.
    - Detects repeating losing patterns via feature-vector cosine similarity.
    """
    _SHARED_SCAN_MEMORY: dict[str, dict] = {}
    _FEATURE_CACHE: dict[str, list[float]] = {}
    _LAST_CLOUD_SYNC_TS: float = 0.0
    _MEMORY_LOCK = threading.RLock()
    MAX_MEMORY_RECORDS = 10000
    FEATURE_COUNT = 17

    @classmethod
    def reset_memory(cls) -> None:
        with cls._MEMORY_LOCK:
            cls._SHARED_SCAN_MEMORY.clear()
            cls._FEATURE_CACHE.clear()
            cls._LAST_CLOUD_SYNC_TS = 0.0
        try:
            if os.path.exists(BACKUP_PATH):
                os.remove(BACKUP_PATH)
        except Exception:
            pass

    def __init__(self):
        self.symbol_models: dict[str, dict] = {}
        self.symbol_fitted: dict[str, bool] = {}
        self.symbol_val_score: dict[str, float] = {}
        self.loss_vectors: dict[str, list[tuple[np.ndarray, str]]] = {}
        self.win_vectors: dict[str, list[np.ndarray]] = {}
        self.loss_bucket_rates: dict[str, tuple[int, float, float]] = {}
        self.blocked_setups: set[str] = set()
        self.learned_samples: int = 0
        self.last_train_ts: float = 0.0
        self.loss_summary: str = "Evidence priors active (awaiting >=12 closed trades)"
        self._model_lock = threading.RLock()
        self._load_local_backup()

    @classmethod
    def _snapshot_memory(cls) -> list[dict]:
        with cls._MEMORY_LOCK:
            return list(cls._SHARED_SCAN_MEMORY.values())

    @staticmethod
    def _build_ensemble() -> dict:
        return {
            "rf": RandomForestClassifier(n_estimators=80, max_depth=4, min_samples_leaf=3, random_state=42),
            "gb": GradientBoostingClassifier(n_estimators=50, max_depth=2, learning_rate=0.05, random_state=42),
            "lr": make_pipeline(StandardScaler(), LogisticRegression(max_iter=300, C=0.5, random_state=42)),
        }

    @staticmethod
    def _norm_sym(symbol: str) -> str:
        s = str(symbol or "").upper().strip()
        if "XAU" in s or "GC" in s or "GOLD" in s:
            return "XAUUSD"
        if "GBP" in s and "USD" in s:
            return "GBPUSD"
        return ""

    @staticmethod
    def _session_info(dt_ref: datetime) -> tuple[str, float]:
        dt_ny = dt_ref.astimezone(NY_TZ) if dt_ref.tzinfo else dt_ref.replace(tzinfo=timezone.utc).astimezone(NY_TZ)
        hr = int(dt_ny.hour)
        if 8 <= hr < 12:
            return "NY_OVERLAP", 1.0
        if 3 <= hr < 8:
            return "LONDON", 0.85
        if 12 <= hr < 17:
            return "NEW_YORK", 0.75
        return "ASIA_OFFPEAK", 0.45

    @staticmethod
    def _setup_sig(sym: str, side: str, sl: float, tp: float) -> str:
        digits = 2 if "XAU" in sym.upper() else 5
        return f"{sym.upper().strip()}|{side.upper().strip()}|{round(float(sl), digits)}|{round(float(tp), digits)}"

    @staticmethod
    def _record_key(r: dict) -> str:
        sym = str(r.get("symbol") or "").upper().strip()
        side = str(r.get("direction") or "").upper().strip()
        raw_ticket = r.get("ticket")
        ticket = str(raw_ticket).strip() if raw_ticket not in (None, "", 0, "0") else ""
        username = str(r.get("username") or AI_MEMORY_USER).strip()
        if ticket and not ticket.startswith("-"):
            return f"{username}|{ticket}"
        ts = str(r.get("entry_time") or r.get("created_at") or "")[:24]
        sl_v = round(float(r.get("stop_loss") or r.get("sl") or 0.0), 6)
        event_id = str(r.get("setup_event_id") or "")
        return f"{username}|{sym}|{side}|{ts}|{sl_v}|{event_id}"

    @staticmethod
    def _synthetic_ticket(rk: str) -> int:
        digest = hashlib.sha256(rk.encode("utf-8")).hexdigest()
        return -(100_000_000 + (int(digest[:12], 16) % 899_999_999))

    def _save_local_backup(self) -> None:
        try:
            with AFISShadowClassifier._MEMORY_LOCK:
                memory = AFISShadowClassifier._SHARED_SCAN_MEMORY
                if len(memory) > AFISShadowClassifier.MAX_MEMORY_RECORDS:
                    ordered = sorted(
                        memory.items(),
                        key=lambda item: str(item[1].get("entry_time") or item[1].get("created_at") or ""),
                    )[-AFISShadowClassifier.MAX_MEMORY_RECORDS:]
                    AFISShadowClassifier._SHARED_SCAN_MEMORY = dict(ordered)
                    keep = set(AFISShadowClassifier._SHARED_SCAN_MEMORY)
                    AFISShadowClassifier._FEATURE_CACHE = {
                        k: v for k, v in AFISShadowClassifier._FEATURE_CACHE.items() if k in keep
                    }
                payload = {
                    "memory": AFISShadowClassifier._SHARED_SCAN_MEMORY,
                    "features": AFISShadowClassifier._FEATURE_CACHE,
                }
                with open(BACKUP_PATH, "w", encoding="utf-8") as f:
                    json.dump(payload, f)
        except Exception as exc:
            logging.warning("AI local backup write failed: %s", exc)

    def _load_local_backup(self) -> None:
        try:
            if os.path.exists(BACKUP_PATH):
                with open(BACKUP_PATH, "r", encoding="utf-8") as f:
                    payload = json.load(f)
                with AFISShadowClassifier._MEMORY_LOCK:
                    if isinstance(payload.get("memory"), dict):
                        AFISShadowClassifier._SHARED_SCAN_MEMORY.update(payload["memory"])
                    if isinstance(payload.get("features"), dict):
                        AFISShadowClassifier._FEATURE_CACHE.update(payload["features"])
                if AFISShadowClassifier._SHARED_SCAN_MEMORY:
                    self._fit_from_records(self._snapshot_memory())
        except Exception:
            pass

    def extract_features(
        self,
        m15: pd.DataFrame,
        h1: pd.DataFrame,
        h4: pd.DataFrame,
        rr_ratio: float,
        bar_time: datetime | None = None,
        direction: str = "",
        setup_context: dict | None = None,
    ) -> np.ndarray:
        # Strategy modules trim the final potentially-forming bar; AI must use the same bars.
        m15_c = m15.iloc[:-1].copy() if m15 is not None and len(m15) > 1 else m15
        h1_c = h1.iloc[:-1].copy() if h1 is not None and len(h1) > 1 else h1
        h4_c = h4.iloc[:-1].copy() if h4 is not None and len(h4) > 1 else h4
        if any(df is None or len(df) < 20 for df in (m15_c, h1_c, h4_c)):
            raise ValueError("Insufficient completed candles for AI feature extraction")
        m15_i = compute_indicators(m15_c).iloc[-1]
        h1_i = compute_indicators(h1_c).iloc[-1]
        h4_ind = compute_indicators(h4_c)
        h4_i = h4_ind.iloc[-1]

        atr_mean = float(h4_ind["atr_14"].tail(50).mean() or 1.0)
        atr_ratio = float(h4_i["atr_14"] / atr_mean) if atr_mean > 0 else 1.0
        slope_val = float(h1_i.get("ema_50_slope", 0.0) or 0.0)

        dt_ref = bar_time if bar_time is not None else datetime.now(timezone.utc)
        _, session_score = self._session_info(dt_ref)
        side = str(direction or "").upper().strip()
        if side not in ("BUY", "SELL"):
            raise ValueError("AI feature extraction requires BUY or SELL direction")
        dir_num = 1.0 if side == "BUY" else -1.0

        ctx = setup_context or {}
        m15_atr = float(m15_i.get("atr_14", 0.0) or 0.0)
        sweep_extreme = float(ctx.get("sweep_extreme") or 0.0)
        liquidity_level = float(ctx.get("liquidity_level") or 0.0)
        setup_model = str(ctx.get("setup_model") or "").upper()
        sweep_depth_atr = (
            abs(sweep_extreme - liquidity_level) / m15_atr
            if "REVERSAL" in setup_model and sweep_extreme > 0 and liquidity_level > 0 and m15_atr > 0
            else 0.0
        )
        setup_model_code = 1.0 if "REVERSAL" in setup_model else (-1.0 if "CONTINUATION" in setup_model else (0.5 if "BREAKOUT_RETEST" in setup_model else 0.0))
        h4_state = str(ctx.get("h4_state") or "").upper()
        h1_state = str(ctx.get("h1_state") or "").upper()
        bias_code = lambda value: 1.0 if value == "BULLISH" else (-1.0 if value == "BEARISH" else 0.0)
        stop_anchor = str(ctx.get("stop_anchor") or "").upper()
        stop_anchor_code = 1.0 if "M5" in stop_anchor else (-1.0 if "M15" in stop_anchor else 0.0)

        vec = [
            float(np.nan_to_num(h4_i["adx_14"], nan=20.0)),
            float(np.nan_to_num(h1_i["adx_14"], nan=20.0)),
            float(np.nan_to_num(m15_i["adx_14"], nan=20.0)),
            float(np.nan_to_num(h4_i["ema_sep_atr"], nan=0.5)),
            float(np.nan_to_num(h1_i["ema_sep_atr"], nan=0.5)),
            float(np.nan_to_num(atr_ratio, nan=1.0)),
            float(np.nan_to_num(slope_val, nan=0.0)),
            float(rr_ratio),
            float(session_score),
            dir_num,
            float(np.nan_to_num(sweep_depth_atr, nan=0.0)),
            float(np.nan_to_num(ctx.get("fvg_width_atr", 0.0), nan=0.0)),
            float(np.nan_to_num(ctx.get("displacement_atr", 0.0), nan=0.0)),
            setup_model_code,
            bias_code(h4_state),
            bias_code(h1_state),
            stop_anchor_code,
        ]
        return np.array([vec], dtype=float)

    def _prior_probability(self, X: np.ndarray) -> dict:
        """
        Deterministic evidence-based prior used ONLY when real closed-trade samples < 12.
        Never fabricates fake training rows.
        """
        h4_adx, h1_adx, m15_adx, h4_sep, h1_sep, atr_ratio, slope_v, rr_ratio, sess_sc, dir_num = X[0][:10]
        score = 0.52
        score += np.clip((h4_adx - 22.0) * 0.003, -0.06, 0.08)
        score += np.clip((h1_adx - 20.0) * 0.0025, -0.05, 0.07)
        score += np.clip((h4_sep - 0.6) * 0.03, -0.04, 0.06)
        score += (sess_sc - 0.70) * 0.12
        if atr_ratio > 2.2 or atr_ratio < 0.45:
            score -= 0.07
        if (dir_num > 0 and slope_v > 0.05) or (dir_num < 0 and slope_v < -0.05):
            score += 0.04
        score -= max(0.0, (rr_ratio - 2.0) * 0.025)
        p = float(np.clip(score, 0.25, 0.82)) * 100.0
        return {
            "ai_win_prob": round(p, 1),
            "rf_prob": round(p, 1),
            "gb_prob": round(p, 1),
            "lr_prob": round(p, 1),
            "score_type": "heuristic_prior_not_validated_probability",
        }

    def _fit_from_records(self, rows: list[dict]) -> None:
        with self._model_lock:
            self._fit_from_records_unlocked(rows)

    def _fit_from_records_unlocked(self, rows: list[dict]) -> None:
        sorted_rows = sorted(
            rows,
            key=lambda r: str(r.get("created_at") or r.get("entry_time") or ""),
        )

        bucket_stats: dict[str, dict] = {}
        new_blocked: set[str] = set()
        new_loss_vecs: dict[str, list[tuple[np.ndarray, str]]] = {"GBPUSD": [], "XAUUSD": []}
        new_win_vecs: dict[str, list[np.ndarray]] = {"GBPUSD": [], "XAUUSD": []}
        sym_datasets: dict[str, tuple[list[list[float]], list[int]]] = {
            "GBPUSD": ([], []),
            "XAUUSD": ([], []),
        }

        for r in sorted_rows:
            status_up = str(r.get("status") or r.get("result") or "").upper()
            pnl_raw = r.get("pnl")
            pnl_val = float(pnl_raw) if pnl_raw is not None and str(pnl_raw).strip() != "" else None
            if status_up in ("WIN", "TP") or (pnl_val is not None and pnl_val > 0):
                outcome = 1
            elif status_up in ("LOSS", "SL") or (pnl_val is not None and pnl_val < 0):
                outcome = 0
            else:
                continue

            sym = self._norm_sym(str(r.get("symbol") or ""))
            side = str(r.get("direction") or "").upper().strip()
            if sym not in sym_datasets or side not in ("BUY", "SELL"):
                continue
            sl_val = float(r.get("stop_loss") or r.get("sl") or 0.0)
            tp_val = float(r.get("take_profit") or r.get("tp") or 0.0)
            setup_mdl = str(r.get("setup_model") or "CORE").upper().strip()
            rk = self._record_key(r)

            if outcome == 0 and sl_val > 0 and tp_val > 0:
                new_blocked.add(self._setup_sig(sym, side, sl_val, tp_val))

            rr_tier = max(2, min(5, int(round(float(r.get("rr_ratio") or r.get("rr") or 2.0)))))
            dt_ref = datetime.now(timezone.utc)
            c_at = str(r.get("created_at") or r.get("entry_time") or "").strip()
            if c_at:
                try:
                    dt_ref = datetime.fromisoformat(c_at.replace("Z", "+00:00"))
                except Exception:
                    pass
            sess_name, _ = self._session_info(dt_ref)

            for key in (
                f"{sym}|{side}|1:{rr_tier}",
                f"{sym}|{side}|{sess_name}",
                f"{sym}|{side}|{setup_mdl}",
            ):
                st = bucket_stats.setdefault(key, {"wins": 0, "losses": 0, "pnl": 0.0})
                if outcome == 1:
                    st["wins"] += 1
                else:
                    st["losses"] += 1
                if pnl_val is not None:
                    st["pnl"] += pnl_val

            feat_vec = r.get("features") or AFISShadowClassifier._FEATURE_CACHE.get(rk)
            if isinstance(feat_vec, list) and len(feat_vec) == AFISShadowClassifier.FEATURE_COUNT:
                X_list, y_list = sym_datasets[sym]
                X_list.append([float(v) for v in feat_vec])
                y_list.append(outcome)
                arr_v = np.array(feat_vec, dtype=float)
                if outcome == 0:
                    new_loss_vecs[sym].append((arr_v, f"{setup_mdl} ({sess_name})"))
                else:
                    new_win_vecs[sym].append(arr_v)

        self.blocked_setups = new_blocked
        self.loss_vectors = new_loss_vecs
        self.win_vectors = new_win_vecs

        self.loss_bucket_rates = {}
        worst_reasons = []
        for k, st in bucket_stats.items():
            total = st["wins"] + st["losses"]
            loss_rate = st["losses"] / total if total > 0 else 0.0
            self.loss_bucket_rates[k] = (total, round(loss_rate * 100.0, 1), round(st["pnl"], 2))
            if total >= 6 and loss_rate >= 0.75 and st["pnl"] < 0:
                worst_reasons.append(f"{k} ({round(loss_rate * 100)}% loss)")

        total_real_samples = 0
        trained_syms = []
        for sym, (X_list, y_list) in sym_datasets.items():
            n_samp = len(y_list)
            total_real_samples += n_samp
            if n_samp < 12 or len(set(y_list)) < 2:
                continue

            X_arr = np.array(X_list, dtype=float)
            y_arr = np.array(y_list, dtype=int)

            split_idx = max(8, int(n_samp * 0.8))
            candidate_models = self._build_ensemble()
            if split_idx < n_samp - 2 and len(set(y_arr[:split_idx])) >= 2:
                for m in candidate_models.values():
                    m.fit(X_arr[:split_idx], y_arr[:split_idx])
                val_probs = sum(m.predict_proba(X_arr[split_idx:])[:, 1] for m in candidate_models.values()) / 3.0
                brier = float(np.mean((val_probs - y_arr[split_idx:]) ** 2))
                val_quality = float(1.0 - brier)
                prev_quality = self.symbol_val_score.get(sym, 0.0)
                if self.symbol_fitted.get(sym) and val_quality < prev_quality - 0.06:
                    logging.warning("AI rollback triggered for %s (Brier quality %.3f < %.3f)", sym, val_quality, prev_quality)
                    continue
                self.symbol_val_score[sym] = val_quality

            for m in candidate_models.values():
                m.fit(X_arr, y_arr)
            self.symbol_models[sym] = candidate_models
            self.symbol_fitted[sym] = True
            trained_syms.append(f"{sym}:{n_samp}")

        self.learned_samples = total_real_samples
        if trained_syms:
            base_msg = f"Real-feature AI ({', '.join(trained_syms)})"
            self.loss_summary = (
                f"{base_msg} • Guarding: {', '.join(worst_reasons[:2])}"
                if worst_reasons
                else f"{base_msg} • Pattern similarity guard active"
            )
        else:
            self.loss_summary = f"Collecting real features ({total_real_samples}/12 needed) • Priors active"

    def observe_closed_trade(
        self,
        symbol: str,
        direction: str,
        entry_time: str,
        entry: float,
        sl: float,
        tp: float,
        rr: float,
        pnl: float,
        result: str,
        features: list[float] | None = None,
        setup_model: str = "",
        username: str = AI_MEMORY_USER,
        ticket: int | None = None,
        setup_event_id: str = "",
    ) -> None:
        """Records a closed trade with its original entry features and stable identity."""
        res_u = str(result or "").upper()
        st_db = "WIN" if (res_u == "TP" or pnl > 0) else ("LOSS" if (res_u == "SL" or pnl < 0) else "BE")
        sym_up = self._norm_sym(symbol)
        rec = {
            "created_at": str(entry_time),
            "entry_time": str(entry_time),
            "exit_time": datetime.now(timezone.utc).isoformat(),
            "username": str(username or AI_MEMORY_USER),
            "ticket": int(ticket) if ticket is not None else None,
            "setup_event_id": str(setup_event_id or ""),
            "symbol": sym_up,
            "direction": str(direction).upper(),
            "lots": 0.0,
            "entry_price": float(entry),
            "stop_loss": float(sl),
            "take_profit": float(tp),
            "rr_ratio": float(rr),
            "setup_model": str(setup_model),
            "status": st_db,
            "pnl": round(float(pnl), 2),
        }
        rk = self._record_key(rec)
        if rec.get("ticket") is None:
            rec["ticket"] = self._synthetic_ticket(rk)
        with AFISShadowClassifier._MEMORY_LOCK:
            if features and len(features) == AFISShadowClassifier.FEATURE_COUNT:
                AFISShadowClassifier._FEATURE_CACHE[rk] = [float(v) for v in features]
                rec["features"] = AFISShadowClassifier._FEATURE_CACHE[rk]
            AFISShadowClassifier._SHARED_SCAN_MEMORY[rk] = rec

    def learn_from_backtest(self, symbol: str, df_trades: pd.DataFrame, cloud=None) -> None:
        if df_trades is None or df_trades.empty:
            return
        sym_up = self._norm_sym(symbol)
        if sym_up not in ("GBPUSD", "XAUUSD"):
            return
        new_db_rows = []
        for _, row in df_trades.iterrows():
            pnl_v = float(row.get("pnl", 0.0))
            res_u = str(row.get("result", "")).upper()
            st_db = "WIN" if (res_u == "TP" or pnl_v > 0) else ("LOSS" if (res_u == "SL" or pnl_v < 0) else "BE")
            et_str = str(row.get("entry_time") or datetime.now(timezone.utc).isoformat())
            rec = {
                "created_at": et_str,
                "entry_time": et_str,
                "exit_time": str(row.get("exit_time") or "") or None,
                "username": AI_MEMORY_USER,
                "symbol": sym_up,
                "direction": str(row.get("direction", "")),
                "lots": 0.0,
                "entry_price": float(row.get("entry", 0.0)),
                "stop_loss": float(row.get("sl", 0.0)),
                "take_profit": float(row.get("tp", 0.0)),
                "rr_ratio": float(row.get("rr", 2.0)),
                "setup_model": str(row.get("setup_model", "")),
                "setup_event_id": str(row.get("setup_event_id", "")),
                "ai_win_prob": 0.0,
                "status": st_db,
                "pnl": round(pnl_v, 2),
            }

            rk = self._record_key(rec)
            rec["ticket"] = self._synthetic_ticket(rk)
            feats = row.get("features")
            with AFISShadowClassifier._MEMORY_LOCK:
                if isinstance(feats, list) and len(feats) == AFISShadowClassifier.FEATURE_COUNT:
                    AFISShadowClassifier._FEATURE_CACHE[rk] = [float(v) for v in feats]
                    rec["features"] = AFISShadowClassifier._FEATURE_CACHE[rk]
                if rk not in AFISShadowClassifier._SHARED_SCAN_MEMORY:
                    new_db_rows.append(rec)
                mem_copy = dict(rec)
                if rk in AFISShadowClassifier._FEATURE_CACHE:
                    mem_copy["features"] = AFISShadowClassifier._FEATURE_CACHE[rk]
                AFISShadowClassifier._SHARED_SCAN_MEMORY[rk] = mem_copy

        self._fit_from_records(self._snapshot_memory())
        self._save_local_backup()

        if cloud and getattr(cloud, "client", None) and new_db_rows:
            try:
                cloud.client.table("afis_trades").upsert(
                    new_db_rows, on_conflict="ticket"
                ).execute()
            except Exception as e:
                logging.warning("AI Supabase memory sync warning: %s", e)

    def train_from_history(self, cloud, force: bool = False) -> None:
        with AFISShadowClassifier._MEMORY_LOCK:
            merged: dict[str, dict] = dict(AFISShadowClassifier._SHARED_SCAN_MEMORY)
        if cloud and getattr(cloud, "client", None):
            now_ts = datetime.now(timezone.utc).timestamp()
            if force or not merged or (now_ts - AFISShadowClassifier._LAST_CLOUD_SYNC_TS) >= 600:
                AFISShadowClassifier._LAST_CLOUD_SYNC_TS = now_ts
                self.last_train_ts = now_ts
                try:
                    offset = 0
                    page_size = 500
                    while offset < 10000:
                        res = (
                            cloud.client.table("afis_trades")
                            .select("created_at,entry_time,exit_time,username,ticket,symbol,direction,entry_price,stop_loss,take_profit,rr_ratio,status,pnl,features,setup_model,setup_event_id")
                            .neq("status", "OPEN")
                            .order("id", desc=True)
                            .range(offset, offset + page_size - 1)
                            .execute()
                        )
                        batch = res.data or []
                        for r in batch:
                            rk = self._record_key(r)
                            rec_copy = dict(r)
                            with AFISShadowClassifier._MEMORY_LOCK:
                                if rk in AFISShadowClassifier._FEATURE_CACHE:
                                    rec_copy["features"] = AFISShadowClassifier._FEATURE_CACHE[rk]
                                merged[rk] = rec_copy
                                if r.get("username") == AI_MEMORY_USER:
                                    AFISShadowClassifier._SHARED_SCAN_MEMORY[rk] = rec_copy
                        if len(batch) < page_size:
                            break
                        offset += page_size
                except Exception as e:
                    logging.warning("AI history training warning: %s", e)

        if merged:
            self._fit_from_records(list(merged.values()))
            self._save_local_backup()

    def _losing_pattern_penalty(self, sym: str, feat_vec: np.ndarray | None) -> tuple[float, str]:
        if feat_vec is None or sym not in self.loss_vectors:
            return 0.0, ""
        losses = self.loss_vectors.get(sym, [])
        wins = self.win_vectors.get(sym, [])
        if not losses:
            return 0.0, ""
        all_vectors = [np.asarray(v, dtype=float).reshape(-1) for v, _ in losses]
        all_vectors.extend(np.asarray(v, dtype=float).reshape(-1) for v in wins)
        q = np.asarray(feat_vec, dtype=float).reshape(-1)
        if any(v.size != q.size for v in all_vectors):
            return 0.0, ""
        matrix = np.vstack(all_vectors)
        center = np.median(matrix, axis=0)
        scale = np.std(matrix, axis=0)
        scale[scale < 1e-6] = 1.0
        qn = (q - center) / scale
        qnorm = float(np.linalg.norm(qn))
        if qnorm <= 1e-9:
            return 0.0, ""

        def similarity(vec):
            vn = (np.asarray(vec, dtype=float).reshape(-1) - center) / scale
            denom = qnorm * float(np.linalg.norm(vn))
            return float(np.dot(qn, vn) / denom) if denom > 1e-9 else -1.0

        similar_losses = [(vec, label) for vec, label in losses if similarity(vec) >= 0.92]
        similar_wins = [vec for vec in wins if similarity(vec) >= 0.92]
        if len(similar_losses) >= 8 and len(similar_wins) == 0:
            label = similar_losses[-1][1]
            return 100.0, f"AI pattern guard blocked ({len(similar_losses)} standardized similar losses; no similar wins; {label})"
        if len(similar_losses) >= 4 and len(similar_losses) > len(similar_wins) * 2:
            return 5.0, f"Similar losing pattern caution ({len(similar_losses)} losses vs {len(similar_wins)} wins)"
        return 0.0, ""

    def score_setup(
        self,
        m15: pd.DataFrame,
        h1: pd.DataFrame,
        h4: pd.DataFrame,
        rr_ratio: float,
        bar_time: datetime | None = None,
        symbol: str = "",
        direction: str = "",
        setup_context: dict | None = None,
    ) -> dict:
        sym = self._norm_sym(symbol) if symbol else ""
        side = str(direction or "").upper().strip()
        if sym not in ("GBPUSD", "XAUUSD") or side not in ("BUY", "SELL"):
            return {"ai_win_prob": 0.0, "rf_prob": 0.0, "gb_prob": 0.0, "lr_prob": 0.0, "score_type": "rejected_missing_symbol_or_direction"}
        X = self.extract_features(m15, h1, h4, rr_ratio, bar_time=bar_time, direction=direction, setup_context=setup_context)
        with self._model_lock:
            if not self.symbol_fitted.get(sym):
                return self._prior_probability(X)
            models = dict(self.symbol_models[sym])
            probs = {name: float(m.predict_proba(X)[0][1]) for name, m in models.items()}
            ensemble_prob = sum(probs.values()) / len(probs)
        return {
            "ai_win_prob": round(ensemble_prob * 100.0, 1),
            "rf_prob": round(probs["rf"] * 100.0, 1),
            "gb_prob": round(probs["gb"] * 100.0, 1),
            "lr_prob": round(probs["lr"] * 100.0, 1),
            "score_type": "uncalibrated_model_score",
        }

    def evaluate_trade_filter(
        self,
        symbol: str,
        direction: str,
        rr_ratio: float,
        ai_win_prob: float,
        bar_time: datetime | None = None,
        sl: float = 0.0,
        tp: float = 0.0,
        is_backtest: bool = False,
        features: np.ndarray | None = None,
    ) -> tuple[bool, str]:
        sym = self._norm_sym(symbol)
        side = direction.upper().strip()
        if sym not in ("GBPUSD", "XAUUSD") or side not in ("BUY", "SELL"):
            return False, "AI filter rejected unsupported symbol or direction"

        if (
            not is_backtest
            and sl > 0
            and tp > 0
            and self._setup_sig(sym, side, sl, tp) in self.blocked_setups
        ):
            return False, "AI Loss-Guard blocked (exact setup previously resulted in SL)"

        penalty, sim_reason = self._losing_pattern_penalty(sym, features)
        if penalty >= 100.0:
            return False, sim_reason

        # Broad symbol/session/RR buckets are diagnostic only; they are not reliable enough
        # to blacklist an otherwise distinct setup. Model scores are not calibrated probabilities.
        if penalty > 0 and penalty < 100.0:
            return True, sim_reason
        return True, (sim_reason if sim_reason else "OK (no statistically strong matching loss pattern)")
