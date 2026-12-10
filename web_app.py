from pathlib import Path
from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from routes.auth_routes import router as auth_router
from routes.client_routes import router as client_router
from routes.admin_routes import router as admin_router
from routes.shared import templates as shared_templates
from utils.telegram_links import get_telegram_links

shared_templates.env.globals["get_telegram_links"] = get_telegram_links

app = FastAPI(title="AFISBot")

ICON_PATH = Path("assets/afisbot.png")
if Path("static").exists():
    app.mount("/static", StaticFiles(directory="static"), name="static")
if Path("assets").exists():
    app.mount("/assets", StaticFiles(directory="assets"), name="assets")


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


app.include_router(auth_router)
app.include_router(client_router)
app.include_router(admin_router)
