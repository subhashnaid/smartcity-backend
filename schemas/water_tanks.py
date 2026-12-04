# schemas/water_tanks.py

from pydantic import BaseModel, ConfigDict, Field
from typing import Any, List, Literal, Optional
from datetime import date, datetime
from uuid import UUID

# Import the Location class from the model file
from models.water_tanks import Location
from services.wg01_calc_types import IndicatorClassification

# --- Schemas for PostgreSQL CRUD ---

class WaterTankBase(BaseModel):
    device_id: str
    title: str = Field(..., example="Water Tank 1")
    tank_height: float = Field(..., example=150.0)
    tank_capacity: float = Field(..., example=1000.0)
    city: str = Field(..., example="Mangalagiri-Tadepalli")
    area: str = Field(..., example="Rajarajeswari Nagar")
    location: Location
    channel_id: Optional[int] = Field(None, example=39, description="LORIOT device template ID (deviceTemplateId).")
    channel_name: Optional[str] = Field(None, example="India-IN865 3 channels 1")


class WaterTankCreate(WaterTankBase):
    device_id: str = Field(..., example="tank_mtmc_01")
    devEUI: str
    appEUI: str
    appKey: str
    deviceTemplateId: int

class WaterTankUpdate(BaseModel):
    title: Optional[str] = None
    city: Optional[str] = None
    area: Optional[str] = None
    location: Optional[Location] = None
    tank_height: Optional[float] = None
    tank_capacity: Optional[float] = None
    channel_id: Optional[int] = None
    channel_name: Optional[str] = None


class DownlinkPayload(BaseModel):
    port: int = Field(default=2, ge=1, le=223)
    priority: int = Field(default=0)
    confirmed: bool = Field(default=False)
    data: str = Field(..., description="Hex string payload, e.g., '01235f'")

class RealTimeKPIs(BaseModel):
    fill_level_percent: float
    is_overflow_incident: bool
    is_leak_incident: bool

class HistoricalKPIs(BaseModel):
    daily_water_consumption_liters: float
    refill_frequency_per_week: int
    battery_life_forecast_days: float

class WaterTankRead(WaterTankBase):
    device_id: str
    id: UUID
    created_at: datetime
    updated_at: Optional[datetime] = None
    
    class Config:
        from_attributes = True

class Message(BaseModel):
    message: str

# --- Schemas for the Final Dashboard Payload ---

class WaterTankReading(BaseModel):
    """
    Defines the structure of raw sensor data read from InfluxDB.
    """
    distance_cm: Optional[float] = None
    temperature_celsius: Optional[float] = None
    tilt_tamper: Optional[str] = "unknown"
    battery_percent: Optional[float] = None
    device_status: Optional[str] = "unknown"
    node_type: Optional[str] = "sensor"


class RawMetrics(WaterTankReading):
    timestamp: Optional[datetime] = None

class WaterTankDashboard(WaterTankBase):
    """The final, consolidated payload returned by the API."""
    raw_metrics: RawMetrics
    real_time_kpis: RealTimeKPIs
    historical_kpis: HistoricalKPIs

    class Config:
        from_attributes = True

# --- City-wide overview analytics ---

class WaterTankOverviewAnalytics(BaseModel):
    city: str
    total_tanks: int = Field(..., example=25, description="Count of registered tank devices in the city.")
    low_water_tanks: int = Field(..., example=2, description="Tanks with fill level below low_water_threshold_percent.")
    low_water_threshold_percent: float = Field(..., example=20.0)
    critical_water_tanks: int = Field(..., example=0, description="Tanks with fill level below critical_water_threshold_percent (a stricter subset of low_water_tanks).")
    critical_water_threshold_percent: float = Field(..., example=5.0)
    online_devices: int = Field(..., example=23, description="Tanks that reported within the last 2 hours.")
    offline_devices: int = Field(..., example=2)

# --- Area-wise water level trend (daily / weekly / monthly views) ---

class WaterLevelTrendPoint(BaseModel):
    timestamp: str = Field(
        ..., example="2026-07-14T02:00:00+05:30",
        description="ISO 8601 bucket start for daily/weekly views; 'YYYY-MM-DD' for monthly."
    )
    average_fill_percent: Optional[float] = Field(
        None, example=63.8, description="None if no tank reported any data in this bucket — render as a gap, not zero."
    )
    min_fill_percent: Optional[float] = Field(None, example=58.0, description="Populated for the monthly view only.")
    max_fill_percent: Optional[float] = Field(None, example=71.2, description="Populated for the monthly view only.")

class WaterLevelTrendResponse(BaseModel):
    city: str
    area: str
    view: str = Field(..., example="weekly", description="Resolution actually used: daily | weekly | monthly.")
    trend: List[WaterLevelTrendPoint]

# --- City-wide storage & consumption ---

class WaterStorageAnalytics(BaseModel):
    city: str
    total_tanks: int
    reporting_tanks: int = Field(
        ..., example=124, description="Tanks with a reading in the last 48h — current_storage_percent is computed against only these."
    )
    total_capacity_liters: float = Field(..., example=756800.0, description="Capacity of every registered tank, reporting or not.")
    current_storage_liters: float = Field(..., example=482300.0)
    current_storage_percent: float = Field(
        ..., example=63.8, description="current_storage_liters as a % of reporting_tanks' capacity, not total_capacity_liters — so a batch of silent devices doesn't deflate this number."
    )
    today_consumption_liters: float = Field(..., example=72000.0)
    yesterday_consumption_liters: float = Field(..., example=66300.0)
    consumption_change_percent: float = Field(
        ..., example=8.6, description="Percent change of today's consumption vs. yesterday's."
    )

# --- City-wide storage distribution (histogram) ---

class WaterStorageDistributionBuckets(BaseModel):
    low_level: int = Field(..., example=12, description="Fill level 0-25%.")
    medium_level: int = Field(..., example=34, description="Fill level 26-50%.")
    normal_level: int = Field(..., example=56, description="Fill level 51-75%.")
    high_level: int = Field(..., example=20, description="Fill level 76-100%.")
    unknown: int = Field(
        ..., example=6, description="No cached reading yet — kept separate so new/offline devices don't inflate 'low'."
    )

class WaterStorageDistribution(BaseModel):
    city: str
    area: Optional[str] = Field(None, description="Echoes the area filter actually applied. None means city-wide (no area filter was given).")
    total_tanks: int
    distribution: WaterStorageDistributionBuckets


# ─────────────────────────────────────────────────────────────────────────────
# Water Supply Governance (WG-01) & Grievance Clustering (WG-03) Schemas
# ─────────────────────────────────────────────────────────────────────────────

class IndicatorSchema(BaseModel):
    value: float | None
    confidence: Literal["HIGH", "LOW", "NONE"]
    provenance: str = "ESTIMATED (ultrasonic mass balance)"
    classification: IndicatorClassification = "ESTIMATED"


class UnavailableIndicatorSchema(BaseModel):
    value: float | None = None
    classification: IndicatorClassification = "NOT_AVAILABLE"
    reason: str
    required_sensor: str


class MetTotalSchema(BaseModel):
    met: int
    total: int


class OnlineTotalSchema(BaseModel):
    online: int
    total: int


def default_kpi_field_classifications() -> dict[str, IndicatorClassification]:
    return {
        "distance_cm": "MEASURED",
        "last_seen": "MEASURED",
        "level_m": "CALCULATED",
        "volume_kl": "CALCULATED",
        "fill_pct": "CALCULATED",
        "est_inflow_kl": "ESTIMATED",
        "est_outflow_kl": "ESTIMATED",
        "ward_allocation_kl": "ESTIMATED",
        "hours_of_supply": "ESTIMATED",
        "lpcd": "ESTIMATED",
        "availability_forecast": "NOT_AVAILABLE",
        "actual_ward_delivery": "NOT_AVAILABLE",
        "actual_household_consumption": "NOT_AVAILABLE",
    }


class KpisResponse(BaseModel):
    date: date
    city_lpcd: IndicatorSchema
    pop_weighted_hours: IndicatorSchema
    wards_meeting_lpcd: MetTotalSchema
    wards_meeting_hours: MetTotalSchema
    sensors_online: OnlineTotalSchema
    data_completeness_pct: float
    benchmarks: dict[str, float]
    as_of: datetime
    provenance: str = "OBSERVED"
    field_classifications: dict[str, IndicatorClassification] = Field(
        default_factory=default_kpi_field_classifications
    )
    actual_ward_delivery: UnavailableIndicatorSchema = Field(
        default_factory=lambda: UnavailableIndicatorSchema(
            reason="Ward inlet ultrasonic clamp-on flow meters are not installed.",
            required_sensor="Ward Inlet Ultrasonic Flow Meter",
        )
    )
    actual_household_consumption: UnavailableIndicatorSchema = Field(
        default_factory=lambda: UnavailableIndicatorSchema(
            reason="Household smart water meters are not installed.",
            required_sensor="Household Smart Water Meter (AMI/AMR)",
        )
    )
    availability_forecast: UnavailableIndicatorSchema = Field(
        default_factory=lambda: UnavailableIndicatorSchema(
            reason="No trained demand/storage forecast model is active.",
            required_sensor="Trained Forecast Model",
        )
    )


class WardSummarySchema(BaseModel):
    ward_no: int
    ward_name: str
    ward_area_km2: float | None = None
    population: int
    households: int | None = None
    water_connections: int | None = None
    water_pipeline_length_km: float | None = None
    centroid_lat: float | None = None
    centroid_lon: float | None = None
    data_year: int | None = None
    tank_id: str | None = None
    tank_name: str | None = None
    share_pct: float | None = None
    latest_date: date | None = None
    lpcd: float | None = None
    hours_of_supply: int | None = None
    data_completeness_pct: float | None = None
    confidence: Literal["HIGH", "LOW", "NONE"] = "NONE"
    meets_lpcd_benchmark: bool | None = None
    meets_hours_benchmark: bool | None = None
    provenance: str = "ESTIMATED"
    classification: IndicatorClassification = "ESTIMATED"
    allocation_valid: bool = True
    allocation_note: str | None = None
    actual_ward_delivery_kl: float | None = None
    actual_household_consumption_kl: float | None = None


class WardHourlySchema(BaseModel):
    ward_no: int
    tank_id: str
    ts: datetime
    supplied_kl: float | None = None
    is_supplying: bool | None = None
    confidence: str | None = None
    population_served: int | None = None
    provenance: str = "ESTIMATED"
    classification: IndicatorClassification = "ESTIMATED"


class TankSummarySchema(BaseModel):
    tank_id: str
    tank_name: str
    tank_type: str | None = None
    capacity_kl: float
    max_water_depth_m: float
    tank_cross_section_m2: float
    sensor_mount_height_m: float
    sensor_blind_zone_cm: float
    sensor_max_range_cm: float
    latitude: float | None = None
    longitude: float | None = None
    device_id: str
    deveui: str | None = None
    commissioned_on: date | None = None
    known_fill_hours: str | None = None
    known_supply_hours: str | None = None
    is_active: bool
    latest_fill_pct: float | None = None
    latest_level_m: float | None = None
    latest_volume_kl: float | None = None
    latest_distance_cm: float | None = None
    latest_temperature_c: float | None = None
    latest_data_quality: str | None = None
    wards_count: int = 0
    population_served: int = 0
    last_seen: datetime | None = None
    battery_v: float | None = None
    battery_percent: float | None = None
    rssi_dbm: int | None = None
    status: Literal["ONLINE", "OFFLINE", "STUCK", "INACTIVE"]
    classification: IndicatorClassification = "CALCULATED"


ComplaintStatus = Literal["OPEN", "ASSIGNED", "IN_PROGRESS", "RESOLVED", "CLOSED"]
RiskSeverity = Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
AlertStatus = Literal["OPEN", "ACK", "RESOLVED"]
SignalType = Literal[
    "REPEATED_WARD_SPIKE",
    "LOCALITY_CLUSTER",
    "CHRONIC_LOW_PRESSURE",
    "QUALITY_CLUSTER",
    "RECURRENCE_AFTER_RESOLUTION",
    "WG01_UNCORROBORATED_GAP",
    "WG01_CORROBORATED",
]
CorroborationStatus = Literal[
    "WG01_CORROBORATED",
    "WG01_UNCORROBORATED_GAP",
    "NOT_OBSERVABLE",
    "INSUFFICIENT_DATA",
]


class ComplaintCategorySchema(BaseModel):
    category_code: str
    label: str
    issue_domain: str
    health_risk: bool
    severity_weight: float
    sla_hours: int
    default_department: str
    is_active: bool


class ComplaintCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    external_ref: str | None = None
    reported_at: datetime
    ward_no: int | None = Field(default=None, ge=1)
    locality: str | None = None
    category_code: str
    description: str | None = None
    latitude: float | None = Field(default=None, ge=-90.0, le=90.0)
    longitude: float | None = Field(default=None, ge=-180.0, le=180.0)
    department: str | None = None
    assigned_officer_id: str | None = None
    assigned_officer_name: str | None = None
    tank_id: str | None = None
    source: str = "manual"


class ComplaintBatchRequest(BaseModel):
    complaints: list[ComplaintCreateRequest] = Field(..., max_length=1000)


class ComplaintPatchRequest(BaseModel):
    status: ComplaintStatus | None = None
    department: str | None = None
    assigned_officer_id: str | None = None
    assigned_officer_name: str | None = None
    notes: str | None = None


class ComplaintActionSchema(BaseModel):
    action_id: int
    complaint_id: int
    action_type: str
    from_status: str | None = None
    to_status: str | None = None
    department: str | None = None
    actor_user_id: str | None = None
    actor_name: str | None = None
    notes: str | None = None
    acted_at: datetime


class ComplaintSchema(BaseModel):
    complaint_id: int
    external_ref: str | None = None
    reported_at: datetime
    ward_no: int
    ward_name: str | None = None
    locality: str | None = None
    locality_key: str | None = None
    category_code: str
    category_label: str | None = None
    health_risk: bool = False
    description: str | None = None
    status: ComplaintStatus
    latitude: float | None = None
    longitude: float | None = None
    department: str | None = None
    assigned_officer_id: str | None = None
    assigned_officer_name: str | None = None
    tank_id: str | None = None
    resolved_at: datetime | None = None
    closed_at: datetime | None = None
    reopened_count: int = 0
    source: str = "manual"
    created_at: datetime
    updated_at: datetime


class ComplaintsPageResponse(BaseModel):
    items: list[ComplaintSchema]
    total: int
    limit: int
    offset: int


class BatchComplaintItemResult(BaseModel):
    row_index: int
    external_ref: str | None = None
    outcome: Literal["created", "duplicate", "rejected"]
    complaint_id: int | None = None
    ward_no: int | None = None
    reason: str | None = None


class BatchComplaintsResponse(BaseModel):
    created_count: int
    duplicate_count: int
    rejected_count: int
    results: list[BatchComplaintItemResult]


class RiskAlertSchema(BaseModel):
    risk_alert_id: int
    ward_no: int
    ward_name: str | None = None
    locality_key: str | None = None
    category_code: str
    tank_id: str | None = None
    signal_type: SignalType
    severity: RiskSeverity
    health_risk: bool
    window_start: datetime
    window_end: datetime
    complaint_count: int
    distinct_days: int
    distinct_reporters_proxy: int | None = None
    threshold_used: int
    risk_score: float
    wg01_supply_hours_avg: float | None = None
    wg01_lpcd_avg: float | None = None
    linked_wg01_alert_id: int | None = None
    status: AlertStatus
    dedupe_key: str | None = None
    payload: dict[str, Any] | None = None
    raised_at: datetime
    acknowledged_by: str | None = None
    acknowledged_at: datetime | None = None
    resolved_at: datetime | None = None


class RiskAlertsPageResponse(BaseModel):
    items: list[RiskAlertSchema]
    next_cursor: str | None = None


class Wg03KpisResponse(BaseModel):
    as_of: datetime
    total_complaints: int
    open_complaints: int
    resolved_complaints: int
    avg_resolution_hours: float | None = None
    sla_breach_pct: float
    open_risk_alerts: int
    critical_or_high_alerts: int
    health_risk_clusters: int
    reopened_complaints: int


class TrendBucketSchema(BaseModel):
    bucket: str
    ward_no: int | None = None
    category_code: str | None = None
    total_complaints: int
    open_complaints: int
    health_risk_complaints: int


class HotspotSchema(BaseModel):
    ward_no: int
    ward_name: str | None = None
    locality_key: str | None = None
    category_code: str
    category_label: str | None = None
    signal_type: SignalType
    severity: RiskSeverity
    health_risk: bool
    is_emerging: bool
    has_recurrence: bool
    complaint_count: int
    distinct_days: int
    last_3d_count: int
    prev_3d_count: int
    risk_score: float
    centroid_lat: float | None = None
    centroid_lon: float | None = None
    tank_id: str | None = None
    corroboration_status: CorroborationStatus
    wg01_supply_hours_avg: float | None = None
    wg01_lpcd_avg: float | None = None
    linked_wg01_alert_id: int | None = None
    explanation: str
    window_start: datetime
    window_end: datetime


class WardCorrelationDayPoint(BaseModel):
    date: date
    complaint_count: int
    health_risk_complaints: int
    wg01_hours_of_supply: float | None = None
    wg01_lpcd: float | None = None
    wg01_alert_types: list[str] = Field(default_factory=list)


class WardCorrelationResponse(BaseModel):
    ward_no: int
    ward_name: str
    tank_id: str | None = None
    corroboration_summary: CorroborationStatus
    explanation: str
    open_risk_alerts: int
    timeline: list[WardCorrelationDayPoint]
    hotspots: list[HotspotSchema]


class EvaluateResponse(BaseModel):
    evaluated_at: datetime
    clusters_detected: int
    alerts_created: int
    alerts_auto_resolved: int
    mirrored_to_wg01: int


class Wg01OverviewResponse(BaseModel):
    kpis: KpisResponse | None = None
    tanks: list[TankSummarySchema] = Field(default_factory=list)
    wards: list[WardSummarySchema] = Field(default_factory=list)


class Wg03OverviewResponse(BaseModel):
    categories: list[ComplaintCategorySchema] = Field(default_factory=list)
    kpis: Wg03KpisResponse
    hotspots: list[HotspotSchema] = Field(default_factory=list)
    trends: list[TrendBucketSchema] = Field(default_factory=list)

