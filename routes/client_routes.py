from fastapi import APIRouter

from routes.dash_render import router as dash_render_router
from routes.control_engine import router as control_engine_router
from routes.risk_set import router as risk_set_router
from routes.bro_tele_con import router as bro_tele_con_router
from routes.manual_scan import router as manual_scan_router
from routes.live_feed import router as live_feed_router

router = APIRouter()
router.include_router(dash_render_router)
router.include_router(control_engine_router)
router.include_router(risk_set_router)
router.include_router(bro_tele_con_router)
router.include_router(manual_scan_router)
router.include_router(live_feed_router)
