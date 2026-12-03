import traceback
from typing import Dict, List

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

# Local application imports
from db.session import get_db
from models.dustbins import Dustbin
from models.drainages import Drainage
from models.water_tanks import WaterTank
from influx_repos.dustbins import DustbinInfluxRepo
from influx_repos.drainages import DrainageInfluxRepo
from influx_repos.water_tanks import WaterTankInfluxRepo
from services.mapbox_routing import get_optimized_route

router = APIRouter()


class LocationCoord(BaseModel):
    latitude: float
    longitude: float

class OptimizedStop(BaseModel):
    device_id: str
    title: str
    location: LocationCoord
    percentage: float

class AreaRouteResult(BaseModel):
    vehicle_start: LocationCoord
    Vehicle: List[OptimizedStop]
    street_path: List[List[float]] = Field(..., description="List of [lat, lon] coordinates representing the street path.")
    distance_meters: float = Field(0.0, description="Total route distance in meters, from Mapbox.")
    duration_seconds: float = Field(0.0, description="Total route duration in seconds, from Mapbox.")

class RouteOptimizationRequest(BaseModel):
    city: str = Field(..., example="Mangalagiri-Tadepalli")
    city_full_name: str = Field(
        ..., example="Mangalagiri-Tadepalli, Andhra Pradesh, India",
        description="Kept for backward compatibility with the frontend payload; no longer used for routing (Mapbox needs no city-level graph)."
    )
    area: str = Field(..., example="Rajarajeswari Nagar", description="The specific area to generate the route for.")
    device_type: str = Field(..., example="dustbins", description="Must be 'dustbins', 'water_tanks', or 'drainage'")
    threshold: float = Field(
        ...,
        example=80.0,
        description="Threshold percentage for this area. (Bins/Drainage >= threshold, Water Tanks <= threshold)"
    )
    driver_location: LocationCoord = Field(
        ...,
        example={"latitude": 16.4456, "longitude": 80.5852},
        description="Starting coordinates for the vehicle."
    )

class RouteOptimizationResponse(BaseModel):
    routes: Dict[str, AreaRouteResult]


@router.post("/route", response_model=RouteOptimizationResponse)
async def generate_optimized_route(
    request: RouteOptimizationRequest,
    db: AsyncSession = Depends(get_db)
):
    """
    Generates an optimized route map for vehicles based on real-time sensor levels
    from InfluxDB and spatial data from PostgreSQL. Uses the Mapbox Optimization/
    Directions API to order the stops and compute the street-level path.
    """

    # --- Step 1: Initialize Database Models & Repositories based on Domain ---
    if request.device_type == "dustbins":
        model_cls = Dustbin
        influx_repo = DustbinInfluxRepo
        height_field = "bin_height"
    elif request.device_type == "drainage":
        model_cls = Drainage
        influx_repo = DrainageInfluxRepo
        height_field = "drain_height"
    elif request.device_type == "water_tanks":
        model_cls = WaterTank
        influx_repo = WaterTankInfluxRepo
        height_field = "tank_height"
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid device_type '{request.device_type}'"
        )

    # --- Step 2: Fetch Base Devices from PostgreSQL (Strictly filtered by City AND Area) ---
    stmt = select(model_cls).where(model_cls.city == request.city).where(model_cls.area == request.area)

    db_devices = (await db.execute(stmt)).scalars().all()
    if not db_devices:
        return {"routes": {}}

    device_map = {device.device_id: device for device in db_devices}
    device_ids = list(device_map.keys())

    # --- Step 3: Fetch Real-Time Fill/Level Measurements from InfluxDB ---
    latest_readings = await influx_repo.get_latest_readings_bulk(device_ids)

    # --- Step 4: Evaluate Thresholds & Populate Targets ---
    targets = []

    for device_id, device in device_map.items():
        reading = latest_readings.get(device_id, {})
        distance_cm = reading.get("distance_cm")

        if distance_cm is None:
            continue # Skip devices lacking real-time telemetry

        total_height = getattr(device, height_field, None)
        if not total_height or total_height <= 0:
            continue

        # Calculate level percentage
        level_pct = max(0.0, min(100.0, ((total_height - distance_cm) / total_height) * 100))

        # Domain Logic Context:
        # Dustbins/Drainage need a vehicle when they are full (>= threshold).
        # Water Tanks need a vehicle to refill them when they are empty (<= threshold).
        needs_vehicle = False
        if request.device_type in ["dustbins", "drainage"]:
            if level_pct >= request.threshold:
                needs_vehicle = True
        elif request.device_type == "water_tanks":
            if level_pct <= request.threshold:
                needs_vehicle = True

        if needs_vehicle:
            targets.append({
                "device_id": device.device_id,
                "title": device.title or device.device_id,
                "location": device.location,
                "percentage": round(level_pct, 2)
            })

    if not targets:
        return {"routes": {}} # No devices triggered alerts

    # --- Step 5: Order the stops and fetch the street route from Mapbox ---
    try:
        area_result = await get_optimized_route(request.driver_location, targets)
    except Exception as e:
        print(f"[Routing] ERROR computing path for area '{request.area}': {e}")
        traceback.print_exc()
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Route calculation via Mapbox failed: {str(e)}"
        )

    return {"routes": {request.area: area_result}}
