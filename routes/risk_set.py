from fastapi import APIRouter, Request, Form
from fastapi.responses import RedirectResponse

from routes.shared import cloud, get_current_user

router = APIRouter()

ALLOWED_TRADE_PAIRS = ("All Pairs", "GBPUSD", "XAUUSD")

def normalize_trade_pair(value: object) -> str:
    cleaned = str(value or "All Pairs").strip().upper()
    if cleaned == "ALL PAIRS":
        return "All Pairs"
    if cleaned in ("GBPUSD", "XAUUSD"):
        return cleaned
    return "All Pairs"

def _parse_optional_float(raw: object) -> float | None:
    txt = str(raw if raw is not None else "").strip()
    if not txt:
        return None
    val = float(txt)
    return val if val > 0.0 else None

def _parse_optional_int(raw: object) -> int | None:
    txt = str(raw if raw is not None else "").strip()
    if not txt:
        return None
    val = int(float(txt))
    return val if val > 0 else None

def _parse_bool(raw: object) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw if raw is not None else "").strip().lower() in ("1", "true", "on", "yes")

def build_user_risk_policy(raw: dict | None) -> dict:
    src = raw if isinstance(raw, dict) else {}
    return {
        "bot_running": bool(src.get("bot_running", True)),
        "trade_pair": normalize_trade_pair(src.get("trade_pair")),
        "risk_per_trade_pct": _parse_optional_float(src.get("risk_per_trade_pct")),
        "min_rr": _parse_optional_float(src.get("min_rr")),
        "max_daily_trades": _parse_optional_int(src.get("max_daily_trades")),
        "max_open_trades": _parse_optional_int(src.get("max_open_trades")),
        "daily_loss_limit_pct": _parse_optional_float(src.get("daily_loss_limit_pct")),
        "gbpusd_sl_min_pips": _parse_optional_float(src.get("gbpusd_sl_min_pips")),
        "gbpusd_sl_max_pips": _parse_optional_float(src.get("gbpusd_sl_max_pips")),
        "xauusd_sl_min_usd": _parse_optional_float(src.get("xauusd_sl_min_usd")),
        "xauusd_sl_max_usd": _parse_optional_float(src.get("xauusd_sl_max_usd")),
        "fvg_cooldown_minutes": _parse_optional_int(src.get("fvg_cooldown_minutes")),
        "use_be": _parse_bool(src.get("use_be", False)),
    }
def load_user_risk_policy(cloud_client, username: str) -> dict:
    return build_user_risk_policy(cloud_client.get_user_settings(username))

def get_symbol_sl_bounds(policy: dict, symbol: str) -> tuple[float | None, float | None]:
    sym = str(symbol or "").upper().strip()
    if sym == "GBPUSD":
        lo = _parse_optional_float(policy.get("gbpusd_sl_min_pips"))
        hi = _parse_optional_float(policy.get("gbpusd_sl_max_pips"))
        return (lo * 0.0001 if lo is not None else None), (hi * 0.0001 if hi is not None else None)
    if sym == "XAUUSD":
        lo = _parse_optional_float(policy.get("xauusd_sl_min_usd"))
        hi = _parse_optional_float(policy.get("xauusd_sl_max_usd"))
        return lo, hi
    return None, None

@router.post("/dashboard/risk")
async def save_risk(
    request: Request,
    trade_pair: str = Form("All Pairs"),
    risk_per_trade_pct: str = Form(""),
    min_rr: str = Form(""),
    max_daily_trades: str = Form(""),
    max_open_trades: str = Form(""),
    daily_loss_limit_pct: str = Form(""),
    gbpusd_sl_min_pips: str = Form(""),
    gbpusd_sl_max_pips: str = Form(""),
    xauusd_sl_min_usd: str = Form(""),
    xauusd_sl_max_usd: str = Form(""),
    fvg_cooldown_minutes: str = Form(""),
    use_be: str = Form("0"),
):
    from routes.dash_render import dash_redirect

    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    is_own = bool(user.get("is_owner", False))
    cfg = cloud.get_user_settings(user["username"])
    try:
        new_cfg = build_user_risk_policy(
            {
                "bot_running": cfg.get("bot_running", True),
                "trade_pair": trade_pair,
                "risk_per_trade_pct": risk_per_trade_pct,
                "min_rr": min_rr,
                "max_daily_trades": max_daily_trades,
                "max_open_trades": max_open_trades,
                "daily_loss_limit_pct": daily_loss_limit_pct,
                "gbpusd_sl_min_pips": gbpusd_sl_min_pips,
                "gbpusd_sl_max_pips": gbpusd_sl_max_pips,
                "xauusd_sl_min_usd": xauusd_sl_min_usd,
                "xauusd_sl_max_usd": xauusd_sl_max_usd,
                "fvg_cooldown_minutes": fvg_cooldown_minutes,
                "use_be": use_be,
            }
        )
    except ValueError:
        return dash_redirect(section="risk", warn="Invalid numeric value in risk settings")

    cloud.update_user_settings(user["username"], new_cfg, is_owner=is_own)
    if cloud.last_error:
        return dash_redirect(section="risk", warn=f"Save failed: {cloud.last_error}")
    if is_own:
        cloud.update_control_state(
            new_cfg["bot_running"],
            float(new_cfg["risk_per_trade_pct"] or 0.0),
        )
    return dash_redirect(section="risk", ok="Risk settings updated")
