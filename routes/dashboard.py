# routes/dashboard.py — Unified Dashboard & Area Telemetry WebSockets (/ws)

import asyncio
import contextlib
import hashlib
import json
import traceback
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel

from auth.security import verify_access_token
from db.session import get_db
from services.dashboard import DashboardService
from services.drainages import DrainageService
from services.dustbins import DustbinService
from services.sewerages import SewerageService
from services.water_tanks import WaterTankService

router = APIRouter()

WsDomainLiteral = Literal["water-tanks", "dustbins", "drainages", "sewerages"]

WS_SERVICE_MAP = {
    "water-tanks": WaterTankService,
    "dustbins": DustbinService,
    "drainages": DrainageService,
    "sewerages": SewerageService,
}


def _json_serial(obj: Any):
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, BaseModel):
        return obj.model_dump()
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    raise TypeError(f"Type {type(obj)} not serializable")


@router.websocket("/dashboard")
async def ws_unified_dashboard(websocket: WebSocket):
    """
    Single multiplexed dashboard WebSocket replacing 9 individual status sockets.
    Fast DB cards refresh every 5s; InfluxDB/MQTT cards refresh every 60s.
    """
    await websocket.accept()
    last_hash = ""
    cached_data_points: dict = {}
    cached_gateways: dict = {}
    cycle = 0
    disconnect_task = asyncio.create_task(websocket.receive_text())

    try:
        while True:
            if disconnect_task.done():
                disconnect_task.result()
                disconnect_task = asyncio.create_task(websocket.receive_text())

            try:
                async with contextlib.asynccontextmanager(get_db)() as db:
                    water_tanks = await DashboardService.get_water_tanks_status(db)
                    smart_parking = await DashboardService.get_smart_parking_status(db)
                    drainage = await DashboardService.get_drainage_monitoring_status(db)
                    smart_bins = await DashboardService.get_smart_bins_status(db)
                    sewerage = await DashboardService.get_sewerage_monitoring_status(db)
                    active_alerts = await DashboardService.get_active_alerts_status(db)
                    device_health = await DashboardService.get_device_health_status(db)

                if cycle % 12 == 0:
                    cached_data_points = await DashboardService.get_data_points_status()
                    cached_gateways = await DashboardService.get_gateways_status()

                payload = {
                    "water_tanks": water_tanks,
                    "smart_parking": smart_parking,
                    "drainage": drainage,
                    "smart_bins": smart_bins,
                    "sewerage": sewerage,
                    "active_alerts": active_alerts,
                    "data_points": cached_data_points,
                    "device_health": device_health,
                    "gateways": cached_gateways,
                }
                serialized = json.dumps(payload, sort_keys=True, default=_json_serial)
                curr_hash = hashlib.md5(serialized.encode("utf-8")).hexdigest()
                if curr_hash != last_hash:
                    await websocket.send_text(serialized)
                    last_hash = curr_hash
            except WebSocketDisconnect:
                break
            except Exception as exc:
                print(f"[Dashboard WS] Poll error: {exc}")

            cycle += 1
            done, _ = await asyncio.wait({disconnect_task}, timeout=5)
            if disconnect_task in done:
                disconnect_task.result()
    except WebSocketDisconnect:
        pass
    except Exception:
        with contextlib.suppress(Exception):
            await websocket.close(code=status.WS_1011_INTERNAL_ERROR)
    finally:
        if not disconnect_task.done():
            disconnect_task.cancel()
            with contextlib.suppress(Exception):
                await disconnect_task


@router.websocket("/devices/{domain}/by-area")
async def ws_devices_by_area(
    websocket: WebSocket,
    domain: str,
    token: str = Query(default=None),
):
    """Unified parameterized WebSocket for area-paginated live telemetry cards."""
    await websocket.accept()

    service = WS_SERVICE_MAP.get(domain)
    if not service:
        await websocket.close(code=4004, reason=f"Unsupported domain '{domain}'")
        return

    if not token:
        await websocket.close(code=4001, reason="Missing token")
        return
    user = await verify_access_token(token)
    if not user:
        await websocket.close(code=4001, reason="Invalid or expired token")
        return

    subscription_details = None
    last_hash = ""
    disconnect_task = None

    try:
        while not subscription_details:
            try:
                initial_data = await websocket.receive_json()
                if all(k in initial_data for k in ("city", "area", "limit", "offset")):
                    subscription_details = initial_data
                else:
                    await websocket.send_json({"error": "Missing required fields: city, area, limit, offset."})
                    return
            except json.JSONDecodeError:
                await websocket.send_json({"error": "Invalid JSON format received."})
                return
            except WebSocketDisconnect:
                return

        disconnect_task = asyncio.create_task(websocket.receive_text())

        while True:
            if disconnect_task.done():
                disconnect_task.result()
                disconnect_task = asyncio.create_task(websocket.receive_text())

            try:
                async with contextlib.asynccontextmanager(get_db)() as db:
                    dashboards, total_count = await service.get_paginated_dashboard_data(
                        db,
                        subscription_details["city"],
                        subscription_details["area"],
                        subscription_details["limit"],
                        subscription_details["offset"],
                    )

                serialized = json.dumps(
                    {
                        "data": [_json_serial(item) if isinstance(item, BaseModel) else item for item in (dashboards or [])],
                        "total": total_count,
                    },
                    sort_keys=True,
                    default=_json_serial,
                )
                curr_hash = hashlib.md5(serialized.encode("utf-8")).hexdigest()
                if curr_hash != last_hash:
                    await websocket.send_text(serialized)
                    last_hash = curr_hash
            except WebSocketDisconnect:
                break
            except Exception as exc:
                print(f"[{domain} WS] Poll error: {exc}")
                traceback.print_exc()

            done, _ = await asyncio.wait({disconnect_task}, timeout=4)
            if disconnect_task in done:
                disconnect_task.result()
    except WebSocketDisconnect:
        pass
    except Exception:
        with contextlib.suppress(Exception):
            await websocket.close(code=status.WS_1011_INTERNAL_ERROR)
    finally:
        if disconnect_task is not None and not disconnect_task.done():
            disconnect_task.cancel()
            with contextlib.suppress(Exception):
                await disconnect_task
