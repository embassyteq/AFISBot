from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple


def ny_trading_day_str(dt_utc: Optional[datetime] = None) -> str:
    now = dt_utc or datetime.now(timezone.utc)
    return (now - timedelta(hours=17)).strftime("%Y-%m-%d")


class AFISSafetyGuard:
    """
    Persistent-ready risk & trade frequency firewall for AFIS v1.0.
    Uses the same New York shifted trading day boundary as the strategy.
    """

    def __init__(
        self,
        risk_per_trade_pct: float = 0.0,
        max_daily_trades: int = 0,
        max_open_trades: int = 0,
        daily_loss_limit_pct: float = 0.0,
        fvg_cooldown_minutes: int = 120,
    ):
        assert 0.0 <= risk_per_trade_pct <= 50.0, "Risk per trade must be 0% - 50%"
        assert 0 <= max_daily_trades <= 5, "Max daily trades must be 0 - 5"
        assert 0 <= max_open_trades <= 5, "Max open trades must be 0 - 5"
        assert 0.0 <= daily_loss_limit_pct <= 100.0, "Daily loss limit must be 0% - 100%"

        self.risk_per_trade_pct = risk_per_trade_pct
        self.max_daily_trades = max_daily_trades
        self.max_open_trades = max_open_trades
        self.daily_loss_limit_pct = daily_loss_limit_pct
        self.fvg_cooldown_minutes = fvg_cooldown_minutes

        self.current_day: Optional[str] = None
        self.day_start_equity: float = 0.0
        self.daily_trades_taken: int = 0
        self.daily_locked: bool = False
        self.recent_entries: Dict[str, datetime] = {}

    def export_state(self) -> dict:
        return {
            "current_day": self.current_day,
            "day_start_equity": float(self.day_start_equity),
            "daily_trades_taken": int(self.daily_trades_taken),
            "daily_locked": bool(self.daily_locked),
            "recent_entries": {
                k: v.isoformat() for k, v in self.recent_entries.items()
            },
        }

    def restore_state(self, state: Optional[dict]) -> None:
        if not isinstance(state, dict):
            return
        self.current_day = state.get("current_day")
        self.day_start_equity = float(state.get("day_start_equity") or 0.0)
        self.daily_trades_taken = int(state.get("daily_trades_taken") or 0)
        self.daily_locked = bool(state.get("daily_locked", False))
        restored: Dict[str, datetime] = {}
        for k, v in (state.get("recent_entries") or {}).items():
            try:
                restored[str(k)] = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
            except Exception:
                continue
        self.recent_entries = restored

    def sync_day(self, current_equity: float) -> None:
        today = ny_trading_day_str()
        if self.current_day != today:
            self.current_day = today
            self.day_start_equity = current_equity
            self.daily_trades_taken = 0
            self.daily_locked = False

    def check_daily_drawdown(self, current_equity: float) -> Tuple[bool, str]:
        self.sync_day(current_equity)
        if self.day_start_equity <= 0:
            return False, "Invalid starting equity"

        dd_pct = ((self.day_start_equity - current_equity) / self.day_start_equity) * 100.0
        if dd_pct >= self.daily_loss_limit_pct:
            self.daily_locked = True
            return False, f"DAILY LOSS LOCKOUT ({dd_pct:.2f}% >= {self.daily_loss_limit_pct}%)"
        return True, "OK"

    def can_open_trade(
        self,
        symbol: str,
        current_equity: float,
        open_positions: List[dict],
        spread_points: float,
        max_allowed_spread: float,
    ) -> Tuple[bool, str]:
        if (
            self.risk_per_trade_pct <= 0
            or self.max_daily_trades <= 0
            or self.max_open_trades <= 0
            or self.daily_loss_limit_pct <= 0
        ):
            return False, "Risk settings are set to 0 — configure Risk & Execution Settings first"

        ok_dd, msg = self.check_daily_drawdown(current_equity)
        if not ok_dd or self.daily_locked:
            return False, msg

        if self.daily_trades_taken >= self.max_daily_trades:
            return False, f"Max daily trades reached ({self.daily_trades_taken}/{self.max_daily_trades})"

        if len(open_positions) >= self.max_open_trades:
            return False, f"Max open trades reached ({len(open_positions)}/{self.max_open_trades})"

        if any(p["symbol"] == symbol for p in open_positions):
            return False, f"Active position already open on {symbol}"

        if spread_points > max_allowed_spread:
            return False, f"Spread too wide on {symbol} ({spread_points} > {max_allowed_spread} pts)"

        last_time = self.recent_entries.get(symbol)
        if last_time:
            elapsed_mins = (datetime.now(timezone.utc) - last_time).total_seconds() / 60.0
            if elapsed_mins < self.fvg_cooldown_minutes:
                return False, f"FVG cooldown active on {symbol} ({int(self.fvg_cooldown_minutes - elapsed_mins)}m left)"

        return True, "APPROVED"

    def record_trade_opened(self, symbol: str) -> None:
        self.daily_trades_taken += 1
        self.recent_entries[symbol] = datetime.now(timezone.utc)
