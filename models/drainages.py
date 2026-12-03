# models/drainages.py

import uuid as uuid_pkg
from datetime import datetime, date, timezone
from pydantic import BaseModel, Field as PydanticField
from sqlmodel import Field, SQLModel
from sqlalchemy import Column, Date, DateTime, ForeignKey, UniqueConstraint, text
from sqlalchemy.sql import func
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from typing import Optional


class Location(BaseModel):
    latitude: float = PydanticField(..., example=16.4456)
    longitude: float = PydanticField(..., example=80.5852)


class Drainage(SQLModel, table=True):
    """
    Represents the Smart Drainage sensor table in PostgreSQL.
    """
    __tablename__ = "drainages"

    device_id: str = Field(primary_key=True, index=True)
    # Internal surrogate identifier — device_id (the DevEUI) remains the primary
    # key used everywhere (routes, InfluxDB correlation, LORIOT calls); this is
    # purely additive.
    id: uuid_pkg.UUID = Field(
        default_factory=uuid_pkg.uuid4,
        sa_column=Column(PGUUID(as_uuid=True), unique=True, nullable=False, server_default=text("gen_random_uuid()")),
    )
    title: Optional[str] = Field(default=None, description="The display name of the drainage sensor device.")

    city: str = Field(index=True, description="The city where the sensor is located.")
    area: str = Field(index=True, description="The intersection or area where the sensor is located.")

    location: dict = Field(sa_column=Column(JSONB))
    channel_id: Optional[int] = Field(default=None, description="LORIOT device template ID (deviceTemplateId) — used to highlight the current channel and to call the LORIOT channel-plan update API when it changes.")
    channel_name: Optional[str] = Field(default=None, description="Display name of channel_id's device template, cached at selection time.")

    # --- Drainage-Specific Fields ---
    drain_height: float = Field(description="The total height of the drain pipe in centimeters.")
    critical_level_percent: float = Field(default=90.0, description="The water level percentage that triggers a critical breach alert.")
    status: str = Field(default="online", description="Online/offline status of the device.")

    # --- Timestamps ---
    created_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True), server_default=func.now(), nullable=False))
    updated_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True), onupdate=func.now()))


class DrainageDailyKPI(SQLModel, table=True):
    """
    One row per drainage sensor per calendar day, upserted by the hourly KPI
    background job — same pattern as WaterTankDailyKPI/DustbinDailyKPI (see
    models/water_tanks.py for the full rationale). Flat typed columns rather
    than JSONB since this table is meant to be queried/aggregated directly
    (e.g. the analytics overview). 60-day retention, pruned by the
    background job after each write.
    """
    __tablename__ = "drainage_daily_kpis"
    __table_args__ = (
        UniqueConstraint("device_id", "kpi_date", name="uq_drainage_daily_kpi_device_date"),
    )

    id: uuid_pkg.UUID = Field(
        default_factory=uuid_pkg.uuid4,
        sa_column=Column(PGUUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    )
    # ondelete="CASCADE" so deleting a drainage sensor doesn't fail with a
    # foreign-key violation against its own accumulated KPI history.
    device_id: str = Field(
        sa_column=Column(ForeignKey("drainages.device_id", ondelete="CASCADE"), index=True, nullable=False)
    )
    kpi_date: date = Field(sa_column=Column(Date, index=True))

    water_level_percent: float
    is_critical_breach: bool = Field(default=False)
    is_flood_warning: bool = Field(default=False)

    rate_of_rise_percent_per_min: float
    is_blockage_detected: bool = Field(default=False)
    battery_life_forecast_days: float

    updated_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False),
    )


class DrainInspection(SQLModel, table=True):
    """
    UF-03 Drain Condition Monitoring: physical inspection observations,
    silt & solid-waste accumulation, blockage locations, and cleaning/maintenance tracking.
    """
    __tablename__ = "drain_inspections"

    id: uuid_pkg.UUID = Field(
        default_factory=uuid_pkg.uuid4,
        sa_column=Column(PGUUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    )
    device_id: str = Field(
        sa_column=Column(ForeignKey("drainages.device_id", ondelete="CASCADE"), index=True, nullable=False)
    )
    inspector_name: str = Field(index=True)
    inspected_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(DateTime(timezone=True), server_default=func.now(), index=True, nullable=False),
    )

    # Silt & solid-waste observations
    silt_level: str = Field(default="none", description="none | low | moderate | high | severe")
    silt_depth_cm: float = Field(default=0.0, ge=0.0)
    solid_waste_level: str = Field(default="none", description="none | low | moderate | high | severe")

    # Blockage & condition classification
    blockage_observed: bool = Field(default=False)
    blockage_location: Optional[str] = Field(default=None)
    observed_condition: str = Field(default="Normal", index=True, description="Normal | Warning | Critical")

    # Maintenance & cleaning lifecycle
    maintenance_status: str = Field(default="none", index=True, description="none | scheduled | in_progress | completed")
    cleaning_performed: bool = Field(default=False)
    cleaned_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True)))
    cleaned_by: Optional[str] = Field(default=None)
    notes: Optional[str] = Field(default=None)

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now(), nullable=False),
    )


class DrainConditionAlert(SQLModel, table=True):
    """
    UF-03 Drain Condition Monitoring alerts generated from abnormal water accumulation,
    suspected blockage patterns, or severe silt/solid-waste inspection findings.
    """
    __tablename__ = "drain_condition_alerts"

    id: uuid_pkg.UUID = Field(
        default_factory=uuid_pkg.uuid4,
        sa_column=Column(PGUUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    )
    device_id: str = Field(
        sa_column=Column(ForeignKey("drainages.device_id", ondelete="CASCADE"), index=True, nullable=False)
    )
    alert_type: str = Field(index=True, description="blockage_suspected | critical_water_level | rapid_rise | severe_silt_waste")
    severity: str = Field(default="Warning", index=True, description="Warning | Critical")
    title: str
    description: str
    is_active: bool = Field(default=True, index=True)
    acknowledged_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True)))
    acknowledged_by: Optional[str] = Field(default=None)
    resolved_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True)))
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now(), index=True, nullable=False),
    )