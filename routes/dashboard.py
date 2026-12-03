# routes/dashboard.py
from fastapi import APIRouter, WebSocket
from db.session import get_db
import contextlib
import asyncio

from services.dashboard import DashboardService

router = APIRouter()


# --- Helper: shared poll loop ---
async def _ws_poll(websocket: WebSocket, coro_factory, interval: int = 5):
    """Generic poll loop — calls coro_factory() every `interval` seconds and sends JSON."""
    await websocket.accept()
    try:
        while True:
            async with contextlib.asynccontextmanager(get_db)() as db:
                data = await coro_factory(db)
            await websocket.send_json(data)
            await asyncio.sleep(interval)
    except Exception:
        with contextlib.suppress(Exception):
            await websocket.close()


# --------------- System Status Endpoints ---------------

@router.websocket("/water-tanks-status")
async def ws_water_tanks_status(websocket: WebSocket):
    await _ws_poll(websocket, DashboardService.get_water_tanks_status)


@router.websocket("/smart-parking-status")
async def ws_smart_parking_status(websocket: WebSocket):
    await _ws_poll(websocket, DashboardService.get_smart_parking_status)


@router.websocket("/drainage-status")
async def ws_drainage_status(websocket: WebSocket):
    await _ws_poll(websocket, DashboardService.get_drainage_monitoring_status)


@router.websocket("/smart-bins-status")
async def ws_smart_bins_status(websocket: WebSocket):
    await _ws_poll(websocket, DashboardService.get_smart_bins_status)


@router.websocket("/sewerage-status")
async def ws_sewerage_status(websocket: WebSocket):
    await _ws_poll(websocket, DashboardService.get_sewerage_monitoring_status)


# --------------- Top Row Card Endpoints ---------------

@router.websocket("/active-alerts-status")
async def ws_active_alerts_status(websocket: WebSocket):
    await _ws_poll(websocket, DashboardService.get_active_alerts_status)


@router.websocket("/data-points-status")
async def ws_data_points_status(websocket: WebSocket):
    """Polls every 60s — InfluxDB aggregation is expensive."""
    await websocket.accept()
    try:
        while True:
            data = await DashboardService.get_data_points_status()
            await websocket.send_json(data)
            await asyncio.sleep(60)
    except Exception:
        with contextlib.suppress(Exception):
            await websocket.close()


@router.websocket("/device-health-status")
async def ws_device_health_status(websocket: WebSocket):
    await _ws_poll(websocket, DashboardService.get_device_health_status)


@router.websocket("/gateways-status")
async def ws_gateways_status(websocket: WebSocket):
    """Polls every 60s — hits the LORIOT API across all networks, not a cheap DB query."""
    await websocket.accept()
    try:
        while True:
            data = await DashboardService.get_gateways_status()
            await websocket.send_json(data)
            await asyncio.sleep(60)
    except Exception:
        with contextlib.suppress(Exception):
            await websocket.close()