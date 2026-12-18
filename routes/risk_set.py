from fastapi import APIRouter, Request, Form
from fastapi.responses import RedirectResponse

from routes.shared import cloud, get_current_user
from routes.dash_render import dash_redirect

router = APIRouter()

ALLOWED_TRADE_PAIRS = ("All Pairs", "GBPUSD", "XAUUSD")


def normalize_trade_pair(value: str) -> str:
    cleaned = str(value or "All Pairs").strip().upper()
    if cleaned in ("ALL PAIRS", "TRADE ALL"):
        return "All Pairs"
    if cleaned in ("GBPUSD", "XAUUSD"):
        return cleaned
    return "All Pairs"


@router.post("/dashboard/risk")
async def save_risk(
    request: Request,
    trade_pair: str = Form("All Pairs"),
    risk_per_trade_pct: float = Form(0.0),
    min_rr: float = Form(2.0),
    max_daily_trades: int = Form(0),
    max_open_trades: int = Form(0),
    daily_loss_limit_pct: float = Form(0.0),
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    is_own = bool(user.get("is_owner", False))
    cfg = cloud.get_user_settings(user["username"])
    new_cfg = {
        "bot_running": cfg.get("bot_running", True),
        "trade_pair": normalize_trade_pair(trade_pair),
        "risk_per_trade_pct": max(0.0, min(50.0, float(risk_per_trade_pct))),
        "min_rr": max(0.0, min(5.0, float(min_rr))),
        "max_daily_trades": max(0, min(5, int(max_daily_trades))),
        "max_open_trades": max(0, min(5, int(max_open_trades))),
        "daily_loss_limit_pct": max(
            0.0, min(100.0, float(daily_loss_limit_pct))
        ),
    }
    cloud.update_user_settings(user["username"], new_cfg, is_owner=is_own)
    if is_own:
        cloud.update_control_state(
            new_cfg["bot_running"], new_cfg["risk_per_trade_pct"]
        )
    return dash_redirect(section="risk", ok="Risk settings updated")
