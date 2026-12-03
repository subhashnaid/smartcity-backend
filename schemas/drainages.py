# schemas/drainages.py

from pydantic import BaseModel, Field
from typing import List, Optional, Literal
from datetime import datetime
from uuid import UUID

from models.drainages import Location

SiltWasteLevel = Literal["none", "low", "moderate", "high", "severe"]
DrainConditionClass = Literal["Normal", "Warning", "Critical"]
MaintenanceStatus = Literal["none", "scheduled", "in_progress", "completed"]


# --- Schemas for PostgreSQL CRUD ---

class DrainageBase(BaseModel):
    device_id: str = Field(..., example="drain_07")
    title: Optional[str] = Field(None, example="Drain-MTMC-07")
    drain_height: float = Field(..., example=50.0, description="Total height of the drain pipe in cm.")
    critical_level_percent: Optional[float] = Field(90.0, example=85.0, description="Water level % for critical breach alerts.")
    city: str = Field(..., example="Mangalagiri-Tadepalli")
    area: str = Field(..., example="Rajarajeswari Nagar")
    location: Location
    channel_id: Optional[int] = Field(None, example=39, description="LORIOT device template ID (deviceTemplateId).")
    channel_name: Optional[str] = Field(None, example="India-IN865 3 channels 1")


class DrainageCreate(DrainageBase):
    device_id: str = Field(..., example="drain_07")
    # --- LoRaWAN OTAA fields (sent to LORIOT only, excluded from DB write) ---
    devEUI: str
    appEUI: str
    appKey: str
    deviceTemplateId: int


class DrainageUpdate(BaseModel):
    title: Optional[str] = None
    city: Optional[str] = None
    area: Optional[str] = None
    location: Optional[Location] = None
    drain_height: Optional[float] = None
    critical_level_percent: Optional[float] = None
    channel_id: Optional[int] = None
    channel_name: Optional[str] = None


class DrainageRead(DrainageBase):
    device_id: str
    id: UUID
    created_at: datetime
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class DownlinkPayload(BaseModel):
    port: int = Field(default=2, ge=1, le=223)
    priority: int = Field(default=0)
    confirmed: bool = Field(default=False)
    data: str = Field(..., description="Hex string payload, e.g., '01235f'")


class Message(BaseModel):
    message: str


# --- Schemas for the Final Dashboard Payload ---

class DrainageReading(BaseModel):
    """Defines the structure of raw sensor data read from InfluxDB."""
    distance_cm: Optional[float] = None
    temperature_celsius: Optional[float] = None
    tilt_tamper: Optional[str] = "unknown"
    battery_percent: Optional[float] = None
    device_status: Optional[str] = "unknown"
    node_type: Optional[str] = "sensor"


class RawMetrics(DrainageReading):
    timestamp: Optional[datetime] = None


class RealTimeKPIs(BaseModel):
    water_level_percent: float
    is_critical_breach: bool
    is_flood_warning: bool


class HistoricalKPIs(BaseModel):
    rate_of_rise_percent_per_min: float
    is_blockage_detected: bool
    battery_life_forecast_days: float


class DrainageDashboard(DrainageBase):
    """The final, consolidated payload returned by the API."""
    raw_metrics: RawMetrics
    real_time_kpis: RealTimeKPIs
    historical_kpis: HistoricalKPIs

    class Config:
        from_attributes = True


# --- City-wide overview analytics ---

class DrainageOverviewAnalytics(BaseModel):
    city: str
    total_drainages: int = Field(..., example=6, description="Count of registered drainage sensor devices in the city.")
    active_devices: int = Field(..., example=6, description="Devices that reported within the last 5 minutes.")
    offline_devices: int = Field(..., example=0)
    warning_threshold_percent: float = Field(..., example=70.0, description="Water level (%) at/above which a device counts as Warning.")
    critical_threshold_percent: float = Field(..., example=90.0, description="Water level (%) at/above which a device counts as Critical.")
    warning_alerts: int = Field(..., example=0, description="Devices with water level in [warning_threshold_percent, critical_threshold_percent).")
    critical_alerts: int = Field(
        ..., example=0,
        description="Devices with water level >= critical_threshold_percent, or flagged is_flood_warning (rapid rise) regardless of level."
    )


# --- Drainage status distribution (GET /analytics/status-distribution) ---

class DrainageStatusDistributionBuckets(BaseModel):
    normal: int = Field(..., example=70, description="Water level below warning_threshold_percent, no blockage detected.")
    warning: int = Field(..., example=12, description="Water level in [warning_threshold_percent, critical_threshold_percent), no blockage detected.")
    critical: int = Field(..., example=3, description="Water level >= critical_threshold_percent, or flagged is_flood_warning — checked before blockage, since a rapidly rising/near-full drain is the worse condition.")
    blocked: int = Field(..., example=1, description="is_blockage_detected, and not already counted as Critical.")


class DrainageStatusDistribution(BaseModel):
    city: str
    area: str
    total_drainages: int = Field(..., example=86)
    warning_threshold_percent: float = Field(..., example=70.0)
    critical_threshold_percent: float = Field(..., example=90.0)
    distribution: DrainageStatusDistributionBuckets


# --- Water level trend (GET /analytics/trend) ---

class DrainageTrendPoint(BaseModel):
    timestamp: str = Field(
        ..., example="2026-05-16",
        description="Calendar date (YYYY-MM-DD), server-local. Every view is one point per day — see DrainageTrend.view."
    )
    average_water_level_percent: Optional[float] = Field(
        None, example=34.5, description="Average across devices with a daily-KPI row for this date. None if no device reported that day."
    )


class DrainageTrend(BaseModel):
    city: str
    area: str
    view: str = Field(
        ..., example="weekly",
        description="Resolution actually used: daily (1 day) | weekly (7 days) | monthly (30 days). Every view returns one point per calendar day."
    )
    trend: List[DrainageTrendPoint]


# --- UF-03: Drain Condition Monitoring, Inspections & Maintenance ---

class DrainInspectionCreate(BaseModel):
    inspector_name: Optional[str] = Field(None, description="Defaults to current logged-in operator if omitted.")
    silt_level: SiltWasteLevel = Field("none")
    silt_depth_cm: float = Field(0.0, ge=0.0, le=500.0)
    solid_waste_level: SiltWasteLevel = Field("none")
    blockage_observed: bool = Field(False)
    blockage_location: Optional[str] = Field(None, max_length=250)
    maintenance_status: MaintenanceStatus = Field("none")
    cleaning_performed: bool = Field(False)
    cleaned_by: Optional[str] = Field(None, max_length=120)
    notes: Optional[str] = Field(None, max_length=1000)


class DrainInspectionUpdate(BaseModel):
    maintenance_status: Optional[MaintenanceStatus] = None
    cleaning_performed: Optional[bool] = None
    cleaned_by: Optional[str] = Field(None, max_length=120)
    silt_level: Optional[SiltWasteLevel] = None
    silt_depth_cm: Optional[float] = Field(None, ge=0.0, le=500.0)
    solid_waste_level: Optional[SiltWasteLevel] = None
    blockage_observed: Optional[bool] = None
    blockage_location: Optional[str] = Field(None, max_length=250)
    notes: Optional[str] = Field(None, max_length=1000)


class DrainInspectionRead(BaseModel):
    id: UUID
    device_id: str
    drain_title: Optional[str] = None
    city: Optional[str] = None
    area: Optional[str] = None
    inspector_name: str
    inspected_at: datetime
    silt_level: str
    silt_depth_cm: float
    solid_waste_level: str
    blockage_observed: bool
    blockage_location: Optional[str] = None
    observed_condition: str
    maintenance_status: str
    cleaning_performed: bool
    cleaned_at: Optional[datetime] = None
    cleaned_by: Optional[str] = None
    notes: Optional[str] = None
    created_at: datetime

    class Config:
        from_attributes = True


class DrainConditionAlertRead(BaseModel):
    id: UUID
    device_id: str
    drain_title: Optional[str] = None
    city: Optional[str] = None
    area: Optional[str] = None
    alert_type: str
    severity: str
    title: str
    description: str
    is_active: bool
    acknowledged_at: Optional[datetime] = None
    acknowledged_by: Optional[str] = None
    resolved_at: Optional[datetime] = None
    created_at: datetime

    class Config:
        from_attributes = True


class DrainConditionAssessment(BaseModel):
    device_id: str
    title: str
    city: str
    area: str
    location: Location
    condition_class: DrainConditionClass
    risk_score: int = Field(..., ge=0, le=100)
    priority_rank: int
    water_level_percent: float
    drain_height: float
    critical_level_percent: float
    rate_of_rise_percent_per_min: float
    is_blockage_detected: bool
    blockage_reason: Optional[str] = None
    silt_level: str
    silt_depth_cm: float
    solid_waste_level: str
    maintenance_status: str
    last_inspected_at: Optional[datetime] = None
    last_cleaned_at: Optional[datetime] = None
    active_alerts_count: int
    recommended_action: str


class DrainConditionOverview(BaseModel):
    total_drains: int
    normal_count: int
    warning_count: int
    critical_count: int
    suspected_blockages: int
    pending_maintenance: int
    active_condition_alerts: int


class DrainageMaintenancePriorityResponse(BaseModel):
    city: str
    area: Optional[str] = None
    overview: DrainConditionOverview
    assessments: List[DrainConditionAssessment]