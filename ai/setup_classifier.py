import numpy as np
import pandas as pd
from datetime import datetime, timezone
from sklearn.ensemble import RandomForestClassifier, GradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler
from sklearn.pipeline import make_pipeline

from core.alms_engine import compute_indicators


class AFISShadowClassifier:
    """
    Shadow-Mode AI Setup Evaluator (Random Forest + Gradient Boosting + Logistic Regression).
    Scores ALMS trade setups (0-100% win probability) without overriding core risk controls.
    """

    def __init__(self):
        self.models = {
            "rf": RandomForestClassifier(n_estimators=80, max_depth=5, random_state=42),
            "gb": GradientBoostingClassifier(n_estimators=60, max_depth=3, random_state=42),
            "lr": make_pipeline(StandardScaler(), LogisticRegression(max_iter=300, random_state=42)),
        }
        self._fitted = False
        self._fit_baseline()

    def _fit_baseline(self) -> None:
        """
        Pre-fits ensemble on synthetic structural regime priors so scoring is immediately
        available out-of-the-box before live closed trades accumulate.
        Features: [h4_adx, h1_adx, m15_adx, h4_ema_sep, h1_ema_sep, atr_ratio, rr_ratio, session_score]
        """
        rng = np.random.default_rng(42)
        n = 400
        h4_adx = rng.uniform(18, 45, n)
        h1_adx = rng.uniform(18, 45, n)
        m15_adx = rng.uniform(15, 45, n)
        h4_sep = rng.uniform(0.3, 3.0, n)
        h1_sep = rng.uniform(0.3, 3.0, n)
        atr_ratio = rng.uniform(0.5, 2.2, n)
        rr_ratio = rng.uniform(2.0, 3.0, n)
        session = rng.choice([0.4, 0.8, 1.0], size=n, p=[0.2, 0.3, 0.5])

        X = np.column_stack([h4_adx, h1_adx, m15_adx, h4_sep, h1_sep, atr_ratio, rr_ratio, session])
        logit = (
            0.04 * (h4_adx - 25)
            + 0.03 * (h1_adx - 24)
            + 0.35 * (h4_sep - 0.8)
            + 0.25 * (h1_sep - 0.8)
            - 0.65 * np.abs(atr_ratio - 1.15)
            + 0.90 * (session - 0.7)
            - 0.15 * (rr_ratio - 2.2)
        )
        probs = 1.0 / (1.0 + np.exp(-logit))
        y = (rng.uniform(0, 1, n) < probs).astype(int)

        for model in self.models.values():
            model.fit(X, y)
        self._fitted = True

    def extract_features(self, m15: pd.DataFrame, h1: pd.DataFrame, h4: pd.DataFrame, rr_ratio: float) -> np.ndarray:
        m15_i = compute_indicators(m15).iloc[-1]
        h1_i = compute_indicators(h1).iloc[-1]
        h4_ind = compute_indicators(h4)
        h4_i = h4_ind.iloc[-1]

        atr_mean = float(h4_ind["atr_14"].tail(50).mean() or 1.0)
        atr_ratio = float(h4_i["atr_14"] / atr_mean) if atr_mean > 0 else 1.0

        hour_utc = datetime.now(timezone.utc).hour
        if 12 <= hour_utc <= 16:
            session_score = 1.0
        elif 7 <= hour_utc <= 11:
            session_score = 0.8
        else:
            session_score = 0.4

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

    def score_setup(self, m15: pd.DataFrame, h1: pd.DataFrame, h4: pd.DataFrame, rr_ratio: float) -> dict:
        if not self._fitted:
            self._fit_baseline()
        X = self.extract_features(m15, h1, h4, rr_ratio)
        probs = {name: float(m.predict_proba(X)[0][1]) for name, m in self.models.items()}
        ensemble_prob = sum(probs.values()) / len(probs)
        return {
            "ai_win_prob": round(ensemble_prob * 100.0, 1),
            "rf_prob": round(probs["rf"] * 100.0, 1),
            "gb_prob": round(probs["gb"] * 100.0, 1),
            "lr_prob": round(probs["lr"] * 100.0, 1),
        }
