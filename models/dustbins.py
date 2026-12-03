# models/dustbins.py

import uuid as uuid_pkg
from datetime import datetime, date
from pydantic import BaseModel, Field as PydanticField
from sqlmodel import Field, SQLModel
from sqlalchemy import Column, Date, DateTime, ForeignKey, UniqueConstraint, text
from sqlalchemy.sql import func
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from typing import Optional

class Location(BaseModel):
    latitude: float = PydanticField(..., example=16.4456)
    longitude: float = PydanticField(..., example=80.5852)


class Dustbin(SQLModel, table=True):
    """
    Represents the Smart Dustbin table in PostgreSQL.
    """
    __tablename__ = "dustbins"

    device_id: str = Field(primary_key=True, index=True)
    # Internal surrogate identifier — device_id (the DevEUI) remains the primary
    # key used everywhere (routes, InfluxDB correlation, LORIOT calls); this is
    # purely additive.
    id: uuid_pkg.UUID = Field(
        default_factory=uuid_pkg.uuid4,
        sa_column=Column(PGUUID(as_uuid=True), unique=True, nullable=False, server_default=text("gen_random_uuid()")),
    )
    title: Optional[str] = Field(default=None, description="The display name of the dustbin device.")

    city: str = Field(index=True, description="The city where the dustbin is located.")
    area: str = Field(index=True, description="The specific area, street, or landmark within the city.")

    location: dict = Field(sa_column=Column(JSONB))
    channel_id: Optional[int] = Field(default=None, description="LORIOT device template ID (deviceTemplateId) — used to highlight the current channel and to call the LORIOT channel-plan update API when it changes.")
    channel_name: Optional[str] = Field(default=None, description="Display name of channel_id's device template, cached at selection time.")

    # --- Dustbin-Specific Fields ---
    bin_height: float = Field(description="The total height of the dustbin in centimeters.")
    fire_alert_threshold_celsius: float = Field(default=60.0, description="The temperature in Celsius at which a fire alert is triggered.")
    status: str = Field(default="online", description="Online/offline status of the device.")

    # --- Timestamps ---
    created_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True), server_default=func.now(), nullable=False))
    updated_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True), onupdate=func.now()))


class DustbinDailyKPI(SQLModel, table=True):
    """
    One row per dustbin per calendar day, upserted by the hourly KPI
    background job — same pattern as WaterTankDailyKPI (see models/water_tanks.py
    for the full rationale). Flat typed columns rather than JSONB since this
    table is meant to be queried/aggregated directly (e.g. the analytics
    overview and collection-efficiency calculations). 60-day retention,
    pruned by the background job after each write.
    """
    __tablename__ = "dustbin_daily_kpis"
    __table_args__ = (
        UniqueConstraint("device_id", "kpi_date", name="uq_dustbin_daily_kpi_device_date"),
    )

    id: uuid_pkg.UUID = Field(
        default_factory=uuid_pkg.uuid4,
        sa_column=Column(PGUUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    )
    # ondelete="CASCADE" so deleting a dustbin doesn't fail with a
    # foreign-key violation against its own accumulated KPI history.
    device_id: str = Field(
        sa_column=Column(ForeignKey("dustbins.device_id", ondelete="CASCADE"), index=True, nullable=False)
    )
    kpi_date: date = Field(sa_column=Column(Date, index=True))

    fill_level_percent: float
    is_overflow_alert: bool = Field(default=False)
    is_fire_alert: bool = Field(default=False)
    is_toppled: bool = Field(default=False)

    collection_frequency_per_week: int
    avg_full_to_empty_time_hours: float
    battery_life_forecast_days: float

    updated_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False),
    )


class DustbinCollectionEvent(SQLModel, table=True):
    """
    One row per *detected* collection (a bin's fill level dropping from a
    real peak down to near-empty), found by walking continuous InfluxDB fill
    history rather than sampling once a day. Unlike the old
    only-counts-after-95%-full detection, this catches proactive collections
    too — so Collection Efficiency (on-time collections / total collections)
    isn't blind to well-managed bins. See
    background_tasks/dustbins.py:DustbinKPIUpdater._detect_collection_events
    for the detection algorithm. 60-day retention, pruned alongside
    DustbinDailyKPI.
    """
    __tablename__ = "dustbin_collection_events"
    __table_args__ = (
        UniqueConstraint("device_id", "collected_at", name="uq_dustbin_collection_event_device_time"),
    )

    id: uuid_pkg.UUID = Field(
        default_factory=uuid_pkg.uuid4,
        sa_column=Column(PGUUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    )
    device_id: str = Field(
        sa_column=Column(ForeignKey("dustbins.device_id", ondelete="CASCADE"), index=True, nullable=False)
    )
    collected_at: datetime = Field(sa_column=Column(DateTime(timezone=True), index=True, nullable=False))
    # None means the bin never crossed the overflow threshold before this
    # collection — i.e. it was collected on time / proactively.
    threshold_crossed_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True)))
    was_on_time: bool
    overflow_duration_minutes: Optional[float] = Field(default=None, description="Minutes between crossing the overflow threshold and collection. None if was_on_time.")

    created_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True), server_default=func.now(), nullable=False))