import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Dict, List, Optional

import pandas as pd
from ctrader_open_api import Client, EndPoints, Protobuf, TcpProtocol
from ctrader_open_api.messages.OpenApiCommonMessages_pb2 import *
from ctrader_open_api.messages.OpenApiMessages_pb2 import *
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import *
from twisted.internet import reactor


@dataclass
class SymbolSpec:
    symbol_id: int
    broker_name: str
    digits: int
    pip_position: int
    lot_size: int
    min_volume: int
    step_volume: int
    max_volume: int
    base_asset_id: int
    quote_asset_id: int
    trading_mode: int


class CTraderOpenAPIExecutor:
    ALIASES = {
        "GBPUSD": ("GBPUSD",),
        "XAUUSD": ("XAUUSD", "GOLD", "XAUUSDX"),
    }
    EXPECTED_PAIR = {
        "GBPUSD": ("GBP", "USD"),
        "XAUUSD": ("XAU", "USD"),
    }

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        access_token: str,
        account_id: int,
        is_live: bool = False,
        symbol_overrides: Optional[Dict[str, str]] = None,
        max_spread_to_stop: float = 0.15,
    ):
        self.client_id = client_id
        self.client_secret = client_secret
        self.access_token = access_token
        self.account_id = int(account_id)
        self.is_live = is_live
        self.symbol_overrides = {
            k.upper(): v for k, v in (symbol_overrides or {}).items()
        }
        self.max_spread_to_stop = max_spread_to_stop

        host = (
            EndPoints.PROTOBUF_LIVE_HOST
            if is_live
            else EndPoints.PROTOBUF_DEMO_HOST
        )
        self.client = Client(host, EndPoints.PROTOBUF_PORT, TcpProtocol)

        self._lock = threading.RLock()
        self.authenticated = False
        self.account_authed = False
        self.last_error: Optional[str] = None
        self.equity = 0.0
        self.money_digits = 2
        self.deposit_asset_id: Optional[int] = None

        self._assets_by_id: Dict[int, str] = {}
        self._light_symbols: List[object] = []
        self.specs: Dict[str, SymbolSpec] = {}
        self._id_to_canonical: Dict[int, str] = {}
        self._fx_conv_id: Optional[int] = None
        self._fx_conv_inverted = False

        self._latest_bid: Dict[str, float] = {}
        self._latest_ask: Dict[str, float] = {}
        self._conv_bid: Optional[float] = None
        self._conv_ask: Optional[float] = None

        self.open_positions: List[dict] = []
        self.closed_pnl_by_position: Dict[int, float] = {}
        self._bar_events: Dict[str, threading.Event] = {}
        self._bar_results: Dict[str, pd.DataFrame] = {}
        self._pending_orders: Dict[str, threading.Event] = {}
        self._order_results: Dict[str, dict] = {}

    def _send_now(self, req, client_msg_id: Optional[str] = None) -> None:
        if not client_msg_id:
            self.client.send(req)
            return
        try:
            self.client.send(req, clientMsgId=client_msg_id)
        except TypeError:
            self.client.send(req)

    def _safe_send(self, req, client_msg_id: Optional[str] = None) -> None:
        if reactor.running:
            reactor.callFromThread(self._send_now, req, client_msg_id)
        else:
            self._send_now(req, client_msg_id)

    def start(self) -> bool:
        with self._lock:
            self.authenticated = False
            self.account_authed = False
            self.last_error = None
            self.specs.clear()

        self.client.setConnectedCallback(self._on_connected)
        self.client.setDisconnectedCallback(self._on_disconnected)
        self.client.setMessageReceivedCallback(self._on_message)

        if not reactor.running:
            threading.Thread(target=self._run_reactor, daemon=True).start()
        else:
            reactor.callFromThread(self.client.startService)

        for _ in range(30):
            if (
                self.account_authed
                and self.authenticated
                and self.specs
                and self.deposit_asset_id is not None
            ):
                return True
            if self.last_error:
                return False
            time.sleep(0.5)
        return False

    def _run_reactor(self):
        self.client.startService()
        if not reactor.running:
            reactor.run(installSignalHandlers=False)

    def _on_connected(self, client):
        self.last_error = None
        req = ProtoOAApplicationAuthReq()
        req.clientId = self.client_id
        req.clientSecret = self.client_secret
        self.client.send(req)

    def _on_disconnected(self, client, reason):
        with self._lock:
            self.authenticated = False
            self.account_authed = False
        logging.warning(f"Disconnected from cTrader: {reason}")

    @staticmethod
    def _norm(name: str) -> str:
        return re.sub(r"[^A-Z0-9]", "", name.upper())

    def _resolve_light_symbol(self, canonical: str):
        override = self.symbol_overrides.get(canonical)
        if override:
            target = self._norm(override)
            for s in self._light_symbols:
                if self._norm(s.symbolName) == target:
                    return s

        aliases = [self._norm(a) for a in self.ALIASES[canonical]]
        scored = []
        for s in self._light_symbols:
            n = self._norm(s.symbolName)
            if n in aliases:
                scored.append(((0, len(n)), s))
            elif any(n.startswith(a) for a in aliases):
                scored.append(((1, len(n)), s))

        if scored:
            scored.sort(key=lambda x: x[0])
            return scored[0][1]

        want = self.EXPECTED_PAIR[canonical]
        for s in self._light_symbols:
            pair = (
                self._assets_by_id.get(getattr(s, "baseAssetId", -1), ""),
                self._assets_by_id.get(getattr(s, "quoteAssetId", -1), ""),
            )
            if pair == want:
                return s
        return None

    def _find_usd_conversion_symbol(self) -> None:
        if self.deposit_asset_id is None:
            return
        dep = self._assets_by_id.get(self.deposit_asset_id, "")
        if dep == "USD":
            self._fx_conv_id = None
            return

        for s in self._light_symbols:
            b = self._assets_by_id.get(getattr(s, "baseAssetId", -1), "")
            q = self._assets_by_id.get(getattr(s, "quoteAssetId", -1), "")
            if b == "USD" and q == dep:
                self._fx_conv_id = s.symbolId
                self._fx_conv_inverted = False
                return
            if b == dep and q == "USD":
                self._fx_conv_id = s.symbolId
                self._fx_conv_inverted = True
                return

    def _request_bootstrap_metadata(self):
        for req_cls in (
            ProtoOATraderReq,
            ProtoOAAssetListReq,
            ProtoOASymbolsListReq,
        ):
            req = req_cls()
            req.ctidTraderAccountId = self.account_id
            self.client.send(req)

    def _maybe_fetch_full_specs(self):
        if (
            not self._assets_by_id
            or not self._light_symbols
            or self.deposit_asset_id is None
        ):
            return

        ids_to_fetch = []
        pending_map: Dict[int, str] = {}
        for canonical in ("GBPUSD", "XAUUSD"):
            match = self._resolve_light_symbol(canonical)
            if match:
                pending_map[match.symbolId] = canonical
                ids_to_fetch.append(match.symbolId)

        self._find_usd_conversion_symbol()
        if self._fx_conv_id and self._fx_conv_id not in ids_to_fetch:
            ids_to_fetch.append(self._fx_conv_id)

        with self._lock:
            self._id_to_canonical = pending_map

        if not ids_to_fetch:
            self.last_error = "Neither GBPUSD nor XAUUSD matched on broker"
            return

        sym_req = ProtoOASymbolByIdReq()
        sym_req.ctidTraderAccountId = self.account_id
        sym_req.symbolId.extend(ids_to_fetch)
        self.client.send(sym_req)

        spot_req = ProtoOASubscribeSpotsReq()
        spot_req.ctidTraderAccountId = self.account_id
        spot_req.symbolId.extend(ids_to_fetch)
        self.client.send(spot_req)

        rec_req = ProtoOAReconcileReq()
        rec_req.ctidTraderAccountId = self.account_id
        self.client.send(rec_req)

    def _on_message(self, client, message):
        payload = Protobuf.extract(message)
        msg_id = getattr(message, "clientMsgId", "")

        if isinstance(payload, ProtoOAErrorRes):
            err = (
                f"{getattr(payload, 'errorCode', '')}: "
                f"{getattr(payload, 'description', '')}"
            )
            logging.error(f"cTrader error: {err}")
            self.last_error = err

        elif isinstance(payload, ProtoOAApplicationAuthRes):
            req = ProtoOAAccountAuthReq()
            req.ctidTraderAccountId = self.account_id
            req.accessToken = self.access_token
            self.client.send(req)

        elif isinstance(payload, ProtoOAAccountAuthRes):
            with self._lock:
                self.account_authed = True
            self._request_bootstrap_metadata()

        elif isinstance(payload, ProtoOATraderRes):
            with self._lock:
                self.money_digits = getattr(payload.trader, "moneyDigits", 2)
                self.equity = payload.trader.balance / (
                    10 ** self.money_digits
                )
                self.deposit_asset_id = int(payload.trader.depositAssetId)
            self._maybe_fetch_full_specs()

        elif isinstance(payload, ProtoOAAssetListRes):
            with self._lock:
                self._assets_by_id = {
                    int(a.assetId): a.name.upper() for a in payload.asset
                }
            self._maybe_fetch_full_specs()

        elif isinstance(payload, ProtoOASymbolsListRes):
            with self._lock:
                self._light_symbols = list(payload.symbol)
            self._maybe_fetch_full_specs()

        elif isinstance(payload, ProtoOASymbolByIdRes):
            with self._lock:
                for s in payload.symbol:
                    canonical = self._id_to_canonical.get(int(s.symbolId))
                    if not canonical:
                        continue
                    self.specs[canonical] = SymbolSpec(
                        symbol_id=int(s.symbolId),
                        broker_name=getattr(s, "symbolName", canonical),
                        digits=int(s.digits),
                        pip_position=int(s.pipPosition),
                        lot_size=int(s.lotSize),
                        min_volume=int(s.minVolume),
                        step_volume=max(1, int(s.stepVolume)),
                        max_volume=int(getattr(s, "maxVolume", 10**12)),
                        base_asset_id=int(s.baseAssetId),
                        quote_asset_id=int(s.quoteAssetId),
                        trading_mode=int(getattr(s, "tradingMode", 0)),
                    )
                if self.specs:
                    self.authenticated = True

        elif isinstance(payload, ProtoOASpotEvent):
            self._handle_spot(payload)
        else:
            self._handle_trade_and_bars(payload, msg_id)

    def _handle_spot(self, payload) -> None:
        sid = int(payload.symbolId)
        with self._lock:
            if sid == self._fx_conv_id:
                if payload.HasField("bid"):
                    self._conv_bid = payload.bid / 100000.0
                if payload.HasField("ask"):
                    self._conv_ask = payload.ask / 100000.0
                return
            canonical = self._id_to_canonical.get(sid)
            if canonical:
                if payload.HasField("bid"):
                    self._latest_bid[canonical] = payload.bid / 100000.0
                if payload.HasField("ask"):
                    self._latest_ask[canonical] = payload.ask / 100000.0

    def _resolve_pending_order(self, msg_id: str, result: dict) -> None:
        target = msg_id if msg_id in self._pending_orders else None
        if target is None and len(self._pending_orders) == 1:
            target = next(iter(self._pending_orders))
        if target:
            self._order_results[target] = result
            self._pending_orders[target].set()

    def _handle_trade_and_bars(self, payload, msg_id: str) -> None:
        if isinstance(payload, ProtoOAReconcileRes):
            positions = []
            with self._lock:
                for p in payload.position:
                    comment = getattr(p.tradeData, "comment", "")
                    if not comment.startswith("AFIS_v1"):
                        continue
                    sid = int(p.tradeData.symbolId)
                    sym = self._id_to_canonical.get(sid, "UNKNOWN")
                    side = (
                        "BUY"
                        if p.tradeData.tradeSide == ProtoOATradeSide.BUY
                        else "SELL"
                    )
                    positions.append(
                        {
                            "ticket": int(p.positionId),
                            "symbol": sym,
                            "direction": side,
                            "entry": float(getattr(p, "price", 0.0)),
                            "sl": float(getattr(p, "stopLoss", 0.0)),
                            "tp": float(getattr(p, "takeProfit", 0.0)),
                        }
                    )
                self.open_positions = positions

        elif isinstance(payload, ProtoOAExecutionEvent):
            if payload.HasField("position"):
                self._resolve_pending_order(
                    msg_id,
                    {
                        "ok": True,
                        "ticket": int(payload.position.positionId),
                        "entry": float(getattr(payload.position, "price", 0.0)),
                    },
                )
            if payload.HasField("deal") and payload.deal.HasField(
                "closePositionDetail"
            ):
                d = payload.deal.closePositionDetail
                pid = int(payload.deal.positionId)
                digits = getattr(d, "moneyDigits", self.money_digits)
                net = (d.grossProfit + d.swap + d.commission) / (10 ** digits)
                with self._lock:
                    self.closed_pnl_by_position[pid] = round(net, 2)

        elif isinstance(payload, ProtoOAOrderErrorEvent):
            err = (
                f"{getattr(payload, 'errorCode', '')}: "
                f"{getattr(payload, 'description', 'Order error')}"
            )
            self._resolve_pending_order(msg_id, {"ok": False, "error": err})

        elif isinstance(payload, ProtoOAGetTrendbarsRes):
            key = f"{payload.symbolId}_{payload.period}"
            rows = []
            for b in payload.trendbar:
                low = b.low / 100000.0
                rows.append(
                    {
                        "time": pd.to_datetime(
                            b.utcTimestampInMinutes * 60, unit="s", utc=True
                        ),
                        "open": low + (b.deltaOpen / 100000.0),
                        "high": low + (b.deltaHigh / 100000.0),
                        "low": low,
                        "close": low + (b.deltaClose / 100000.0),
                    }
                )
            df = pd.DataFrame(rows)
            if not df.empty:
                df = df.set_index("time").sort_index()
            self._bar_results[key] = df
            if key in self._bar_events:
                self._bar_events[key].set()

    def _usd_to_account_rate(self) -> Optional[float]:
        dep = self._assets_by_id.get(self.deposit_asset_id or -1, "")
        if dep == "USD":
            return 1.0
        if self._conv_bid and self._conv_ask:
            mid = (self._conv_bid + self._conv_ask) / 2.0
            return (1.0 / mid) if self._fx_conv_inverted else mid
        return None

    def get_spread_pips(self, symbol: str) -> Optional[float]:
        with self._lock:
            spec = self.specs.get(symbol)
            bid = self._latest_bid.get(symbol)
            ask = self._latest_ask.get(symbol)
            if not spec or not bid or not ask or ask < bid:
                return None
            return (ask - bid) * (10 ** spec.pip_position)

    def _floor_volume(
        self, spec: SymbolSpec, raw_vol_cents: int
    ) -> Optional[int]:
        vol = min(raw_vol_cents, spec.max_volume)
        vol = (vol // spec.step_volume) * spec.step_volume
        return vol if vol >= spec.min_volume else None

    def get_ohlcv(
        self, symbol: str, period_enum, count: int = 250
    ) -> Optional[pd.DataFrame]:
        with self._lock:
            spec = self.specs.get(symbol)
            if not spec:
                return None

        key = f"{spec.symbol_id}_{period_enum}"
        evt = threading.Event()
        self._bar_events[key] = evt
        mins = {
            ProtoOATrendbarPeriod.M5: 5,
            ProtoOATrendbarPeriod.M15: 15,
            ProtoOATrendbarPeriod.H1: 60,
            ProtoOATrendbarPeriod.H4: 240,
        }.get(period_enum, 15)

        now_ms = int(time.time() * 1000)
        lookback_ms = max(int(count * 2.2), count + 600) * mins * 60 * 1000
        req = ProtoOAGetTrendbarsReq()
        req.ctidTraderAccountId = self.account_id
        req.symbolId = spec.symbol_id
        req.period = period_enum
        req.fromTimestamp = now_ms - lookback_ms
        req.toTimestamp = now_ms
        self._safe_send(req)

        if not evt.wait(timeout=10.0):
            return None
        df = self._bar_results.get(key)
        if df is None or df.empty:
            return df
        return df.iloc[:-1].tail(count)

    def trail_breakeven_positions(self) -> None:
        with self._lock:
            snapshot = list(self.open_positions)

        for pos in snapshot:
            sym = pos["symbol"]
            with self._lock:
                spec = self.specs.get(sym)
                bid = self._latest_bid.get(sym)
                ask = self._latest_ask.get(sym)
            if not spec or not bid or not ask:
                continue

            entry, sl, tp = pos["entry"], pos["sl"], pos["tp"]
            direction = pos["direction"]
            if not entry or not sl:
                continue

            pad = 0.5 * (10 ** (-spec.pip_position))
            be = round(entry + (pad if direction == "BUY" else -pad), spec.digits)
            if direction == "BUY":
                risk_d = entry - sl
                if risk_d <= 0 or bid < entry + 1.5 * risk_d or sl >= be:
                    continue
            else:
                risk_d = sl - entry
                if risk_d <= 0 or ask > entry - 1.5 * risk_d or sl <= be:
                    continue

            req = ProtoOAAmendPositionSLTPReq()
            req.ctidTraderAccountId = self.account_id
            req.positionId = int(pos["ticket"])
            req.stopLoss = be
            if tp > 0:
                req.takeProfit = tp
            self._safe_send(req)
            with self._lock:
                pos["sl"] = be

    def place_market_order(
        self,
        symbol: str,
        direction: str,
        stop_loss: float,
        take_profit: float,
        risk_pct: float = 1.0,
    ) -> dict:
        with self._lock:
            spec = self.specs.get(symbol)
            bid = self._latest_bid.get(symbol)
            ask = self._latest_ask.get(symbol)
            equity = self.equity
            if not spec:
                return {"ok": False, "error": f"{symbol} not resolved"}
            if not bid or not ask:
                return {"ok": False, "error": f"No live quote for {symbol}"}
            if spec.trading_mode != ProtoOATradingMode.ENABLED:
                return {"ok": False, "error": f"{spec.broker_name} disabled"}

            ref = ask if direction == "BUY" else bid
            stop_dist = abs(ref - stop_loss)
            tp_dist = abs(take_profit - ref)
            if stop_dist <= 0 or tp_dist <= 0:
                return {"ok": False, "error": "Invalid SL/TP distance"}
            if (ask - bid) > stop_dist * self.max_spread_to_stop:
                return {"ok": False, "error": "Spread too wide"}

            usd_to_acct = self._usd_to_account_rate()
            if not usd_to_acct:
                return {"ok": False, "error": "Missing USD conversion quote"}

            risk_acct = equity * (risk_pct / 100.0)
            units = risk_acct / (stop_dist * usd_to_acct)
            vol_cents = self._floor_volume(spec, int(units * 100))
            if vol_cents is None:
                return {"ok": False, "error": "Size below broker minVolume"}

        msg_id = uuid.uuid4().hex
        evt = threading.Event()
        self._pending_orders[msg_id] = evt

        req = ProtoOANewOrderReq()
        req.ctidTraderAccountId = self.account_id
        req.symbolId = spec.symbol_id
        req.orderType = ProtoOAOrderType.MARKET
        req.tradeSide = (
            ProtoOATradeSide.BUY if direction == "BUY" else ProtoOATradeSide.SELL
        )
        req.volume = vol_cents
        req.relativeStopLoss = int(round(stop_dist * 100000))
        req.relativeTakeProfit = int(round(tp_dist * 100000))
        req.comment = "AFIS_v1_ALMS"
        self._safe_send(req, client_msg_id=msg_id)

        done = evt.wait(timeout=10.0)
        self._pending_orders.pop(msg_id, None)
        res = self._order_results.pop(msg_id, {})
        if done and res.get("ok"):
            return {
                "ok": True,
                "ticket": res["ticket"],
                "lots": round(vol_cents / spec.lot_size, 4),
                "volume": vol_cents,
                "entry": res.get("entry") or ref,
            }
        return {"ok": False, "error": res.get("error", "Order timeout")}
