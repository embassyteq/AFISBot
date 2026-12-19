import logging
import re
import socket
import ssl
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional

import pandas as pd
from ctrader_open_api import Client, EndPoints, Protobuf, TcpProtocol
from ctrader_open_api.messages.OpenApiCommonMessages_pb2 import *
from ctrader_open_api.messages.OpenApiMessages_pb2 import *
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import *
from twisted.internet import reactor

from execution.preflight_check import (
    PreflightResult,
    classify_auth_error,
    classify_demo_id,
)

TcpProtocol.MAX_LENGTH = 10 * 1024 * 1024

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
        self.client: Optional[Client] = None

        self._lock = threading.RLock()
        self.tcp_connected = False
        self.app_authed = False
        self.token_authed = False
        self.account_authed = False
        self.authenticated = False
        self._bootstrap_requested = False
        self._specs_requested = False
        self._allowed_accounts: Dict[int, bool] = {}
        self._auth_stage_error: Optional[str] = None
        self.last_error: Optional[str] = None
        self.last_preflight: Optional[PreflightResult] = None

        self._refresh_evt: Optional[threading.Event] = None
        self._refresh_result: Optional[dict] = None

        # cTrader TraderRes exposes account balance in this integration.
        # This is NOT broker-reported equity and excludes unrealised PnL.
        self.balance = 0.0
        self.equity = 0.0  # estimated balance plus marked floating PnL when positions exist
        self.equity_source = "balance_proxy_not_live_equity"
        self.money_digits = 2
        self.deposit_asset_id: Optional[int] = None
        self.current_spread_points: Dict[str, int] = {
            "GBPUSD": 15,
            "XAUUSD": 25,
        }

        self._assets_by_id: Dict[int, str] = {}
        self._light_symbols: List[object] = []
        self._light_by_id: Dict[int, object] = {}
        self.specs: Dict[str, SymbolSpec] = {}
        self._id_to_canonical: Dict[int, str] = {}
        self._fx_conv_id: Optional[int] = None
        self._fx_conv_inverted = False

        self._latest_bid: Dict[str, float] = {}
        self._latest_ask: Dict[str, float] = {}
        self._conv_bid: Optional[float] = None
        self._conv_ask: Optional[float] = None

        self.open_positions: List[dict] = []
        self._initial_risk_by_pos: Dict[int, float] = {}
        self.closed_pnl_by_position: Dict[int, float] = {}
        self.closed_ts_by_position: Dict[int, str] = {}
        self._deals_evt: Optional[threading.Event] = None
        self._deals_by_position: Dict[int, dict] = {}
        self._bar_events: Dict[str, threading.Event] = {}
        self._bar_results: Dict[str, pd.DataFrame] = {}
        self._pending_orders: Dict[str, threading.Event] = {}
        self._order_results: Dict[str, dict] = {}

    def _send_now(self, req, client_msg_id: Optional[str] = None) -> None:
        if not self.client:
            return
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

    def _probe_tls_endpoint(self) -> Optional[str]:
        host = (
            EndPoints.PROTOBUF_LIVE_HOST
            if self.is_live
            else EndPoints.PROTOBUF_DEMO_HOST
        )
        port = int(EndPoints.PROTOBUF_PORT)
        try:
            ctx = ssl.create_default_context()
            with socket.create_connection((host, port), timeout=5.0) as sock:
                with ctx.wrap_socket(sock, server_hostname=host):
                    pass
            return None
        except Exception as e:
            return f"TLS probe failed ({host}:{port} -> {type(e).__name__}: {e})"

    def _stop_old_client_now(self) -> None:
        old = self.client
        self.client = None
        if old is not None:
            try:
                old.stopService()
            except Exception:
                pass

    def _bind_and_start_client(self) -> None:
        self._stop_old_client_now()
        host = (
            EndPoints.PROTOBUF_LIVE_HOST
            if self.is_live
            else EndPoints.PROTOBUF_DEMO_HOST
        )
        c = Client(host, EndPoints.PROTOBUF_PORT, TcpProtocol)
        c.setConnectedCallback(self._on_connected)
        c.setDisconnectedCallback(self._on_disconnected)
        c.setMessageReceivedCallback(self._on_message)
        self.client = c
        c.startService()

    def disconnect(self) -> None:
        self._reset_auth_state(clear_specs=False)
        if reactor.running:
            reactor.callFromThread(self._stop_old_client_now)
        else:
            self._stop_old_client_now()

    def _reset_auth_state(self, clear_specs: bool = False) -> None:
        with self._lock:
            self.tcp_connected = False
            self.app_authed = False
            self.token_authed = False
            self.account_authed = False
            self.authenticated = False
            self._bootstrap_requested = False
            self._specs_requested = False
            self._allowed_accounts.clear()
            self._auth_stage_error = None
            self.last_error = None
            self.last_preflight = None
            if clear_specs:
                self.specs.clear()

    def _current_auth_stage(self) -> str:
        if not self.tcp_connected:
            return "tls_connect"
        if not self.app_authed:
            return "app_auth"
        if not self.token_authed:
            return "account_list"
        return "account_id"

    def _bootstrap_diag(self) -> str:
        missing = []
        if self.deposit_asset_id is None:
            missing.append("trader")
        if not self._assets_by_id:
            missing.append("assets")
        if not self._light_symbols:
            missing.append("symbols_list")
        if not self.specs:
            missing.append("symbol_specs")
        return ",".join(missing) or "ready"

    def refresh_access_token(
        self, refresh_token: str, timeout: float = 20.0
    ) -> dict:
        rt = (refresh_token or "").strip()
        if not rt:
            return {"ok": False, "error": "missing_refresh_token"}

        with self._lock:
            already_app = (
                self.tcp_connected
                and self.app_authed
                and self.client is not None
            )

        if not already_app:
            self._reset_auth_state(clear_specs=False)
            if not reactor.running:
                threading.Thread(
                    target=self._run_reactor, daemon=True
                ).start()
            else:
                reactor.callFromThread(self._bind_and_start_client)

            deadline = time.time() + timeout
            while time.time() < deadline:
                with self._lock:
                    if self.app_authed:
                        already_app = True
                        break
                    err = self._auth_stage_error or self.last_error
                if err:
                    return {"ok": False, "error": err}
                time.sleep(0.2)

        if not already_app:
            return {"ok": False, "error": "app_auth_timeout_before_refresh"}

        evt = threading.Event()
        with self._lock:
            self._refresh_evt = evt
            self._refresh_result = None

        req = ProtoOARefreshTokenReq()
        req.refreshToken = rt
        self._safe_send(req)

        done = evt.wait(timeout=timeout)
        with self._lock:
            self._refresh_evt = None
            res = self._refresh_result or {}
            self._refresh_result = None

        if done and res.get("ok"):
            self.access_token = res["access_token"]
            return res
        return {"ok": False, "error": res.get("error", "refresh_timeout")}

    def start(self) -> bool:
        with self._lock:
            already_authed = (
                self.tcp_connected
                and self.account_authed
                and self.client is not None
            )
            need_bootstrap = not self._bootstrap_requested
            if already_authed:
                self._auth_stage_error = None
                self.last_error = None

        if already_authed:
            if need_bootstrap:
                self._safe_send_bootstrap()
        else:
            self._reset_auth_state(clear_specs=True)
            if not reactor.running:
                threading.Thread(
                    target=self._run_reactor, daemon=True
                ).start()
            else:
                reactor.callFromThread(self._bind_and_start_client)

        for _ in range(90):
            with self._lock:
                done = (
                    self.account_authed
                    and self.authenticated
                    and bool(self.specs)
                    and self.deposit_asset_id is not None
                )
                err = self._auth_stage_error or self.last_error
            if done:
                return True
            if err:
                return False
            time.sleep(0.5)

        self.last_error = f"missing:{self._bootstrap_diag()}"
        return False

    def ensure_connected(self) -> bool:
        if self.account_authed and self.authenticated:
            return True
        return self.start()

    def validate_credentials(self, timeout: float = 25.0) -> dict:
        if not self.client_id.strip() or not self.client_secret.strip():
            pf = classify_auth_error("app_auth", "MISSING_APP_KEYS")
            self.last_preflight = pf
            return {
                "ok": False,
                "stage": pf.stage,
                "error": pf.reason,
                "wipe_token": pf.wipe_token,
                "resolved_ctid": None,
            }
        if not self.access_token.strip() or self.account_id <= 0:
            pf = classify_auth_error("account_list", "MISSING_TOKEN_OR_ID")
            self.last_preflight = pf
            return {
                "ok": False,
                "stage": pf.stage,
                "error": pf.reason,
                "wipe_token": pf.wipe_token,
                "resolved_ctid": None,
            }

        probe_err = self._probe_tls_endpoint()
        if probe_err:
            return {
                "ok": False,
                "stage": "tls_connect",
                "error": probe_err,
                "wipe_token": False,
                "resolved_ctid": None,
            }

        self._reset_auth_state(clear_specs=False)
        if not reactor.running:
            threading.Thread(
                target=self._run_reactor, daemon=True
            ).start()
        else:
            reactor.callFromThread(self._bind_and_start_client)

        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                if self.account_authed:
                    pf = self.last_preflight
                    return {
                        "ok": True,
                        "stage": "account_id",
                        "error": None,
                        "wipe_token": False,
                        "resolved_ctid": self.account_id,
                        "id_note": pf.reason if pf else "matched_ctid",
                    }
                err = self._auth_stage_error or self.last_error
                pf = self.last_preflight
            if err:
                stage = pf.stage if pf else self._current_auth_stage()
                return {
                    "ok": False,
                    "stage": stage,
                    "error": pf.reason if pf else err,
                    "wipe_token": pf.wipe_token if pf else (stage != "account_id"),
                    "resolved_ctid": pf.resolved_ctid if pf else None,
                }
            time.sleep(0.25)

        stage = self._current_auth_stage()
        return {
            "ok": False,
            "stage": stage,
            "error": f"Validation timeout at {stage}",
            "wipe_token": False,
            "resolved_ctid": None,
        }

    def _run_reactor(self):
        reactor.callWhenRunning(self._bind_and_start_client)
        if not reactor.running:
            reactor.run(installSignalHandlers=False)

    def _on_connected(self, client):
        with self._lock:
            self.tcp_connected = True
            self.last_error = None
        req = ProtoOAApplicationAuthReq()
        req.clientId = self.client_id
        req.clientSecret = self.client_secret
        self._send_now(req)

    def _on_disconnected(self, client, reason):
        with self._lock:
            self.tcp_connected = False
            self.app_authed = False
            self.token_authed = False
            self.account_authed = False
            self.authenticated = False
            self._bootstrap_requested = False
            self._specs_requested = False
        logging.warning("Disconnected from cTrader")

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
        with self._lock:
            if self._bootstrap_requested:
                return
            self._bootstrap_requested = True

        for req_cls in (
            ProtoOATraderReq,
            ProtoOAAssetListReq,
            ProtoOASymbolsListReq,
        ):
            req = req_cls()
            req.ctidTraderAccountId = self.account_id
            self._send_now(req)

    def _safe_send_bootstrap(self):
        if reactor.running:
            reactor.callFromThread(self._request_bootstrap_metadata)
        else:
            self._request_bootstrap_metadata()

    def _update_equity_estimate(self) -> None:
        """Estimate equity as balance plus quote-marked open PnL for USD-quoted AFIS symbols."""
        with self._lock:
            balance = float(self.balance)
            positions = list(self.open_positions)
            if not positions:
                self.equity = balance
                self.equity_source = "balance_no_open_positions"
                return
            usd_to_account = self._usd_to_account_rate()
            if not usd_to_account:
                self.equity = 0.0
                self.equity_source = "unavailable_open_pnl_conversion"
                return
            floating = 0.0
            for pos in positions:
                symbol = str(pos.get("symbol") or "")
                spec = self.specs.get(symbol)
                entry = float(pos.get("entry") or 0.0)
                volume_cents = int(pos.get("volume") or 0)
                side = str(pos.get("direction") or "").upper()
                bid = self._latest_bid.get(symbol)
                ask = self._latest_ask.get(symbol)
                if not spec or entry <= 0 or volume_cents <= 0 or not bid or not ask:
                    self.equity = 0.0
                    self.equity_source = "unavailable_open_position_mark"
                    return
                mark = bid if side == "BUY" else ask
                units = (volume_cents / 100.0) * float(spec.lot_size)
                pnl_quote_usd = ((mark - entry) if side == "BUY" else (entry - mark)) * units
                floating += pnl_quote_usd * usd_to_account
            self.equity = max(0.0, balance + floating)
            self.equity_source = "estimated_balance_plus_floating_pnl_excludes_fees"

    def refresh_account_and_positions(self):
        t_req = ProtoOATraderReq()
        t_req.ctidTraderAccountId = self.account_id
        self._safe_send(t_req)

        r_req = ProtoOAReconcileReq()
        r_req.ctidTraderAccountId = self.account_id
        self._safe_send(r_req)

    def _maybe_fetch_full_specs(self):
        with self._lock:
            if (
                self._specs_requested
                or not self._assets_by_id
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

            if not ids_to_fetch:
                self.last_error = "Neither GBPUSD nor XAUUSD matched on broker"
                return

            self._specs_requested = True
            self._id_to_canonical = pending_map

        sym_req = ProtoOASymbolByIdReq()
        sym_req.ctidTraderAccountId = self.account_id
        sym_req.symbolId.extend(ids_to_fetch)
        self._send_now(sym_req)

        spot_req = ProtoOASubscribeSpotsReq()
        spot_req.ctidTraderAccountId = self.account_id
        spot_req.symbolId.extend(ids_to_fetch)
        self._send_now(spot_req)

        rec_req = ProtoOAReconcileReq()
        rec_req.ctidTraderAccountId = self.account_id
        self._send_now(rec_req)

    def _on_message(self, client, message):
        payload = Protobuf.extract(message)
        msg_id = getattr(message, "clientMsgId", "")

        if isinstance(payload, (ProtoOAErrorRes, ProtoErrorRes)):
            code = str(getattr(payload, "errorCode", "") or "UNKNOWN").upper()
            desc = getattr(payload, "description", "") or ""
            stage = self._current_auth_stage()

            if code == "ALREADY_LOGGED_IN" and stage == "app_auth":
                with self._lock:
                    self.app_authed = True
                    refresh_pending = self._refresh_evt is not None
                if not refresh_pending:
                    req = ProtoOAGetAccountListByAccessTokenReq()
                    req.accessToken = self.access_token
                    self._send_now(req)
                return

            if code == "ALREADY_LOGGED_IN" and stage == "account_id":
                with self._lock:
                    self.account_authed = True
                self._request_bootstrap_metadata()
                return

            pf = classify_auth_error(stage, code)
            detail = f"{pf.reason} ({desc})" if desc else pf.reason
            logging.error(
                "cTrader error stage=%s reason=%s wipe_token=%s",
                pf.stage,
                detail,
                pf.wipe_token,
            )
            with self._lock:
                if self._refresh_evt is not None:
                    self._refresh_result = {"ok": False, "error": detail}
                    self._refresh_evt.set()
                    return
                self.last_preflight = pf
                self._auth_stage_error = detail
                self.last_error = detail

        elif isinstance(payload, ProtoOARefreshTokenRes):
            with self._lock:
                self._refresh_result = {
                    "ok": True,
                    "access_token": str(getattr(payload, "accessToken", "")),
                    "refresh_token": str(getattr(payload, "refreshToken", "")),
                    "expires_in": int(getattr(payload, "expiresIn", 2628000)),
                }
                if self._refresh_evt is not None:
                    self._refresh_evt.set()

        elif isinstance(payload, ProtoOAApplicationAuthRes):
            with self._lock:
                self.app_authed = True
                refresh_pending = self._refresh_evt is not None
            if not refresh_pending:
                req = ProtoOAGetAccountListByAccessTokenReq()
                req.accessToken = self.access_token
                self._send_now(req)

        elif isinstance(payload, ProtoOAGetAccountListByAccessTokenRes):
            rows = [
                {
                    "ctidTraderAccountId": int(a.ctidTraderAccountId),
                    "traderLogin": getattr(a, "traderLogin", None),
                    "isLive": bool(getattr(a, "isLive", False)),
                }
                for a in payload.ctidTraderAccount
            ]
            allowed = {
                r["ctidTraderAccountId"]: r["isLive"] for r in rows
            }
            pf = classify_demo_id(self.account_id, rows)
            with self._lock:
                self.token_authed = True
                self._allowed_accounts = allowed
                self.last_preflight = pf

            if pf.resolved_ctid is None:
                self._auth_stage_error = pf.reason
                return

            if pf.reason == "broker_login_given":
                logging.info(
                    "Resolved broker login to ctidTraderAccountId=%s",
                    pf.resolved_ctid,
                )
                self.account_id = pf.resolved_ctid

            if allowed[self.account_id] != self.is_live:
                self._auth_stage_error = "demo/live mode mismatch"
                return

            req = ProtoOAAccountAuthReq()
            req.ctidTraderAccountId = self.account_id
            req.accessToken = self.access_token
            self._send_now(req)

        elif isinstance(payload, ProtoOAAccountAuthRes):
            with self._lock:
                self.account_authed = True
            self._request_bootstrap_metadata()

        elif isinstance(payload, ProtoOATraderRes):
            with self._lock:
                self.money_digits = getattr(payload.trader, "moneyDigits", 2)
                self.balance = payload.trader.balance / (10 ** self.money_digits)
                self.equity = self.balance
                self.equity_source = "balance_proxy_not_live_equity"
                self.deposit_asset_id = int(payload.trader.depositAssetId)
                self._update_equity_estimate()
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
                self._light_by_id = {
                    int(s.symbolId): s for s in self._light_symbols
                }
            self._maybe_fetch_full_specs()

        elif isinstance(payload, ProtoOASymbolByIdRes):
            with self._lock:
                for s in payload.symbol:
                    sid = int(s.symbolId)
                    canonical = self._id_to_canonical.get(sid)
                    if not canonical:
                        continue
                    light = self._light_by_id.get(sid)
                    b_id = int(
                        getattr(s, "baseAssetId", getattr(light, "baseAssetId", 0))
                    )
                    q_id = int(
                        getattr(s, "quoteAssetId", getattr(light, "quoteAssetId", 0))
                    )
                    b_name = getattr(light, "symbolName", canonical)
                    self.specs[canonical] = SymbolSpec(
                        symbol_id=sid,
                        broker_name=getattr(s, "symbolName", b_name),
                        digits=int(s.digits),
                        pip_position=int(s.pipPosition),
                        lot_size=int(s.lotSize),
                        min_volume=int(s.minVolume),
                        step_volume=max(1, int(s.stepVolume)),
                        max_volume=int(getattr(s, "maxVolume", 10**12)),
                        base_asset_id=b_id,
                        quote_asset_id=q_id,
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
                self._update_equity_estimate()
                return
            canonical = self._id_to_canonical.get(sid)
            if not canonical:
                return
            if payload.HasField("bid"):
                self._latest_bid[canonical] = payload.bid / 100000.0
            if payload.HasField("ask"):
                self._latest_ask[canonical] = payload.ask / 100000.0
            bid = self._latest_bid.get(canonical)
            ask = self._latest_ask.get(canonical)
            spec = self.specs.get(canonical)
            if bid and ask and ask >= bid and spec:
                self.current_spread_points[canonical] = int(
                    round((ask - bid) * (10 ** spec.digits))
                )
            self._update_equity_estimate()

    def _resolve_pending_order(self, msg_id: str, result: dict) -> None:
        target = msg_id if msg_id in self._pending_orders else None
        if target is None and len(self._pending_orders) == 1:
            target = next(iter(self._pending_orders))
        if target:
            self._order_results[target] = result
            self._pending_orders[target].set()

    @staticmethod
    def _ms_to_iso(ts_ms: int) -> Optional[str]:
        if not ts_ms or int(ts_ms) <= 0:
            return None
        try:
            return datetime.fromtimestamp(int(ts_ms) / 1000.0, tz=timezone.utc).isoformat()
        except Exception:
            return None

    def _handle_trade_and_bars(self, payload, msg_id: str) -> None:
        if isinstance(payload, ProtoOAReconcileRes):
            positions = []
            with self._lock:
                active_ids = set()
                for p in payload.position:
                    comment = getattr(p.tradeData, "comment", "")
                    if not comment.startswith("AFIS_v1"):
                        continue
                    pid = int(p.positionId)
                    active_ids.add(pid)
                    sid = int(p.tradeData.symbolId)
                    sym = self._id_to_canonical.get(sid, "UNKNOWN")
                    side = "BUY" if p.tradeData.tradeSide == ProtoOATradeSide.BUY else "SELL"
                    open_ms = int(getattr(p.tradeData, "openTimestamp", 0) or 0)
                    vol_cents = int(getattr(p.tradeData, "volume", 0) or 0)
                    entry_px = float(getattr(p, "price", 0.0))
                    sl_px = float(getattr(p, "stopLoss", 0.0))
                    if pid not in self._initial_risk_by_pos and entry_px > 0 and sl_px > 0:
                        init_r = abs(entry_px - sl_px)
                        if init_r > 0:
                            self._initial_risk_by_pos[pid] = init_r

                    positions.append(
                        {
                            "ticket": pid,
                            "symbol": sym,
                            "direction": side,
                            "volume": vol_cents,
                            "entry": entry_px,
                            "sl": sl_px,
                            "tp": float(getattr(p, "takeProfit", 0.0)),
                            "open_iso": self._ms_to_iso(open_ms),
                        }
                    )
                for stale_id in list(self._initial_risk_by_pos.keys()):
                    if stale_id not in active_ids:
                        self._initial_risk_by_pos.pop(stale_id, None)
                self.open_positions = positions
            self._update_equity_estimate()
        elif isinstance(payload, ProtoOAExecutionEvent):
            if payload.HasField("position"):
                open_ms = int(getattr(payload.position.tradeData, "openTimestamp", 0) or 0) if payload.position.HasField("tradeData") else 0
                self._resolve_pending_order(
                    msg_id,
                    {
                        "ok": True,
                        "ticket": int(payload.position.positionId),
                        "entry": float(getattr(payload.position, "price", 0.0)),
                        "open_iso": self._ms_to_iso(open_ms),
                    },
                )
            if payload.HasField("deal") and payload.deal.HasField("closePositionDetail"):
                d = payload.deal.closePositionDetail
                pid = int(payload.deal.positionId)
                digits = getattr(d, "moneyDigits", self.money_digits)
                net = (d.grossProfit + d.swap + d.commission) / (10 ** digits)
                exec_ms = int(getattr(payload.deal, "executionTimestamp", 0) or getattr(payload.deal, "createTimestamp", 0) or 0)
                close_iso = self._ms_to_iso(exec_ms)
                with self._lock:
                    self.closed_pnl_by_position[pid] = round(net, 2)
                    if close_iso:
                        self.closed_ts_by_position[pid] = close_iso
        elif isinstance(payload, ProtoOADealListRes):
            deals_map: Dict[int, dict] = {}
            for deal in payload.deal:
                pid = int(getattr(deal, "positionId", 0) or 0)
                if pid <= 0:
                    continue
                exec_ms = int(getattr(deal, "executionTimestamp", 0) or getattr(deal, "createTimestamp", 0) or 0)
                iso_val = self._ms_to_iso(exec_ms)
                entry = deals_map.setdefault(pid, {"open_iso": None, "close_iso": None, "pnl": None})
                if deal.HasField("closePositionDetail"):
                    d = deal.closePositionDetail
                    digits = getattr(d, "moneyDigits", self.money_digits)
                    entry["pnl"] = round((d.grossProfit + d.swap + d.commission) / (10 ** digits), 2)
                    if iso_val:
                        entry["close_iso"] = iso_val
                elif iso_val and not entry["open_iso"]:
                    entry["open_iso"] = iso_val
            with self._lock:
                self._deals_by_position = deals_map
                if self._deals_evt is not None:
                    self._deals_evt.set()

        elif isinstance(payload, ProtoOAOrderErrorEvent):
            err = f"{getattr(payload, 'errorCode', '')}: {getattr(payload, 'description', 'Order error')}"
            self._resolve_pending_order(msg_id, {"ok": False, "error": err})
        elif isinstance(payload, ProtoOAGetTrendbarsRes):
            key = f"{payload.symbolId}_{payload.period}"
            rows = [{"time": pd.to_datetime(b.utcTimestampInMinutes * 60, unit="s", utc=True), "open": (b.low + b.deltaOpen) / 100000.0, "high": (b.low + b.deltaHigh) / 100000.0, "low": b.low / 100000.0, "close": (b.low + b.deltaClose) / 100000.0} for b in payload.trendbar]
            df = pd.DataFrame(rows).set_index("time").sort_index() if rows else pd.DataFrame(rows)
            self._bar_results[key] = df
            if key in self._bar_events:
                self._bar_events[key].set()

    def fetch_historical_deals(self, days: int = 14, timeout: float = 10.0) -> Dict[int, dict]:
        if not self.account_authed:
            return {}
        evt = threading.Event()
        with self._lock:
            self._deals_evt, self._deals_by_position = evt, {}
        now_ms = int(time.time() * 1000)
        req = ProtoOADealListReq()
        req.ctidTraderAccountId, req.fromTimestamp, req.toTimestamp, req.maxRows = self.account_id, now_ms - (int(days) * 86400 * 1000), now_ms, 200
        self._safe_send(req)
        evt.wait(timeout=timeout)
        with self._lock:
            self._deals_evt = None
            return dict(self._deals_by_position)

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
            spec, bid, ask = self.specs.get(symbol), self._latest_bid.get(symbol), self._latest_ask.get(symbol)
            return (ask - bid) * (10 ** spec.pip_position) if (spec and bid and ask and ask >= bid) else None

    def _floor_volume(self, spec: SymbolSpec, raw_vol_cents: int) -> Optional[int]:
        vol = (min(raw_vol_cents, spec.max_volume) // spec.step_volume) * spec.step_volume
        return vol if vol >= spec.min_volume else None

    def get_ohlcv(self, symbol: str, period_enum, count: int = 250) -> Optional[pd.DataFrame]:
        with self._lock:
            spec = self.specs.get(symbol)
            if not spec:
                return None
        key, evt = f"{spec.symbol_id}_{period_enum}", threading.Event()
        self._bar_events[key] = evt
        mins = {ProtoOATrendbarPeriod.M5: 5, ProtoOATrendbarPeriod.M15: 15, ProtoOATrendbarPeriod.H1: 60, ProtoOATrendbarPeriod.H4: 240}.get(period_enum, 15)
        now_ms = int(time.time() * 1000)
        req = ProtoOAGetTrendbarsReq()
        req.ctidTraderAccountId, req.symbolId, req.period = self.account_id, spec.symbol_id, period_enum
        req.fromTimestamp, req.toTimestamp = now_ms - max(int(count * 2.2), count + 600) * mins * 60 * 1000, now_ms
        self._safe_send(req)
        if not evt.wait(timeout=10.0):
            return None
        df = self._bar_results.get(key)
        # Return raw broker bars. Strategy modules own the single completed-bar trim.
        return df.tail(count) if (df is not None and not df.empty) else df

    def place_market_order(
        self,
        symbol: str,
        direction: str,
        stop_loss: float,
        take_profit: float,
        risk_pct: float = 1.0,
        entry_price: Optional[float] = None,
    ) -> dict:
        direction = str(direction or "").upper().strip()
        if direction not in ("BUY", "SELL"):
            return {"ok": False, "error": "Invalid direction"}
        with self._lock:
            spec = self.specs.get(symbol)
            bid = self._latest_bid.get(symbol)
            ask = self._latest_ask.get(symbol)
            equity = self.equity
            if not spec:
                return {"ok": False, "error": f"{symbol} not resolved"}
            if not (0.0 < float(risk_pct) <= 2.0):
                return {"ok": False, "error": "Risk per trade must be greater than 0% and no more than the 2% system ceiling"}
            if equity <= 0:
                return {"ok": False, "error": "Account equity estimate unavailable; new order blocked"}
            if not bid or not ask:
                return {"ok": False, "error": f"No live quote for {symbol}"}
            if spec.trading_mode != ProtoOATradingMode.ENABLED:
                return {"ok": False, "error": f"{spec.broker_name} disabled"}

            ref = ask if direction == "BUY" else bid
            stop_loss = float(stop_loss)
            take_profit = float(take_profit)
            if direction == "BUY" and not (stop_loss < ref < take_profit):
                return {"ok": False, "error": "BUY rejected: require SL < live ask < TP"}
            if direction == "SELL" and not (take_profit < ref < stop_loss):
                return {"ok": False, "error": "SELL rejected: require TP < live bid < SL"}
            if entry_price is not None:
                intended = float(entry_price)
                stop_dist_from_intended = abs(intended - stop_loss)
                if intended <= 0 or stop_dist_from_intended <= 0:
                    return {"ok": False, "error": "Invalid intended entry or stop distance"}
                max_deviation = max((ask - bid) * 2.0, stop_dist_from_intended * 0.10)
                if abs(ref - intended) > max_deviation:
                    return {"ok": False, "error": f"Entry missed: live price deviated {abs(ref-intended):.6f}, allowed {max_deviation:.6f}"}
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
            pid = int(res["ticket"])
            actual_entry = float(res.get("entry") or entry_price or ref)
            with self._lock:
                self._initial_risk_by_pos[pid] = abs(actual_entry - float(stop_loss))
            return {
                "ok": True,
                "ticket": pid,
                "lots": round(vol_cents / spec.lot_size, 4),
                "volume": vol_cents,
                "entry": actual_entry,
                "open_iso": res.get("open_iso"),
            }
        return {"ok": False, "error": res.get("error", "Order timeout")}

