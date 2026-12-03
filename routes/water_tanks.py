# routes/water_tanks.py

from fastapi import APIRouter, Depends, HTTPException, status, Query, Response, WebSocket, WebSocketDisconnect
from sqlalchemy.ext.asyncio import AsyncSession
from typing import List, Optional, Dict, Union
from datetime import UTC, date, datetime
import contextlib
import json
import asyncio
import hashlib
import traceback

# Local application imports
from db.session import get_db, get_wg01_repository
from auth.security import verify_access_token, get_current_user, AuthenticatedUser, require_role
from models.users import User
from models.water_tanks import WaterTank
from schemas.water_tanks import (
    WaterTankCreate, WaterTankRead, WaterTankUpdate, WaterTankDashboard, Message, DownlinkPayload,
    WaterTankOverviewAnalytics, WaterLevelTrendResponse, WaterStorageAnalytics, WaterStorageDistribution,
    KpisResponse, TankSummarySchema, WardSummarySchema, WardHourlySchema,
)
from services.water_tanks import WaterTankService
from services.wg01_repository import WG01Repository
from services.mqtt_service import MqttService
from core.config import settings, Settings, get_settings

router = APIRouter()
# New API for Overall

# --- Custom JSON Encoder to handle datetime objects and Pydantic objects ---
def json_serial_datetime(obj):
    if isinstance(obj, datetime): return obj.isoformat()
    if hasattr(obj, 'model_dump'): return obj.model_dump()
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


# --------------- Dashboard Endpoints ---------------

@router.get("/cities", response_model=List[str])
async def get_all_water_tank_cities(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Returns the distinct city list available in the water tank table.
    This is used by the frontend to populate the city filter dropdown.
    """
    return await WaterTankService.get_all_cities(db)


@router.get("/areas", response_model=List[str])
async def get_water_tank_areas_by_city(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    city: str = Query(..., description="The city to fetch areas for.", example="Mangalagiri-Tadepalli"),
):
    """
    Returns the distinct area list for the given city in the water tank table.
    This is used by the frontend to populate the area filter dropdown.
    """
    return await WaterTankService.get_areas_by_city(db, city)


@router.get("/analytics/overview", response_model=WaterTankOverviewAnalytics)
async def get_water_tank_overview_analytics(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    city: str = Query("Mangalagiri-Tadepalli", description="The city to compute analytics for."),
    low_water_threshold_percent: float = Query(20.0, ge=0, le=100, description="Fill level (%) below which a tank counts as low."),
    critical_water_threshold_percent: float = Query(5.0, ge=0, le=100, description="Fill level (%) below which a tank counts as critical."),
):
    """
    City-wide summary for the water tanks dashboard: total tanks, low-water
    and critical-water tank counts, and online device count (devices that
    reported within the last 2 hours).
    """
    return await WaterTankService.get_overview_analytics(
        db, city, low_water_threshold_percent, critical_water_threshold_percent
    )


VALID_TREND_VIEWS = {"daily", "weekly", "monthly"}


@router.get("/analytics/water-level-trend", response_model=WaterLevelTrendResponse)
async def get_water_level_trend(
    *,
    db: AsyncSession = Depends(get_db),
    city: str = Query("Mangalagiri-Tadepalli", description="The city to compute the trend for."),
    area: str = Query(..., description="The area to compute the trend for.", example="Rajarajeswari Nagar"),
    view: Optional[str] = Query(None, description="Requested view: 'daily', 'weekly', or 'monthly'"),
    days: Optional[int] = Query(None, description="Legacy parameter (1=daily, 7=weekly, 30=monthly)"),
):
    """
    Dynamic water level trend that supports precise time-series bucketing.
    - Daily: Hourly raw data points.
    - Weekly: 2-Hour interval smoothed data points.
    - Monthly: Daily aggregated metrics including true Min, Max, and Average.
    """
    # Map legacy 'days' integer to our new 'view' system so the frontend doesn't break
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

    return await WaterTankService.get_water_level_trend(db, city, area, view_mode)


@router.get("/analytics/storage", response_model=WaterStorageAnalytics)
async def get_water_storage_analytics(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    city: str = Query("Mangalagiri-Tadepalli", description="The city to compute storage analytics for."),
):
    """
    City-wide storage summary: total capacity vs. current storage (liters),
    plus today's and yesterday's consumption for a day-over-day comparison.
    """
    return await WaterTankService.get_storage_analytics(db, city)


@router.get("/analytics/storage-distribution", response_model=WaterStorageDistribution)
async def get_water_storage_distribution(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    city: str = Query("Mangalagiri-Tadepalli", description="The city to compute the storage distribution for."),
    area: Optional[str] = Query(None, description="Optional area to scope the distribution to. Omit for city-wide."),
):
    """
    Water storage distribution based on fill levels — city-wide, or scoped
    to a single area if provided. Categories: Low (0-25%), Medium (26-50%),
    Normal (51-75%), High (76-100%). Useful for histogram or bar chart
    visualizations.
    """
    return await WaterTankService.get_water_storage_distribution(db, city, area)

@router.websocket("/ws/dashboard/by-area")
async def websocket_dashboard_by_area(
    websocket: WebSocket,
    token: str = Query(default=None)
):
    
    await websocket.accept()
    print(f"[WaterTank WS] Client connected: {websocket.client}")

    # Auth check — before anything else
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
                    print(f"[WaterTank WS] Subscription received: {initial_data}")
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
                    bulk_dashboard_data, total_count = await WaterTankService.get_paginated_dashboard_data(
                        db,
                        subscription_details["city"],
                        subscription_details["area"],
                        subscription_details["limit"],
                        subscription_details["offset"],
                    )
                # DB connection released here, before the sleep

                serializable_data = []
                for item in (bulk_dashboard_data or []):
                    if hasattr(item, "model_dump"):
                        serializable_data.append(item.model_dump())
                    elif isinstance(item, dict):
                        serializable_data.append(item)
                    else:
                        serializable_data.append(WaterTankDashboard.model_validate(item).model_dump())

                payload_str = json.dumps(
                    {"data": serializable_data, "total": total_count},
                    sort_keys=True,
                    default=json_serial_datetime
                )
                data_hash = hashlib.md5(payload_str.encode()).hexdigest()

                if data_hash != last_sent_data_hash:
                    await websocket.send_text(payload_str)
                    last_sent_data_hash = data_hash
                    print(f"[WaterTank WS] Sent update — {len(serializable_data)} tanks, total={total_count}")

            except WebSocketDisconnect:
                raise
            except Exception as e:
                print(f"[WaterTank WS] Poll error: {e}")

            done, _ = await asyncio.wait({disconnect_task}, timeout=3)
            if disconnect_task in done:
                disconnect_task.result()

    except WebSocketDisconnect as e:
        print(f"[WaterTank WS] Client disconnected: {e.code}")
    except Exception as e:
        print(f"[WaterTank WS] Unexpected error: {e}")
        traceback.print_exc()
        with contextlib.suppress(Exception):
            await websocket.close(code=status.WS_1011_INTERNAL_ERROR)
    finally:
        if disconnect_task is not None and not disconnect_task.done():
            disconnect_task.cancel()
            with contextlib.suppress(Exception):
                await disconnect_task


@router.get("/dashboard/by-area", response_model=Dict[str, Union[List[WaterTankDashboard], int]])
async def get_tanks_dashboard_by_area(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    city: str = Query(..., description="The city to filter by.", example="Mangalagiri-Tadepalli"),
    area: str = Query(..., description="The area within the city to filter by.", example="Rajarajeswari Nagar"),
    limit: int = Query(8, description="The maximum number of tanks to return."), 
    offset: int = Query(0, description="The number of items to skip (for pagination).") 
):
    bulk_dashboard_data, total_count = await WaterTankService.get_paginated_dashboard_data(
        db, city, area, limit, offset
    )
    return {"data": bulk_dashboard_data, "total": total_count}


@router.get("/dashboard/{device_id}", response_model=WaterTankDashboard)
async def get_tank_dashboard(*, db: AsyncSession = Depends(get_db), device_id: str):
    dashboard_data = await WaterTankService.get_dashboard_data(db, device_id)
    if not dashboard_data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Device '{device_id}' not found."
        )
    return dashboard_data


# --------------- CRUD Endpoints ---------------

@router.post("/", response_model=WaterTankRead, status_code=status.HTTP_201_CREATED)
async def create_water_tank(
    *, 
    db: AsyncSession = Depends(get_db), 
    current_user: User = Depends(get_current_user),
    tank_in: WaterTankCreate
):
    """
    Create a new water tank, register the device on the LORIOT Network Server via OTAA,
    and seamlessly assign the corresponding channel plan in one flow.
    """
    db_tank = await db.get(WaterTank, tank_in.device_id)
    if db_tank:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Water tank with device_id '{tank_in.device_id}' already exists."
        )

    await MqttService.register_device_with_channel(tank_in)
    
    # 4. Save to PostgreSQL Database
    # Exclude loriot specific fields as they only belong to Loriot, not our local PostgreSQL DB
    tank_data = tank_in.model_dump(exclude={"devEUI", "appEUI", "appKey", "deviceTemplateId"})
    db_tank = WaterTank.model_validate(tank_data)
    
    db.add(db_tank)
    await db.commit()
    await db.refresh(db_tank)
    
    return db_tank


@router.patch("/{device_id}", response_model=Message)
async def update_water_tank(
    *, 
    db: AsyncSession = Depends(get_db), 
    current_user: User = Depends(get_current_user),
    device_id: str, 
    tank_in: WaterTankUpdate
):
    db_tank = await db.get(WaterTank, device_id)
    if not db_tank:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Water tank not found")
    
    update_data = tank_in.model_dump(exclude_unset=True)
    
    for key, value in update_data.items():
        setattr(db_tank, key, value)
    
    db.add(db_tank)
    await db.commit()
    
    return {"message": f"Water tank '{device_id}' updated successfully."}


@router.delete("/{device_id}", response_model=Message)
async def delete_water_tank(
    *, 
    db: AsyncSession = Depends(get_db), 
    current_user: User = Depends(get_current_user),
    device_id: str
):
    """
    Delete a water tank and return a success message.
    """
    db_tank = await db.get(WaterTank, device_id)
    if not db_tank:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Water tank not found")

    await MqttService.delete_device(device_id)
    
    await db.delete(db_tank)
    await db.commit()
    
    return {"message": f"Water tank '{device_id}' deleted successfully."}




@router.post("/{device_id}/channel-plan", response_model=Message)
async def update_water_tank_channel_plan(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    device_id: str,
    device_template_id: int = Query(..., description="LORIOT device template ID to resolve the new channel plan."),
):
    """
    Update the LoRaWAN channel plan for an existing water tank device on LORIOT.
    """
    db_tank = await db.get(WaterTank, device_id)
    if not db_tank:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Water tank not found in database.")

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
    Publish a downlink command to a specific water tank device via MQTT broker.
    """
    db_tank = await db.get(WaterTank, device_id)
    if not db_tank:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Water tank not found in database.")
    
    await MqttService.send_downlink(
        dev_eui=device_id,
        port=payload.port,
        priority=payload.priority,
        confirmed=payload.confirmed,
        data=payload.data
    )
    return {"message": f"Downlink published via MQTT for {device_id}."}


# ---------------------------------------------------------------------------
# WG-01 Service-Level Supply & Tank/Ward Endpoints (mounted at /wg01)
# ---------------------------------------------------------------------------
wg01_router = APIRouter(tags=["Water Supply Service Level (WG-01)"])


@wg01_router.get("/kpis", response_model=KpisResponse)
def get_wg01_city_kpis(
    response: Response,
    date_param: date | None = Query(default=None, alias="date"),
    _user: AuthenticatedUser = Depends(require_role("viewer")),
    repo: WG01Repository = Depends(get_wg01_repository),
    cfg: Settings = Depends(get_settings),
) -> KpisResponse:
    response.headers["Cache-Control"] = "max-age=30"
    res = repo.get_kpis(date_param, cfg.wg01_asof_mode, datetime.now(UTC))
    if res is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "no_data",
                "message": "No daily KPI data available for the requested date",
            },
        )
    return res


@wg01_router.get("/tanks", response_model=list[TankSummarySchema])
def list_wg01_tanks(
    response: Response,
    _user: AuthenticatedUser = Depends(require_role("viewer")),
    repo: WG01Repository = Depends(get_wg01_repository),
    cfg: Settings = Depends(get_settings),
) -> list[TankSummarySchema]:
    response.headers["Cache-Control"] = "max-age=30"
    return repo.list_tanks(cfg.wg01_asof_mode, datetime.now(UTC))


@wg01_router.get("/wards", response_model=list[WardSummarySchema])
def list_wg01_wards(
    response: Response,
    _user: AuthenticatedUser = Depends(require_role("viewer")),
    repo: WG01Repository = Depends(get_wg01_repository),
) -> list[WardSummarySchema]:
    response.headers["Cache-Control"] = "max-age=30"
    return repo.list_wards()


@wg01_router.get("/wards/{ward_no}/hourly", response_model=list[WardHourlySchema])
def get_wg01_ward_hourly(
    response: Response,
    ward_no: int,
    date_param: date = Query(..., alias="date"),
    _user: AuthenticatedUser = Depends(require_role("viewer")),
    repo: WG01Repository = Depends(get_wg01_repository),
) -> list[WardHourlySchema]:
    response.headers["Cache-Control"] = "max-age=30"
    return repo.get_ward_hourly(ward_no, date_param)
