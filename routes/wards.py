# routes/wards.py
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from db.session import get_db
from models.wards import MTMCWard

router = APIRouter()


@router.get("")
async def get_wards(
    *,
    db: AsyncSession = Depends(get_db),
    format: Literal["full", "names", "geojson"] = Query(
        "full", description="Response format: full | names | geojson"
    ),
    search: Optional[str] = Query(None, description="Search ward by name or id (when format=full)"),
):
    """
    Unified MTMC wards endpoint supporting full metadata, sorted ward names,
    and GeoJSON FeatureCollection for Mapbox polygon layers.
    """
    if format == "names":
        query = select(MTMCWard.ward_name).order_by(MTMCWard.ward_no)
        result = await db.execute(query)
        return list(result.scalars().all())

    query = select(MTMCWard).order_by(MTMCWard.ward_no)
    result = await db.execute(query)
    wards = list(result.scalars().all())

    if format == "geojson":
        features = [
            {
                "type": "Feature",
                "properties": {
                    "ward_no": w.ward_no,
                    "ward_name": w.ward_name,
                    "ward_id": w.ward_id,
                    "ward_area_km2": float(w.ward_area_km2),
                    "center_lat": float(w.center_latitude),
                    "center_lon": float(w.center_longitude),
                    "population_total": w.population_total,
                    "households_total": w.households_total,
                    "water_demand_mld": float(w.water_demand_mld),
                    "water_supply_mld": float(w.water_supply_mld),
                    "sewer_demand_mld": float(w.sewer_demand_mld),
                    "drainage_length_km": float(w.drainage_length_km),
                    "builtup_percentage": float(w.builtup_percentage),
                },
                "geometry": w.boundary_geojson,
            }
            for w in wards
        ]
        return {"type": "FeatureCollection", "features": features}

    if search:
        search_lower = search.lower()
        wards = [
            w for w in wards
            if search_lower in w.ward_name.lower() or search_lower in w.ward_id.lower()
        ]
    return wards
