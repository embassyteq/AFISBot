from fastapi import APIRouter

from routes.dash_render import router as dash_render_router
from routes.control_engine import router as control_engine_router
from routes.risk_set import router as risk_set_router
from routes.broker_settings import router as broker_settings_router
from routes.manual_scan import router as manual_scan_router
from routes.live_feed import router as live_feed_router
from utils.telegram_alert import router as telegram_alert_router

router = APIRouter()
router.include_router(dash_render_router)
router.include_router(control_engine_router)
router.include_router(risk_set_router)
router.include_router(broker_settings_router)
router.include_router(manual_scan_router)
router.include_router(live_feed_router)
router.include_router(telegram_alert_router)
