import unittest

import numpy as np
import pandas as pd

from ai.setup_classifier import AFISShadowClassifier
from core.alms_engine import _simulate_bar_exit, _validate_candidate
from core.gbp_usd import _opposing_liquidity_target as gbp_target
from core.xau_usd import _opposing_liquidity_target as xau_target
from risk.safety_guard import AFISSafetyGuard
from routes.risk_set import build_user_risk_policy


class SafetyGuardTests(unittest.TestCase):
    def test_daily_state_round_trip(self):
        guard = AFISSafetyGuard(1.0, 3, 2, 5.0, fvg_cooldown_minutes=30)
        guard.sync_day(10000.0)
        guard.record_trade_opened("GBPUSD")

        restored = AFISSafetyGuard(1.0, 3, 2, 5.0, fvg_cooldown_minutes=30)
        restored.restore_state(guard.export_state())

        self.assertEqual(restored.daily_trades_taken, 1)
        self.assertEqual(restored.current_day, guard.current_day)
        self.assertIn("GBPUSD", restored.recent_entries)

    def test_drawdown_lockout_and_no_hidden_ceilings(self):
        guard = AFISSafetyGuard(1.0, 3, 2, 5.0)
        allowed, _ = guard.can_open_trade("GBPUSD", 10000.0, [], 1.0, 5.0)
        self.assertTrue(allowed)
        allowed, reason = guard.can_open_trade("GBPUSD", 9400.0, [], 1.0, 5.0)
        self.assertFalse(allowed)
        self.assertIn("DAILY LOSS LOCKOUT", reason)
        custom = AFISSafetyGuard(risk_per_trade_pct=3.5, max_daily_trades=12)
        self.assertEqual(custom.risk_per_trade_pct, 3.5)
        self.assertEqual(custom.max_daily_trades, 12)
class StrategyTargetTests(unittest.TestCase):
    def test_gbp_target_uses_nearest_opposing_liquidity(self):
        self.assertEqual(gbp_target("BUY", 1.10000, {"BSL": [1.10300], "SSL": []}), 1.10280)
        self.assertEqual(gbp_target("BUY", 1.10000, {"BSL": [], "SSL": []}), 0.0)

    def test_gold_target_uses_nearest_opposing_liquidity(self):
        self.assertEqual(xau_target("SELL", 2000.0, {"BSL": [], "SSL": [1995.0]}), 1995.05)
        self.assertEqual(xau_target("SELL", 2000.0, {"BSL": [], "SSL": []}), 0.0)


class CandidateChronologyTests(unittest.TestCase):
    def _candidate(self):
        return {
            "symbol": "GBPUSD",
            "direction": "BUY",
            "entry": 1.10000,
            "sl": 1.09900,
            "tp": 1.10200,
            "rr": 2.0,
            "sweep_time": "2026-12-19T09:00:00+00:00",
            "trigger_time": "2026-12-19T09:15:00+00:00",
            "retest_time": "2026-12-19T09:15:00+00:00",
            "setup_event_id": "GBP_TEST_20261219T090000",
            "h4_state": "BULLISH",
            "h1_state": "BULLISH",
        }

    def test_candidate_with_correct_event_order_and_user_bounds_is_accepted(self):
        policy = build_user_risk_policy({
            "min_rr": 2.0,
            "gbpusd_sl_min_pips": 5.0,
            "gbpusd_sl_max_pips": 15.0,
            "use_be": True,
        })
        ok, _, clean = _validate_candidate(self._candidate(), "GBPUSD", policy)
        self.assertTrue(ok)
        self.assertTrue(clean["use_be"])
        self.assertEqual(clean["setup_event_id"], "GBP_TEST_20261219T090000")

    def test_candidate_with_retest_before_trigger_is_rejected(self):
        policy = build_user_risk_policy({"min_rr": 2.0})
        candidate = self._candidate()
        candidate["retest_time"] = "2026-12-19T09:10:00+00:00"
        ok, reason, _ = _validate_candidate(candidate, "GBPUSD", policy)
        self.assertFalse(ok)
        self.assertIn("chronology", reason.lower())
class BacktestExecutionTests(unittest.TestCase):
    def test_same_m5_bar_sl_and_tp_is_resolved_sl_first(self):
        trade = {"direction": "BUY", "entry": 100.0, "sl": 99.0, "tp": 102.0, "risk_dist": 1.0, "risk_amt": 100.0, "rr": 2.0}
        m15_bar = pd.Series({"high": 102.0, "low": 98.0, "open": 100.0, "close": 100.0})
        m5 = pd.DataFrame([{"high": 102.0, "low": 98.0, "open": 100.0, "close": 100.0}])
        closed, label, pnl = _simulate_bar_exit(trade, m15_bar, m5, spread_cost=3.0, use_be=False)
        self.assertTrue(closed)
        self.assertEqual(label, "SL")
        self.assertEqual(pnl, -103.0)

    def test_empty_post_entry_bars_do_not_fall_back_to_pre_entry_m15_bar(self):
        trade = {"direction": "BUY", "entry": 100.0, "sl": 99.0, "tp": 102.0, "risk_dist": 1.0, "risk_amt": 100.0, "rr": 2.0}
        m15_bar = pd.Series({"high": 102.0, "low": 98.0, "open": 100.0, "close": 100.0})
        closed, _, _ = _simulate_bar_exit(trade, m15_bar, pd.DataFrame(), 3.0, fallback_to_m15=False)
        self.assertFalse(closed)

    def test_use_be_moves_stop_only_when_enabled(self):
        trade = {"direction": "BUY", "entry": 100.0, "sl": 99.0, "tp": 103.0, "risk_dist": 1.0, "risk_amt": 100.0, "rr": 3.0}
        m15_bar = pd.Series({"high": 101.2, "low": 100.0, "open": 100.0, "close": 101.0})
        m5 = pd.DataFrame([
            {"high": 101.2, "low": 100.1, "open": 100.0, "close": 101.0},
            {"high": 100.5, "low": 99.9, "open": 101.0, "close": 100.0},
        ])
        closed, label, pnl = _simulate_bar_exit(trade, m15_bar, m5, spread_cost=3.0, use_be=True)
        self.assertTrue(closed)
        self.assertEqual(label, "BE")
        self.assertEqual(pnl, -3.0)
class AIDataIntegrityTests(unittest.TestCase):
    @staticmethod
    def _frame(freq, n, start=1.1):
        rng = np.random.default_rng(7)
        index = pd.date_range("2026-01-01", periods=n, freq=freq, tz="UTC")
        close = start + np.cumsum(rng.normal(0, 0.0002, n))
        open_ = np.r_[close[0], close[:-1]]
        return pd.DataFrame(
            {
                "open": open_,
                "high": np.maximum(open_, close) + 0.0003,
                "low": np.minimum(open_, close) - 0.0003,
                "close": close,
            },
            index=index,
        )

    def test_ai_requires_explicit_supported_symbol_and_direction(self):
        ai = AFISShadowClassifier()
        m15 = self._frame("15min", 250)
        h1 = self._frame("1h", 250)
        h4 = self._frame("4h", 250)
        missing = ai.score_setup(m15, h1, h4, 2.0, direction="SELL")
        unknown = ai.score_setup(m15, h1, h4, 2.0, symbol="USDJPY", direction="SELL")
        self.assertEqual(missing["score_type"], "rejected_missing_symbol_or_direction")
        self.assertEqual(unknown["score_type"], "rejected_missing_symbol_or_direction")

    def test_feature_extraction_ignores_unfinished_final_bar(self):
        ai = AFISShadowClassifier()
        m15 = self._frame("15min", 250)
        h1 = self._frame("1h", 250)
        h4 = self._frame("4h", 250)
        base = ai.extract_features(m15, h1, h4, 2.0, direction="SELL")
        changed = m15.copy()
        changed.iloc[-1, changed.columns.get_loc("close")] = 99.0
        changed.iloc[-1, changed.columns.get_loc("high")] = 100.0
        changed_features = ai.extract_features(changed, h1, h4, 2.0, direction="SELL")
        np.testing.assert_allclose(base, changed_features)
        self.assertEqual(base.shape, (1, AFISShadowClassifier.FEATURE_COUNT))
        self.assertEqual(base[0, 9], -1.0)
        context = {
            "setup_model": "GBP_REVERSAL",
            "sweep_extreme": 1.1020,
            "liquidity_level": 1.1000,
            "fvg_width_atr": 0.45,
            "displacement_atr": 1.35,
            "h4_state": "BULLISH",
            "h1_state": "BEARISH",
            "stop_anchor": "M5_SWING",
        }
        strategy_features = ai.extract_features(m15, h1, h4, 2.0, direction="BUY", setup_context=context)
        self.assertEqual(strategy_features.shape, (1, AFISShadowClassifier.FEATURE_COUNT))
        self.assertAlmostEqual(strategy_features[0, 11], 0.45)
        self.assertAlmostEqual(strategy_features[0, 12], 1.35)
        self.assertEqual(strategy_features[0, 13], 1.0)
        self.assertEqual(strategy_features[0, 14], 1.0)
        self.assertEqual(strategy_features[0, 15], -1.0)
        self.assertEqual(strategy_features[0, 16], 1.0)


if __name__ == "__main__":
    unittest.main()
