# schemas/parking.py

from pydantic import BaseModel, Field
from typing import List, Optional
from datetime import datetime, date, time
from uuid import UUID
from models.parking import Location

# --- Base and CRUD Schemas ---

class ParkingSlotBase(BaseModel):
    # This defines the core device info with a specific order
    device_id: str = Field(..., example="parking_01")
    title: Optional[str] = Field(None, example="Parking-Zone1-Slot-01")
    parking_tariff_per_hour: Optional[float] = Field(0.0, example=50.0)
    city: str = Field(..., example="Mangalagiri-Tadepalli")
    area: str = Field(..., example="Rajarajeswari Nagar")
    zone: str = Field(..., example="Zone 1")
    location: Location
    channel_id: Optional[int] = Field(None, example=39, description="LORIOT device template ID (deviceTemplateId).")
    channel_name: Optional[str] = Field(None, example="India-IN865 3 channels 1")

class ParkingSlotCreate(ParkingSlotBase):
    # --- LoRaWAN OTAA fields (sent to LORIOT only, excluded from DB write) ---
    devEUI: str
    appEUI: str
    appKey: str
    deviceTemplateId: int

class ParkingSlotUpdate(BaseModel):
    title: Optional[str] = None
    city: Optional[str] = None
    area: Optional[str] = None
    zone: Optional[str] = None
    location: Optional[Location] = None
    parking_tariff_per_hour: Optional[float] = None
    channel_id: Optional[int] = None
    channel_name: Optional[str] = None

class ParkingSlotRead(ParkingSlotBase):
    id: UUID
    booking_status: str = "available"
    created_at: datetime
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True

class Message(BaseModel):
    message: str

class DownlinkPayload(BaseModel):
    port: int = Field(default=2, ge=1, le=223)
    priority: int = Field(default=0)
    confirmed: bool = Field(default=False)
    data: str = Field(..., description="Hex string payload, e.g., '01235f'")

# --- Schemas for Zone-Wise Dashboard (High-Level) ---

class ZoneKPIs(BaseModel):
    total_slots: int
    available_slots: int = 0          # green — nothing booked today, not occupied
    partially_booked_slots: int = 0   # orange — some hours booked today, some still free
    occupied_slots: int               # red — physically occupied now, or booked the full 24h
    current_occupancy_percent: float
    peak_hour_utilization: str = Field(..., example="4 PM - 6 PM")

class ParkingZoneDashboard(BaseModel):
    # This schema now includes location and tariff for the zone view
    city: str
    area: str
    zone: str
    location: Location
    parking_tariff_per_hour: float
    date: date
    kpis: ZoneKPIs

# --- NEW: Schemas for the Detailed Single-Device Dashboard ---

class ParkingReading(BaseModel):
    """ Defines raw data from a single parking sensor. """
    occupied: bool
    battery_percent: float
    device_status: str = "unknown"
    node_type: str = Field("unknown", example="magnetometer")

class RawMetrics(ParkingReading):
    timestamp: Optional[datetime] = None

class RealTimeKPIs(BaseModel):
    is_occupied: bool

class HistoricalKPIs(BaseModel):
    # average_dwell_time_minutes: float
    # turnover_rate_per_day: float
    battery_life_forecast_days: float

class ParkingSlotDashboard(ParkingSlotBase):
    """ The final, flattened payload for a single device (replaces ParkingSlotDetail). """
    booking_status: str = "available"
    raw_metrics: RawMetrics
    real_time_kpis: RealTimeKPIs
    historical_kpis: HistoricalKPIs

    class Config:
        from_attributes = True

# --- Booking Schemas ---

class BookingCreate(BaseModel):
    customer_name: str = Field(..., example="John Doe")
    customer_email: str = Field(..., example="john@example.com")
    customer_phone: str = Field(..., example="+91 98765 43210")
    vehicle_number: str = Field(..., example="KA 01 AB 1234")
    booking_date: date = Field(..., example="2026-07-20")
    from_time: time = Field(..., example="14:00")
    to_time: time = Field(..., example="16:00")

class BookingRead(BaseModel):
    id: UUID
    device_id: str
    city: str
    area: str
    zone: str
    customer_name: str
    customer_email: str
    customer_phone: str
    vehicle_number: str
    booking_date: date
    from_time: time
    to_time: time
    rate_per_hour: float
    total_amount: float
    status: str
    created_at: datetime

    class Config:
        from_attributes = True

# --- Zone Availability (per-slot, per-date booking status, for the booking dialog) ---

class SlotAvailability(BaseModel):
    device_id: str
    title: Optional[str] = None
    parking_tariff_per_hour: float
    bookings_for_date: List[BookingRead] = []
    booked_hours: float = 0.0
    # green = nothing booked that date, orange = partially booked (some
    # hours still free), red = booked_hours >= 24 (fully booked that date).
    availability_status: str = "green"

class ZoneAvailability(BaseModel):
    city: str
    area: str
    zone: str
    booking_date: date
    slots: List[SlotAvailability]


# --- City-wide overview analytics (GET /analytics/overview) ---

class ParkingOverviewAnalytics(BaseModel):
    city: str
    total_zones: int = Field(..., example=8, description="Count of distinct zones among the city's registered slots.")
    total_slots: int = Field(..., example=250, description="Count of registered parking slot devices in the city.")
    available_slots: int = Field(..., example=70)
    occupied_slots: int = Field(
        ..., example=180,
        description="Physically occupied right now (sensor reading) OR booked the full 24h today — same rule used by the zone dashboard, sensor takes priority over booking_status."
    )
    average_occupancy_rate_percent: float = Field(..., example=72.0, description="(occupied_slots / total_slots) * 100.")
    turnover_window_days: int = Field(..., example=7, description="Trailing window used to compute turnover_rate_per_day.")
    turnover_rate_per_day: float = Field(
        ..., example=2.0,
        description="Average number of new occupancy sessions (vehicle arrivals) per slot per day, over turnover_window_days."
    )


# --- Occupancy trend (GET /analytics/trend) ---

class ParkingTrendPoint(BaseModel):
    timestamp: str = Field(
        ..., example="2026-05-16",
        description="Calendar date (YYYY-MM-DD), server-local. Every view is one point per day — see ParkingTrend.view."
    )
    average_occupancy_percent: Optional[float] = Field(
        None, example=68.4, description="Average across slots with a daily-KPI row for this date. None if no slot reported that day."
    )


class ParkingTrend(BaseModel):
    city: str
    area: Optional[str] = Field(None, description="Omitted/None if the trend is city-wide across all areas.")
    view: str = Field(
        ..., example="weekly",
        description="Resolution actually used: daily (1 day) | weekly (7 days) | monthly (30 days). Every view returns one point per calendar day."
    )
    trend: List[ParkingTrendPoint]


# --- Parking availability distribution (GET /analytics/availability-distribution) ---
# Buckets ZONES (not individual slots) by that zone's current availability
# rate, so the donut answers "how many zones are crowded vs. underutilized"
# — matches the "Identifies crowded and underutilized zones" remark in the
# analytics spec.

class ParkingAvailabilityDistributionBuckets(BaseModel):
    gt_50_percent: int = Field(..., example=45, description="Zones with availability > 50%.")
    between_25_and_50_percent: int = Field(..., example=30, description="Zones with availability in [25%, 50%].")
    lt_25_percent: int = Field(..., example=15, description="Zones with availability in (0%, 25%).")
    zero_percent: int = Field(..., example=10, description="Zones with 0% availability (fully occupied/booked).")


class ParkingAvailabilityDistribution(BaseModel):
    city: str
    area: Optional[str] = Field(None, description="Omitted/None if the distribution is city-wide across all areas.")
    total_zones: int = Field(..., example=100)
    distribution: ParkingAvailabilityDistributionBuckets


# --- Average occupancy (GET /analytics/average-occupancy) ---

class ParkingAverageOccupancy(BaseModel):
    city: str
    area: Optional[str] = Field(None, description="Omitted/None if the average is city-wide across all areas.")
    total_zones: int = Field(..., example=3)
    average_occupancy_percent: float = Field(
        ..., example=71.7,
        description="Mean of each zone's own occupancy rate (sum of per-zone occupancy rates / number of zones) — a zone-weighted average, distinct from analytics/overview's slot-weighted average_occupancy_rate_percent."
    )

class ZoneLocation(BaseModel):
    zone: str
    latitude: float
    longitude: float
