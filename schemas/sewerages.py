# schemas/sewerages.py

from pydantic import BaseModel, Field
from typing import List, Optional, Literal
from datetime import datetime
from uuid import UUID

from models.sewerages import Location

AccumulationLevel = Literal["none", "low", "moderate", "high", "severe"]
OverflowRiskClass = Literal["Normal", "Warning", "Critical"]
ManholeCondition = Literal["Good", "Fair", "Damaged", "Structural Defect"]
MaintenanceActivity = Literal["inspection", "cleaning", "desilting", "blockage_removal", "repair"]
MaintenanceStatus = Literal["none", "scheduled", "in_progress", "completed"]


class SewerManholeBase(BaseModel):
    device_id: str = Field(..., example="sew_mtmc_01")
    title: Optional[str] = Field(None, example="Manhole MH-01 - Rajarajeswari Nagar")
    manhole_depth: float = Field(250.0, gt=0, example=250.0, description="Total depth of manhole in cm.")
    warning_level_percent: Optional[float] = Field(70.0, ge=0, le=100)
    critical_level_percent: Optional[float] = Field(85.0, ge=0, le=100)
    city: str = Field(..., example="Mangalagiri-Tadepalli")
    area: str = Field(..., example="Rajarajeswari Nagar")
    location: Location
    channel_id: Optional[int] = Field(None)
    channel_name: Optional[str] = Field(None)


class SewerManholeCreate(SewerManholeBase):
    devEUI: Optional[str] = None
    appEUI: Optional[str] = None
    appKey: Optional[str] = None
    deviceTemplateId: Optional[int] = None


class SewerManholeUpdate(BaseModel):
    title: Optional[str] = None
    city: Optional[str] = None
    area: Optional[str] = None
    location: Optional[Location] = None
    manhole_depth: Optional[float] = Field(None, gt=0)
    warning_level_percent: Optional[float] = Field(None, ge=0, le=100)
    critical_level_percent: Optional[float] = Field(None, ge=0, le=100)
    channel_id: Optional[int] = None
    channel_name: Optional[str] = None


class SewerManholeRead(SewerManholeBase):
    device_id: str
    id: UUID
    status: str
    created_at: datetime
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class SewerRawMetrics(BaseModel):
    distance_cm: Optional[float] = None
    temperature_celsius: Optional[float] = None
    tilt_tamper: Optional[str] = "unknown"
    battery_percent: Optional[float] = None
    device_status: Optional[str] = "online"
    node_type: Optional[str] = "sewer_manhole"
    timestamp: Optional[datetime] = None


class SewerRealTimeKPIs(BaseModel):
    sewage_level_percent: float
    is_critical_overflow: bool
    is_overflow_warning: bool
    is_abnormal_rise: bool
    overflow_risk_class: OverflowRiskClass


class SewerHistoricalKPIs(BaseModel):
    rate_of_rise_percent_per_min: float
    is_blockage_detected: bool
    battery_life_forecast_days: float


class SewerManholeDashboard(SewerManholeBase):
    status: str = "online"
    raw_metrics: SewerRawMetrics
    real_time_kpis: SewerRealTimeKPIs
    historical_kpis: SewerHistoricalKPIs

    class Config:
        from_attributes = True


class SewerOverviewAnalytics(BaseModel):
    city: str
    area: Optional[str] = None
    total_manholes: int
    active_devices: int
    offline_devices: int
    normal_count: int
    warning_count: int
    critical_count: int
    suspected_blockages: int
    abnormal_rising_count: int
    pending_maintenance: int
    avg_sewage_level_percent: float


class SewerRiskDistributionBuckets(BaseModel):
    normal: int
    warning: int
    critical: int
    blocked: int


class SewerRiskDistribution(BaseModel):
    city: str
    area: Optional[str] = None
    total_manholes: int
    distribution: SewerRiskDistributionBuckets


class SewerTrendPoint(BaseModel):
    timestamp: str
    average_sewage_level_percent: Optional[float] = None


class SewerTrend(BaseModel):
    city: str
    area: Optional[str] = None
    view: str
    trend: List[SewerTrendPoint]


class SewerInspectionCreate(BaseModel):
    inspector_name: Optional[str] = None
    manhole_condition: ManholeCondition = Field("Good")
    silt_level: AccumulationLevel = Field("none")
    silt_depth_cm: float = Field(0.0, ge=0.0, le=500.0)
    grease_debris_level: AccumulationLevel = Field("none")
    blockage_observed: bool = Field(False)
    blockage_location: Optional[str] = Field(None, max_length=250)
    maintenance_activity: MaintenanceActivity = Field("inspection")
    maintenance_status: MaintenanceStatus = Field("none")
    cleaning_performed: bool = Field(False)
    cleaned_by: Optional[str] = Field(None, max_length=120)
    notes: Optional[str] = Field(None, max_length=1000)


class SewerInspectionUpdate(BaseModel):
    manhole_condition: Optional[ManholeCondition] = None
    maintenance_activity: Optional[MaintenanceActivity] = None
    maintenance_status: Optional[MaintenanceStatus] = None
    cleaning_performed: Optional[bool] = None
    cleaned_by: Optional[str] = Field(None, max_length=120)
    silt_level: Optional[AccumulationLevel] = None
    silt_depth_cm: Optional[float] = Field(None, ge=0.0, le=500.0)
    grease_debris_level: Optional[AccumulationLevel] = None
    blockage_observed: Optional[bool] = None
    blockage_location: Optional[str] = Field(None, max_length=250)
    notes: Optional[str] = Field(None, max_length=1000)


class SewerInspectionRead(BaseModel):
    id: UUID
    device_id: str
    manhole_title: Optional[str] = None
    city: Optional[str] = None
    area: Optional[str] = None
    inspector_name: str
    inspected_at: datetime
    manhole_condition: str
    silt_level: str
    silt_depth_cm: float
    grease_debris_level: str
    blockage_observed: bool
    blockage_location: Optional[str] = None
    observed_risk_class: str
    maintenance_activity: str
    maintenance_status: str
    cleaning_performed: bool
    cleaned_at: Optional[datetime] = None
    cleaned_by: Optional[str] = None
    notes: Optional[str] = None
    created_at: datetime

    class Config:
        from_attributes = True


class SewerAssessment(BaseModel):
    device_id: str
    title: str
    city: str
    area: str
    location: Location
    sensor_status: str
    overflow_risk_class: OverflowRiskClass
    risk_score: int = Field(..., ge=0, le=100)
    priority_rank: int
    sewage_level_percent: float
    manhole_depth: float
    warning_level_percent: float
    critical_level_percent: float
    rate_of_rise_percent_per_min: float
    is_abnormal_rise: bool
    is_blockage_detected: bool
    blockage_reason: Optional[str] = None
    manhole_condition: str
    silt_level: AccumulationLevel
    silt_depth_cm: float
    grease_debris_level: AccumulationLevel
    maintenance_activity: str
    maintenance_status: MaintenanceStatus
    last_inspected_at: Optional[datetime] = None
    last_cleaned_at: Optional[datetime] = None
    recommended_action: str


class SewerMaintenancePriorityOverview(BaseModel):
    total_manholes: int
    normal_count: int
    warning_count: int
    critical_count: int
    suspected_blockages: int
    abnormal_rising_count: int
    pending_maintenance: int


class SewerMaintenancePriorityResponse(BaseModel):
    city: str
    area: Optional[str] = None
    overview: SewerMaintenancePriorityOverview
    assessments: List[SewerAssessment]
