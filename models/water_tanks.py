# models/water_tanks.py

import uuid as uuid_pkg
from datetime import datetime, date
from pydantic import BaseModel, Field as PydanticField
from sqlmodel import Field, SQLModel
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Date,
    Double,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.sql import func
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from typing import Any, Optional


class Location(BaseModel):
    latitude: float = PydanticField(..., example=16.4456)
    longitude: float = PydanticField(..., example=80.5852)


class WaterTank(SQLModel, table=True):
    """
    Represents the water_tanks table in PostgreSQL.
    """
    __tablename__ = "water_tanks"

    device_id: str = Field(primary_key=True, index=True)
    # Internal surrogate identifier — device_id (the DevEUI) remains the primary
    # key used everywhere (routes, InfluxDB correlation, LORIOT calls); this is
    # purely additive.
    id: uuid_pkg.UUID = Field(
        default_factory=uuid_pkg.uuid4,
        sa_column=Column(PGUUID(as_uuid=True), unique=True, nullable=False, server_default=text("gen_random_uuid()")),
    )
    title: Optional[str] = Field(default=None, description="The title of the water tank.")
    city: str = Field(index=True, description="The city where the tank is located.")
    area: str = Field(index=True, description="The specific area within the city.")
    location: dict = Field(sa_column=Column(JSONB))
    channel_id: Optional[int] = Field(default=None, description="LORIOT device template ID (deviceTemplateId) — used to highlight the current channel and to call the LORIOT channel-plan update API when it changes.")
    channel_name: Optional[str] = Field(default=None, description="Display name of channel_id's device template, cached at selection time.")

    # --- Tank-Specific Fields ---
    tank_height: float
    tank_capacity: float
    status: str = Field(default="online", description="Online/offline status of the device.")

    created_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True), server_default=func.now(), nullable=False))
    updated_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True), onupdate=func.now()))


class WaterTankDailyKPI(SQLModel, table=True):
    """
    One row per water tank per calendar day, upserted by the hourly KPI
    background job (replaces the old cached_real_time_kpis/
    cached_historical_kpis columns that used to live on WaterTank and only
    ever held a single overwritten snapshot). Keeping a row per day gives a
    real history instead of losing the previous value on every refresh; the
    background job also prunes rows older than 2 months so this table
    doesn't grow unbounded.

    "Latest" reads (overview/distribution/dashboard) query the most recent
    row per device rather than strictly today's row, so they stay populated
    across the midnight rollover until the next hourly run creates today's.
    """
    __tablename__ = "water_tank_daily_kpis"
    __table_args__ = (
        UniqueConstraint("device_id", "kpi_date", name="uq_water_tank_daily_kpi_device_date"),
    )

    id: uuid_pkg.UUID = Field(
        default_factory=uuid_pkg.uuid4,
        sa_column=Column(PGUUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    )
    # ondelete="CASCADE" so deleting a tank (via the DELETE endpoint or a
    # test-data reseed) doesn't fail with a foreign-key violation against
    # its own accumulated KPI history.
    device_id: str = Field(
        sa_column=Column(ForeignKey("water_tanks.device_id", ondelete="CASCADE"), index=True, nullable=False)
    )
    kpi_date: date = Field(sa_column=Column(Date, index=True))

    # Flat typed columns rather than the two JSONB blobs this started as —
    # this table exists to be queried/aggregated (trends, thresholds,
    # averages), and the KPI set is small and fixed, so plain columns beat
    # unpacking JSON on every read and let Postgres index/aggregate them
    # directly (e.g. AVG(fill_level_percent), WHERE fill_level_percent < 20).
    fill_level_percent: float
    is_overflow_incident: bool = Field(default=False)
    is_leak_incident: bool = Field(default=False)

    daily_water_consumption_liters: float
    refill_frequency_per_week: int
    battery_life_forecast_days: float

    updated_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Water Supply Governance (WG-01) & Grievance Clustering (WG-03) ORM Models
# ─────────────────────────────────────────────────────────────────────────────

class WgBase(DeclarativeBase):
    pass


Base = WgBase


class WardMaster(WgBase):
    __tablename__ = "wg_ward_master"

    ward_no: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    ward_name: Mapped[str] = mapped_column(Text, nullable=False)
    ward_area_km2: Mapped[float | None] = mapped_column(Numeric(10, 4), nullable=True)
    population: Mapped[int] = mapped_column(
        Integer,
        CheckConstraint("population >= 0", name="ck_wg_ward_population_nonneg"),
        nullable=False,
    )
    households: Mapped[int | None] = mapped_column(Integer, nullable=True)
    water_connections: Mapped[int | None] = mapped_column(Integer, nullable=True)
    water_pipeline_length_km: Mapped[float | None] = mapped_column(Numeric(8, 2), nullable=True)
    centroid_lat: Mapped[float | None] = mapped_column(Double, nullable=True)
    centroid_lon: Mapped[float | None] = mapped_column(Double, nullable=True)
    data_year: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)


class Tank(WgBase):
    __tablename__ = "wg_tanks"

    tank_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tank_name: Mapped[str] = mapped_column(Text, nullable=False)
    tank_type: Mapped[str | None] = mapped_column(
        Text,
        CheckConstraint("tank_type IN ('OHT','ESR','GLSR','SUMP')", name="ck_wg_tank_type"),
        nullable=True,
    )
    capacity_kl: Mapped[float] = mapped_column(Numeric(10, 1), nullable=False)
    max_water_depth_m: Mapped[float] = mapped_column(Numeric(5, 2), nullable=False)
    tank_cross_section_m2: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False)
    sensor_mount_height_m: Mapped[float] = mapped_column(Numeric(5, 2), nullable=False)
    sensor_blind_zone_cm: Mapped[float] = mapped_column(
        Numeric(5, 1), nullable=False, server_default=text("25")
    )
    sensor_max_range_cm: Mapped[float] = mapped_column(
        Numeric(6, 1), nullable=False, server_default=text("450")
    )
    latitude: Mapped[float | None] = mapped_column(Double, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Double, nullable=True)
    device_id: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    deveui: Mapped[str | None] = mapped_column(Text, unique=True, nullable=True)
    commissioned_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    known_fill_hours: Mapped[str | None] = mapped_column(Text, nullable=True)
    known_supply_hours: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))


class TankWardService(WgBase):
    __tablename__ = "wg_tank_ward_service"

    tank_id: Mapped[str] = mapped_column(Text, ForeignKey("wg_tanks.tank_id"), primary_key=True)
    ward_no: Mapped[int] = mapped_column(
        SmallInteger, ForeignKey("wg_ward_master.ward_no"), primary_key=True
    )
    share_pct: Mapped[float] = mapped_column(
        Numeric(6, 3),
        CheckConstraint("share_pct BETWEEN 0 AND 100", name="ck_wg_share_pct"),
        nullable=False,
    )


class SensorReadingHourly(WgBase):
    __tablename__ = "wg_sensor_readings_hourly"
    __table_args__ = (Index("ix_wg_sensor_device_ts", "device_id", text("ts DESC")),)

    tank_id: Mapped[str] = mapped_column(Text, ForeignKey("wg_tanks.tank_id"), primary_key=True)
    device_id: Mapped[str] = mapped_column(Text, nullable=False)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    distance_cm: Mapped[float | None] = mapped_column(Numeric(7, 1), nullable=True)
    sample_count: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    battery_v: Mapped[float | None] = mapped_column(Numeric(5, 3), nullable=True)
    battery_percent: Mapped[float | None] = mapped_column(Numeric(5, 2), nullable=True)
    rssi_dbm: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    temperature_c: Mapped[float | None] = mapped_column(Numeric(5, 1), nullable=True)
    quality_flag: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'OK'"))


class TankHourly(WgBase):
    __tablename__ = "wg_tank_hourly"
    __table_args__ = (
        Index("ix_wg_tankh_ts", "ts"),
        Index("ix_wg_tankh_tank_ts", "tank_id", text("ts DESC")),
    )

    tank_id: Mapped[str] = mapped_column(Text, ForeignKey("wg_tanks.tank_id"), primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    level_m: Mapped[float | None] = mapped_column(Numeric(6, 3), nullable=True)
    volume_kl: Mapped[float | None] = mapped_column(Numeric(10, 2), nullable=True)
    fill_pct: Mapped[float | None] = mapped_column(Numeric(5, 1), nullable=True)
    net_change_kl: Mapped[float | None] = mapped_column(Numeric(10, 2), nullable=True)
    est_outflow_kl: Mapped[float | None] = mapped_column(Numeric(10, 2), nullable=True)
    est_inflow_kl: Mapped[float | None] = mapped_column(Numeric(10, 2), nullable=True)
    is_supplying: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    supply_minutes: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    data_quality: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[str] = mapped_column(Text, nullable=False)


class WardHourly(WgBase):
    __tablename__ = "wg_ward_hourly"
    __table_args__ = (Index("ix_wg_wardh_ts", "ts"),)

    ward_no: Mapped[int] = mapped_column(
        SmallInteger, ForeignKey("wg_ward_master.ward_no"), primary_key=True
    )
    tank_id: Mapped[str] = mapped_column(Text, ForeignKey("wg_tanks.tank_id"), primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    supplied_kl: Mapped[float | None] = mapped_column(Numeric(10, 3), nullable=True)
    is_supplying: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    confidence: Mapped[str | None] = mapped_column(Text, nullable=True)
    population_served: Mapped[int | None] = mapped_column(Integer, nullable=True)


class WardDaily(WgBase):
    __tablename__ = "wg_ward_daily"
    __table_args__ = (
        Index("ix_wg_wardd_date", "date"),
        Index("ix_wg_wardd_ward_date", "ward_no", "date"),
    )

    ward_no: Mapped[int] = mapped_column(
        SmallInteger, ForeignKey("wg_ward_master.ward_no"), primary_key=True
    )
    tank_id: Mapped[str] = mapped_column(Text, ForeignKey("wg_tanks.tank_id"), primary_key=True)
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    population_served: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hours_of_supply: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    supplied_kl: Mapped[float | None] = mapped_column(Numeric(12, 2), nullable=True)
    low_conf_hours: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    data_completeness_pct: Mapped[float | None] = mapped_column(Numeric(5, 1), nullable=True)
    lpcd: Mapped[float | None] = mapped_column(Numeric(8, 1), nullable=True)
    meets_lpcd_benchmark: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    meets_hours_benchmark: Mapped[bool | None] = mapped_column(Boolean, nullable=True)


class AlertRecord(WgBase):
    __tablename__ = "wg_alerts"
    __table_args__ = (
        Index("ix_wg_alerts_ts", text("raised_at DESC")),
        Index("ix_wg_alerts_status_sev_ts", "status", "severity", text("raised_at DESC")),
        Index(
            "ux_wg_alerts_active_dedupe",
            "dedupe_key",
            unique=True,
            postgresql_where=text("dedupe_key IS NOT NULL AND status IN ('OPEN', 'ACK')"),
        ),
    )

    alert_id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    tank_id: Mapped[str | None] = mapped_column(Text, ForeignKey("wg_tanks.tank_id"), nullable=True)
    ward_no: Mapped[int | None] = mapped_column(
        SmallInteger, ForeignKey("wg_ward_master.ward_no"), nullable=True
    )
    raised_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    alert_type: Mapped[str] = mapped_column(Text, nullable=False)
    severity: Mapped[str] = mapped_column(Text, nullable=False)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        Text,
        CheckConstraint("status IN ('OPEN','ACK','RESOLVED')", name="ck_wg_alert_status"),
        nullable=False,
        server_default=text("'OPEN'"),
    )
    dedupe_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    acknowledged_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    source: Mapped[str | None] = mapped_column(Text, nullable=True, server_default=text("'wg01'"))
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    external_alert_id: Mapped[str | None] = mapped_column(Text, nullable=True)


class Benchmark(WgBase):
    __tablename__ = "wg_benchmarks"

    code: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[float | None] = mapped_column(Numeric, nullable=True)
    unit: Mapped[str | None] = mapped_column(Text, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)


class PipelineState(WgBase):
    __tablename__ = "wg_pipeline_state"

    job: Mapped[str] = mapped_column(Text, primary_key=True)
    tank_id: Mapped[str] = mapped_column(Text, primary_key=True)
    watermark_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'IDLE'"))
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class ComplaintCategory(WgBase):
    __tablename__ = "wg_complaint_categories"

    category_code: Mapped[str] = mapped_column(Text, primary_key=True)
    label: Mapped[str] = mapped_column(Text, nullable=False)
    issue_domain: Mapped[str] = mapped_column(
        Text,
        CheckConstraint(
            "issue_domain IN ('QUANTITY','PRESSURE','QUALITY','TIMING','INFRASTRUCTURE')",
            name="ck_wg03_category_domain",
        ),
        nullable=False,
    )
    health_risk: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    severity_weight: Mapped[float] = mapped_column(Numeric(4, 2), nullable=False)
    sla_hours: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    default_department: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))


class WaterComplaint(WgBase):
    __tablename__ = "wg_water_complaints"
    __table_args__ = (
        Index("ix_wg_complaints_ward_reported", "ward_no", text("reported_at DESC")),
        Index(
            "ix_wg_complaints_cluster",
            "ward_no",
            "locality_key",
            "category_code",
            text("reported_at DESC"),
        ),
        Index("ix_wg_complaints_status_reported", "status", text("reported_at DESC")),
        Index("ix_wg_complaints_reported", text("reported_at DESC")),
    )

    complaint_id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    external_ref: Mapped[str | None] = mapped_column(Text, unique=True, nullable=True)
    reported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ward_no: Mapped[int] = mapped_column(
        SmallInteger, ForeignKey("wg_ward_master.ward_no"), nullable=False
    )
    locality: Mapped[str | None] = mapped_column(Text, nullable=True)
    locality_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    category_code: Mapped[str] = mapped_column(
        Text, ForeignKey("wg_complaint_categories.category_code"), nullable=False
    )
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        Text,
        CheckConstraint(
            "status IN ('OPEN','ASSIGNED','IN_PROGRESS','RESOLVED','CLOSED')",
            name="ck_wg03_complaint_status",
        ),
        nullable=False,
        server_default=text("'OPEN'"),
    )
    latitude: Mapped[float | None] = mapped_column(
        Double,
        CheckConstraint("latitude IS NULL OR (latitude BETWEEN -90 AND 90)", name="ck_wg03_lat"),
        nullable=True,
    )
    longitude: Mapped[float | None] = mapped_column(
        Double,
        CheckConstraint(
            "longitude IS NULL OR (longitude BETWEEN -180 AND 180)", name="ck_wg03_lon"
        ),
        nullable=True,
    )
    department: Mapped[str | None] = mapped_column(Text, nullable=True)
    assigned_officer_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    assigned_officer_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    tank_id: Mapped[str | None] = mapped_column(Text, ForeignKey("wg_tanks.tank_id"), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reopened_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    source: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'manual'"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ComplaintRiskAlert(WgBase):
    __tablename__ = "wg_complaint_risk_alerts"
    __table_args__ = (
        Index("ix_wg_risk_alerts_status_sev", "status", "severity", text("raised_at DESC")),
        Index(
            "ux_wg_risk_alerts_active_dedupe",
            "dedupe_key",
            unique=True,
            postgresql_where=text("dedupe_key IS NOT NULL AND status <> 'RESOLVED'"),
        ),
    )

    risk_alert_id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    ward_no: Mapped[int] = mapped_column(
        SmallInteger, ForeignKey("wg_ward_master.ward_no"), nullable=False
    )
    locality_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    category_code: Mapped[str] = mapped_column(
        Text, ForeignKey("wg_complaint_categories.category_code"), nullable=False
    )
    tank_id: Mapped[str | None] = mapped_column(Text, ForeignKey("wg_tanks.tank_id"), nullable=True)
    signal_type: Mapped[str] = mapped_column(Text, nullable=False)
    severity: Mapped[str] = mapped_column(Text, nullable=False)
    health_risk: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    window_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    complaint_count: Mapped[int] = mapped_column(Integer, nullable=False)
    distinct_days: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    distinct_reporters_proxy: Mapped[int | None] = mapped_column(Integer, nullable=True)
    threshold_used: Mapped[int] = mapped_column(Integer, nullable=False)
    risk_score: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False)
    wg01_supply_hours_avg: Mapped[float | None] = mapped_column(Numeric(6, 2), nullable=True)
    wg01_lpcd_avg: Mapped[float | None] = mapped_column(Numeric(8, 1), nullable=True)
    linked_wg01_alert_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    status: Mapped[str] = mapped_column(
        Text,
        CheckConstraint("status IN ('OPEN','ACK','RESOLVED')", name="ck_wg03_risk_status"),
        nullable=False,
        server_default=text("'OPEN'"),
    )
    dedupe_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    raised_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    acknowledged_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ComplaintActionHistory(WgBase):
    __tablename__ = "wg_complaint_action_history"
    __table_args__ = (Index("ix_wg_complaint_actions_cid", "complaint_id", text("acted_at DESC")),)

    action_id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    complaint_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("wg_water_complaints.complaint_id", ondelete="CASCADE"),
        nullable=False,
    )
    action_type: Mapped[str] = mapped_column(Text, nullable=False)
    from_status: Mapped[str | None] = mapped_column(Text, nullable=True)
    to_status: Mapped[str | None] = mapped_column(Text, nullable=True)
    department: Mapped[str | None] = mapped_column(Text, nullable=True)
    actor_user_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    actor_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    acted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

