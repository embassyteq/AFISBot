import argparse
import logging
import sys
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from typing import Dict, Optional

from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAAmendPositionSLTPReq,
    ProtoOAClosePositionReq,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
    ProtoOATradingMode,
)

from data.cloud_sync import AFISCloudSync
from execution.ctrader_executor import CTraderOpenAPIExecutor, SymbolSpec
from risk.safety_guard import AFISSafetyGuard

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
    force=True,
)


@dataclass
class PairReadiness:
    symbol: str
    ready: bool
    broker_name: str
    bid: float
    ask: float
    spread_pips: float
    digits: int
    lot_size: int
    min_lots: float
    step_lots: float
    max_lots: float
    sample_lots: float
    reason: str = "OK"


class LiveExecutionVerifier:
    """
    Fail-safe execution & fill verification wrapper around
    CTraderOpenAPIExecutor and AFISSafetyGuard.
    """

    DEFAULT_MAX_SPREAD_PIPS = {
        "GBPUSD": 3.5,
        "XAUUSD": 6.0,
    }

    def __init__(
        self,
        executor: CTraderOpenAPIExecutor,
        guard: Optional[AFISSafetyGuard] = None,
        cloud: Optional[AFISCloudSync] = None,
    ):
        self.ex = executor
        self.guard = guard
        self.cloud = cloud

    def _acct_to_usd_rate(self) -> Optional[float]:
        dep = self.ex._assets_by_id.get(self.ex.deposit_asset_id or -1, "")
        if dep == "USD":
            return 1.0
        if self.ex._conv_bid and self.ex._conv_ask:
            mid = (self.ex._conv_bid + self.ex._conv_ask) / 2.0
            if mid <= 0:
                return None
            return mid if self.ex._fx_conv_inverted else (1.0 / mid)
        return None

    def compute_verified_lots(
        self, symbol: str, stop_distance: float, risk_pct: float
    ) -> dict:
        with self.ex._lock:
            spec: Optional[SymbolSpec] = self.ex.specs.get(symbol)
            equity = float(self.ex.equity)
        if not spec:
            return {"ok": False, "error": f"{symbol} spec not loaded"}
        if stop_distance <= 0 or risk_pct <= 0 or equity <= 0:
            return {"ok": False, "error": "Invalid equity, risk_pct, or stop_distance"}

        acct_to_usd = self._acct_to_usd_rate()
        if not acct_to_usd:
            return {"ok": False, "error": "Missing USD conversion quote"}

        risk_usd = equity * (risk_pct / 100.0) * acct_to_usd
        units = risk_usd / stop_distance
        vol_cents = self.ex._floor_volume(spec, int(units * 100))
        if vol_cents is None:
            return {
                "ok": False,
                "error": f"Calculated size below minVolume ({spec.min_volume})",
            }
        return {
            "ok": True,
            "volume_cents": vol_cents,
            "lots": round(vol_cents / spec.lot_size, 4),
            "risk_usd": round(risk_usd, 2),
        }

    def _emergency_close(self, ticket: int, volume: int) -> None:
        logging.critical("EMERGENCY CLOSE triggered for unprotected ticket=%s", ticket)
        close_req = ProtoOAClosePositionReq()
        close_req.ctidTraderAccountId = self.ex.account_id
        close_req.positionId = int(ticket)
        close_req.volume = int(volume)
        self.ex._safe_send(close_req)

    @staticmethod
    def _sl_tp_valid(
        direction: str,
        entry: float,
        sl: float,
        tp: float,
        exp_sl: float,
        exp_tp: float,
        tol: float,
    ) -> bool:
        if sl <= 0 or tp <= 0 or entry <= 0:
            return False
        if direction == "BUY" and not (sl < entry < tp):
            return False
        if direction == "SELL" and not (tp < entry < sl):
            return False
        return abs(sl - exp_sl) <= tol and abs(tp - exp_tp) <= tol

    def verify_position_sl_tp(
        self,
        ticket: int,
        direction: str,
        expected_sl: float,
        expected_tp: float,
        digits: int,
        volume: int = 0,
        auto_repair: bool = True,
    ) -> dict:
        tol = max(2.0 * (10 ** (-digits)), 1e-6)
        self.ex.refresh_account_and_positions()
        time.sleep(1.0)
        pos = next(
            (p for p in self.ex.open_positions if int(p.get("ticket", 0)) == int(ticket)),
            None,
        )
        if not pos:
            return {"verified": False, "reason": "Position not found in reconcile"}

        entry = round(float(pos.get("entry") or 0.0), digits)
        actual_sl = round(float(pos.get("sl") or 0.0), digits)
        actual_tp = round(float(pos.get("tp") or 0.0), digits)
        if self._sl_tp_valid(direction, entry, actual_sl, actual_tp, expected_sl, expected_tp, tol):
            return {"verified": True, "entry": entry, "sl": actual_sl, "tp": actual_tp, "repaired": False}

        if not auto_repair:
            return {"verified": False, "reason": f"Invalid SL/TP (sl={actual_sl}, tp={actual_tp})"}

        amend = ProtoOAAmendPositionSLTPReq()
        amend.ctidTraderAccountId = self.ex.account_id
        amend.positionId = int(ticket)
        amend.stopLoss = round(expected_sl, digits)
        amend.takeProfit = round(expected_tp, digits)
        self.ex._safe_send(amend)
        time.sleep(1.0)

        self.ex.refresh_account_and_positions()
        time.sleep(1.0)
        pos2 = next(
            (p for p in self.ex.open_positions if int(p.get("ticket", 0)) == int(ticket)),
            None,
        )
        if pos2:
            e2 = round(float(pos2.get("entry") or 0.0), digits)
            sl2 = round(float(pos2.get("sl") or 0.0), digits)
            tp2 = round(float(pos2.get("tp") or 0.0), digits)
            if self._sl_tp_valid(direction, e2, sl2, tp2, expected_sl, expected_tp, tol):
                return {"verified": True, "entry": e2, "sl": sl2, "tp": tp2, "repaired": True}

        if volume > 0:
            self._emergency_close(ticket, volume)
        return {"verified": False, "reason": "SL/TP confirmation failed after amend; emergency close sent"}

    def execute_verified_order(
        self,
        symbol: str,
        direction: str,
        stop_loss: float,
        take_profit: float,
        risk_pct: float = 1.0,
        username: Optional[str] = None,
        rr_ratio: float = 0.0,
        ai_win_prob: float = 0.0,
        entry_price: Optional[float] = None,
        invalidation_price: Optional[float] = None,
        max_entry_deviation: Optional[float] = None,
        setup_model: str = "",
        event_id: str = "",
        features: Optional[list] = None,
    ) -> dict:
        if not self.ex.ensure_connected():
            return {"ok": False, "stage": "connect", "error": "Executor not connected"}
        spec = self.ex.specs.get(symbol)
        if not spec:
            return {"ok": False, "stage": "spec", "error": f"{symbol} unresolved"}
        spread_pips = self.ex.get_spread_pips(symbol)
        if spread_pips is None:
            return {"ok": False, "stage": "quote", "error": f"No live spread for {symbol}"}
        if self.guard is not None:
            max_pips = self.DEFAULT_MAX_SPREAD_PIPS.get(symbol, 5.0)
            ok_guard, reason = self.guard.can_open_trade(
                symbol=symbol,
                current_equity=self.ex.equity,
                open_positions=self.ex.open_positions,
                spread_points=spread_pips,
                max_allowed_spread=max_pips,
            )
            if not ok_guard:
                return {"ok": False, "stage": "safety_guard", "error": reason}

        sl_clean = round(float(stop_loss), spec.digits)
        tp_clean = round(float(take_profit), spec.digits)
        order_res = self.ex.place_market_order(
            symbol=symbol,
            direction=direction,
            stop_loss=sl_clean,
            take_profit=tp_clean,
            risk_pct=risk_pct,
            entry_price=entry_price,
            invalidation_price=invalidation_price,
            max_entry_deviation=max_entry_deviation,
        )
        if not order_res.get("ok"):
            return {"ok": False, "stage": "order_send", "error": order_res.get("error", "Order failed")}

        ticket = int(order_res["ticket"])
        sl_tp_check = self.verify_position_sl_tp(
            ticket=ticket,
            direction=direction,
            expected_sl=sl_clean,
            expected_tp=tp_clean,
            digits=spec.digits,
            volume=int(order_res["volume"]),
            auto_repair=True,
        )
        if not sl_tp_check.get("verified"):
            return {"ok": False, "stage": "sl_tp_verify", "error": sl_tp_check.get("reason", "Unprotected position")}
        if self.guard is not None:
            self.guard.record_trade_opened(symbol)

        final_entry = round(float(sl_tp_check["entry"]), spec.digits)
        final_sl = round(float(sl_tp_check["sl"]), spec.digits)
        final_tp = round(float(sl_tp_check["tp"]), spec.digits)
        risk_dist = abs(final_entry - final_sl)
        reward_dist = abs(final_tp - final_entry)
        logged_rr = round(reward_dist / risk_dist, 2) if risk_dist > 0 else round(float(rr_ratio or 2.0), 2)
        opened_iso = order_res.get("open_iso") or datetime.now(timezone.utc).isoformat()
        if self.cloud and username:
            self.cloud.log_trade({
                "created_at": opened_iso,
                "entry_time": opened_iso,
                "username": username,
                "ticket": ticket,
                "symbol": symbol,
                "direction": direction,
                "lots": order_res["lots"],
                "entry_price": final_entry,
                "stop_loss": final_sl,
                "take_profit": final_tp,
                "rr_ratio": logged_rr,
                "ai_win_prob": ai_win_prob,
                "setup_model": setup_model,
                "event_id": event_id,
                "features": features,
                "status": "OPEN",
            })
        return {"ok": True, "ticket": ticket, "symbol": symbol, "broker_symbol": spec.broker_name, "direction": direction, "lots": order_res["lots"], "volume": order_res["volume"], "entry": final_entry, "sl": final_sl, "tp": final_tp, "open_iso": opened_iso, "rr_ratio": logged_rr, "sl_tp_verified": True, "sl_tp_repaired": sl_tp_check.get("repaired", False)}
