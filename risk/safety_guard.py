from datetime import date, datetime, timezone
from typing import Dict, List, Tuple
from routes.risk_set import build_user_risk_policy


class AFISSafetyGuard:
    """
    User-driven risk & trade frequency firewall backed by routes/risk_set.py.
    """

    def __init__(
        self,
        risk_per_trade_pct: float | None = None,
        max_daily_trades: int | None = None,
        max_open_trades: int | None = None,
        daily_loss_limit_pct: float | None = None,
        fvg_cooldown_minutes: int | None = None,
        risk_policy: dict | None = None,
    ):
        policy = build_user_risk_policy(
            risk_policy
            if risk_policy is not None
            else {
                "risk_per_trade_pct": risk_per_trade_pct,
                "max_daily_trades": max_daily_trades,
                "max_open_trades": max_open_trades,
                "daily_loss_limit_pct": daily_loss_limit_pct,
                "fvg_cooldown_minutes": fvg_cooldown_minutes,
            }
        )
        self.policy = policy
        self.risk_per_trade_pct = policy.get("risk_per_trade_pct")
        self.max_daily_trades = policy.get("max_daily_trades")
        self.max_open_trades = policy.get("max_open_trades")
        self.daily_loss_limit_pct = policy.get("daily_loss_limit_pct")
        self.fvg_cooldown_minutes = policy.get("fvg_cooldown_minutes")

        self.current_day = None
        self.day_start_equity: float = 0.0
        self.daily_trades_taken: int = 0
        self.daily_locked: bool = False
        self.recent_entries: Dict[str, datetime] = {}
    def export_state(self) -> dict:
        return {
            "trading_day": self.current_day.isoformat() if self.current_day else None,
            "day_start_equity": float(self.day_start_equity),
            "daily_trades_taken": int(self.daily_trades_taken),
            "daily_locked": bool(self.daily_locked),
            "recent_entries": {
                k: v.astimezone(timezone.utc).isoformat()
                for k, v in self.recent_entries.items()
            },
        }

    def restore_state(self, state: dict | None) -> None:
        if not isinstance(state, dict):
            return
        try:
            day = state.get("trading_day")
            self.current_day = date.fromisoformat(str(day)) if day else None
            self.day_start_equity = max(0.0, float(state.get("day_start_equity") or 0.0))
            self.daily_trades_taken = max(0, int(state.get("daily_trades_taken") or 0))
            self.daily_locked = bool(state.get("daily_locked", False))
            recent = state.get("recent_entries") or {}
            restored = {}
            for symbol, stamp in recent.items():
                try:
                    dt = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    restored[str(symbol).upper()] = dt.astimezone(timezone.utc)
                except Exception:
                    continue
            self.recent_entries = restored
        except (TypeError, ValueError):
            self.current_day = None
            self.day_start_equity = 0.0
            self.daily_trades_taken = 0
            self.daily_locked = True
            self.recent_entries = {}
    def sync_day(self, current_equity: float) -> None:
        today = datetime.now(timezone.utc).date()
        if self.current_day is None:
            self.current_day = today
            if self.day_start_equity <= 0:
                self.day_start_equity = current_equity
        elif self.current_day != today:
            self.current_day = today
            self.day_start_equity = current_equity
            self.daily_trades_taken = 0
            self.daily_locked = False

    def check_daily_drawdown(self, current_equity: float) -> Tuple[bool, str]:
        self.sync_day(current_equity)
        if self.day_start_equity <= 0:
            return False, "Invalid starting equity"
        if self.daily_loss_limit_pct is None or float(self.daily_loss_limit_pct) <= 0:
            return True, "OK"

        dd_pct = ((self.day_start_equity - current_equity) / self.day_start_equity) * 100.0
        if dd_pct >= float(self.daily_loss_limit_pct):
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
        if current_equity <= 0:
            return False, "Account equity estimate unavailable — fail-closed"

        if self.risk_per_trade_pct is None or float(self.risk_per_trade_pct) <= 0:
            return False, "Risk per trade is unset — configure Risk & Execution Settings first"

        ok_dd, msg = self.check_daily_drawdown(current_equity)
        if not ok_dd or self.daily_locked:
            return False, msg

        if self.max_daily_trades is not None and self.daily_trades_taken >= int(self.max_daily_trades):
            return False, f"Max daily trades reached ({self.daily_trades_taken}/{self.max_daily_trades})"

        if self.max_open_trades is not None and len(open_positions) >= int(self.max_open_trades):
            return False, f"Max open trades reached ({len(open_positions)}/{self.max_open_trades})"

        if any(p["symbol"] == symbol for p in open_positions):
            return False, f"Active position already open on {symbol}"

        if spread_points > max_allowed_spread:
            return False, f"Spread too wide on {symbol} ({spread_points} > {max_allowed_spread} pts)"

        if self.fvg_cooldown_minutes is not None and int(self.fvg_cooldown_minutes) > 0:
            last_time = self.recent_entries.get(symbol)
            if last_time:
                elapsed_mins = (datetime.now(timezone.utc) - last_time).total_seconds() / 60.0
                if elapsed_mins < int(self.fvg_cooldown_minutes):
                    rem = int(int(self.fvg_cooldown_minutes) - elapsed_mins)
                    return False, f"FVG cooldown active on {symbol} ({rem}m left)"

        return True, "APPROVED"

    def record_trade_opened(self, symbol: str) -> None:
        self.daily_trades_taken += 1
        self.recent_entries[symbol] = datetime.now(timezone.utc)
