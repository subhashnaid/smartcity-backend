# routes/wards.py
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select
from typing import List, Optional

from db.session import get_db
from models.wards import MTMCWard, MTMCWardCivicHistory

router = APIRouter()


@router.get("", response_model=List[MTMCWard])
async def list_wards(
    *,
    db: AsyncSession = Depends(get_db),
    search: Optional[str] = Query(None, description="Search ward by name or id"),
):
    """
    List all 64 Mangalagiri-Tadepalli Municipal Corporation (MTMC) wards
    with their geographic centroids and current civic metrics.
    """
    query = select(MTMCWard).order_by(MTMCWard.ward_no)
    result = await db.execute(query)
    wards = result.scalars().all()
    if search:
        search_lower = search.lower()
        wards = [w for w in wards if search_lower in w.ward_name.lower() or search_lower in w.ward_id.lower()]
    return wards


@router.get("/names", response_model=List[str])
async def list_ward_names(
    *,
    db: AsyncSession = Depends(get_db),
):
    """
    Returns a sorted list of all 64 MTMC ward names for dropdown filters.
    """
    query = select(MTMCWard.ward_name).order_by(MTMCWard.ward_no)
    result = await db.execute(query)
    return list(result.scalars().all())


@router.get("/geojson/all")
async def get_all_wards_geojson(
    *,
    db: AsyncSession = Depends(get_db),
):
    """
    Returns the complete GeoJSON FeatureCollection of all 64 MTMC wards
    for direct ingestion by Mapbox GL polygon layers.
    """
    query = select(MTMCWard).order_by(MTMCWard.ward_no)
    result = await db.execute(query)
    wards = result.scalars().all()

    features = []
    for w in wards:
        features.append({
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
        })

    return {
        "type": "FeatureCollection",
        "features": features,
    }


@router.get("/{ward_no}", response_model=MTMCWard)
async def get_ward(
    ward_no: int,
    db: AsyncSession = Depends(get_db),
):
    """
    Get full details and 2025 civic metrics for a specific MTMC ward.
    """
    query = select(MTMCWard).where(MTMCWard.ward_no == ward_no)
    result = await db.execute(query)
    ward = result.scalar_one_or_none()
    if not ward:
        raise HTTPException(status_code=404, detail=f"MTMC Ward {ward_no} not found.")
    return ward


@router.get("/{ward_no}/history", response_model=List[MTMCWardCivicHistory])
async def get_ward_history(
    ward_no: int,
    db: AsyncSession = Depends(get_db),
):
    """
    Get historical yearly civic metrics (2017 to 2025) for a specific MTMC ward.
    """
    query = select(MTMCWardCivicHistory).where(MTMCWardCivicHistory.ward_no == ward_no).order_by(MTMCWardCivicHistory.year)
    result = await db.execute(query)
    return list(result.scalars().all())
