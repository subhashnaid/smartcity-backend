# schemas/dustbins.py

from pydantic import BaseModel, Field
from typing import List, Optional
from datetime import datetime
from uuid import UUID

# Import the Location class from the model file
from models.dustbins import Location

# --- Schemas for PostgreSQL CRUD ---

class DustbinBase(BaseModel):
    device_id: str
    title: Optional[str] = Field(None, example="Bin-RK-Beach-01")
    bin_height: float = Field(..., example=120.0)
    fire_alert_threshold_celsius: Optional[float] = Field(60.0)
    city: str = Field(..., example="Mangalagiri-Tadepalli")
    area: str = Field(..., example="City Park Entrance")
    location: Location
    channel_id: Optional[int] = Field(None, example=39, description="LORIOT device template ID (deviceTemplateId).")
    channel_name: Optional[str] = Field(None, example="India-IN865 3 channels 1")


class DustbinCreate(DustbinBase):
    device_id: str = Field(..., example="bin_rk_beach_01")
    # --- LoRaWAN OTAA fields (sent to LORIOT only, excluded from DB write) ---
    devEUI: str
    appEUI: str
    appKey: str
    deviceTemplateId: int


class DustbinUpdate(BaseModel):
    title: Optional[str] = None
    city: Optional[str] = None
    area: Optional[str] = None
    location: Optional[Location] = None
    bin_height: Optional[float] = None
    fire_alert_threshold_celsius: Optional[float] = None
    channel_id: Optional[int] = None
    channel_name: Optional[str] = None


class DustbinRead(DustbinBase):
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


# --- Schemas for the Final Dashboard Payload ---

class DustbinReading(BaseModel):
    """Defines the structure of raw sensor data read from InfluxDB."""
    distance_cm: Optional[float] = None
    temperature_celsius: Optional[float] = None
    tilt_tamper: Optional[str] = "unknown"
    battery_percent: Optional[float] = None
    device_status: Optional[str] = "unknown"
    node_type: Optional[str] = "sensor"


class RawMetrics(DustbinReading):
    timestamp: Optional[datetime] = None


class RealTimeKPIs(BaseModel):
    fill_level_percent: float
    is_overflow_alert: bool
    is_fire_alert: bool
    is_toppled: bool


class HistoricalKPIs(BaseModel):
    collection_frequency_per_week: int
    avg_full_to_empty_time_hours: float
    battery_life_forecast_days: float


class DustbinDashboard(DustbinBase):
    """The final, consolidated payload returned by the API."""
    raw_metrics: RawMetrics
    real_time_kpis: RealTimeKPIs
    historical_kpis: HistoricalKPIs

    class Config:
        from_attributes = True


class Message(BaseModel):
    message: str


# --- City-wide overview analytics ---

class DustbinOverviewAnalytics(BaseModel):
    city: str
    total_smart_bins: int = Field(..., example=50, description="Count of registered dustbin devices in the city.")
    active_smart_bins: int = Field(..., example=46, description="Bins that reported within the last 2 hours.")
    offline_smart_bins: int = Field(..., example=4)
    average_fill_level_percent: Optional[float] = Field(
        None, example=66.7, description="Average of bins with a cached reading. None if no bin has one yet."
    )
    overflow_bins: int = Field(..., example=8, description="Bins currently flagged is_overflow_alert (fill level > 95%).")
    collection_threshold_percent: float = Field(..., example=80.0, description="Fill level (%) at/above which a bin counts as requiring collection.")
    bins_requiring_collection: int = Field(..., example=8)


# --- Collection efficiency detail (GET /analytics/collection-efficiency) ---

class DustbinCollectionEfficiency(BaseModel):
    city: str
    window_days: int = Field(..., example=7)
    total_collections: int = Field(..., example=50)
    on_time_collections: int = Field(..., example=42)
    late_collections: int = Field(..., example=8)
    collection_efficiency_percent: Optional[float] = Field(
        None, example=84.0,
        description=(
            "Of all detected collection events city-wide in the window, the % that happened before the "
            "bin ever crossed the overflow threshold (on-time vs. total collections). None if there were "
            "no collection events in the window at all."
        ),
    )
    total_bins_in_city: int = Field(..., example=50)
    bins_never_collected_in_window: int = Field(
        ..., example=6, description="Bins with zero detected collections in the window — not reflected in the efficiency ratio above, since there's nothing to grade, but worth surfacing separately so neglected bins aren't invisible."
    )


# --- Bin status distribution (GET /analytics/status-distribution) ---

class DustbinStatusDistributionBuckets(BaseModel):
    normal: int = Field(..., example=85, description="Online, fill level below warning_threshold_percent.")
    warning: int = Field(..., example=35, description="Online, fill level at/above warning_threshold_percent but below collection_threshold_percent.")
    full: int = Field(..., example=8, description="Online, fill level at/above collection_threshold_percent.")
    offline: int = Field(..., example=0, description="Hasn't reported within the last 2 hours. Checked before fill level, so a stale bin's last-known reading can't misclassify it as Normal/Warning/Full.")


class DustbinStatusDistribution(BaseModel):
    city: str
    area: str
    total_bins: int = Field(..., example=128)
    warning_threshold_percent: float = Field(..., example=50.0)
    collection_threshold_percent: float = Field(..., example=80.0, description="Same threshold /analytics/overview uses for 'requires collection' — Full here means the same thing.")
    distribution: DustbinStatusDistributionBuckets


# --- Fill level / overflow trend (GET /analytics/trend) ---

class DustbinTrendPoint(BaseModel):
    timestamp: str = Field(
        ..., example="2026-05-16",
        description="Calendar date (YYYY-MM-DD), server-local. Unlike water-level-trend, every view here is one point per day — see DustbinTrend.view."
    )
    average_fill_level_percent: Optional[float] = Field(
        None, example=72.4, description="Average across bins with a daily-KPI row for this date. None if no bin reported that day."
    )
    overflow_bins_count: int = Field(..., example=110, description="Count of bins with an overflow alert on this date.")


class DustbinTrend(BaseModel):
    city: str
    area: str
    view: str = Field(
        ..., example="weekly",
        description="Resolution actually used: daily (1 day) | weekly (7 days) | monthly (30 days). Every view returns one point per calendar day."
    )
    trend: List[DustbinTrendPoint]