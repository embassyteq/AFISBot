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

        self.equity = 0.0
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
