import os
from typing import Optional
import pandas as pd

try:
    from supabase import create_client, Client
except ImportError:
    create_client = None

ALLOWED_TRADE_PAIRS = ("All Pairs", "GBPUSD", "XAUUSD")

def _normalize_trade_pair(value: object) -> str:
    cleaned = str(value or "All Pairs").strip().upper()
    if cleaned == "ALL PAIRS":
        return "All Pairs"
    if cleaned in ("GBPUSD", "XAUUSD"):
        return cleaned
    return "All Pairs"

class AFISCloudSync:
    def __init__(self, url: Optional[str] = None, key: Optional[str] = None):
        self.url = (url or os.getenv("SUPABASE_URL", "")).strip()
        self.key = (
            key
            or os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
            or os.getenv("SUPABASE_KEY", "")
        ).strip()
        self.client: Optional[Client] = None
        self.last_error: str = ""
        self._init_client()

    def _init_client(self) -> None:
        if create_client and self.url and self.key:
            try:
                self.client = create_client(self.url, self.key)
                self.last_error = ""
            except Exception as e:
                self.last_error = str(e)
        elif not create_client:
            self.last_error = "supabase package not installed"
        else:
            self.last_error = "SUPABASE_URL or SUPABASE_KEY missing"

    def is_connected(self) -> bool:
        if self.client is None:
            self._init_client()
        return self.client is not None and self.last_error == ""

    def update_control_state(self, bot_running: bool, risk_pct: float) -> None:
        if not self.client:
            return
        try:
            self.client.table("afis_control").upsert(
                {"id": 1, "bot_running": bot_running, "risk_per_trade_pct": risk_pct}
            ).execute()
            self.last_error = ""
        except Exception as e:
            self.last_error = str(e)

    def get_user_settings(self, username: str) -> dict:
        default = {
            "bot_running": True,
            "trade_pair": "All Pairs",
            "risk_per_trade_pct": 0.0,
            "min_rr": 2.0,
            "max_daily_trades": 0,
            "max_open_trades": 0,
            "daily_loss_limit_pct": 0.0,
        }
        if not self.client or not username:
            return default
        try:
            res = self.client.table("afis_users").select("*").eq("username", username).execute()
            self.last_error = ""
            rec = next(iter(res.data or []), {})
            if not rec:
                return default

            return {
                "bot_running": bool(rec.get("bot_running", True)) if rec.get("bot_running") is not None else True,
                "trade_pair": _normalize_trade_pair(rec.get("trade_pair")),
                "risk_per_trade_pct": float(rec.get("risk_per_trade_pct") if rec.get("risk_per_trade_pct") is not None else 0.0),
                "min_rr": max(2.0, min(5.0, float(rec.get("min_rr") if rec.get("min_rr") is not None else 2.0))),
                "max_daily_trades": int(rec.get("max_daily_trades") if rec.get("max_daily_trades") is not None else 0),
                "max_open_trades": int(rec.get("max_open_trades") if rec.get("max_open_trades") is not None else 0),
                "daily_loss_limit_pct": float(rec.get("daily_loss_limit_pct") if rec.get("daily_loss_limit_pct") is not None else 0.0),
            }
        except Exception as e:
            self.last_error = str(e)
            return default

    def update_user_settings(self, username: str, settings: dict, is_owner: bool = False) -> None:
        if not self.client or not username:
            return
        try:
            clean_settings = dict(settings)
            if "trade_pair" in clean_settings:
                clean_settings["trade_pair"] = _normalize_trade_pair(clean_settings["trade_pair"])
            existing = self.client.table("afis_users").select("username").eq("username", username).execute()
            if existing.data and len(existing.data) > 0:
                self.client.table("afis_users").update(clean_settings).eq("username", username).execute()
            else:
                payload = {
                    "username": username,
                    "password_hash": "ADMIN_BYPASS" if is_owner else "PENDING",
                    "is_owner": is_owner,
                    "license_active": True,
                    **clean_settings,
                }
                self.client.table("afis_users").upsert(payload).execute()
            self.last_error = ""
        except Exception as e:
            self.last_error = str(e)


    def load_risk_state(self, username: str) -> dict | None:
        if not self.client or not username:
            return None
        try:
            res = (self.client.table("afis_risk_state").select("state")
                   .eq("username", username).limit(1).execute())
            rows = res.data or []
            return dict(rows[0].get("state") or {}) if rows else None
        except Exception as e:
            self.last_error = str(e)
            return None

    def save_risk_state(self, username: str, state: dict) -> bool:
        if not self.client or not username:
            return False
        try:
            self.client.table("afis_risk_state").upsert({
                "username": username,
                "state": state,
                "updated_at": pd.Timestamp.now(tz="UTC").isoformat(),
            }, on_conflict="username").execute()
            self.last_error = ""
            return True
        except Exception as e:
            self.last_error = str(e)
            return False

    def log_trade(self, trade_dict: dict) -> bool:
        if not self.client:
            return False
        try:
            self.client.table("afis_trades").insert(trade_dict).execute()
            self.last_error = ""
            return True
        except Exception as e:
            self.last_error = str(e)
            return False

    def fetch_trades(self, limit: int = 50, username: Optional[str] = None) -> pd.DataFrame:
        if not self.client:
            return pd.DataFrame()
        try:
            query = self.client.table("afis_trades").select("*").neq("username", "__AI_SCAN_MEMORY__")
            if username:
                query = query.eq("username", username)
            res = query.order("id", desc=True).limit(limit).execute()
            self.last_error = ""
            return pd.DataFrame(res.data) if res.data else pd.DataFrame()
        except Exception as e:
            self.last_error = str(e)
            return pd.DataFrame()
