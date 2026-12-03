# models/wards.py
from datetime import datetime
from typing import Optional, Dict, Any
from sqlmodel import Field, SQLModel
from sqlalchemy import Column, DateTime, Integer, Numeric, ForeignKey, UniqueConstraint
from sqlalchemy.sql import func
from sqlalchemy.dialects.postgresql import JSONB


class MTMCWard(SQLModel, table=True):
    """
    Core Ward Directory for Mangalagiri-Tadepalli Municipal Corporation (MTMC).
    Stores ward geographic boundaries, calculated centroids, and latest (2025)
    civic infrastructure metrics.
    """
    __tablename__ = "mtmc_wards"

    ward_no: int = Field(primary_key=True, description="Ward number (1 to 64)")
    ward_id: str = Field(index=True, max_length=100, description="Formatted identifier, e.g. 'Ward 1: Rajarajeswari Nagar'")
    ward_name: str = Field(index=True, max_length=100, description="Ward name, e.g. 'Rajarajeswari Nagar'")
    municipality: str = Field(default="Mangalagiri-Tadepalli", index=True, max_length=50)
    district: str = Field(default="Guntur", max_length=50)
    state: str = Field(default="AndhraPradesh", max_length=50)

    # Geographic metrics
    ward_area_km2: float = Field(sa_column=Column(Numeric(8, 4, asdecimal=False), nullable=False))
    center_latitude: float = Field(sa_column=Column(Numeric(9, 6, asdecimal=False), nullable=False), description="Centroid latitude")
    center_longitude: float = Field(sa_column=Column(Numeric(9, 6, asdecimal=False), nullable=False), description="Centroid longitude")
    boundary_geojson: Dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False), description="Polygon boundary geometry")

    # Civic & Infrastructure Snapshot (Latest 2025)
    population_total: int = Field(sa_column=Column(Integer, nullable=False, default=0))
    households_total: int = Field(sa_column=Column(Integer, nullable=False, default=0))
    builtup_area_km2: float = Field(sa_column=Column(Numeric(8, 4, asdecimal=False), nullable=False, default=0.0))
    builtup_percentage: float = Field(sa_column=Column(Numeric(6, 2, asdecimal=False), nullable=False, default=0.0))
    
    # Water & Sanitation
    water_connections: int = Field(sa_column=Column(Integer, nullable=False, default=0))
    water_pipeline_length_km: float = Field(sa_column=Column(Numeric(8, 2, asdecimal=False), nullable=False, default=0.0))
    water_demand_mld: float = Field(sa_column=Column(Numeric(8, 4, asdecimal=False), nullable=False, default=0.0), description="Daily water demand in Million Litres per Day")
    water_supply_mld: float = Field(sa_column=Column(Numeric(8, 4, asdecimal=False), nullable=False, default=0.0), description="Daily water supply in MLD")
    sewer_connections: int = Field(sa_column=Column(Integer, nullable=False, default=0))
    sewer_pipeline_length_km: float = Field(sa_column=Column(Numeric(8, 2, asdecimal=False), nullable=False, default=0.0))
    sewer_demand_mld: float = Field(sa_column=Column(Numeric(8, 4, asdecimal=False), nullable=False, default=0.0))
    drainage_length_km: float = Field(sa_column=Column(Numeric(8, 4, asdecimal=False), nullable=False, default=0.0))

    # Timestamps
    created_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True), server_default=func.now(), nullable=False))
    updated_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True), onupdate=func.now()))


class MTMCWardCivicHistory(SQLModel, table=True):
    """
    Yearly historical metrics (2017 to 2025) for each MTMC ward.
    Enables historical trend analytics (population growth, water demand vs supply, drainage).
    """
    __tablename__ = "mtmc_ward_civic_history"
    __table_args__ = (
        UniqueConstraint("ward_no", "year", name="uq_ward_civic_history_ward_year"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    ward_no: int = Field(sa_column=Column(Integer, ForeignKey("mtmc_wards.ward_no", ondelete="CASCADE"), nullable=False, index=True))
    year: int = Field(sa_column=Column(Integer, nullable=False, index=True))

    population_total: int = Field(default=0)
    households_total: int = Field(default=0)
    builtup_percentage: float = Field(default=0.0)
    water_connections: int = Field(default=0)
    water_demand_mld: float = Field(default=0.0)
    water_supply_mld: float = Field(default=0.0)
    sewer_demand_mld: float = Field(default=0.0)
    drainage_length_km: float = Field(default=0.0)
