from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Request, Form
from fastapi.responses import RedirectResponse

from routes.shared import cloud, get_current_user
from routes.dash_render import dash_redirect

router = APIRouter()


@router.post("/dashboard/broker")
async def save_broker(
    request: Request,
    ctrader_client_id: str = Form(""),
    ctrader_client_secret: str = Form(""),
    ctrader_access_token: str = Form(""),
    ctrader_refresh_token: str = Form(""),
    ctrader_account_id: str = Form(""),
    ctrader_is_live: str = Form("0"),
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/", status_code=303)

    cid = ctrader_client_id.replace(" ", "").strip()
    csec = ctrader_client_secret.replace(" ", "").strip()
    tok = ctrader_access_token.replace(" ", "").strip()
    rtok = ctrader_refresh_token.replace(" ", "").strip()
    acc_clean = ctrader_account_id.replace(" ", "").strip()
    is_live = ctrader_is_live == "1"

    if not cid or not csec or not tok or not acc_clean:
        return dash_redirect(section="broker", warn="Fill in all cTrader fields")
    if not acc_clean.isdigit():
        return dash_redirect(section="broker", warn="Account ID must be numeric")

    exp_iso = (
        datetime.now(timezone.utc) + timedelta(seconds=2628000)
    ).isoformat()
    payload = {
        "ctrader_client_id": cid,
        "ctrader_client_secret": csec,
        "ctrader_access_token": tok,
        "ctrader_token_expires_at": exp_iso,
        "ctrader_account_id": acc_clean,
        "ctrader_is_live": is_live,
        "ctrader_status": "PENDING",
        "ctrader_status_msg": "Verifying credentials with cTrader...",
    }
    if rtok:
        payload["ctrader_refresh_token"] = rtok

    cloud.update_user_settings(
        user["username"],
        payload,
        is_owner=bool(user.get("is_owner", False)),
    )
    return dash_redirect(section="broker", ok="Keys saved for worker check")
