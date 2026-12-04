# routes/devices.py — Unified IoT Device CRUD, Filters, Analytics & Field Inspections

from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from auth.security import get_current_user, get_shared_user
from db.session import get_db
from models.drainages import Drainage
from models.dustbins import Dustbin
from models.parking import ParkingSlot
from models.sewerages import SewerManhole
from models.users import User
from models.water_tanks import WaterTank
from schemas.drainages import (
    DrainInspectionCreate,
    DrainInspectionUpdate,
    DrainageCreate,
    DrainageUpdate,
)
from schemas.dustbins import DustbinCreate, DustbinUpdate
from schemas.parking import ParkingSlotCreate, ParkingSlotUpdate
from schemas.sewerages import (
    SewerInspectionCreate,
    SewerInspectionUpdate,
    SewerManholeCreate,
    SewerManholeUpdate,
)
from schemas.water_tanks import WaterTankCreate, WaterTankUpdate
from services.drainages import DrainConditionService, DrainageService
from services.dustbins import DustbinService
from services.mqtt_service import MqttService
from services.parking import ParkingSlotService
from services.sewerages import SewerageService
from services.water_tanks import WaterTankService

router = APIRouter()

DomainLiteral = Literal["water-tanks", "dustbins", "drainages", "sewerages", "parking"]
InspectionDomainLiteral = Literal["drainages", "sewerages"]
VALID_TREND_VIEWS = {"daily", "weekly", "monthly"}

DOMAIN_SPEC: Dict[str, Dict[str, Any]] = {
    "water-tanks": {
        "model": WaterTank,
        "create_schema": WaterTankCreate,
        "update_schema": WaterTankUpdate,
        "service": WaterTankService,
        "label": "Water tank",
        "supports_all_wards": False,
    },
    "dustbins": {
        "model": Dustbin,
        "create_schema": DustbinCreate,
        "update_schema": DustbinUpdate,
        "service": DustbinService,
        "label": "Dustbin",
        "supports_all_wards": False,
    },
    "drainages": {
        "model": Drainage,
        "create_schema": DrainageCreate,
        "update_schema": DrainageUpdate,
        "service": DrainageService,
        "label": "Drainage sensor",
        "supports_all_wards": True,
    },
    "sewerages": {
        "model": SewerManhole,
        "create_schema": SewerManholeCreate,
        "update_schema": SewerManholeUpdate,
        "service": SewerageService,
        "label": "Manhole",
        "supports_all_wards": True,
    },
    "parking": {
        "model": ParkingSlot,
        "create_schema": ParkingSlotCreate,
        "update_schema": ParkingSlotUpdate,
        "service": ParkingSlotService,
        "label": "Parking slot",
        "supports_all_wards": False,
    },
}


def _dump(item: Any) -> Any:
    return item.model_dump() if isinstance(item, BaseModel) else item


def _validate(schema_cls: type[BaseModel], payload: Dict[str, Any]) -> BaseModel:
    try:
        return schema_cls.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=exc.errors(),
        ) from exc


# --------------- Unified Device Filter Lookup ---------------


@router.get("/devices/{domain}/filters", tags=["Unified Devices"])
async def get_device_filters(
    domain: DomainLiteral,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_shared_user),
    city: Optional[str] = Query(None),
    area: Optional[str] = Query(None),
    include_all_wards: bool = Query(False),
):
    """Returns cascading city, area, and (for parking) zone options in one endpoint."""
    spec = DOMAIN_SPEC[domain]
    service = spec["service"]

    cities = await service.get_all_cities(db)
    areas = []
    if city:
        if spec["supports_all_wards"]:
            areas = await service.get_areas_by_city(db, city, include_all_wards=include_all_wards)
        else:
            areas = await service.get_areas_by_city(db, city)

    zones = []
    if domain == "parking" and city and area:
        zones = await ParkingSlotService.get_zones_by_area(db, city, area)

    return {"cities": cities, "areas": areas, "zones": zones}


# --------------- Unified Device Read & CRUD ---------------


@router.get("/devices/{domain}", tags=["Unified Devices"])
async def get_devices(
    domain: DomainLiteral,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_shared_user),
    device_id: Optional[str] = Query(None),
    city: Optional[str] = Query(None),
    area: Optional[str] = Query(None),
    zone: Optional[str] = Query(None),
    limit: int = Query(24, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """Single-device dashboard, parking zone summary/detail, or paginated area list."""
    spec = DOMAIN_SPEC[domain]
    service = spec["service"]

    if device_id:
        data = await service.get_dashboard_data(db, device_id)
        if not data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"{spec['label']} '{device_id}' not found.",
            )
        return _dump(data)

    if domain == "parking":
        if not city or not area:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Parking queries require both 'city' and 'area'.",
            )
        if zone:
            return await ParkingSlotService.get_zone_detail_data(db, city, area, zone)
        return await ParkingSlotService.get_zone_dashboard_data(db, city, area)

    if not city:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Query parameter 'city' is required when 'device_id' is omitted.",
        )
    if domain != "sewerages" and not area:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Query parameter 'area' is required for domain '{domain}'.",
        )

    dashboards, total = await service.get_paginated_dashboard_data(db, city, area, limit, offset)
    return {
        "data": [_dump(item) for item in (dashboards or [])],
        "total": total,
    }


@router.post("/devices/{domain}", status_code=status.HTTP_201_CREATED, tags=["Unified Devices"])
async def create_device(
    domain: DomainLiteral,
    payload: Dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Registers a device on MQTT and persists it in PostgreSQL."""
    spec = DOMAIN_SPEC[domain]
    validated = _validate(spec["create_schema"], payload)
    model = spec["model"]

    existing = await db.get(model, validated.device_id)
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{spec['label']} with device_id '{validated.device_id}' already exists.",
        )

    await MqttService.register_device_with_channel(validated)

    if domain == "sewerages":
        db_obj = SewerManhole(
            device_id=validated.device_id,
            title=validated.title,
            city=validated.city,
            area=validated.area,
            location=validated.location.model_dump(),
            manhole_depth=validated.manhole_depth,
            warning_level_percent=validated.warning_level_percent or 70.0,
            critical_level_percent=validated.critical_level_percent or 85.0,
            channel_id=validated.channel_id,
            channel_name=validated.channel_name,
            status="online",
        )
    else:
        db_data = validated.model_dump(exclude={"devEUI", "appEUI", "appKey", "deviceTemplateId"})
        db_obj = model.model_validate(db_data)

    db.add(db_obj)
    await db.commit()
    await db.refresh(db_obj)
    return db_obj


@router.patch("/devices/{domain}/{device_id}", tags=["Unified Devices"])
async def update_device(
    domain: DomainLiteral,
    device_id: str,
    payload: Dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Updates configuration fields for a provisioned device."""
    spec = DOMAIN_SPEC[domain]
    validated = _validate(spec["update_schema"], payload)

    db_obj = await db.get(spec["model"], device_id)
    if not db_obj:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{spec['label']} '{device_id}' not found.",
        )

    update_data = validated.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(db_obj, key, value.model_dump() if isinstance(value, BaseModel) else value)

    db.add(db_obj)
    await db.commit()
    return {"message": f"{spec['label']} '{device_id}' updated successfully."}


@router.delete("/devices/{domain}", tags=["Unified Devices"])
async def delete_device(
    domain: DomainLiteral,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    device_id: Optional[str] = Query(None),
    city: Optional[str] = Query(None),
    area: Optional[str] = Query(None),
    zone: Optional[str] = Query(None),
):
    """Deletes a single device by `device_id`, or an entire parking zone via `city`+`area`+`zone`."""
    spec = DOMAIN_SPEC[domain]

    if domain == "parking" and city and area and zone and not device_id:
        deleted_ids = await ParkingSlotService.delete_zone(db, city, area, zone)
        for did in deleted_ids:
            await MqttService.delete_device(did)
        return {"message": f"Zone '{zone}' in {area}, {city} and its {len(deleted_ids)} slots deleted."}

    if not device_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Provide 'device_id' (or 'city', 'area', and 'zone' for parking zone deletion).",
        )

    db_obj = await db.get(spec["model"], device_id)
    if not db_obj:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{spec['label']} '{device_id}' not found.",
        )

    await MqttService.delete_device(device_id)
    await db.delete(db_obj)
    await db.commit()
    return {"message": f"{spec['label']} '{device_id}' deleted successfully."}


# --------------- Unified Analytics Bundle ---------------


@router.get("/analytics/{domain}", tags=["Unified Analytics"])
async def get_domain_analytics(
    domain: DomainLiteral,
    response: Response,
    db: AsyncSession = Depends(get_db),
    city: str = Query("Mangalagiri-Tadepalli"),
    area: Optional[str] = Query(None),
    view: str = Query("daily"),
):
    """Returns `{overview, distribution, trend, extra}` for any dashboard domain in 1 HTTP call."""
    view_mode = view.lower()
    if view_mode not in VALID_TREND_VIEWS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid view '{view_mode}'. Must be one of: {', '.join(sorted(VALID_TREND_VIEWS))}.",
        )

    response.headers["Cache-Control"] = "max-age=15"

    # Run sequentially — SQLAlchemy AsyncSession cannot execute concurrent queries on one session.
    if domain == "water-tanks":
        overview = await WaterTankService.get_overview_analytics(db, city)
        distribution = await WaterTankService.get_water_storage_distribution(db, city, area)
        trend = await WaterTankService.get_water_level_trend(db, city, area, view_mode) if area else None
        extra = await WaterTankService.get_storage_analytics(db, city)
    elif domain == "dustbins":
        overview = await DustbinService.get_overview_analytics(db, city)
        distribution = await DustbinService.get_status_distribution(db, city, area) if area else None
        trend = await DustbinService.get_trend(db, city, area, view_mode) if area else None
        extra = await DustbinService.get_collection_efficiency(db, city)
    elif domain == "drainages":
        overview = await DrainageService.get_overview_analytics(db, city)
        distribution = await DrainageService.get_status_distribution(db, city, area) if area else None
        trend = await DrainageService.get_trend(db, city, area, view_mode) if area else None
        extra = {}
    elif domain == "sewerages":
        overview = await SewerageService.get_overview_analytics(db, city, area)
        distribution = await SewerageService.get_status_distribution(db, city, area)
        trend = await SewerageService.get_trend(db, city, area, view_mode)
        extra = {}
    else:  # parking
        overview = await ParkingSlotService.get_overview_analytics(db, city)
        distribution = await ParkingSlotService.get_availability_distribution(db, city, area)
        trend = await ParkingSlotService.get_trend(db, city, area, view_mode)
        extra = await ParkingSlotService.get_average_occupancy(db, city, area)

    return {
        "domain": domain,
        "city": city,
        "area": area,
        "view": view_mode,
        "overview": overview,
        "distribution": distribution,
        "trend": trend,
        "extra": extra,
    }


# --------------- Unified Condition & Maintenance Inspections ---------------


@router.get("/inspections/{domain}/priorities", tags=["Unified Inspections"])
async def get_inspection_priorities(
    domain: InspectionDomainLiteral,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    city: str = Query("Mangalagiri-Tadepalli"),
    area: Optional[str] = Query(None),
):
    if domain == "drainages":
        return await DrainConditionService.get_condition_assessments_and_priorities(db, city, area)
    return await SewerageService.get_maintenance_priorities(db, city, area)


@router.get("/inspections/{domain}", tags=["Unified Inspections"])
async def list_inspections(
    domain: InspectionDomainLiteral,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    city: str = Query("Mangalagiri-Tadepalli"),
    area: Optional[str] = Query(None),
    device_id: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
):
    if domain == "drainages":
        return await DrainConditionService.list_inspections(db, city, area, device_id, limit)
    return await SewerageService.list_inspections(db, city, area, device_id, limit)


@router.post("/inspections/{domain}/{device_id}", status_code=status.HTTP_201_CREATED, tags=["Unified Inspections"])
async def create_inspection(
    domain: InspectionDomainLiteral,
    device_id: str,
    payload: Dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    operator = current_user.fullname or current_user.email
    if domain == "drainages":
        drain = await db.get(Drainage, device_id)
        if not drain:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Drainage sensor '{device_id}' not found.")
        validated = _validate(DrainInspectionCreate, payload)
        return await DrainConditionService.create_inspection(db, drain, validated, default_inspector=operator)

    manhole = await db.get(SewerManhole, device_id)
    if not manhole:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Manhole sensor '{device_id}' not found.")
    validated = _validate(SewerInspectionCreate, payload)
    return await SewerageService.create_inspection(db, manhole, validated, default_inspector=operator)


@router.patch("/inspections/{domain}/{inspection_id}", tags=["Unified Inspections"])
async def update_inspection(
    domain: InspectionDomainLiteral,
    inspection_id: str,
    payload: Dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    operator = current_user.fullname or current_user.email
    if domain == "drainages":
        validated = _validate(DrainInspectionUpdate, payload)
        updated = await DrainConditionService.update_inspection_maintenance(
            db, inspection_id, validated, operator_name=operator
        )
    else:
        validated = _validate(SewerInspectionUpdate, payload)
        updated = await SewerageService.update_inspection_maintenance(
            db, inspection_id, validated, operator_name=operator
        )

    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Inspection record not found.")
    return updated
