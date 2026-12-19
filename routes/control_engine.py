from fastapi import APIRouter, Request, Form
from fastapi.responses import RedirectResponse

from routes.shared import cloud, get_current_user
from routes.dash_render import dash_redirect

router = APIRouter()

@router.post("/dashboard/engine")
async def toggle_engine(request: Request, bot_running: str = Form("1")):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)
    running = bot_running == "1"
    is_own = bool(user.get("is_owner", False))
    cfg = cloud.get_user_settings(user["username"])
    cloud.update_user_settings(
        user["username"], {"bot_running": running}, is_owner=is_own
    )
    if is_own:
        cloud.update_control_state(
            running, cfg.get("risk_per_trade_pct", 0.0)
        )
    return dash_redirect(
        section="engine",
        ok="Engine started" if running else "Engine paused",
    )
