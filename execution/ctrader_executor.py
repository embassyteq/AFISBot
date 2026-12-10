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
        self.symbol_min_vol: Dict[str, int] = {}
        self.symbol_step_vol: Dict[str, int] = {}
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
        logging.info("Connected to cTrader socket. Authenticating app...")
        req = ProtoOAApplicationAuthReq()
        req.clientId = self.client_id
        req.clientSecret = self.client_secret
        self.client.send(req)

    def _on_disconnected(self, client, reason):
        self.authenticated = False
        logging.warning(f"Disconnected from cTrader: {reason}")

    def _on_message(self, client, message):
        payload = Protobuf.extract(message)

        if isinstance(payload, ProtoOAApplicationAuthRes):
            req = ProtoOAAccountAuthReq()
            req.ctidTraderAccountId = self.account_id
            req.accessToken = self.access_token
            self.client.send(req)

        elif isinstance(payload, ProtoOAAccountAuthRes):
            logging.info(f"CT_OK acct={self.account_id} live={self.is_live}")
            sym_req = ProtoOASymbolsListReq()
            sym_req.ctidTraderAccountId = self.account_id
            self.client.send(sym_req)

        elif isinstance(payload, ProtoOASymbolsListRes):
            for s in payload.symbol:
                raw = s.symbolName.upper().replace("/", "")
                key = None
                if raw == "GBPUSD" or raw.startswith("GBPUSD"):
                    key = "GBPUSD"
                elif raw in ("XAUUSD", "GOLD") or raw.startswith("XAUUSD"):
                    key = "XAUUSD"
                if key and key not in self.symbol_ids:
                    self.symbol_ids[key] = s.symbolId
                    self.symbol_digits[key] = int(getattr(s, "digits", self.symbol_digits[key]))
                    self.symbol_min_vol[key] = int(getattr(s, "minVolume", 100))
                    self.symbol_step_vol[key] = int(getattr(s, "stepVolume", 100))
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
