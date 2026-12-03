# routes/dustbins.py

import asyncio
import json
import hashlib
import traceback
import contextlib
from datetime import datetime
from typing import List, Dict, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, status, Query, WebSocket, WebSocketDisconnect
from sqlalchemy.ext.asyncio import AsyncSession

# Local application imports
from db.session import get_db
from auth.security import get_current_user, verify_access_token
from models.users import User
from models.dustbins import Dustbin
from schemas.dustbins import (
    DustbinDashboard, DustbinRead, DustbinCreate, DustbinUpdate,
    DownlinkPayload, Message, DustbinOverviewAnalytics, DustbinCollectionEfficiency,
    DustbinStatusDistribution, DustbinTrend,
)
from services.dustbins import DustbinService
from services.mqtt_service import MqttService
from core.config import settings

router = APIRouter()


# --- Utility: Custom JSON Encoder for datetime and Pydantic objects ---
def json_serial_datetime(obj):
    if isinstance(obj, datetime):
        return obj.isoformat()
    if hasattr(obj, 'model_dump'):
        return obj.model_dump()
    raise TypeError(f"Type {type(obj)} not serializable")


# --------------- MQTT Network Proxy Endpoints ---------------

@router.get("/loriot/device-profiles")
@router.get("/mqtt/device-profiles")
async def get_mqtt_device_profiles(
    current_user: User = Depends(get_current_user),
):
    """Fetches available MQTT device telemetry profiles."""
    return MqttService.get_device_profiles()


@router.get("/loriot/device-status/{dev_eui}")
@router.get("/mqtt/device-status/{dev_eui}")
async def get_mqtt_device_status(
    dev_eui: str,
    current_user: User = Depends(get_current_user),
):
    """Checks live MQTT connection / last-seen telemetry status for a device."""
    return MqttService.get_device_status(dev_eui)


# --------------- Filter Lookup Endpoints ---------------

@router.get("/cities", response_model=List[str])
async def get_all_dustbin_cities(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Returns the distinct city list available in the dustbin table.
    """
    return await DustbinService.get_all_cities(db)


@router.get("/areas", response_model=List[str])
async def get_dustbin_areas_by_city(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    city: str = Query(..., description="The city to fetch areas for.", example="Mangalagiri-Tadepalli"),
):
    """
    Returns the distinct area list for the given city in the dustbin table.
    """
    return await DustbinService.get_areas_by_city(db, city)


@router.get("/analytics/overview", response_model=DustbinOverviewAnalytics)
async def get_dustbin_overview_analytics(
    *,
    db: AsyncSession = Depends(get_db),
    city: str = Query("Mangalagiri-Tadepalli", description="The city to compute analytics for."),
    collection_threshold_percent: float = Query(80.0, ge=0, le=100, description="Fill level (%) at/above which a bin counts as requiring collection."),
):
    """
    City-wide summary for the dustbin dashboard: total/active/offline bin
    counts, average fill level, and bins requiring collection (see
    DustbinOverviewAnalytics for the exact definition). Collection
    efficiency has its own endpoint — GET /analytics/collection-efficiency.
    """
    return await DustbinService.get_overview_analytics(db, city, collection_threshold_percent)


@router.get("/analytics/collection-efficiency", response_model=DustbinCollectionEfficiency)
async def get_dustbin_collection_efficiency(
    *,
    db: AsyncSession = Depends(get_db),
    city: str = Query("Mangalagiri-Tadepalli", description="The city to compute collection efficiency for."),
    window_days: int = Query(7, ge=1, le=60, description="Trailing window (days) to compute efficiency over."),
):
    """
    City-wide collection-efficiency summary: on-time/late/total collection
    counts and the resulting percentage, plus a count of bins never
    collected in the window (see DustbinCollectionEfficiency for the exact
    definitions).
    """
    return await DustbinService.get_collection_efficiency(db, city, window_days)


@router.get("/analytics/status-distribution", response_model=DustbinStatusDistribution)
async def get_dustbin_status_distribution(
    *,
    db: AsyncSession = Depends(get_db),
    city: str = Query("Mangalagiri-Tadepalli", description="The city to compute the distribution for."),
    area: str = Query(..., description="The area to compute the distribution for.", example="Rajarajeswari Nagar"),
    warning_threshold_percent: float = Query(50.0, ge=0, le=100, description="Fill level (%) at/above which a bin counts as Warning."),
    collection_threshold_percent: float = Query(80.0, ge=0, le=100, description="Fill level (%) at/above which a bin counts as Full — same threshold /analytics/overview uses for 'requires collection'."),
):
    """
    Bin status distribution for the donut-chart widget: Normal / Warning /
    Full (by current fill level) / Offline (hasn't reported in 2 hours) — see
    DustbinStatusDistribution for the exact classification order.
    """
    return await DustbinService.get_status_distribution(
        db, city, area, warning_threshold_percent, collection_threshold_percent
    )


VALID_TREND_VIEWS = {"daily", "weekly", "monthly"}


@router.get("/analytics/trend", response_model=DustbinTrend)
async def get_dustbin_trend(
    *,
    db: AsyncSession = Depends(get_db),
    city: str = Query("Mangalagiri-Tadepalli", description="The city to compute the trend for."),
    area: str = Query(..., description="The area to compute the trend for.", example="Rajarajeswari Nagar"),
    view: Optional[str] = Query(None, description="Requested view: 'daily', 'weekly', or 'monthly'"),
    days: Optional[int] = Query(None, description="Legacy parameter (1=daily, 7=weekly, 30=monthly)"),
):
    """
    Daily Average Fill Level % and Overflow Bins count trend for a
    city/area. Same request/response contract as
    /water-tanks/analytics/water-level-trend (view or legacy days in,
    {city, area, view, trend} out) — but unlike that endpoint, every view
    here returns one point per calendar day rather than hourly/2h buckets,
    since dustbin_daily_kpis (what this reads from) is daily-granularity
    already. See DustbinTrend.
    """
    view_mode = "daily"
    if view:
        view_mode = view.lower()
    elif days:
        if days <= 1:
            view_mode = "daily"
        elif days >= 30:
            view_mode = "monthly"
        else:
            view_mode = "weekly"

    if view_mode not in VALID_TREND_VIEWS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid view '{view_mode}'. Must be one of: {', '.join(sorted(VALID_TREND_VIEWS))}.",
        )

    return await DustbinService.get_trend(db, city, area, view_mode)


# --------------- WebSocket Dashboard ---------------

@router.websocket("/ws/dashboard/by-area")
async def websocket_dustbin_dashboard(
    websocket: WebSocket,
    token: str = Query(default=None)
):
    await websocket.accept()
    print(f"[Dustbin WS] Client connected: {websocket.client}")

    if not token:
        await websocket.close(code=4001, reason="Missing token")
        return
    user = await verify_access_token(token)
    if not user:
        await websocket.close(code=4001, reason="Invalid or expired token")
        return

    subscription_details = None
    last_sent_data_hash = ""
    disconnect_task = None

    try:
        # Step 1: Receive subscription — no DB needed
        while not subscription_details:
            try:
                initial_data = await websocket.receive_json()
                if all(key in initial_data for key in ["city", "area", "limit", "offset"]):
                    subscription_details = initial_data
                    print(f"[Dustbin WS] Subscription received: {initial_data}")
                else:
                    await websocket.send_json({"error": "Missing required fields: city, area, limit, offset."})
                    return
            except json.JSONDecodeError:
                await websocket.send_json({"error": "Invalid JSON format received."})
                return
            except WebSocketDisconnect:
                return

        # Step 2: Poll loop — fresh DB session per cycle, released before sleep.
        # A background receive() watches for the client's close frame so a
        # disconnect is noticed immediately instead of only being discovered
        # on the next failed send(), which otherwise leaves the task polling
        # the DB for an abandoned socket for up to one extra cycle.
        disconnect_task = asyncio.create_task(websocket.receive_text())

        while True:
            if disconnect_task.done():
                disconnect_task.result()  # re-raises WebSocketDisconnect if that's why it finished
                # Client sent unexpected text data; keep listening for the real disconnect.
                disconnect_task = asyncio.create_task(websocket.receive_text())

            try:
                async with contextlib.asynccontextmanager(get_db)() as db:
                    dashboard_data, total_count = await DustbinService.get_paginated_dashboard_data(
                        db,
                        subscription_details["city"],
                        subscription_details["area"],
                        subscription_details["limit"],
                        subscription_details["offset"],
                    )
                # DB connection released here, before the sleep

                serializable_data = []
                for item in (dashboard_data or []):
                    if hasattr(item, "model_dump"):
                        serializable_data.append(item.model_dump())
                    elif isinstance(item, dict):
                        serializable_data.append(item)
                    else:
                        serializable_data.append(DustbinDashboard.model_validate(item).model_dump())

                payload_str = json.dumps(
                    {"data": serializable_data, "total": total_count},
                    sort_keys=True,
                    default=json_serial_datetime
                )
                data_hash = hashlib.md5(payload_str.encode()).hexdigest()

                if data_hash != last_sent_data_hash:
                    await websocket.send_text(payload_str)
                    last_sent_data_hash = data_hash
                    print(f"[Dustbin WS] Sent update — {len(serializable_data)} bins, total={total_count}")

            except WebSocketDisconnect:
                raise
            except Exception as e:
                print(f"[Dustbin WS] Poll error: {e}")

            done, _ = await asyncio.wait({disconnect_task}, timeout=3)
            if disconnect_task in done:
                disconnect_task.result()

    except WebSocketDisconnect as e:
        print(f"[Dustbin WS] Client disconnected: {e.code}")
    except Exception as e:
        print(f"[Dustbin WS] Unexpected error: {e}")
        traceback.print_exc()
        with contextlib.suppress(Exception):
            await websocket.close(code=status.WS_1011_INTERNAL_ERROR)
    finally:
        if disconnect_task is not None and not disconnect_task.done():
            disconnect_task.cancel()
            with contextlib.suppress(Exception):
                await disconnect_task


# --------------- HTTP Dashboard Endpoints ---------------

@router.get(
    "/dashboard/by-area",
    response_model=Dict[str, Union[List[DustbinDashboard], int]],
    response_model_exclude_none=True
)
async def get_dustbins_dashboard_by_area(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    city: str = Query(..., example="Mangalagiri-Tadepalli"),
    area: str = Query(..., example="Rajarajeswari Nagar"),
    limit: int = Query(8, description="The maximum number of items to return per page."),
    offset: int = Query(0, description="The number of items to skip for pagination.")
):
    dashboards, total = await DustbinService.get_paginated_dashboard_data(db, city, area, limit, offset)
    return {"data": dashboards, "total": total}


@router.get("/dashboard/{device_id}", response_model=DustbinDashboard, response_model_exclude_none=True)
async def get_dustbin_dashboard(*, db: AsyncSession = Depends(get_db), device_id: str):
    dashboard_data = await DustbinService.get_dashboard_data(db, device_id)
    if not dashboard_data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Dashboard data could not be generated for '{device_id}'. Device not found."
        )
    return dashboard_data


# --------------- CRUD Endpoints ---------------

@router.post("/", response_model=DustbinRead, status_code=status.HTTP_201_CREATED)
async def create_dustbin(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    dustbin_in: DustbinCreate
):
    """
    Create a new smart dustbin, register the device on the LORIOT Network Server
    via OTAA, and assign the corresponding channel plan in one flow.
    """
    db_dustbin = await db.get(Dustbin, dustbin_in.device_id)
    if db_dustbin:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Dustbin with device_id '{dustbin_in.device_id}' already exists."
        )

    await MqttService.register_device_with_channel(dustbin_in)

    # Exclude LORIOT-only fields before writing to PostgreSQL
    dustbin_data = dustbin_in.model_dump(exclude={"devEUI", "appEUI", "appKey", "deviceTemplateId"})
    db_dustbin = Dustbin.model_validate(dustbin_data)

    db.add(db_dustbin)
    await db.commit()
    await db.refresh(db_dustbin)

    return db_dustbin


@router.patch("/{device_id}", response_model=Message)
async def update_dustbin(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    device_id: str,
    dustbin_in: DustbinUpdate
):
    db_dustbin = await db.get(Dustbin, device_id)
    if not db_dustbin:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Dustbin not found")

    update_data = dustbin_in.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(db_dustbin, key, value)

    db.add(db_dustbin)
    await db.commit()

    return {"message": f"Dustbin '{device_id}' updated successfully."}


@router.delete("/{device_id}", response_model=Message)
async def delete_dustbin(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    device_id: str
):
    db_dustbin = await db.get(Dustbin, device_id)
    if not db_dustbin:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Dustbin not found")
    
    await MqttService.delete_device(device_id)

    await db.delete(db_dustbin)
    await db.commit()

    return {"message": f"Dustbin '{device_id}' deleted successfully."}




@router.post("/{device_id}/channel-plan", response_model=Message)
async def update_dustbin_channel_plan(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    device_id: str,
    device_template_id: int = Query(..., description="LORIOT device template ID to resolve the new channel plan."),
):
    """
    Update the LoRaWAN channel plan for an existing dustbin device on LORIOT.
    """
    db_dustbin = await db.get(Dustbin, device_id)
    if not db_dustbin:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Dustbin not found in database.")

    await MqttService.update_channel_plan(device_id, device_template_id)
    return {"message": f"Channel plan updated successfully for {device_id}."}


@router.post("/{device_id}/downlink", response_model=Message)
async def enqueue_downlink(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    device_id: str,
    payload: DownlinkPayload
):
    """
    Publish a downlink command to a specific dustbin device via MQTT broker.
    """
    db_dustbin = await db.get(Dustbin, device_id)
    if not db_dustbin:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Dustbin not found in database.")

    await MqttService.send_downlink(
        dev_eui=device_id,
        port=payload.port,
        priority=payload.priority,
        confirmed=payload.confirmed,
        data=payload.data
    )
    return {"message": f"Downlink published via MQTT for {device_id}."}