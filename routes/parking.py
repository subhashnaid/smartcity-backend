# routes/parking.py

from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy.ext.asyncio import AsyncSession
from typing import List, Optional
from datetime import date

# Local application imports
from db.session import get_db
# 1. Imported the new get_shared_user for our specific shared APIs
from auth.security import get_current_user, get_shared_user
from models.users import User
from models.parking import ParkingSlot
from schemas.parking import *
from services.parking import ParkingSlotService
from services.mqtt_service import MqttService
from core.config import settings

router = APIRouter()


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


@router.get("/analytics/overview", response_model=ParkingOverviewAnalytics)
async def get_parking_overview_analytics(
    *,
    db: AsyncSession = Depends(get_db),
    city: str = Query("Mangalagiri-Tadepalli", description="The city to compute analytics for."),
    turnover_window_days: int = Query(7, ge=1, le=60, description="Trailing window (days) to compute turnover rate over."),
):
    """
    City-wide summary for the parking dashboard: total zones/slots,
    available/occupied slot counts, average occupancy rate, and turnover
    rate (see ParkingOverviewAnalytics for the exact definitions).
    """
    return await ParkingSlotService.get_overview_analytics(db, city, turnover_window_days)


VALID_TREND_VIEWS = {"daily", "weekly", "monthly"}


@router.get("/analytics/trend", response_model=ParkingTrend)
async def get_parking_trend(
    *,
    db: AsyncSession = Depends(get_db),
    city: str = Query("Mangalagiri-Tadepalli", description="The city to compute the trend for."),
    area: Optional[str] = Query(None, description="Optional area to narrow the trend to. Omit for a city-wide trend across all areas.", example="Rajarajeswari Nagar"),
    view: Optional[str] = Query(None, description="Requested view: 'daily', 'weekly', or 'monthly'"),
    days: Optional[int] = Query(None, description="Legacy parameter (1=daily, 7=weekly, 30=monthly)"),
):
    """
    Daily average occupancy % trend for a city (optionally narrowed to one
    area). Same request/response contract as /drainages/analytics/trend
    and /dustbins/analytics/trend (view or legacy days in,
    {city, area, view, trend} out) — every view here returns one point per
    calendar day. See ParkingTrend.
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

    return await ParkingSlotService.get_trend(db, city, area, view_mode)


@router.get("/analytics/availability-distribution", response_model=ParkingAvailabilityDistribution)
async def get_parking_availability_distribution(
    *,
    db: AsyncSession = Depends(get_db),
    city: str = Query("Mangalagiri-Tadepalli", description="The city to compute the distribution for."),
    area: Optional[str] = Query(None, description="Optional area to narrow the distribution to. Omit for a city-wide distribution across all areas.", example="Rajarajeswari Nagar"),
):
    """
    Zones bucketed by their current availability rate — >50% / 25-50% /
    <25% / 0% — for the "Parking Availability Distribution" donut widget.
    See ParkingAvailabilityDistribution for the exact classification.
    """
    return await ParkingSlotService.get_availability_distribution(db, city, area)


@router.get("/analytics/average-occupancy", response_model=ParkingAverageOccupancy)
async def get_parking_average_occupancy(
    *,
    db: AsyncSession = Depends(get_db),
    city: str = Query("Mangalagiri-Tadepalli", description="The city to compute average occupancy for."),
    area: Optional[str] = Query(None, description="Optional area to narrow the average to. Omit for a city-wide average across all areas.", example="Rajarajeswari Nagar"),
):
    """
    Mean of each zone's own occupancy rate (sum of per-zone occupancy
    rates / number of zones) for the "Average Occupancy" gauge widget. See
    ParkingAverageOccupancy for how this differs from analytics/overview's
    slot-weighted figure.
    """
    return await ParkingSlotService.get_average_occupancy(db, city, area)


@router.get("/dashboard/by-area", response_model=List[ParkingZoneDashboard])
async def get_parking_dashboard_by_area(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user), # Management Only
    city: str = Query(..., description="The city to filter by.", example="Mangalagiri-Tadepalli"),
    area: str = Query(..., description="The parking facility or area to filter by.", example="Rajarajeswari Nagar")
):
    """
    Retrieves a high-level overview with aggregated KPIs for each zone
    within a specific city and area.
    """
    return await ParkingSlotService.get_zone_dashboard_data(db, city, area)

@router.get("/dashboard/by-zone", response_model=List[ParkingSlotDashboard])
async def get_parking_dashboard_by_zone(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_shared_user), # 2. SHARED RBAC APPLIED
    city: str = Query(..., description="The city of the parking facility.", example="Mangalagiri-Tadepalli"),
    area: str = Query(..., description="The name of the parking facility.", example="Rajarajeswari Nagar"),
    zone: str = Query(..., description="The specific zone to get details for.", example="Zone 1")
):
    """
    Retrieves the detailed dashboard of every single parking slot device
    within a specific zone.
    """
    return await ParkingSlotService.get_zone_detail_data(db, city, area, zone)


@router.get("/dashboard/{device_id}", response_model=ParkingSlotDashboard)
async def get_parking_slot_dashboard(*, db: AsyncSession = Depends(get_db), device_id: str):
    """
    Full dashboard payload for a single parking slot device — device info,
    latest raw reading, and computed KPIs. Same endpoint shape as
    /dashboard/{device_id} on water_tanks, dustbins, and drainages.
    """
    dashboard_data = await ParkingSlotService.get_dashboard_data(db, device_id)
    if not dashboard_data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Parking slot '{device_id}' not found."
        )
    return dashboard_data


# --------------- Filter Lookup Endpoints ---------------
# Power the Create/Edit dialog's cascading City -> Area -> Zone pickers.
# Zone is not a stored entity — it's a free-text value shared by slot rows,
# so "existing zones for this area" is just the distinct zone list; typing
# a new name there and creating a slot with it is how a zone gets created.

@router.get("/cities", response_model=List[str])
async def get_all_parking_cities(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_shared_user), # 3. SHARED RBAC APPLIED
):
    """
    Returns the distinct city list available in the parking slots table.
    """
    return await ParkingSlotService.get_all_cities(db)


@router.get("/areas", response_model=List[str])
async def get_parking_areas_by_city(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_shared_user), # 4. SHARED RBAC APPLIED
    city: str = Query(..., description="The city to fetch areas for.", example="Mangalagiri-Tadepalli"),
):
    """
    Returns the distinct area list for the given city in the parking slots table.
    """
    return await ParkingSlotService.get_areas_by_city(db, city)


@router.get("/zones", response_model=List[str])
async def get_parking_zones_by_area(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_shared_user), # 5. SHARED RBAC APPLIED
    city: str = Query(..., description="The city to fetch zones for.", example="Mangalagiri-Tadepalli"),
    area: str = Query(..., description="The area to fetch zones for.", example="Rajarajeswari Nagar"),
):
    """
    Returns the distinct zone list for the given city/area, so the frontend
    can offer existing zones or let the user enter a new one.
    """
    return await ParkingSlotService.get_zones_by_area(db, city, area)

@router.get("/zones/locations", response_model=List[ZoneLocation])
async def get_parking_zones_locations_by_area(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_shared_user), # 6. SHARED RBAC APPLIED
    city: str = Query(..., description="The city to fetch zones for.", example="Mangalagiri-Tadepalli"),
    area: str = Query(..., description="The area to fetch zones for.", example="Rajarajeswari Nagar"),
):
    """
    Returns the distinct zone list for the given city/area along with their 
    calculated latitude and longitude for mapping on the live dashboard.
    """
    return await ParkingSlotService.get_zones_locations_by_area(db, city, area)


@router.delete("/zones", response_model=Message)
async def delete_parking_zone(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user), # Management Only (Safe)
    city: str = Query(..., example="Mangalagiri-Tadepalli"),
    area: str = Query(..., example="Rajarajeswari Nagar"),
    zone: str = Query(..., example="Zone 1"),
):
    """
    Deletes every parking slot device belonging to the given zone
    (used by the "delete zone card" action in the UI).
    """
    deleted_device_ids = await ParkingSlotService.delete_zone(db, city, area, zone)
    if not deleted_device_ids:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No parking slots found for zone '{zone}' in {area}, {city}."
        )

    for device_id in deleted_device_ids:
        await MqttService.delete_device(device_id)

    return {"message": f"Deleted {len(deleted_device_ids)} parking slot(s) from zone '{zone}'."}


# --------------- Booking Endpoints ---------------

@router.get("/zones/availability", response_model=ZoneAvailability)
async def get_parking_zone_availability(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_shared_user), # 7. SHARED RBAC APPLIED
    city: str = Query(..., example="Mangalagiri-Tadepalli"),
    area: str = Query(..., example="Rajarajeswari Nagar"),
    zone: str = Query(..., example="Zone 1"),
    booking_date: Optional[date] = Query(default=None, description="Defaults to today if omitted."),
):
    """
    Lists every slot device in a zone with its bookings for the given date,
    classified green/orange/red (free all day / partially booked / fully
    booked). Powers the booking dialog's slot picker.
    """
    return await ParkingSlotService.get_zone_availability(db, city, area, zone, booking_date or date.today())


@router.get("/zones/bookings", response_model=List[BookingRead])
async def get_parking_zone_bookings(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_shared_user), # 8. SHARED RBAC APPLIED
    city: str = Query(..., example="Mangalagiri-Tadepalli"),
    area: str = Query(..., example="Rajarajeswari Nagar"),
    zone: str = Query(..., example="Zone 1"),
):
    """
    Lists bookings for a given zone, most recent first.
    """
    return await ParkingSlotService.get_zone_bookings(db, city, area, zone)


@router.post("/{device_id}/book", response_model=BookingRead, status_code=status.HTTP_201_CREATED)
async def book_parking_slot(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user), # Management Override Booking
    device_id: str,
    booking_in: BookingCreate
):
    """
    Reserves the given slot device for the requested date/time window. Sets
    its booking_status to "booked" until the window passes (reverted
    automatically by a background job).
    """
    return await ParkingSlotService.create_booking(db, device_id, booking_in)


# --------------- CRUD Endpoints (individual slot devices) ---------------

@router.post("/", response_model=ParkingSlotRead, status_code=status.HTTP_201_CREATED)
async def create_parking_slot(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user), # Management Only
    slot_in: ParkingSlotCreate
):
    """
    Register a new smart parking slot sensor, register the device on the
    LORIOT Network Server via OTAA, and assign the corresponding channel
    plan in one flow. If `zone` doesn't match any existing zone in this
    city/area, it's created implicitly.
    """
    db_slot = await db.get(ParkingSlot, slot_in.device_id)
    if db_slot:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Parking slot with device_id '{slot_in.device_id}' already exists."
        )

    await MqttService.register_device_with_channel(slot_in)

    # Exclude LORIOT-only fields before writing to PostgreSQL
    slot_data = slot_in.model_dump(exclude={"devEUI", "appEUI", "appKey", "deviceTemplateId"})
    db_slot = ParkingSlot.model_validate(slot_data)

    db.add(db_slot)
    await db.commit()
    await db.refresh(db_slot)

    return db_slot


@router.patch("/{device_id}", response_model=Message)
async def update_parking_slot(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user), # Management Only
    device_id: str,
    slot_in: ParkingSlotUpdate
):
    """
    Update a smart parking slot's information and return a success message.
    """
    db_slot = await db.get(ParkingSlot, device_id)
    if not db_slot:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Parking slot not found")

    update_data = slot_in.model_dump(exclude_unset=True)

    for key, value in update_data.items():
        setattr(db_slot, key, value)

    db.add(db_slot)
    await db.commit()

    return {"message": f"Parking slot '{device_id}' updated successfully."}


@router.post("/{device_id}/channel-plan", response_model=Message)
async def update_parking_channel_plan(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user), # Management Only
    device_id: str,
    device_template_id: int = Query(..., description="LORIOT device template ID to resolve the new channel plan."),
):
    """
    Update the LoRaWAN channel plan for an existing parking slot device on LORIOT.
    """
    db_slot = await db.get(ParkingSlot, device_id)
    if not db_slot:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Parking slot not found in database.")

    await MqttService.update_channel_plan(device_id, device_template_id)
    return {"message": f"Channel plan updated successfully for {device_id}."}


@router.post("/{device_id}/downlink", response_model=Message)
async def enqueue_parking_downlink(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user), # Management Only
    device_id: str,
    payload: DownlinkPayload
):
    """
    Publish a downlink command to a specific parking slot device via MQTT broker.
    """
    db_slot = await db.get(ParkingSlot, device_id)
    if not db_slot:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Parking slot not found in database.")

    await MqttService.send_downlink(
        dev_eui=device_id,
        port=payload.port,
        priority=payload.priority,
        confirmed=payload.confirmed,
        data=payload.data
    )
    return {"message": f"Downlink published via MQTT for {device_id}."}


@router.delete("/{device_id}", response_model=Message)
async def delete_parking_slot(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user), # Management Only
    device_id: str
):
    """
    Delete a single smart parking slot and return a success message.
    """
    db_slot = await db.get(ParkingSlot, device_id)
    if not db_slot:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Parking slot not found")

    await MqttService.delete_device(device_id)

    await db.delete(db_slot)
    await db.commit()

    return {"message": f"Parking slot '{device_id}' deleted successfully."}