# routes/sewerages.py

import asyncio
import json
import hashlib
import contextlib
import traceback
from datetime import datetime
from typing import List, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, status, Query, WebSocket, WebSocketDisconnect
from sqlalchemy.ext.asyncio import AsyncSession

from db.session import get_db
from auth.security import verify_access_token, get_current_user
from models.users import User
from models.sewerages import SewerManhole
from schemas.sewerages import (
    SewerManholeCreate,
    SewerManholeRead,
    SewerManholeUpdate,
    SewerManholeDashboard,
    SewerOverviewAnalytics,
    SewerRiskDistribution,
    SewerTrend,
    SewerInspectionCreate,
    SewerInspectionUpdate,
    SewerInspectionRead,
    SewerMaintenancePriorityResponse,
)
from schemas.drainages import DownlinkPayload, Message
from services.sewerages import SewerageService
from services.mqtt_service import MqttService
from core.config import settings

router = APIRouter()


def _json_serial(obj):
    if isinstance(obj, datetime):
        return obj.isoformat()
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    raise TypeError(f"Type {type(obj)} not serializable")


@router.get("/cities", response_model=List[str])
async def get_all_sewerage_cities(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await SewerageService.get_all_cities(db)


@router.get("/areas", response_model=List[str])
async def get_sewerage_areas_by_city(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    city: str = Query(..., example="Mangalagiri-Tadepalli"),
    include_all_wards: bool = Query(False),
):
    return await SewerageService.get_areas_by_city(db, city, include_all_wards=include_all_wards)


@router.get("/analytics/overview", response_model=SewerOverviewAnalytics)
async def get_sewerage_overview_analytics(
    *,
    db: AsyncSession = Depends(get_db),
    city: str = Query("Mangalagiri-Tadepalli"),
    area: Optional[str] = Query(None),
):
    return await SewerageService.get_overview_analytics(db, city, area)


@router.get("/analytics/status-distribution", response_model=SewerRiskDistribution)
async def get_sewerage_status_distribution(
    *,
    db: AsyncSession = Depends(get_db),
    city: str = Query("Mangalagiri-Tadepalli"),
    area: Optional[str] = Query(None),
):
    return await SewerageService.get_status_distribution(db, city, area)


VALID_TREND_VIEWS = {"daily", "weekly", "monthly"}


@router.get("/analytics/trend", response_model=SewerTrend)
async def get_sewerage_trend(
    *,
    db: AsyncSession = Depends(get_db),
    city: str = Query("Mangalagiri-Tadepalli"),
    area: Optional[str] = Query(None),
    view: str = Query("weekly"),
):
    view_mode = view.lower()
    if view_mode not in VALID_TREND_VIEWS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid view '{view_mode}'. Must be one of: daily, weekly, monthly.",
        )
    return await SewerageService.get_trend(db, city, area, view_mode)


@router.get("/condition/priorities", response_model=SewerMaintenancePriorityResponse)
async def get_sewer_maintenance_priorities(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    city: str = Query("Mangalagiri-Tadepalli"),
    area: Optional[str] = Query(None),
):
    return await SewerageService.get_maintenance_priorities(db, city, area)


@router.get("/inspections", response_model=List[SewerInspectionRead])
async def list_sewer_inspections(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    city: Optional[str] = Query(None),
    area: Optional[str] = Query(None),
    device_id: Optional[str] = Query(None),
    limit: int = Query(60, ge=1, le=200),
):
    return await SewerageService.list_inspections(db, city, area, device_id, limit)


@router.post("/{device_id}/inspections", response_model=SewerInspectionRead, status_code=status.HTTP_201_CREATED)
async def create_sewer_inspection(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    device_id: str,
    payload: SewerInspectionCreate,
):
    manhole = await db.get(SewerManhole, device_id)
    if not manhole:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Manhole sensor '{device_id}' not found.")
    return await SewerageService.create_inspection(
        db, manhole, payload, default_inspector=current_user.fullname or current_user.email
    )


@router.patch("/inspections/{inspection_id}", response_model=SewerInspectionRead)
async def update_sewer_inspection_maintenance(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    inspection_id: str,
    payload: SewerInspectionUpdate,
):
    updated = await SewerageService.update_inspection_maintenance(
        db, inspection_id, payload, operator_name=current_user.fullname or current_user.email
    )
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sewer inspection record not found.")
    return updated


@router.get("/manholes", response_model=Dict[str, object])
async def list_sewer_manholes(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    city: str = Query("Mangalagiri-Tadepalli"),
    area: Optional[str] = Query(None),
    limit: int = Query(24, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    dashboards, total = await SewerageService.get_paginated_dashboard_data(db, city, area, limit, offset)
    return {
        "data": [d.model_dump() for d in dashboards],
        "total": total,
    }


@router.get("/dashboard/{device_id}", response_model=SewerManholeDashboard)
async def get_sewer_manhole_dashboard(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    device_id: str,
):
    data = await SewerageService.get_dashboard_data(db, device_id)
    if not data:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Manhole sensor '{device_id}' not found.")
    return data


@router.post("/", response_model=SewerManholeRead, status_code=status.HTTP_201_CREATED)
async def create_sewer_manhole(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    payload: SewerManholeCreate,
):
    existing = await db.get(SewerManhole, payload.device_id)
    if existing:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Manhole '{payload.device_id}' already exists.")

    await MqttService.register_device_with_channel(payload)

    manhole = SewerManhole(
        device_id=payload.device_id,
        title=payload.title,
        city=payload.city,
        area=payload.area,
        location=payload.location.model_dump(),
        manhole_depth=payload.manhole_depth,
        warning_level_percent=payload.warning_level_percent or 70.0,
        critical_level_percent=payload.critical_level_percent or 85.0,
        channel_id=payload.channel_id,
        channel_name=payload.channel_name,
        status="online",
    )
    db.add(manhole)
    await db.commit()
    await db.refresh(manhole)
    return manhole


@router.patch("/{device_id}", response_model=SewerManholeRead)
async def update_sewer_manhole(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    device_id: str,
    payload: SewerManholeUpdate,
):
    manhole = await db.get(SewerManhole, device_id)
    if not manhole:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Manhole '{device_id}' not found.")

    update_data = payload.model_dump(exclude_unset=True)
    if "location" in update_data and update_data["location"] is not None:
        update_data["location"] = payload.location.model_dump()
    for k, v in update_data.items():
        setattr(manhole, k, v)

    db.add(manhole)
    await db.commit()
    await db.refresh(manhole)
    return manhole


@router.delete("/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_sewer_manhole(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    device_id: str,
):
    manhole = await db.get(SewerManhole, device_id)
    if not manhole:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Manhole '{device_id}' not found.")
    await db.delete(manhole)
    await db.commit()
    return None


@router.post("/{device_id}/downlink", response_model=Message)
async def send_sewer_downlink(
    *,
    device_id: str,
    payload: DownlinkPayload,
    current_user: User = Depends(get_current_user),
):
    await MqttService.send_downlink(
        dev_eui=device_id,
        port=payload.port,
        priority=payload.priority,
        confirmed=payload.confirmed,
        data=payload.data,
    )
    return {"message": f"Downlink command enqueued for {device_id}."}


@router.websocket("/ws/dashboard/by-area")
async def websocket_sewerage_dashboard(
    websocket: WebSocket,
    token: str = Query(default=None),
):
    await websocket.accept()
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
                if all(k in initial_data for k in ["city", "area", "limit", "offset"]):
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
                    dashboards, total_count = await SewerageService.get_paginated_dashboard_data(
                        db,
                        subscription_details["city"],
                        subscription_details["area"],
                        subscription_details["limit"],
                        subscription_details["offset"],
                    )
                payload = {
                    "data": [d.model_dump() for d in dashboards],
                    "total": total_count,
                }
                serialized = json.dumps(payload, default=_json_serial, sort_keys=True)
                curr_hash = hashlib.md5(serialized.encode("utf-8")).hexdigest()
                if curr_hash != last_hash:
                    await websocket.send_text(serialized)
                    last_hash = curr_hash
            except WebSocketDisconnect:
                break
            except Exception as e:
                print(f"[Sewerage WS] Error polling data: {e}")
                traceback.print_exc()

            await asyncio.sleep(5)
    finally:
        if disconnect_task and not disconnect_task.done():
            disconnect_task.cancel()
