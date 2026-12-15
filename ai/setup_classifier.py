import hashlib
import logging
import numpy as np
import pandas as pd
from datetime import datetime, timezone
from sklearn.ensemble import RandomForestClassifier, GradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler
from sklearn.pipeline import make_pipeline

from core.alms_engine import compute_indicators

AI_MEMORY_USER = "__AI_SCAN_MEMORY__"


class AFISShadowClassifier:
    """
    Self-Learning AI Setup Evaluator (Random Forest + Gradient Boosting + Logistic Regression).
    Blocks exact historical losing setups without over-blocking profitable R:R/session clusters.
    """
    _SHARED_SCAN_MEMORY: dict[str, dict] = {}

    def __init__(self):
        self.models = {
            "rf": RandomForestClassifier(n_estimators=80, max_depth=5, random_state=42),
            "gb": GradientBoostingClassifier(n_estimators=60, max_depth=3, random_state=42),
            "lr": make_pipeline(StandardScaler(), LogisticRegression(max_iter=300, random_state=42)),
        }
        self._fitted = False
        self._base_X: np.ndarray | None = None
        self._base_y: np.ndarray | None = None
        self.loss_bucket_rates: dict = {}
        self.blocked_setups: set[str] = set()
        self.learned_samples: int = 0
        self.last_train_ts: float = 0.0
        self.loss_summary: str = "Baseline priors active"
        self._fit_baseline()

    def _fit_baseline(self) -> None:
        rng = np.random.default_rng(42)
        n = 400
        h4_adx = rng.uniform(18, 45, n)
        h1_adx = rng.uniform(18, 45, n)
        m15_adx = rng.uniform(15, 45, n)
        h4_sep = rng.uniform(0.3, 3.0, n)
        h1_sep = rng.uniform(0.3, 3.0, n)
        atr_ratio = rng.uniform(0.5, 2.2, n)
        rr_ratio = rng.uniform(2.0, 5.0, n)
        session = rng.choice([0.4, 0.8, 1.0], size=n, p=[0.2, 0.3, 0.5])

        X = np.column_stack([h4_adx, h1_adx, m15_adx, h4_sep, h1_sep, atr_ratio, rr_ratio, session])
        logit = (
            0.04 * (h4_adx - 25)
            + 0.03 * (h1_adx - 24)
            + 0.35 * (h4_sep - 0.8)
            + 0.25 * (h1_sep - 0.8)
            - 0.65 * np.abs(atr_ratio - 1.15)
            + 0.90 * (session - 0.7)
            - 0.22 * (rr_ratio - 2.0)
        )
        probs = 1.0 / (1.0 + np.exp(-logit))
        y = (rng.uniform(0, 1, n) < probs).astype(int)

        self._base_X = X
        self._base_y = y
        for model in self.models.values():
            model.fit(X, y)
        self._fitted = True

    @staticmethod
    def _session_bucket(hour_utc: int) -> tuple[str, float]:
        if 12 <= hour_utc <= 16:
            return "NY_OVERLAP", 1.0
        if 7 <= hour_utc <= 11:
            return "LONDON", 0.8
        return "OFF_PEAK", 0.4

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

    def _fit_from_records(self, rows: list[dict]) -> None:
        bucket_stats: dict = {}
        self.blocked_setups = set()
        hist_X, hist_y = [], []

        for r in rows:
            status_up = str(r.get("status") or r.get("result") or "").upper()
            pnl_raw = r.get("pnl")
            pnl_val = float(pnl_raw) if pnl_raw is not None and str(pnl_raw).strip() != "" else None
            if status_up in ("WIN", "TP") or (pnl_val is not None and pnl_val > 0):
                outcome = 1
            elif status_up in ("LOSS", "SL") or (pnl_val is not None and pnl_val < 0):
                outcome = 0
            else:
                continue

            sym = str(r.get("symbol") or "").upper().strip()
            side = str(r.get("direction") or "").upper().strip()
            sl_val = float(r.get("stop_loss") or r.get("sl") or 0.0)
            tp_val = float(r.get("take_profit") or r.get("tp") or 0.0)
            if outcome == 0 and sl_val > 0 and tp_val > 0:
                self.blocked_setups.add(self._setup_sig(sym, side, sl_val, tp_val))

            rr_tier = max(2, min(5, int(round(float(r.get("rr_ratio") or r.get("rr") or 2.0)))))
            hour_utc = 13
            c_at = str(r.get("created_at") or r.get("entry_time") or "").strip()
            if c_at:
                try:
                    dt = datetime.fromisoformat(c_at.replace("Z", "+00:00"))
                    hour_utc = dt.hour
                except Exception:
                    pass
            sess_name, sess_score = self._session_bucket(hour_utc)

            for key in (
                f"{sym}|{side}|1:{rr_tier}",
                f"{sym}|{side}|{sess_name}",
            ):
                st = bucket_stats.setdefault(key, {"wins": 0, "losses": 0})
                if outcome == 1:
                    st["wins"] += 1
                else:
                    st["losses"] += 1

            adx_proxy = 31.0 if outcome == 1 else 21.0
            sep_proxy = 1.35 if outcome == 1 else 0.55
            atr_proxy = 1.15 if outcome == 1 else 1.75
            hist_X.append([
                adx_proxy, adx_proxy, adx_proxy - 2.0,
                sep_proxy, sep_proxy, atr_proxy,
                float(rr_tier), sess_score,
            ])
            hist_y.append(outcome)

        self.loss_bucket_rates = {}
        worst_reasons = []
        for k, st in bucket_stats.items():
            total = st["wins"] + st["losses"]
            loss_rate = st["losses"] / total if total > 0 else 0.0
            self.loss_bucket_rates[k] = (total, round(loss_rate * 100.0, 1))
            if total >= 6 and loss_rate >= 0.75:
                worst_reasons.append(f"{k} ({round(loss_rate * 100)}% loss)")

        if hist_X and self._base_X is not None and self._base_y is not None:
            X_real = np.repeat(np.array(hist_X, dtype=float), 3, axis=0)
            y_real = np.repeat(np.array(hist_y, dtype=int), 3, axis=0)
            X_comb = np.vstack([self._base_X, X_real])
            y_comb = np.concatenate([self._base_y, y_real])
            for model in self.models.values():
                model.fit(X_comb, y_comb)
            self.learned_samples = len(hist_y)
            self.loss_summary = (
                f"Trained on {self.learned_samples} trades • Blocking: {', '.join(worst_reasons[:2])}"
                if worst_reasons
                else f"Trained on {self.learned_samples} trades • Optimal clusters active"
            )

    def learn_from_backtest(self, symbol: str, df_trades: pd.DataFrame, cloud=None) -> None:
        if df_trades is None or df_trades.empty:
            return
        sym_up = symbol.upper().strip()
        new_db_rows = []
        for _, row in df_trades.iterrows():
            pnl_v = float(row.get("pnl", 0.0))
            res_u = str(row.get("result", "")).upper()
            st_db = "WIN" if (res_u == "TP" or pnl_v > 0) else ("LOSS" if (res_u == "SL" or pnl_v < 0) else "BE")
            if st_db == "BE":
                continue
            et_str = str(row.get("entry_time") or datetime.now(timezone.utc).isoformat())
            rr_v = float(row.get("rr", 2.0))
            sl_v = float(row.get("sl", 0.0))
            rec = {
                "created_at": et_str,
                "username": AI_MEMORY_USER,
                "symbol": sym_up,
                "direction": str(row.get("direction", "")),
                "lots": 0.0,
                "entry_price": float(row.get("entry", 0.0)),
                "stop_loss": sl_v,
                "take_profit": float(row.get("tp", 0.0)),
                "rr_ratio": rr_v,
                "ai_win_prob": 0.0,
                "status": st_db,
                "pnl": round(pnl_v, 2),
            }
            rk = self._record_key(rec)
            rec["ticket"] = self._synthetic_ticket(rk)
            if rk not in AFISShadowClassifier._SHARED_SCAN_MEMORY:
                new_db_rows.append(rec)
            AFISShadowClassifier._SHARED_SCAN_MEMORY[rk] = rec

        self._fit_from_records(list(AFISShadowClassifier._SHARED_SCAN_MEMORY.values()))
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
            if force or not merged or (now_ts - self.last_train_ts) >= 600:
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
                        merged[rk] = r
                        if r.get("username") == AI_MEMORY_USER:
                            AFISShadowClassifier._SHARED_SCAN_MEMORY[rk] = r
                except Exception as e:
                    logging.warning("AI history training warning: %s", e)

        if merged:
            self._fit_from_records(list(merged.values()))

    def extract_features(
        self,
        m15: pd.DataFrame,
        h1: pd.DataFrame,
        h4: pd.DataFrame,
        rr_ratio: float,
        bar_time: datetime | None = None,
    ) -> np.ndarray:
        m15_i = compute_indicators(m15).iloc[-1]
        h1_i = compute_indicators(h1).iloc[-1]
        h4_ind = compute_indicators(h4)
        h4_i = h4_ind.iloc[-1]

        atr_mean = float(h4_ind["atr_14"].tail(50).mean() or 1.0)
        atr_ratio = float(h4_i["atr_14"] / atr_mean) if atr_mean > 0 else 1.0

        dt_ref = bar_time if bar_time is not None else datetime.now(timezone.utc)
        _, session_score = self._session_bucket(int(dt_ref.hour))

        return np.array([[
            float(h4_i["adx_14"]),
            float(h1_i["adx_14"]),
            float(m15_i["adx_14"]),
            float(h4_i["ema_sep_atr"]),
            float(h1_i["ema_sep_atr"]),
            atr_ratio,
            float(rr_ratio),
            session_score,
        ]])

    def score_setup(
        self,
        m15: pd.DataFrame,
        h1: pd.DataFrame,
        h4: pd.DataFrame,
        rr_ratio: float,
        bar_time: datetime | None = None,
    ) -> dict:
        if not self._fitted:
            self._fit_baseline()
        X = self.extract_features(m15, h1, h4, rr_ratio, bar_time=bar_time)
        probs = {name: float(m.predict_proba(X)[0][1]) for name, m in self.models.items()}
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
    ) -> tuple[bool, str]:
        sym = symbol.upper().strip()
        side = direction.upper().strip()
        if (
            not is_backtest
            and sl > 0
            and tp > 0
            and self._setup_sig(sym, side, sl, tp) in self.blocked_setups
        ):
            return False, "AI Loss-Guard blocked (exact setup previously resulted in SL)"

        rr_tier = max(2, min(5, int(round(float(rr_ratio or 2.0)))))
        dt_ref = bar_time if bar_time is not None else datetime.now(timezone.utc)
        sess_name, _ = self._session_bucket(int(dt_ref.hour))

        for key in (f"{sym}|{side}|1:{rr_tier}", f"{sym}|{side}|{sess_name}"):
            total, loss_pct = self.loss_bucket_rates.get(key, (0, 0.0))
            if total >= 6 and loss_pct >= 75.0:
                return False, f"AI Loss-Guard blocked ({key} has {loss_pct:.0f}% historical loss rate)"

        if ai_win_prob < 48.0:
            return False, f"AI Loss-Guard blocked (win prob {ai_win_prob:.1f}% < 48.0%)"

        return True, "OK"
