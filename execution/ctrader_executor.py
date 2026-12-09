import os
import time
import threading
import logging
from typing import Dict, List, Optional
import pandas as pd

from ctrader_open_api import Client, Protobuf, TcpProtocol, EndPoints
from ctrader_open_api.messages.OpenApiCommonMessages_pb2 import *
from ctrader_open_api.messages.OpenApiMessages_pb2 import *
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import *
from twisted.internet import reactor


class CTraderOpenAPIExecutor:
    """
    Cloud-native cTrader Open API execution bridge (runs on Linux cloud without Windows/MT5).
    Supports live Break-Even (+1.5R) trailing, live spot spread tracking, and exact positionId / realized P&L tracking.
    """

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        access_token: str,
        account_id: int,
        is_live: bool = False,
    ):
        self.client_id = client_id
        self.client_secret = client_secret
        self.access_token = access_token
        self.account_id = int(account_id)
        self.is_live = is_live

        host = EndPoints.PROTOBUF_LIVE_HOST if is_live else EndPoints.PROTOBUF_DEMO_HOST
        self.client = Client(host, EndPoints.PROTOBUF_PORT, TcpProtocol)

        self.authenticated = False
        self.equity = 10000.0
        self.money_digits = 2
        self.symbol_ids: Dict[str, int] = {}
        self.symbol_digits: Dict[str, int] = {"GBPUSD": 5, "XAUUSD": 2}
        self.current_spread_points: Dict[str, int] = {"GBPUSD": 15, "XAUUSD": 25}
        self._latest_bid: Dict[str, float] = {}
        self._latest_ask: Dict[str, float] = {}
        self.open_positions: List[dict] = []
        self.closed_pnl_by_position: Dict[int, float] = {}
        self._bar_events: Dict[str, threading.Event] = {}
        self._bar_results: Dict[str, pd.DataFrame] = {}
        self._order_event: Optional[threading.Event] = None
        self._last_order_result: dict = {}

    def _safe_send(self, req) -> None:
        if reactor.running:
            reactor.callFromThread(self.client.send, req)
        else:
            self.client.send(req)

    def start(self) -> bool:
        self.client.setConnectedCallback(self._on_connected)
        self.client.setDisconnectedCallback(self._on_disconnected)
        self.client.setMessageReceivedCallback(self._on_message)

        if not reactor.running:
            thread = threading.Thread(target=self._run_reactor, daemon=True)
            thread.start()
        else:
            reactor.callFromThread(self.client.startService)

        for _ in range(30):
            if self.authenticated:
                return True
            time.sleep(0.5)
        return False

    def _run_reactor(self):
        self.client.startService()
        if not reactor.running:
            reactor.run(installSignalHandlers=False)

    def _on_connected(self, client):
        logging.info("Connected to cTrader Open API socket. Authenticating application...")
        req = ProtoOAApplicationAuthReq()
        req.clientId = self.client_id
        req.clientSecret = self.client_secret
        self.client.send(req)

    def _on_disconnected(self, client, reason):
        self.authenticated = False
        logging.warning(f"Disconnected from cTrader Open API: {reason}")

    def _on_message(self, client, message):
        payload = Protobuf.extract(message)

        if isinstance(payload, ProtoOAApplicationAuthRes):
            req = ProtoOAAccountAuthReq()
            req.ctidTraderAccountId = self.account_id
            req.accessToken = self.access_token
            self.client.send(req)

        elif isinstance(payload, ProtoOAAccountAuthRes):
            logging.info(f"Authenticated cTrader Account ID: {self.account_id}")
            sym_req = ProtoOASymbolsListReq()
            sym_req.ctidTraderAccountId = self.account_id
            self.client.send(sym_req)

        elif isinstance(payload, ProtoOASymbolsListRes):
            for s in payload.symbol:
                raw_name = s.symbolName.upper().replace("/", "")
                if raw_name == "GBPUSD" or raw_name.startswith("GBPUSD"):
                    self.symbol_ids.setdefault("GBPUSD", s.symbolId)
                elif raw_name in ("XAUUSD", "GOLD") or raw_name.startswith("XAUUSD"):
                    self.symbol_ids.setdefault("XAUUSD", s.symbolId)
            if self.symbol_ids:
                spot_req = ProtoOASubscribeSpotsReq()
                spot_req.ctidTraderAccountId = self.account_id
                spot_req.symbolId.extend(list(self.symbol_ids.values()))
                self.client.send(spot_req)
            self.refresh_account_and_positions()
            self.authenticated = True

        elif isinstance(payload, ProtoOASpotEvent):
            sym_name = next((k for k, v in self.symbol_ids.items() if v == payload.symbolId), None)
            if sym_name:
                if payload.HasField("bid"):
                    self._latest_bid[sym_name] = payload.bid / 100000.0
                if payload.HasField("ask"):
                    self._latest_ask[sym_name] = payload.ask / 100000.0
                bid = self._latest_bid.get(sym_name)
                ask = self._latest_ask.get(sym_name)
                if bid and ask and ask >= bid:
                    mult = 100000 if sym_name == "GBPUSD" else 100
                    self.current_spread_points[sym_name] = int(round((ask - bid) * mult))

        elif isinstance(payload, ProtoOAReconcileRes):
            self.open_positions = []
            for p in payload.position:
                if getattr(p.tradeData, "comment", "").startswith("AFIS_v1"):
                    sym_name = next((k for k, v in self.symbol_ids.items() if v == p.tradeData.symbolId), "UNKNOWN")
                    side = "BUY" if p.tradeData.tradeSide == ProtoOATradeSide.BUY else "SELL"
                    self.open_positions.append({
                        "ticket": int(p.positionId),
                        "symbol": sym_name,
                        "direction": side,
                        "entry": float(getattr(p, "price", 0.0)),
                        "sl": float(getattr(p, "stopLoss", 0.0)),
                        "tp": float(getattr(p, "takeProfit", 0.0)),
                    })

        elif isinstance(payload, ProtoOATraderRes):
            self.money_digits = getattr(payload.trader, "moneyDigits", 2)
            self.equity = payload.trader.balance / (10 ** self.money_digits)

        elif isinstance(payload, ProtoOAExecutionEvent):
            if payload.HasField("position"):
                pos_id = int(payload.position.positionId)
                exec_price = getattr(payload.position, "price", 0.0)
                if self._order_event and not self._order_event.is_set():
                    self._last_order_result = {"ok": True, "ticket": pos_id, "entry": exec_price}
                    self._order_event.set()
            if payload.HasField("deal") and payload.deal.HasField("closePositionDetail"):
                detail = payload.deal.closePositionDetail
                pos_id = int(payload.deal.positionId)
                digits = getattr(detail, "moneyDigits", self.money_digits)
                net = (detail.grossProfit + detail.swap + detail.commission) / (10 ** digits)
                self.closed_pnl_by_position[pos_id] = round(net, 2)

        elif isinstance(payload, ProtoOAOrderErrorEvent):
            if self._order_event and not self._order_event.is_set():
                self._last_order_result = {"ok": False, "error": getattr(payload, "description", "cTrader Order Error")}
                self._order_event.set()

        elif isinstance(payload, ProtoOAGetTrendbarsRes):
            key = f"{payload.symbolId}_{payload.period}"
            rows = []
            for b in payload.trendbar:
                low = b.low / 100000.0
                rows.append({
                    "time": pd.to_datetime(b.utcTimestampInMinutes * 60, unit="s", utc=True),
                    "open": low + (b.deltaOpen / 100000.0),
                    "high": low + (b.deltaHigh / 100000.0),
                    "low": low,
                    "close": low + (b.deltaClose / 100000.0),
                })
            df = pd.DataFrame(rows)
            if not df.empty:
                df = df.set_index("time").sort_index()
            self._bar_results[key] = df
            if key in self._bar_events:
                self._bar_events[key].set()

    def ensure_connected(self) -> bool:
        if self.authenticated:
            return True
        logging.info(f"Reconnecting cTrader Account {self.account_id}...")
        if not reactor.running:
            thread = threading.Thread(target=self._run_reactor, daemon=True)
            thread.start()
        else:
            try:
                reactor.callFromThread(self.client.stopService)
            except Exception:
                pass
            time.sleep(0.5)
            reactor.callFromThread(self.client.startService)

        for _ in range(25):
            if self.authenticated:
                return True
            time.sleep(0.5)
        return False

    def refresh_account_and_positions(self):
        t_req = ProtoOATraderReq()
        t_req.ctidTraderAccountId = self.account_id
        self._safe_send(t_req)

        r_req = ProtoOAReconcileReq()
        r_req.ctidTraderAccountId = self.account_id
        self._safe_send(r_req)

    def trail_breakeven_positions(self, current_prices: Dict[str, float]) -> None:
        """Moves Stop Loss to Break-Even (+tiny buffer) once an open trade reaches +1.5R."""
        for pos in self.open_positions:
            sym = pos.get("symbol")
            price = current_prices.get(sym, 0.0)
            entry = pos.get("entry", 0.0)
            sl = pos.get("sl", 0.0)
            tp = pos.get("tp", 0.0)
            direction = pos.get("direction")
            if not price or not entry or not sl:
                continue

            if direction == "BUY":
                risk_d = entry - sl
                if risk_d <= 0:
                    continue
                be_level = round(entry + (0.00005 if sym == "GBPUSD" else 0.15), 5 if sym == "GBPUSD" else 2)
                if price >= entry + (1.5 * risk_d) and sl < be_level:
                    req = ProtoOAAmendPositionSLTPReq()
                    req.ctidTraderAccountId = self.account_id
                    req.positionId = int(pos["ticket"])
                    req.stopLoss = be_level
                    if tp > 0:
                        req.takeProfit = tp
                    self._safe_send(req)
                    logging.info(f"[{sym}] Trailed SL to Break-Even ({be_level}) on Ticket {pos['ticket']}")

            elif direction == "SELL":
                risk_d = sl - entry
                if risk_d <= 0:
                    continue
                be_level = round(entry - (0.00005 if sym == "GBPUSD" else 0.15), 5 if sym == "GBPUSD" else 2)
                if price <= entry - (1.5 * risk_d) and sl > be_level:
                    req = ProtoOAAmendPositionSLTPReq()
                    req.ctidTraderAccountId = self.account_id
                    req.positionId = int(pos["ticket"])
                    req.stopLoss = be_level
                    if tp > 0:
                        req.takeProfit = tp
                    self._safe_send(req)
                    logging.info(f"[{sym}] Trailed SL to Break-Even ({be_level}) on Ticket {pos['ticket']}")

    def get_ohlcv(self, symbol: str, period_enum, count: int = 250) -> Optional[pd.DataFrame]:
        sym_id = self.symbol_ids.get(symbol)
        if not sym_id:
            return None

        key = f"{sym_id}_{period_enum}"
        evt = threading.Event()
        self._bar_events[key] = evt

        now_ms = int(time.time() * 1000)
        minutes_per_bar = {
            ProtoOATrendbarPeriod.M5: 5,
            ProtoOATrendbarPeriod.M15: 15,
            ProtoOATrendbarPeriod.H1: 60,
            ProtoOATrendbarPeriod.H4: 240,
        }.get(period_enum, 15)

        lookback_bars = int(count * 1.65)
        req = ProtoOAGetTrendbarsReq()
        req.ctidTraderAccountId = self.account_id
        req.symbolId = sym_id
        req.period = period_enum
        req.fromTimestamp = now_ms - (lookback_bars * minutes_per_bar * 60 * 1000)
        req.toTimestamp = now_ms
        self._safe_send(req)

        if evt.wait(timeout=10.0):
            return self._bar_results.get(key)
        return None

    def place_market_order(
        self,
        symbol: str,
        direction: str,
        entry_price: float,
        stop_loss: float,
        take_profit: float,
        risk_pct: float = 1.0,
    ) -> dict:
        sym_id = self.symbol_ids.get(symbol)
        if not sym_id:
            return {"ok": False, "error": f"Symbol {symbol} not mapped"}

        risk_usd = self.equity * (risk_pct / 100.0)
        stop_dist = abs(entry_price - stop_loss)
        if stop_dist <= 0:
            return {"ok": False, "error": "Invalid stop distance"}

        if symbol == "GBPUSD":
            lots = max(0.01, round(risk_usd / (stop_dist * 100000.0), 2))
            volume_cents = int(lots * 10000000)
        else:
            lots = max(0.01, round(risk_usd / (stop_dist * 100.0), 2))
            volume_cents = int(lots * 10000)

        rel_sl = int(round(abs(entry_price - stop_loss) * 100000))
        rel_tp = int(round(abs(take_profit - entry_price) * 100000))

        self._last_order_result = {}
        self._order_event = threading.Event()

        req = ProtoOANewOrderReq()
        req.ctidTraderAccountId = self.account_id
        req.symbolId = sym_id
        req.orderType = ProtoOAOrderType.MARKET
        req.tradeSide = ProtoOATradeSide.BUY if direction == "BUY" else ProtoOATradeSide.SELL
        req.volume = volume_cents
        req.relativeStopLoss = rel_sl
        req.relativeTakeProfit = rel_tp
        req.comment = "AFIS_v1_ALMS"
        self._safe_send(req)

        if self._order_event.wait(timeout=10.0) and self._last_order_result.get("ok"):
            return {
                "ok": True,
                "ticket": self._last_order_result["ticket"],
                "lots": lots,
                "entry": self._last_order_result.get("entry") or entry_price,
            }
        return {"ok": False, "error": self._last_order_result.get("error", "Order confirmation timeout")}
