# routes/drainages.py

import asyncio
import json
import hashlib
import contextlib
import traceback
from datetime import datetime
from typing import List, Dict, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, status, Query, WebSocket, WebSocketDisconnect
from sqlalchemy.ext.asyncio import AsyncSession

# Local application imports
from db.session import get_db
from auth.security import verify_access_token, get_current_user
from models.users import User
from models.drainages import Drainage
from schemas.drainages import (
    DrainageCreate, DrainageRead, DrainageUpdate,
    DrainageDashboard, DownlinkPayload, Message, DrainageOverviewAnalytics,
    DrainageStatusDistribution, DrainageTrend,
    DrainInspectionCreate, DrainInspectionUpdate, DrainInspectionRead,
    DrainConditionAlertRead, DrainageMaintenancePriorityResponse,
)
from services.drainages import DrainageService, DrainConditionService
from services.mqtt_service import MqttService
from core.config import settings

router = APIRouter()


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
async def get_all_drainage_cities(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Returns the distinct city list available in the drainage table.
    """
    return await DrainageService.get_all_cities(db)


@router.get("/areas", response_model=List[str])
async def get_drainage_areas_by_city(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    city: str = Query(..., description="The city to fetch areas for.", example="Mangalagiri-Tadepalli"),
    include_all_wards: bool = Query(
        False,
        description="Include the complete municipal wards list for the selected city alongside active sensor areas.",
    ),
):
    """
    Returns the distinct area list for the given city in the drainage table,
    optionally enriched with all municipal wards for that city.
    """
    return await DrainageService.get_areas_by_city(db, city, include_all_wards=include_all_wards)


@router.get("/analytics/overview", response_model=DrainageOverviewAnalytics)
async def get_drainage_overview_analytics(
    *,
    db: AsyncSession = Depends(get_db),
    city: str = Query("Mangalagiri-Tadepalli", description="The city to compute analytics for."),
    warning_threshold_percent: float = Query(70.0, ge=0, le=100, description="Water level (%) at/above which a device counts as Warning."),
    critical_threshold_percent: float = Query(90.0, ge=0, le=100, description="Water level (%) at/above which a device counts as Critical."),
):
    """
    City-wide summary for the drainage dashboard: total/active/offline
    device counts (active = reported within the last 5 minutes), and
    Warning/Critical alert counts by water level (see
    DrainageOverviewAnalytics for the exact definitions).
    """
    return await DrainageService.get_overview_analytics(
        db, city, warning_threshold_percent, critical_threshold_percent
    )


@router.get("/analytics/status-distribution", response_model=DrainageStatusDistribution)
async def get_drainage_status_distribution(
    *,
    db: AsyncSession = Depends(get_db),
    city: str = Query("Mangalagiri-Tadepalli", description="The city to compute the distribution for."),
    area: str = Query(..., description="The area to compute the distribution for.", example="Rajarajeswari Nagar"),
    warning_threshold_percent: float = Query(70.0, ge=0, le=100, description="Water level (%) at/above which a device counts as Warning."),
    critical_threshold_percent: float = Query(90.0, ge=0, le=100, description="Water level (%) at/above which a device counts as Critical."),
):
    """
    Drain status distribution for the donut-chart widget: Normal / Warning /
    Critical (by current water level) / Blocked (is_blockage_detected) — see
    DrainageStatusDistribution for the exact classification order.
    """
    return await DrainageService.get_status_distribution(
        db, city, area, warning_threshold_percent, critical_threshold_percent
    )


VALID_TREND_VIEWS = {"daily", "weekly", "monthly"}


@router.get("/analytics/trend", response_model=DrainageTrend)
async def get_drainage_trend(
    *,
    db: AsyncSession = Depends(get_db),
    city: str = Query("Mangalagiri-Tadepalli", description="The city to compute the trend for."),
    area: str = Query(..., description="The area to compute the trend for.", example="Rajarajeswari Nagar"),
    view: Optional[str] = Query(None, description="Requested view: 'daily', 'weekly', or 'monthly'"),
    days: Optional[int] = Query(None, description="Legacy parameter (1=daily, 7=weekly, 30=monthly)"),
):
    """
    Daily average water level % trend for a city/area. Same request/
    response contract as /dustbins/analytics/trend and
    /water-tanks/analytics/water-level-trend (view or legacy days in,
    {city, area, view, trend} out) — every view here returns one point per
    calendar day, since drainage_daily_kpis (what this reads from) is
    daily-granularity already. See DrainageTrend.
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

    return await DrainageService.get_trend(db, city, area, view_mode)


# --------------- UF-03: Drain Condition, Inspections & Maintenance ---------------

@router.get("/condition/priorities", response_model=DrainageMaintenancePriorityResponse)
async def get_drain_condition_priorities(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    city: str = Query("Mangalagiri-Tadepalli", description="City to assess drain conditions for."),
    area: Optional[str] = Query(None, description="Optional ward/area filter. Omit or 'All Areas' for city-wide."),
):
    """
    UF-03: Returns drain condition classification (Normal / Warning / Critical),
    blockage assessment, latest silt/waste observations, and a maintenance
    priority queue sorted by risk score (0-100).
    """
    return await DrainConditionService.get_condition_assessments_and_priorities(db, city, area)


@router.get("/inspections", response_model=List[DrainInspectionRead])
async def list_drain_inspections(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    city: Optional[str] = Query(None),
    area: Optional[str] = Query(None),
    device_id: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
):
    """
    UF-03: Lists physical drain inspection records, silt/waste levels, and cleaning history.
    """
    return await DrainConditionService.list_inspections(db, city, area, device_id, limit)


@router.post("/{device_id}/inspections", response_model=DrainInspectionRead, status_code=status.HTTP_201_CREATED)
async def create_drain_inspection(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    device_id: str,
    payload: DrainInspectionCreate,
):
    """
    UF-03: Records a physical drain inspection (silt depth, solid-waste accumulation,
    blockage observation, cleaning status) and raises condition alerts if required.
    """
    drain = await db.get(Drainage, device_id)
    if not drain:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Drainage sensor '{device_id}' not found.")
    return await DrainConditionService.create_inspection(
        db, drain, payload, default_inspector=current_user.fullname or current_user.email
    )


@router.patch("/inspections/{inspection_id}", response_model=DrainInspectionRead)
async def update_drain_inspection_maintenance(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    inspection_id: str,
    payload: DrainInspectionUpdate,
):
    """
    UF-03: Updates maintenance status or records drain cleaning completion (auto-resolving blockage/silt alerts).
    """
    updated = await DrainConditionService.update_inspection_maintenance(
        db, inspection_id, payload, operator_name=current_user.fullname or current_user.email
    )
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Inspection record not found.")
    return updated


@router.get("/condition/alerts", response_model=List[DrainConditionAlertRead])
async def list_drain_condition_alerts(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    city: Optional[str] = Query(None),
    area: Optional[str] = Query(None),
    active_only: bool = Query(True),
):
    """
    UF-03: Lists generated drain condition & suspected blockage alerts.
    """
    return await DrainConditionService.list_condition_alerts(db, city, area, active_only)


@router.put("/condition/alerts/{alert_id}/acknowledge", response_model=DrainConditionAlertRead)
async def acknowledge_drain_condition_alert(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    alert_id: str,
):
    updated = await DrainConditionService.acknowledge_alert(
        db, alert_id, operator_name=current_user.fullname or current_user.email
    )
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Drain condition alert not found.")
    return updated


@router.put("/condition/alerts/{alert_id}/resolve", response_model=DrainConditionAlertRead)
async def resolve_drain_condition_alert(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    alert_id: str,
):
    updated = await DrainConditionService.resolve_alert(db, alert_id)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Drain condition alert not found.")
    return updated


# --------------- WebSocket Dashboard ---------------

@router.websocket("/ws/dashboard/by-area")
async def websocket_drainage_dashboard(
    websocket: WebSocket,
    token: str = Query(default=None)
):
    await websocket.accept()
    print(f"[Drainage WS] Client connected: {websocket.client}")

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
                    print(f"[Drainage WS] Subscription received: {initial_data}")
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
                    dashboards, total_count = await DrainageService.get_paginated_dashboard_data(
                        db,
                        subscription_details["city"],
                        subscription_details["area"],
                        subscription_details["limit"],
                        subscription_details["offset"],
                    )
                # DB connection released here, before the sleep

                serializable_data = []
                for item in (dashboards or []):
                    if hasattr(item, "model_dump"):
                        serializable_data.append(item.model_dump())
                    elif isinstance(item, dict):
                        serializable_data.append(item)
                    else:
                        serializable_data.append(DrainageDashboard.model_validate(item).model_dump())

                payload_str = json.dumps(
                    {"data": serializable_data, "total": total_count},
                    sort_keys=True,
                    default=json_serial_datetime
                )
                data_hash = hashlib.md5(payload_str.encode()).hexdigest()

                if data_hash != last_sent_data_hash:
                    await websocket.send_text(payload_str)
                    last_sent_data_hash = data_hash
                    print(f"[Drainage WS] Sent update — {len(serializable_data)} sensors, total={total_count}")

            except WebSocketDisconnect:
                raise
            except Exception as e:
                print(f"[Drainage WS] Poll error: {e}")

            done, _ = await asyncio.wait({disconnect_task}, timeout=3)
            if disconnect_task in done:
                disconnect_task.result()

    except WebSocketDisconnect as e:
        print(f"[Drainage WS] Client disconnected: {e.code}")
    except Exception as e:
        print(f"[Drainage WS] Unexpected error: {e}")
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
    response_model=Dict[str, Union[List[DrainageDashboard], int]],
    response_model_exclude_none=True
)
async def get_drainages_dashboard_by_area(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    city: str = Query(..., example="Mangalagiri-Tadepalli"),
    area: str = Query(..., example="Rajarajeswari Nagar"),
    limit: int = Query(8, description="The maximum number of sensors to return."),
    offset: int = Query(0, description="The number of items to skip for pagination.")
):
    dashboards, total = await DrainageService.get_paginated_dashboard_data(db, city, area, limit, offset)
    return {"data": dashboards, "total": total}


@router.get("/dashboard/{device_id}", response_model=DrainageDashboard, response_model_exclude_none=True)
async def get_drainage_dashboard(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    device_id: str
):
    dashboard_data = await DrainageService.get_dashboard_data(db, device_id)
    if not dashboard_data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Dashboard data could not be generated for '{device_id}'. Device not found."
        )
    return dashboard_data


# --------------- CRUD Endpoints ---------------

@router.post("/", response_model=DrainageRead, status_code=status.HTTP_201_CREATED)
async def create_drainage_sensor(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    drainage_in: DrainageCreate
):
    """
    Register a new smart drainage sensor, register on LORIOT via OTAA,
    and assign the channel plan in one flow.
    """
    db_drainage = await db.get(Drainage, drainage_in.device_id)
    if db_drainage:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Drainage sensor with device_id '{drainage_in.device_id}' already exists."
        )

    await MqttService.register_device_with_channel(drainage_in)

    # Exclude LORIOT-only fields before writing to PostgreSQL
    drainage_data = drainage_in.model_dump(exclude={"devEUI", "appEUI", "appKey", "deviceTemplateId"})
    db_drainage = Drainage.model_validate(drainage_data)

    db.add(db_drainage)
    await db.commit()
    await db.refresh(db_drainage)

    return db_drainage


@router.patch("/{device_id}", response_model=Message)
async def update_drainage_sensor(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    device_id: str,
    drainage_in: DrainageUpdate
):
    db_drainage = await db.get(Drainage, device_id)
    if not db_drainage:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Drainage sensor not found")

    update_data = drainage_in.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(db_drainage, key, value)

    db.add(db_drainage)
    await db.commit()

    return {"message": f"Drainage sensor '{device_id}' updated successfully."}


@router.delete("/{device_id}", response_model=Message)
async def delete_drainage_sensor(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    device_id: str
):
    db_drainage = await db.get(Drainage, device_id)
    if not db_drainage:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Drainage sensor not found")
    
    await MqttService.delete_device(device_id)

    await db.delete(db_drainage)
    await db.commit()

    return {"message": f"Drainage sensor '{device_id}' deleted successfully."}




@router.post("/{device_id}/channel-plan", response_model=Message)
async def update_drainage_channel_plan(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    device_id: str,
    device_template_id: int = Query(..., description="LORIOT device template ID to resolve the new channel plan."),
):
    """
    Update the LoRaWAN channel plan for an existing drainage sensor device on LORIOT.
    """
    db_drainage = await db.get(Drainage, device_id)
    if not db_drainage:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Drainage sensor not found in database.")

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
    Publish a downlink command to a specific drainage sensor device via MQTT broker.
    """
    db_drainage = await db.get(Drainage, device_id)
    if not db_drainage:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Drainage sensor not found in database.")

    await MqttService.send_downlink(
        dev_eui=device_id,
        port=payload.port,
        priority=payload.priority,
        confirmed=payload.confirmed,
        data=payload.data
    )
    return {"message": f"Downlink published via MQTT for {device_id}."}