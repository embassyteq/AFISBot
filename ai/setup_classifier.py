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
    Thread-safe Evidence-Based Self-Learning AI Setup Evaluator.
    - Learns exclusively from real recorded entry features.
    - Maintains separate per-symbol ensembles (GBPUSD vs XAUUSD).
    - Validates updates chronologically (80/20 walk-forward) with rollback.
    """
    _MEM_LOCK = threading.RLock()
    _SHARED_SCAN_MEMORY: dict[str, dict] = {}
    _FEATURE_CACHE: dict[str, list[float]] = {}
    _LAST_CLOUD_SYNC_TS: float = 0.0

    @classmethod
    def reset_memory(cls) -> None:
        with cls._MEM_LOCK:
            cls._SHARED_SCAN_MEMORY.clear()
            cls._FEATURE_CACHE.clear()
            cls._LAST_CLOUD_SYNC_TS = 0.0
        try:
            if os.path.exists(BACKUP_PATH):
                os.remove(BACKUP_PATH)
        except Exception:
            pass

    def __init__(self):
        self._model_lock = threading.RLock()
        self.symbol_models: dict[str, dict] = {}
        self.symbol_fitted: dict[str, bool] = {}
        self.symbol_val_score: dict[str, float] = {}
        self.loss_vectors: dict[str, list[tuple[np.ndarray, str]]] = {}
        self.win_vectors: dict[str, list[np.ndarray]] = {}
        self.loss_bucket_rates: dict[str, tuple[int, float, float]] = {}
        self.blocked_setups: set[str] = set()
        self.learned_samples: int = 0
        self.last_train_ts: float = 0.0
        self.loss_summary: str = "Heuristic priors active (awaiting >=12 closed trades)"
        self._load_local_backup()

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
        if "XAU" in s or "GC" in s:
            return "XAUUSD"
        return "GBPUSD"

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
        digits = 2 if "XAU" in sym.upper() else 4
        return f"{sym.upper().strip()}|{side.upper().strip()}|{round(float(sl), digits)}|{round(float(tp), digits)}"

    @staticmethod
    def _record_key(r: dict) -> str:
        ev_id = str(r.get("setup_event_id") or r.get("event_id") or "").strip()
        uid = str(r.get("ticket") or r.get("id") or "").strip()
        if ev_id:
            return f"EV|{ev_id}|{uid}"
        sym = str(r.get("symbol") or "").upper().strip()
        side = str(r.get("direction") or "").upper().strip()
        ts = str(r.get("entry_time") or r.get("created_at") or "")[:19]
        sl_v = round(float(r.get("stop_loss") or r.get("sl") or 0.0), 5)
        return f"{sym}|{side}|{ts}|{sl_v}|{uid}"

    @staticmethod
    def _synthetic_ticket(rk: str) -> int:
        digest = hashlib.sha256(rk.encode("utf-8")).hexdigest()
        return -(100_000_000 + (int(digest[:12], 16) % 899_999_999))

    def _save_local_backup(self) -> None:
        try:
            with AFISShadowClassifier._MEM_LOCK:
                payload = {
                    "memory": dict(AFISShadowClassifier._SHARED_SCAN_MEMORY),
                    "features": dict(AFISShadowClassifier._FEATURE_CACHE),
                }
            with open(BACKUP_PATH, "w", encoding="utf-8") as f:
                json.dump(payload, f)
        except Exception:
            pass

    def _load_local_backup(self) -> None:
        try:
            if os.path.exists(BACKUP_PATH):
                with open(BACKUP_PATH, "r", encoding="utf-8") as f:
                    payload = json.load(f)
                with AFISShadowClassifier._MEM_LOCK:
                    if isinstance(payload.get("memory"), dict):
                        AFISShadowClassifier._SHARED_SCAN_MEMORY.update(payload["memory"])
                    if isinstance(payload.get("features"), dict):
                        AFISShadowClassifier._FEATURE_CACHE.update(payload["features"])
                    rows = list(AFISShadowClassifier._SHARED_SCAN_MEMORY.values())
                if rows:
                    self._fit_from_records(rows)
        except Exception:
            pass

    def extract_features(
        self,
        m15: pd.DataFrame,
        h1: pd.DataFrame,
        h4: pd.DataFrame,
        rr_ratio: float,
        bar_time: datetime | None = None,
        direction: str = "BUY",
        setup_context: dict | None = None,
    ) -> np.ndarray:
        m15_i = compute_indicators(m15).iloc[-1]
        h1_i = compute_indicators(h1).iloc[-1]
        h4_ind = compute_indicators(h4)
        h4_i = h4_ind.iloc[-1]

        atr_mean = float(h4_ind["atr_14"].tail(50).mean() or 1.0)
        atr_ratio = float(h4_i["atr_14"] / atr_mean) if atr_mean > 0 else 1.0
        slope_val = float(h1_i.get("ema_50_slope", 0.0) or 0.0)
        dt_ref = bar_time if bar_time is not None else datetime.now(timezone.utc)
        _, session_score = self._session_info(dt_ref)
        dir_num = 1.0 if str(direction).upper() == "BUY" else -1.0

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
        ]
        return np.array([vec], dtype=float)

    def _prior_probability(self, X: np.ndarray) -> dict:
        """Heuristic score used ONLY when real closed-trade samples < 12."""
        h4_adx, h1_adx, m15_adx, h4_sep, h1_sep, atr_ratio, slope_v, rr_ratio, sess_sc, dir_num = X[0]
        score = 0.52 + np.clip((h4_adx - 22.0) * 0.003, -0.06, 0.08) + np.clip((h1_adx - 20.0) * 0.0025, -0.05, 0.07) + np.clip((h4_sep - 0.6) * 0.03, -0.04, 0.06) + (sess_sc - 0.70) * 0.12
        if atr_ratio > 2.2 or atr_ratio < 0.45:
            score -= 0.07
        if (dir_num > 0 and slope_v > 0.05) or (dir_num < 0 and slope_v < -0.05):
            score += 0.04
        p = float(np.clip(score - max(0.0, (rr_ratio - 2.0) * 0.025), 0.25, 0.82)) * 100.0
        return {"ai_win_prob": round(p, 1), "rf_prob": round(p, 1), "gb_prob": round(p, 1), "lr_prob": round(p, 1), "is_heuristic": True}

    def _fit_from_records(self, rows: list[dict]) -> None:
        sorted_rows = sorted(
            rows,
            key=lambda r: str(r.get("entry_time") or r.get("created_at") or ""),
        )
        bucket_stats: dict[str, dict] = {}
        new_blocked: set[str] = set()
        new_loss_vecs: dict[str, list[tuple[np.ndarray, str]]] = {"GBPUSD": [], "XAUUSD": []}
        new_win_vecs: dict[str, list[np.ndarray]] = {"GBPUSD": [], "XAUUSD": []}
        sym_datasets: dict[str, tuple[list[list[float]], list[int]]] = {"GBPUSD": ([], []), "XAUUSD": ([], [])}

        for r in sorted_rows:
            status_up = str(r.get("status") or r.get("result") or "").upper()
            if status_up == "END_OF_TEST":
                continue
            pnl_raw = r.get("pnl")
            pnl_val = float(pnl_raw) if pnl_raw is not None and str(pnl_raw).strip() != "" else None
            if status_up in ("WIN", "TP") or (pnl_val is not None and pnl_val > 0):
                outcome = 1
            elif status_up in ("LOSS", "SL") or (pnl_val is not None and pnl_val < 0):
                outcome = 0
            else:
                continue

            sym = self._norm_sym(str(r.get("symbol") or "GBPUSD"))
            side = str(r.get("direction") or "BUY").upper().strip()
            sl_val = float(r.get("stop_loss") or r.get("sl") or 0.0)
            tp_val = float(r.get("take_profit") or r.get("tp") or 0.0)
            setup_mdl = str(r.get("setup_model") or "CORE").upper().strip()
            rk = self._record_key(r)
            if outcome == 0 and sl_val > 0 and tp_val > 0:
                new_blocked.add(self._setup_sig(sym, side, sl_val, tp_val))

            rr_tier = max(2, min(5, int(round(float(r.get("rr_ratio") or r.get("rr") or 2.0)))))
            dt_ref = datetime.now(timezone.utc)
            c_at = str(r.get("entry_time") or r.get("created_at") or "").strip()
            if c_at:
                try:
                    dt_ref = datetime.fromisoformat(c_at.replace("Z", "+00:00"))
                except Exception:
                    pass
            sess_name, _ = self._session_info(dt_ref)
            for key in (f"{sym}|{side}|1:{rr_tier}|{setup_mdl}", f"{sym}|{side}|{sess_name}|{setup_mdl}"):
                st = bucket_stats.setdefault(key, {"wins": 0, "losses": 0, "pnl": 0.0})
                st["wins" if outcome == 1 else "losses"] += 1
                if pnl_val is not None:
                    st["pnl"] += pnl_val

            feat_vec = r.get("features")
            if isinstance(feat_vec, str):
                try:
                    feat_vec = json.loads(feat_vec)
                except Exception:
                    feat_vec = None
            if not feat_vec:
                with AFISShadowClassifier._MEM_LOCK:
                    feat_vec = AFISShadowClassifier._FEATURE_CACHE.get(rk)
            if isinstance(feat_vec, list) and len(feat_vec) == 10:
                sym_datasets[sym][0].append([float(v) for v in feat_vec])
                sym_datasets[sym][1].append(outcome)
                arr_v = np.array(feat_vec, dtype=float)
                (new_loss_vecs[sym] if outcome == 0 else new_win_vecs[sym]).append((arr_v, f"{setup_mdl} ({sess_name})") if outcome == 0 else arr_v)

        new_rates: dict[str, tuple[int, float, float]] = {}
        worst_reasons = []
        for k, st in bucket_stats.items():
            total = st["wins"] + st["losses"]
            loss_rate = st["losses"] / total if total > 0 else 0.0
            new_rates[k] = (total, round(loss_rate * 100.0, 1), round(st["pnl"], 2))
            if total >= 12 and loss_rate >= 0.75 and st["pnl"] < 0:
                worst_reasons.append(f"{k} ({round(loss_rate * 100)}% loss)")

        new_models: dict[str, dict] = {}
        new_fitted: dict[str, bool] = {}
        new_scores: dict[str, float] = dict(self.symbol_val_score)
        total_real_samples = 0
        trained_syms = []
        for sym, (X_list, y_list) in sym_datasets.items():
            n_samp = len(y_list)
            total_real_samples += n_samp
            if n_samp < 12 or len(set(y_list)) < 2:
                continue
            X_arr, y_arr = np.array(X_list, dtype=float), np.array(y_list, dtype=int)
            split_idx = max(8, int(n_samp * 0.8))
            cand = self._build_ensemble()
            if split_idx < n_samp - 2 and len(set(y_arr[:split_idx])) >= 2:
                for m in cand.values():
                    m.fit(X_arr[:split_idx], y_arr[:split_idx])
                val_probs = sum(m.predict_proba(X_arr[split_idx:])[:, 1] for m in cand.values()) / 3.0
                val_brier_score = float(1.0 - np.mean((val_probs - y_arr[split_idx:]) ** 2))
                prev = new_scores.get(sym, 0.0)
                if self.symbol_fitted.get(sym) and val_brier_score < prev - 0.06:
                    logging.warning("AI rollback triggered for %s (score %.3f < %.3f)", sym, val_brier_score, prev)
                    continue
                new_scores[sym] = val_brier_score
            for m in cand.values():
                m.fit(X_arr, y_arr)
            new_models[sym], new_fitted[sym] = cand, True
            trained_syms.append(f"{sym}:{n_samp}")

        with self._model_lock:
            self.blocked_setups = new_blocked
            self.loss_vectors = new_loss_vecs
            self.win_vectors = new_win_vecs
            self.loss_bucket_rates = new_rates
            for sym, mdl in new_models.items():
                self.symbol_models[sym] = mdl
                self.symbol_fitted[sym] = new_fitted[sym]
            self.symbol_val_score = new_scores
            self.learned_samples = total_real_samples
            self.loss_summary = (
                f"Real-feature AI ({', '.join(trained_syms)})"
                + (f" • Caution: {', '.join(worst_reasons[:2])}" if worst_reasons else " • Similarity guard active")
                if trained_syms
                else f"Collecting real features ({total_real_samples}/12 needed) • Priors active"
            )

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
    ) -> None:
        res_u = str(result or "").upper()
        if res_u == "END_OF_TEST":
            return
        st_db = "WIN" if (res_u == "TP" or pnl >= 0) else "LOSS"
        sym_up = self._norm_sym(symbol)
        rec = {
            "created_at": str(entry_time),
            "entry_time": str(entry_time),
            "username": AI_MEMORY_USER,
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
        rec["ticket"] = self._synthetic_ticket(rk)
        with AFISShadowClassifier._MEM_LOCK:
            if features and len(features) == 10:
                AFISShadowClassifier._FEATURE_CACHE[rk] = [float(v) for v in features]
                rec["features"] = AFISShadowClassifier._FEATURE_CACHE[rk]
            AFISShadowClassifier._SHARED_SCAN_MEMORY[rk] = rec

    def learn_from_backtest(self, symbol: str, df_trades: pd.DataFrame, cloud=None) -> None:
        if df_trades is None or df_trades.empty:
            return
        sym_up = self._norm_sym(symbol)
        new_db_rows = []
        for _, row in df_trades.iterrows():
            res_u = str(row.get("result", "")).upper()
            if res_u == "END_OF_TEST":
                continue
            pnl_v = float(row.get("pnl", 0.0))
            st_db = "WIN" if (res_u == "TP" or pnl_v >= 0) else "LOSS"
            et_str = str(row.get("entry_time") or datetime.now(timezone.utc).isoformat())
            rec = {"created_at": et_str, "entry_time": et_str, "username": AI_MEMORY_USER, "symbol": sym_up, "direction": str(row.get("direction", "")), "lots": 0.0, "entry_price": float(row.get("entry", 0.0)), "stop_loss": float(row.get("sl", 0.0)), "take_profit": float(row.get("tp", 0.0)), "rr_ratio": float(row.get("rr", 2.0)), "setup_model": str(row.get("setup_model", "")), "setup_event_id": str(row.get("setup_event_id", "")), "ai_win_prob": 0.0, "status": st_db, "pnl": round(pnl_v, 2)}
            rk = self._record_key(rec)
            rec["ticket"] = self._synthetic_ticket(rk)
            feats = row.get("features")
            with AFISShadowClassifier._MEM_LOCK:
                if isinstance(feats, list) and len(feats) == 10:
                    AFISShadowClassifier._FEATURE_CACHE[rk] = [float(v) for v in feats]
                    rec["features"] = AFISShadowClassifier._FEATURE_CACHE[rk]
                if rk not in AFISShadowClassifier._SHARED_SCAN_MEMORY:
                    new_db_rows.append(rec)
                AFISShadowClassifier._SHARED_SCAN_MEMORY[rk] = dict(rec)
        with AFISShadowClassifier._MEM_LOCK:
            rows = list(AFISShadowClassifier._SHARED_SCAN_MEMORY.values())
        self._fit_from_records(rows)
        self._save_local_backup()
        if cloud and getattr(cloud, "client", None) and new_db_rows:
            try:
                cloud.client.table("afis_trades").upsert(new_db_rows, on_conflict="ticket").execute()
            except Exception as e:
                logging.warning("AI Supabase memory sync warning: %s", e)

    def train_from_history(self, cloud, force: bool = False) -> None:
        with AFISShadowClassifier._MEM_LOCK:
            merged: dict[str, dict] = dict(AFISShadowClassifier._SHARED_SCAN_MEMORY)
        if cloud and getattr(cloud, "client", None):
            now_ts = datetime.now(timezone.utc).timestamp()
            if force or not merged or (now_ts - AFISShadowClassifier._LAST_CLOUD_SYNC_TS) >= 600:
                AFISShadowClassifier._LAST_CLOUD_SYNC_TS = now_ts
                self.last_train_ts = now_ts
                try:
                    res = cloud.client.table("afis_trades").select("id,ticket,created_at,entry_time,exit_time,username,symbol,direction,entry_price,stop_loss,take_profit,rr_ratio,setup_model,setup_event_id,features,status,pnl").neq("status", "OPEN").order("id", desc=True).limit(1000).execute()
                    with AFISShadowClassifier._MEM_LOCK:
                        for r in res.data or []:
                            rk = self._record_key(r)
                            rec_copy = dict(r)
                            if not rec_copy.get("features") and rk in AFISShadowClassifier._FEATURE_CACHE:
                                rec_copy["features"] = AFISShadowClassifier._FEATURE_CACHE[rk]
                            merged[rk] = rec_copy
                            if r.get("username") == AI_MEMORY_USER:
                                AFISShadowClassifier._SHARED_SCAN_MEMORY[rk] = rec_copy
                except Exception as e:
                    logging.warning("AI history training warning: %s", e)
        if merged:
            self._fit_from_records(list(merged.values()))
            self._save_local_backup()

    def _losing_pattern_penalty(self, sym: str, feat_vec: np.ndarray | None) -> tuple[float, str]:
        if feat_vec is None or sym not in self.loss_vectors:
            return 0.0, ""
        q = feat_vec.flatten()
        q_norm = float(np.linalg.norm(q))
        if q_norm <= 1e-9:
            return 0.0, ""
        similar_losses = sum(1 for l_vec, _ in self.loss_vectors[sym] if np.sign(l_vec[-1]) == np.sign(q[-1]) and (float(np.dot(q, l_vec)) / max(1e-9, q_norm * float(np.linalg.norm(l_vec)))) >= 0.965)
        if similar_losses < 4:
            return 0.0, ""
        similar_wins = sum(1 for w_vec in self.win_vectors.get(sym, []) if np.sign(w_vec[-1]) == np.sign(q[-1]) and (float(np.dot(q, w_vec)) / max(1e-9, q_norm * float(np.linalg.norm(w_vec)))) >= 0.965)
        return (8.0, f"Similar losing pattern caution ({similar_losses}L/{similar_wins}W, -8%)") if similar_losses > similar_wins else (0.0, "")

    def score_setup(self, m15: pd.DataFrame, h1: pd.DataFrame, h4: pd.DataFrame, rr_ratio: float, bar_time: datetime | None = None, symbol: str = "", direction: str = "BUY", setup_context: dict | None = None) -> dict:
        sym = self._norm_sym(symbol) if symbol else ("XAUUSD" if float(m15["close"].iloc[-1]) >= 50.0 else "GBPUSD")
        X = self.extract_features(m15, h1, h4, rr_ratio, bar_time=bar_time, direction=direction, setup_context=setup_context)
        with self._model_lock:
            if not self.symbol_fitted.get(sym):
                return self._prior_probability(X)
            models = dict(self.symbol_models[sym])
        probs = {name: float(m.predict_proba(X)[0][1]) for name, m in models.items()}
        ensemble_prob = sum(probs.values()) / len(probs)
        return {"ai_win_prob": round(ensemble_prob * 100.0, 1), "rf_prob": round(probs["rf"] * 100.0, 1), "gb_prob": round(probs["gb"] * 100.0, 1), "lr_prob": round(probs["lr"] * 100.0, 1), "is_heuristic": False}

    def evaluate_trade_filter(self, symbol: str, direction: str, rr_ratio: float, ai_win_prob: float, bar_time: datetime | None = None, sl: float = 0.0, tp: float = 0.0, is_backtest: bool = False, features: np.ndarray | None = None) -> tuple[bool, str]:
        sym, side = self._norm_sym(symbol), direction.upper().strip()
        if not is_backtest and sl > 0 and tp > 0 and self._setup_sig(sym, side, sl, tp) in self.blocked_setups:
            return False, "AI Loss-Guard blocked (exact setup previously resulted in SL)"
        penalty, sim_reason = self._losing_pattern_penalty(sym, features)
        adj_prob = ai_win_prob - penalty
        if adj_prob < 48.0:
            return False, f"AI Loss-Guard blocked (adjusted win prob {adj_prob:.1f}% < 48.0%)"
        return True, (sim_reason if sim_reason else "OK (Verified by AI evidence)")

