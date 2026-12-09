import os
from pathlib import Path
from fastapi import FastAPI, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from data.cloud_sync import AFISCloudSync
from utils.helpers import hash_pw
from utils.session_auth import make_auth_cookie_token, verify_auth_cookie_token

app = FastAPI(title="AFISBot")
templates = Jinja2Templates(directory="templates")

ICON_PATH = Path("assets/afisbot.png")
if Path("static").exists():
    app.mount("/static", StaticFiles(directory="static"), name="static")
if Path("assets").exists():
    app.mount("/assets", StaticFiles(directory="assets"), name="assets")

cloud = AFISCloudSync(
    url=os.environ.get("SUPABASE_URL", ""),
    key=os.environ.get("SUPABASE_KEY", ""),
)


def get_current_user(request: Request) -> dict | None:
    tok = request.cookies.get("afis_auth", "")
    return verify_auth_cookie_token(tok) if tok else None


def get_home_win_rate() -> str:
    df = cloud.fetch_trades(limit=5000)
    if not df.empty and "status" in df.columns:
        closed = df[df["status"].isin(["WIN", "LOSS", "CLOSED"])]
        if len(closed) > 0:
            wins = closed[(closed["status"] == "WIN") | (closed["pnl"] > 0)]
            return f"{(len(wins) / len(closed) * 100.0):.1f}%"
    return "Tracking..."


@app.get("/favicon.ico", include_in_schema=False)
@app.get("/apple-touch-icon.png", include_in_schema=False)
async def serve_icon():
    return FileResponse(ICON_PATH, media_type="image/png")


@app.get("/manifest.json", include_in_schema=False)
async def serve_manifest():
    return JSONResponse({
        "name": "AFISBot",
        "short_name": "AFISBot",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#000000",
        "theme_color": "#8B1A2B",
        "icons": [{"src": "/assets/afisbot.png", "sizes": "400x400", "type": "image/png"}],
    })

@app.get("/", response_class=HTMLResponse)
async def home_page(request: Request):
    user = get_current_user(request)
    if user:
        return RedirectResponse(url="/dashboard", status_code=303)
    return templates.TemplateResponse(
        "login.html",
        {
            "request": request,
            "title": "AFISBot",
            "header_title": "AFISBot Home",
            "user": None,
            "win_rate_label": get_home_win_rate(),
            "error": None,
        },
    )


@app.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request, username: str = Form(...), password: str = Form(...)):
    u_in = username.replace(" ", "").strip().lower()
    p_in = password.replace(" ", "").strip()

    adm_u = os.environ.get("ADMIN_USER", "").replace(" ", "").lower()
    adm_p = os.environ.get("ADMIN_PASS", "").replace(" ", "")

    if adm_u and adm_p and u_in == adm_u and p_in == adm_p:
        tok = make_auth_cookie_token(adm_u, True, days=30)
        resp = RedirectResponse(url="/dashboard", status_code=303)
        resp.set_cookie("afis_auth", tok, max_age=30 * 86400, httponly=True, samesite="lax")
        return resp

    if cloud.client and u_in and p_in:
        res = cloud.client.table("afis_users").select("*").eq("username", u_in).execute()
        rec = next(iter(res.data or []), {})
        if rec.get("password_hash") == hash_pw(p_in):
            is_own = bool(rec.get("is_owner", False))
            tok = make_auth_cookie_token(u_in, is_own, days=30)
            resp = RedirectResponse(url="/dashboard", status_code=303)
            resp.set_cookie("afis_auth", tok, max_age=30 * 86400, httponly=True, samesite="lax")
            return resp

    return templates.TemplateResponse(
        "login.html",
        {
            "request": request,
            "title": "AFISBot",
            "header_title": "AFISBot Home",
            "user": None,
            "win_rate_label": get_home_win_rate(),
            "error": "Invalid username or password.",
        },
    )


@app.get("/logout")
async def logout():
    resp = RedirectResponse(url="/", status_code=303)
    resp.delete_cookie("afis_auth")
    return resp
