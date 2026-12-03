# models/parking.py

import uuid as uuid_pkg
from datetime import datetime, date, time
from pydantic import BaseModel, Field as PydanticField
from sqlmodel import Field, SQLModel
from sqlalchemy import Column, Date, DateTime, ForeignKey, UniqueConstraint, text
from sqlalchemy.sql import func
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from typing import Optional

class Location(BaseModel):
    latitude: float = PydanticField(..., example=16.4456)
    longitude: float = PydanticField(..., example=80.5852)


class ParkingSlot(SQLModel, table=True):
    """
    Represents the Smart Parking slot sensor table in PostgreSQL with the updated structure.
    """
    __tablename__ = "parking_slots"

    device_id: str = Field(primary_key=True, index=True)
    # Internal surrogate identifier — device_id (the DevEUI) remains the primary
    # key used everywhere (routes, InfluxDB correlation, LORIOT calls); this is
    # purely additive.
    id: uuid_pkg.UUID = Field(
        default_factory=uuid_pkg.uuid4,
        sa_column=Column(PGUUID(as_uuid=True), unique=True, nullable=False, server_default=text("gen_random_uuid()")),
    )
    title: Optional[str] = Field(default=None, description="The display name of the parking slot device.")

    city: str = Field(index=True, description="The city where the parking slot is located.")
    area: str = Field(index=True, description="The parking lot, level, or zone where the slot is located.")
    zone: str = Field(index=True)
    status: str = Field(default="online", description="Online/offline status of the device.")
    booking_status: str = Field(default="available", index=True, description="available | booked — reservation state, distinct from the physical `status`/occupancy sensor reading.")

    location: dict = Field(sa_column=Column(JSONB))
    channel_id: Optional[int] = Field(default=None, description="LORIOT device template ID (deviceTemplateId) — used to highlight the current channel and to call the LORIOT channel-plan update API when it changes.")
    channel_name: Optional[str] = Field(default=None, description="Display name of channel_id's device template, cached at selection time.")

    # --- Parking-Specific Fields ---
    parking_tariff_per_hour: float = Field(default=0.0, description="The cost per hour for parking in this slot.")

    # --- Timestamps ---
    created_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True), server_default=func.now(), nullable=False))
    updated_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True), onupdate=func.now()))



class ParkingPayment(SQLModel, table=True):
    """
    Financial transaction and booking intent for a parking reservation.
    """
    __tablename__ = "parking_payments"

    id: uuid_pkg.UUID = Field(
        default_factory=uuid_pkg.uuid4,
        sa_column=Column(PGUUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    )
    
    pay_id: Optional[str] = Field(default=None, index=True, description="Payment gateway transaction ID (e.g., pay_xxx)")
    ord_id: str = Field(unique=True, index=True, description="Payment gateway order ID (e.g., order_xxx)")
    
    amount: float
    country_code: str = Field(default="IN")
    currency: str = Field(default="INR")

    # Booking Intent (Saved here so we don't trust the client during the capture phase)
    device_id: str = Field(foreign_key="parking_slots.device_id", index=True)
    city: str
    area: str
    zone: str
    booking_date: date
    from_time: time
    to_time: time
    vehicle_number: str

    user_id: str = Field(foreign_key="users.id", index=True)
    status: str = Field(default="created", index=True, description="created | captured | failed")
    
    created_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True), server_default=func.now(), nullable=False))


class ParkingBooking(SQLModel, table=True):
    """
    A reservation of a single parking slot device for a date/time window.
    """
    __tablename__ = "parking_bookings"

    id: uuid_pkg.UUID = Field(
        default_factory=uuid_pkg.uuid4,
        sa_column=Column(PGUUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    )
    device_id: str = Field(foreign_key="parking_slots.device_id", index=True)
    user_id: str = Field(foreign_key="users.id", index=True)
    payment_id: uuid_pkg.UUID = Field(foreign_key="parking_payments.id", index=True)

    city: str
    area: str
    zone: str = Field(index=True)
    
    # Legacy fields kept for Management UI compatibility
    customer_name: str
    customer_email: str
    customer_phone: str
    vehicle_number: str

    booking_date: date = Field(index=True)
    from_time: time
    to_time: time

    rate_per_hour: float
    total_amount: float

    status: str = Field(default="confirmed", index=True, description="confirmed | expired | cancelled")

    created_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True), server_default=func.now(), nullable=False))


class ParkingDailyKPI(SQLModel, table=True):
    """
    One row per parking slot device per calendar day, upserted by the hourly
    KPI background job — same pattern as WaterTankDailyKPI/DustbinDailyKPI/
    DrainageDailyKPI. occupancy_percent/is_occupied are a snapshot of the
    slot's state at the last job run that day (same convention as the other
    daily-KPI tables — not a full-day average), which is what the
    trend/availability-distribution/average-occupancy analytics read
    instead of hitting InfluxDB directly. avg_dwell_time_minutes and
    turnover_rate_per_day are trailing-window figures recomputed each run
    (via the same helpers as ParkingSlotService, duplicated here per this
    codebase's existing background_tasks/service split — see
    background_tasks/drainages.py for precedent). 60-day retention, pruned
    by the background job after each write.
    """
    __tablename__ = "parking_daily_kpis"
    __table_args__ = (
        UniqueConstraint("device_id", "kpi_date", name="uq_parking_daily_kpi_device_date"),
    )

    id: uuid_pkg.UUID = Field(
        default_factory=uuid_pkg.uuid4,
        sa_column=Column(PGUUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    )
    # ondelete="CASCADE" so deleting a parking slot doesn't fail with a
    # foreign-key violation against its own accumulated KPI history.
    device_id: str = Field(
        sa_column=Column(ForeignKey("parking_slots.device_id", ondelete="CASCADE"), index=True, nullable=False)
    )
    kpi_date: date = Field(sa_column=Column(Date, index=True))

    is_occupied: bool = Field(default=False)
    occupancy_percent: float = Field(description="100.0 if occupied at the time of this snapshot, else 0.0.")

    avg_dwell_time_minutes: float = Field(default=0.0)
    turnover_rate_per_day: float = Field(default=0.0, description="New occupancy sessions per day, averaged over the trailing turnover window.")

    updated_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False),
    )

