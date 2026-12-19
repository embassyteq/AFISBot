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
    Non-invasive execution & fill verification wrapper around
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

    def verify_readiness(self, risk_pct: float = 1.0) -> dict:
        dep = self.ex._assets_by_id.get(self.ex.deposit_asset_id or -1, "UNKNOWN")
        report: Dict[str, dict] = {}
        all_ok = True

        for sym in ("GBPUSD", "XAUUSD"):
            with self.ex._lock:
                spec = self.ex.specs.get(sym)
                bid = self.ex._latest_bid.get(sym)
                ask = self.ex._latest_ask.get(sym)

            if not spec:
                all_ok = False
                report[sym] = asdict(
                    PairReadiness(
                        sym, False, "", 0.0, 0.0, 0.0, 5, 100000,
                        0.0, 0.0, 0.0, 0.0, "Symbol unresolved on broker"
                    )
                )
                continue

            if spec.trading_mode != ProtoOATradingMode.ENABLED:
                all_ok = False
                report[sym] = asdict(
                    PairReadiness(
                        sym, False, spec.broker_name, 0.0, 0.0, 0.0,
                        spec.digits, spec.lot_size,
                        round(spec.min_volume / spec.lot_size, 4),
                        round(spec.step_volume / spec.lot_size, 4),
                        round(spec.max_volume / spec.lot_size, 4),
                        0.0, f"Trading disabled (mode={spec.trading_mode})"
                    )
                )
                continue

            if not bid or not ask or ask < bid:
                all_ok = False
                report[sym] = asdict(
                    PairReadiness(
                        sym, False, spec.broker_name, 0.0, 0.0, 0.0,
                        spec.digits, spec.lot_size,
                        round(spec.min_volume / spec.lot_size, 4),
                        round(spec.step_volume / spec.lot_size, 4),
                        round(spec.max_volume / spec.lot_size, 4),
                        0.0, "Waiting for live spot quote"
                    )
                )
                continue

            spread_pips = round((ask - bid) * (10 ** spec.pip_position), 2)
            sample_stop = 20.0 * (10 ** (-spec.pip_position))
            lot_check = self.compute_verified_lots(sym, sample_stop, risk_pct)
            sample_lots = lot_check["lots"] if lot_check.get("ok") else 0.0

            report[sym] = asdict(
                PairReadiness(
                    symbol=sym,
                    ready=True,
                    broker_name=spec.broker_name,
                    bid=round(bid, spec.digits),
                    ask=round(ask, spec.digits),
                    spread_pips=spread_pips,
                    digits=spec.digits,
                    lot_size=spec.lot_size,
                    min_lots=round(spec.min_volume / spec.lot_size, 4),
                    step_lots=round(spec.step_volume / spec.lot_size, 4),
                    max_lots=round(spec.max_volume / spec.lot_size, 4),
                    sample_lots=sample_lots,
                    reason="OK",
                )
            )

        return {
            "ok": all_ok,
            "account_id": self.ex.account_id,
            "is_live": self.ex.is_live,
            "deposit_currency": dep,
            "equity": round(float(self.ex.equity), 2),
            "equity_source": str(getattr(self.ex, "equity_source", "unknown")),
            "pairs": report,
        }

    def _emergency_close(self, ticket: int, position: dict | None) -> bool:
        """Request closure when broker-side protection cannot be verified."""
        if not position:
            return False
        try:
            req = ProtoOAClosePositionReq()
            req.ctidTraderAccountId = self.ex.account_id
            req.positionId = int(ticket)
            req.volume = int(position.get("volume") or 0)
            if req.volume <= 0:
                return False
            self.ex._safe_send(req)
            time.sleep(1.0)
            self.ex.refresh_account_and_positions()
            time.sleep(0.8)
            return not any(int(p.get("ticket", 0)) == int(ticket) for p in self.ex.open_positions)
        except Exception as exc:
            logging.critical("Emergency close request failed for %s: %s", ticket, exc)
            return False

    def verify_position_sl_tp(
        self,
        ticket: int,
        expected_sl: float,
        expected_tp: float,
        digits: int,
        direction: str,
        auto_repair: bool = True,
    ) -> dict:
        tolerance = max(10 ** (-int(digits)), 1e-8) * 2.0

        def reconcile():
            self.ex.refresh_account_and_positions()
            time.sleep(1.0)
            return next(
                (p for p in self.ex.open_positions if int(p.get("ticket", 0)) == int(ticket)),
                None,
            )

        pos = reconcile()
        if not pos:
            logging.critical("Order %s is not visible in broker reconciliation; manual account verification required", ticket)
            return {"verified": False, "reason": "Position not found in broker reconciliation; manual account verification required"}

        def check(current):
            entry = round(float(current.get("entry") or 0.0), digits)
            sl = round(float(current.get("sl") or 0.0), digits)
            tp = round(float(current.get("tp") or 0.0), digits)
            levels_match = (
                sl > 0 and tp > 0
                and abs(sl - round(expected_sl, digits)) <= tolerance
                and abs(tp - round(expected_tp, digits)) <= tolerance
            )
            actual_direction = str(current.get("direction") or "").upper()
            ordering = (
                entry > 0 and (sl < entry < tp if direction == "BUY" else tp < entry < sl)
            )
            direction_match = actual_direction == direction
            return entry, sl, tp, levels_match and ordering and direction_match

        entry, actual_sl, actual_tp, valid = check(pos)
        repaired = False
        if not valid and auto_repair:
            amend = ProtoOAAmendPositionSLTPReq()
            amend.ctidTraderAccountId = self.ex.account_id
            amend.positionId = int(ticket)
            amend.stopLoss = round(expected_sl, digits)
            amend.takeProfit = round(expected_tp, digits)
            self.ex._safe_send(amend)
            # An amendment request is not proof of acceptance: reconcile again.
            pos = reconcile()
            if pos:
                entry, actual_sl, actual_tp, valid = check(pos)
                repaired = valid

        if not valid:
            closed = self._emergency_close(ticket, pos)
            if not closed:
                logging.critical("Position %s still may be open without verified protection; immediate manual broker check required", ticket)
            return {
                "verified": False,
                "reason": f"Broker SL/TP mismatch or invalid ordering (SL={actual_sl}, TP={actual_tp}); emergency_close_confirmed={closed}",
                "emergency_close_confirmed": closed,
            }

        return {
            "verified": True,
            "entry": entry,
            "sl": actual_sl,
            "tp": actual_tp,
            "repaired": repaired,
        }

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
        intended_entry: float | None = None,
        features: list[float] | None = None,
        setup_model: str = "",
        setup_event_id: str = "",
        signal_time: str = "",
        trigger_time: str = "",
        sweep_time: str = "",
    ) -> dict:
        if not self.ex.ensure_connected():
            return {"ok": False, "stage": "connect", "error": "Executor not connected"}

        if not signal_time:
            return {"ok": False, "stage": "signal_freshness", "error": "Missing M5 retest timestamp"}
        try:
            signal_dt = datetime.fromisoformat(str(signal_time).replace("Z", "+00:00"))
            if signal_dt.tzinfo is None:
                signal_dt = signal_dt.replace(tzinfo=timezone.utc)
            age_seconds = (datetime.now(timezone.utc) - signal_dt.astimezone(timezone.utc)).total_seconds()
            if age_seconds < -120 or age_seconds > 600:
                return {"ok": False, "stage": "signal_freshness", "error": f"M5 retest signal expired or clock-skewed ({age_seconds:.0f}s old)"}
        except (TypeError, ValueError):
            return {"ok": False, "stage": "signal_freshness", "error": "Invalid M5 retest timestamp"}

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
                if self.cloud and username:
                    self.cloud.save_risk_state(username, self.guard.export_state())
                return {"ok": False, "stage": "safety_guard", "error": reason}
            if username and (not self.cloud or not self.cloud.save_risk_state(username, self.guard.export_state())):
                return {"ok": False, "stage": "risk_state_persistence", "error": "Daily risk state could not be persisted; order blocked"}

        sl_clean = round(float(stop_loss), spec.digits)
        tp_clean = round(float(take_profit), spec.digits)
        order_res = self.ex.place_market_order(
            symbol=symbol,
            direction=direction,
            stop_loss=sl_clean,
            take_profit=tp_clean,
            risk_pct=risk_pct,
            entry_price=intended_entry,
        )
        if not order_res.get("ok"):
            return {
                "ok": False,
                "stage": "order_send",
                "error": order_res.get("error", "Order failed"),
            }

        ticket = int(order_res["ticket"])
        sl_tp_check = self.verify_position_sl_tp(
            ticket=ticket,
            expected_sl=sl_clean,
            expected_tp=tp_clean,
            digits=spec.digits,
            direction=str(direction).upper(),
            auto_repair=True,
        )
        if not sl_tp_check.get("verified"):
            return {
                "ok": False,
                "stage": "protection_verification",
                "error": sl_tp_check.get("reason", "Broker protection could not be verified"),
                "ticket": ticket,
                "emergency_close_confirmed": bool(sl_tp_check.get("emergency_close_confirmed")),
            }

        final_entry = round(
            float(sl_tp_check.get("entry") or order_res["entry"]), spec.digits
        )
        final_sl = round(float(sl_tp_check.get("sl") or sl_clean), spec.digits)
        final_tp = round(float(sl_tp_check.get("tp") or tp_clean), spec.digits)

        if intended_entry is not None:
            with self.ex._lock:
                live_bid = self.ex._latest_bid.get(symbol)
                live_ask = self.ex._latest_ask.get(symbol)
            spread_abs = abs(float(live_ask or 0.0) - float(live_bid or 0.0))
            intended_stop_dist = abs(float(intended_entry) - sl_clean)
            max_fill_deviation = max(2.0 * spread_abs, 0.10 * intended_stop_dist)
            if abs(final_entry - float(intended_entry)) > max_fill_deviation:
                current_pos = next((p for p in self.ex.open_positions if int(p.get("ticket", 0)) == ticket), None)
                closed = self._emergency_close(ticket, current_pos)
                return {"ok": False, "stage": "fill_slippage", "error": "Actual fill moved outside the permitted entry tolerance", "emergency_close_confirmed": closed}

        risk_dist = abs(final_entry - final_sl)
        reward_dist = abs(final_tp - final_entry)
        logged_rr = round(reward_dist / risk_dist, 2) if risk_dist > 0 else 0.0
        minimum_acceptable_rr = max(1.95, float(rr_ratio or 2.0) - 0.10)
        if logged_rr < minimum_acceptable_rr:
            current_pos = next((p for p in self.ex.open_positions if int(p.get("ticket", 0)) == ticket), None)
            closed = self._emergency_close(ticket, current_pos)
            return {"ok": False, "stage": "post_fill_validation", "error": f"Actual fill RR {logged_rr:.2f} is below required {minimum_acceptable_rr:.2f}", "emergency_close_confirmed": closed}
        if self.guard is not None:
            self.guard.record_trade_opened(symbol)
            if self.cloud and username and not self.cloud.save_risk_state(username, self.guard.export_state()):
                current_pos = next((p for p in self.ex.open_positions if int(p.get("ticket", 0)) == ticket), None)
                closed = self._emergency_close(ticket, current_pos)
                logging.critical("Risk state persistence failed after order %s; emergency_close_confirmed=%s", ticket, closed)
                return {"ok": False, "stage": "risk_state_persistence", "error": "Trade count could not be persisted after order", "ticket": ticket, "emergency_close_confirmed": closed}
        opened_iso = order_res.get("open_iso") or datetime.now(timezone.utc).isoformat()

        if self.cloud and username:
            trade_saved = self.cloud.log_trade(
                {
                    "created_at": opened_iso,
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
                    "status": "OPEN",
                    "features": features,
                    "setup_model": setup_model,
                    "setup_event_id": setup_event_id,
                    "signal_time": signal_time,
                    "trigger_time": trigger_time,
                    "sweep_time": sweep_time,
                    "actual_rr": logged_rr,
                    "entry_time": opened_iso,
                }
            )
            if not trade_saved:
                current_pos = next((p for p in self.ex.open_positions if int(p.get("ticket", 0)) == ticket), None)
                closed = self._emergency_close(ticket, current_pos)
                logging.critical("Trade/feature persistence failed for %s; emergency_close_confirmed=%s; cloud_error=%s", ticket, closed, self.cloud.last_error)
                return {
                    "ok": False,
                    "stage": "trade_persistence",
                    "error": "Trade and AI feature record could not be persisted",
                    "ticket": ticket,
                    "emergency_close_confirmed": closed,
                }

        return {
            "ok": True,
            "ticket": ticket,
            "symbol": symbol,
            "broker_symbol": spec.broker_name,
            "direction": direction,
            "lots": order_res["lots"],
            "volume": order_res["volume"],
            "entry": final_entry,
            "sl": final_sl,
            "tp": final_tp,
            "open_iso": opened_iso,
            "rr_ratio": logged_rr,
            "sl_tp_verified": sl_tp_check.get("verified", False),
            "sl_tp_repaired": sl_tp_check.get("repaired", False),
            "actual_rr": logged_rr,
        }

    def run_demo_roundtrip_test(self, symbol: str = "GBPUSD") -> dict:
        """
        Places a minimum-volume demo market order with safe SL/TP,
        verifies fill + SL/TP attachment, and immediately closes it.
        Strictly blocked on Live accounts.
        """
        if self.ex.is_live:
            return {"ok": False, "error": "Refused: demo roundtrip test blocked on LIVE account"}

        with self.ex._lock:
            spec = self.ex.specs.get(symbol)
            bid = self.ex._latest_bid.get(symbol)
            ask = self.ex._latest_ask.get(symbol)
            equity = float(self.ex.equity)
        if not spec or not bid or not ask or equity <= 0:
            return {"ok": False, "error": f"{symbol} spec, quote, or equity unavailable"}

        pip = 10 ** (-spec.pip_position)
        stop_dist = 50 * pip
        sl = round(ask - stop_dist, spec.digits)
        tp = round(ask + 100 * pip, spec.digits)

        acct_to_usd = self._acct_to_usd_rate() or 1.0
        min_units = spec.min_volume / 100.0
        min_risk_usd = min_units * stop_dist
        needed_risk_pct = max(0.05, (min_risk_usd / (equity * acct_to_usd)) * 105.0)

        res = self.execute_verified_order(
            symbol=symbol,
            direction="BUY",
            stop_loss=sl,
            take_profit=tp,
            risk_pct=min(2.0, needed_risk_pct),
            intended_entry=ask,
            rr_ratio=2.0,
            signal_time=datetime.now(timezone.utc).isoformat(),
        )
        if not res.get("ok"):
            return res

        close_req = ProtoOAClosePositionReq()
        close_req.ctidTraderAccountId = self.ex.account_id
        close_req.positionId = int(res["ticket"])
        close_req.volume = int(res["volume"])
        self.ex._safe_send(close_req)
        time.sleep(1.5)
        self.ex.refresh_account_and_positions()

        res["closed_after_test"] = True
        return res


def _cli_main() -> None:
    parser = argparse.ArgumentParser(description="AFISBot Live Execution Verifier")
    parser.add_argument("--username", required=True, help="afis_users.username")
    parser.add_argument("--demo-roundtrip", action="store_true", help="Run 0.01-lot demo open/verify/close")
    parser.add_argument("--symbol", default="GBPUSD", choices=["GBPUSD", "XAUUSD"])
    args = parser.parse_args()

    cloud = AFISCloudSync()
    if not cloud.is_connected():
        logging.error("Supabase offline: %s", cloud.last_error)
        sys.exit(1)

    rows = (
        cloud.client.table("afis_users")
        .select("*")
        .eq("username", args.username)
        .execute()
        .data
        or []
    )
    if not rows:
        logging.error("User not found: %s", args.username)
        sys.exit(1)

    u = rows[0]
    ex = CTraderOpenAPIExecutor(
        client_id=u["ctrader_client_id"].strip(),
        client_secret=u["ctrader_client_secret"].strip(),
        access_token=u["ctrader_access_token"].strip(),
        account_id=int(str(u["ctrader_account_id"]).strip()),
        is_live=bool(u.get("ctrader_is_live", False)),
    )
    val = ex.validate_credentials(timeout=25.0)
    if not val.get("ok") or not ex.start():
        logging.error("Connection failed: %s", val.get("error") or ex.last_error)
        ex.disconnect()
        sys.exit(1)

    time.sleep(1.5)
    verifier = LiveExecutionVerifier(executor=ex, cloud=cloud)
    readiness = verifier.verify_readiness(risk_pct=1.0)
    logging.info("READINESS REPORT: %s", readiness)

    if args.demo_roundtrip:
        rt_res = verifier.run_demo_roundtrip_test(symbol=args.symbol)
        logging.info("DEMO ROUNDTRIP RESULT: %s", rt_res)

    ex.disconnect()


if __name__ == "__main__":
    _cli_main()
