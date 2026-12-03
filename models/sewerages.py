# models/sewerages.py

import uuid as uuid_pkg
from datetime import datetime, date, timezone
from typing import Optional
from sqlmodel import Field, SQLModel
from sqlalchemy import Column, Date, DateTime, ForeignKey, UniqueConstraint, text
from sqlalchemy.sql import func
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID

from models.drainages import Location  # reuse shared Location Pydantic model


class SewerManhole(SQLModel, table=True):
    """
    Represents ultrasonic manhole sensors in the Sewerage Monitoring system.
    """
    __tablename__ = "sewer_manholes"

    device_id: str = Field(primary_key=True, index=True)
    id: uuid_pkg.UUID = Field(
        default_factory=uuid_pkg.uuid4,
        sa_column=Column(PGUUID(as_uuid=True), unique=True, nullable=False, server_default=text("gen_random_uuid()")),
    )
    title: Optional[str] = Field(default=None, description="Display name of the sewer manhole sensor.")

    city: str = Field(index=True, description="City / municipality where the manhole is located.")
    area: str = Field(index=True, description="Ward / area where the manhole is located.")

    location: dict = Field(sa_column=Column(JSONB))
    channel_id: Optional[int] = Field(default=None)
    channel_name: Optional[str] = Field(default=None)

    # --- Manhole-Specific Thresholds ---
    manhole_depth: float = Field(default=250.0, description="Total vertical depth of the manhole in centimeters.")
    warning_level_percent: float = Field(default=70.0, description="Sewage level % that triggers a Warning state.")
    critical_level_percent: float = Field(default=85.0, description="Sewage level % that triggers a Critical overflow state.")
    status: str = Field(default="online", description="Online/offline status of the sensor.")

    # --- Timestamps ---
    created_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    )
    updated_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), onupdate=func.now())
    )


class SewerDailyKPI(SQLModel, table=True):
    """
    One row per sewer manhole sensor per calendar day for abnormal level
    identification, blockage detection, and trend analytics.
    """
    __tablename__ = "sewer_daily_kpis"
    __table_args__ = (
        UniqueConstraint("device_id", "kpi_date", name="uq_sewer_daily_kpi_device_date"),
    )

    id: uuid_pkg.UUID = Field(
        default_factory=uuid_pkg.uuid4,
        sa_column=Column(PGUUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    )
    device_id: str = Field(
        sa_column=Column(ForeignKey("sewer_manholes.device_id", ondelete="CASCADE"), index=True, nullable=False)
    )
    kpi_date: date = Field(sa_column=Column(Date, index=True))

    sewage_level_percent: float
    is_critical_overflow: bool = Field(default=False)
    is_overflow_warning: bool = Field(default=False)
    is_abnormal_rise: bool = Field(default=False)

    rate_of_rise_percent_per_min: float = Field(default=0.0)
    is_blockage_detected: bool = Field(default=False)
    overflow_risk_class: str = Field(default="Normal", description="Normal | Warning | Critical")
    battery_life_forecast_days: float = Field(default=180.0)

    updated_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False),
    )


class SewerInspection(SQLModel, table=True):
    """
    Physical sewer inspection records, manhole structural condition, silt/grease/debris
    observations, blockage details, and cleaning/desilting/repair maintenance tracking.
    """
    __tablename__ = "sewer_inspections"

    id: uuid_pkg.UUID = Field(
        default_factory=uuid_pkg.uuid4,
        sa_column=Column(PGUUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    )
    device_id: str = Field(
        sa_column=Column(ForeignKey("sewer_manholes.device_id", ondelete="CASCADE"), index=True, nullable=False)
    )
    inspector_name: str = Field(index=True)
    inspected_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(DateTime(timezone=True), server_default=func.now(), index=True, nullable=False),
    )

    # Manhole structural & internal accumulation observations
    manhole_condition: str = Field(default="Good", description="Good | Fair | Damaged | Structural Defect")
    silt_level: str = Field(default="none", description="none | low | moderate | high | severe")
    silt_depth_cm: float = Field(default=0.0, ge=0.0)
    grease_debris_level: str = Field(default="none", description="none | low | moderate | high | severe")

    # Blockage & risk classification
    blockage_observed: bool = Field(default=False)
    blockage_location: Optional[str] = Field(default=None)
    observed_risk_class: str = Field(default="Normal", index=True, description="Normal | Warning | Critical")

    # Cleaning, desilting, blockage removal & repair lifecycle
    maintenance_activity: str = Field(
        default="inspection",
        description="inspection | cleaning | desilting | blockage_removal | repair",
    )
    maintenance_status: str = Field(default="none", index=True, description="none | scheduled | in_progress | completed")
    cleaning_performed: bool = Field(default=False)
    cleaned_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True)))
    cleaned_by: Optional[str] = Field(default=None)
    notes: Optional[str] = Field(default=None)

    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now(), nullable=False),
    )


class SewerAlert(SQLModel, table=True):
    """
    Overflow, abnormal rising-level, suspected blockage, and inspection alerts
    for sewer manholes. Surfaced centrally in the platform Alerts module.
    """
    __tablename__ = "sewer_alerts"

    id: uuid_pkg.UUID = Field(
        default_factory=uuid_pkg.uuid4,
        sa_column=Column(PGUUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    )
    device_id: str = Field(
        sa_column=Column(ForeignKey("sewer_manholes.device_id", ondelete="CASCADE"), index=True, nullable=False)
    )
    alert_type: str = Field(
        index=True,
        description="overflow_critical | overflow_warning | abnormal_rise | blockage_suspected | inspection_critical",
    )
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
