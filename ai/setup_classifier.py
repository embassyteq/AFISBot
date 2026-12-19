from __future__ import annotations
import hashlib
import json
import logging
import os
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

    @classmethod
    def reset_memory(cls) -> None:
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
        sym = str(r.get("symbol") or "").upper().strip()
        side = str(r.get("direction") or "").upper().strip()
        ts = str(r.get("created_at") or r.get("entry_time") or "")[:16]
        sl_v = round(float(r.get("stop_loss") or r.get("sl") or 0.0), 4)
        return f"{sym}|{side}|{ts}|{sl_v}"

    @staticmethod
    def _synthetic_ticket(rk: str) -> int:
        digest = hashlib.sha256(rk.encode("utf-8")).hexdigest()
        return -(100_000_000 + (int(digest[:12], 16) % 899_999_999))

    def _save_local_backup(self) -> None:
        try:
            payload = {
                "memory": AFISShadowClassifier._SHARED_SCAN_MEMORY,
                "features": AFISShadowClassifier._FEATURE_CACHE,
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
                if isinstance(payload.get("memory"), dict):
                    AFISShadowClassifier._SHARED_SCAN_MEMORY.update(payload["memory"])
                if isinstance(payload.get("features"), dict):
                    AFISShadowClassifier._FEATURE_CACHE.update(payload["features"])
                if AFISShadowClassifier._SHARED_SCAN_MEMORY:
                    self._fit_from_records(list(AFISShadowClassifier._SHARED_SCAN_MEMORY.values()))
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
        """
        Deterministic evidence-based prior used ONLY when real closed-trade samples < 12.
        Never fabricates fake training rows.
        """
        h4_adx, h1_adx, m15_adx, h4_sep, h1_sep, atr_ratio, slope_v, rr_ratio, sess_sc, dir_num = X[0]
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
        }

    def _fit_from_records(self, rows: list[dict]) -> None:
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
            if isinstance(feat_vec, list) and len(feat_vec) == 10:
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
                val_acc = float(1.0 - brier)
                prev_acc = self.symbol_val_score.get(sym, 0.0)
                if self.symbol_fitted.get(sym) and val_acc < prev_acc - 0.06:
                    logging.warning("AI rollback triggered for %s (val_acc %.3f < %.3f)", sym, val_acc, prev_acc)
                    continue
                self.symbol_val_score[sym] = val_acc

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
    ) -> None:
        """Records a single closed trade causally during live or backtest execution."""
        res_u = str(result or "").upper()
        st_db = "WIN" if (res_u == "TP" or pnl > 0) else ("LOSS" if (res_u == "SL" or pnl < 0) else "BE")
        if st_db == "BE":
            return
        sym_up = self._norm_sym(symbol)
        rec = {
            "created_at": str(entry_time),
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
            pnl_v = float(row.get("pnl", 0.0))
            res_u = str(row.get("result", "")).upper()
            st_db = "WIN" if (res_u == "TP" or pnl_v > 0) else ("LOSS" if (res_u == "SL" or pnl_v < 0) else "BE")
            if st_db == "BE":
                continue
            et_str = str(row.get("entry_time") or datetime.now(timezone.utc).isoformat())
            rec = {
                "created_at": et_str,
                "username": AI_MEMORY_USER,
                "symbol": sym_up,
                "direction": str(row.get("direction", "")),
                "lots": 0.0,
                "entry_price": float(row.get("entry", 0.0)),
                "stop_loss": float(row.get("sl", 0.0)),
                "take_profit": float(row.get("tp", 0.0)),
                "rr_ratio": float(row.get("rr", 2.0)),
                "ai_win_prob": 0.0,
                "status": st_db,
                "pnl": round(pnl_v, 2),
            }

            rk = self._record_key(rec)
            rec["ticket"] = self._synthetic_ticket(rk)
            feats = row.get("features")
            if isinstance(feats, list) and len(feats) == 10:
                AFISShadowClassifier._FEATURE_CACHE[rk] = [float(v) for v in feats]
            if rk not in AFISShadowClassifier._SHARED_SCAN_MEMORY:
                new_db_rows.append(rec)
            mem_copy = dict(rec)
            if rk in AFISShadowClassifier._FEATURE_CACHE:
                mem_copy["features"] = AFISShadowClassifier._FEATURE_CACHE[rk]
            AFISShadowClassifier._SHARED_SCAN_MEMORY[rk] = mem_copy

        self._fit_from_records(list(AFISShadowClassifier._SHARED_SCAN_MEMORY.values()))
        self._save_local_backup()

        if cloud and getattr(cloud, "client", None) and new_db_rows:
            try:
                cloud.client.table("afis_trades").upsert(
                    new_db_rows, on_conflict="ticket"
                ).execute()
            except Exception as e:
                logging.warning("AI Supabase memory sync warning: %s", e)

    def train_from_history(self, cloud, force: bool = False) -> None:
        merged: dict[str, dict] = dict(AFISShadowClassifier._SHARED_SCAN_MEMORY)
        if cloud and getattr(cloud, "client", None):
            now_ts = datetime.now(timezone.utc).timestamp()
            if force or not merged or (now_ts - AFISShadowClassifier._LAST_CLOUD_SYNC_TS) >= 600:
                AFISShadowClassifier._LAST_CLOUD_SYNC_TS = now_ts
                self.last_train_ts = now_ts
                try:
                    res = (
                        cloud.client.table("afis_trades")
                        .select("created_at,username,symbol,direction,entry_price,stop_loss,take_profit,rr_ratio,status,pnl")
                        .neq("status", "OPEN")
                        .order("id", desc=True)
                        .limit(500)
                        .execute()
                    )
                    for r in res.data or []:
                        rk = self._record_key(r)
                        rec_copy = dict(r)
                        if rk in AFISShadowClassifier._FEATURE_CACHE:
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

        similar_losses = 0
        matched_label = ""
        for l_vec, lbl in self.loss_vectors[sym]:
            if np.sign(l_vec[-1]) != np.sign(q[-1]):
                continue
            denom = q_norm * float(np.linalg.norm(l_vec))
            if denom > 1e-9 and (float(np.dot(q, l_vec)) / denom) >= 0.965:
                similar_losses += 1
                matched_label = lbl

        if similar_losses < 3:
            return 0.0, ""

        similar_wins = 0
        for w_vec in self.win_vectors.get(sym, []):
            if np.sign(w_vec[-1]) != np.sign(q[-1]):
                continue
            denom = q_norm * float(np.linalg.norm(w_vec))
            if denom > 1e-9 and (float(np.dot(q, w_vec)) / denom) >= 0.965:
                similar_wins += 1

        if similar_losses >= 4 and similar_wins == 0:
            return 100.0, f"AI Pattern-Guard blocked ({similar_losses}x similar losing {matched_label} pattern)"
        if similar_losses > similar_wins:
            return 8.0, f"Similar losing {matched_label} penalty (-8%)"
        return 0.0, ""

    def score_setup(
        self,
        m15: pd.DataFrame,
        h1: pd.DataFrame,
        h4: pd.DataFrame,
        rr_ratio: float,
        bar_time: datetime | None = None,
        symbol: str = "",
        direction: str = "BUY",
    ) -> dict:
        sym = self._norm_sym(symbol) if symbol else ("XAUUSD" if float(m15["close"].iloc[-1]) >= 50.0 else "GBPUSD")
        X = self.extract_features(m15, h1, h4, rr_ratio, bar_time=bar_time, direction=direction)
        if not self.symbol_fitted.get(sym):
            return self._prior_probability(X)

        models = self.symbol_models[sym]
        probs = {name: float(m.predict_proba(X)[0][1]) for name, m in models.items()}
        ensemble_prob = sum(probs.values()) / len(probs)
        return {
            "ai_win_prob": round(ensemble_prob * 100.0, 1),
            "rf_prob": round(probs["rf"] * 100.0, 1),
            "gb_prob": round(probs["gb"] * 100.0, 1),
            "lr_prob": round(probs["lr"] * 100.0, 1),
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

        rr_tier = max(2, min(5, int(round(float(rr_ratio or 2.0)))))
        dt_ref = bar_time if bar_time is not None else datetime.now(timezone.utc)
        sess_name, _ = self._session_info(dt_ref)

        for key in (f"{sym}|{side}|1:{rr_tier}", f"{sym}|{side}|{sess_name}"):
            total, loss_pct, net_pnl = self.loss_bucket_rates.get(key, (0, 0.0, 0.0))
            if total >= 6 and loss_pct >= 75.0 and net_pnl < 0:
                return False, f"AI Loss-Guard blocked ({key} has {loss_pct:.0f}% historical loss rate)"

        adj_prob = ai_win_prob - penalty
        if adj_prob < 48.0:
            extra = f" [{sim_reason}]" if sim_reason else ""
            return False, f"AI Loss-Guard blocked (adjusted win prob {adj_prob:.1f}% < 48.0%{extra})"

        return True, (sim_reason if sim_reason else "OK (Verified by AI evidence)")
