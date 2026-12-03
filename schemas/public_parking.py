# schemas/public_parking.py
from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime, date, time
from uuid import UUID

class PublicCreateOrderRequest(BaseModel):
    device_id: str = Field(..., example="parking_01")
    booking_date: date = Field(..., example="2026-08-20")
    from_time: time = Field(..., example="14:00")
    to_time: time = Field(..., example="16:00")
    vehicle_number: str = Field(..., example="AP 31 AB 1234")

class PublicCapturePaymentRequest(BaseModel):
    ord_id: str = Field(..., example="order_abc123")
    pay_id: str = Field(..., example="pay_xyz987")
    signature: Optional[str] = Field(None, description="Razorpay signature for verification.")

class PublicOrderResponse(BaseModel):
    ord_id: str
    amount: float
    currency: str
    message: str = "Order created successfully."

class PublicPaymentRead(BaseModel):
    id: UUID
    pay_id: Optional[str]
    ord_id: str
    amount: float
    currency: str
    device_id: str
    city: str
    area: str
    zone: str
    booking_date: date
    from_time: time
    to_time: time
    vehicle_number: str
    status: str
    created_at: datetime

    class Config:
        from_attributes = True

class PublicBookingRead(BaseModel):
    id: UUID
    device_id: str
    payment_id: UUID
    city: str
    area: str
    zone: str
    
    # Included these so the driver's app can display a complete receipt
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

# ---------------------------------------------------------------------------
# TEMPORARY / DEV-ONLY: dummy booking (no payment gateway)
# ---------------------------------------------------------------------------
# These exist only so the frontend team can build and test the end-to-end
# booking flow before the Razorpay credentials/config arrive. Once the real
# gateway is wired into /create-order + /capture, this schema and its route
# can be deleted without touching anything else.

class PublicDummyBookingRequest(BaseModel):
    """
    Everything the booking screen already collects. `city`/`area`/`zone` are
    accepted for convenience but the slot's own stored location always wins,
    so the saved row can never drift from the device record. `amount` is
    optional — leave it out and the server computes it from the slot tariff.
    """
    device_id: str = Field(..., description="Parking slot device id (DevEUI).", example="parking_01")
    booking_date: date = Field(..., example="2026-11-10")
    from_time: time = Field(..., example="14:00")
    to_time: time = Field(..., example="16:00")
    vehicle_number: str = Field(..., example="AP 31 AB 1234")

    amount: Optional[float] = Field(
        default=None,
        ge=0,
        description="Amount the frontend showed the driver. If omitted, computed as duration × slot tariff.",
        example=60.0,
    )

    # Accepted but informational only — the slot's stored values are used.
    city: Optional[str] = Field(default=None, example="Mangalagiri-Tadepalli")
    area: Optional[str] = Field(default=None, example="Beach Road")
    zone: Optional[str] = Field(default=None, example="Zone A")

    # Optional overrides; default to the logged-in user's profile.
    customer_name: Optional[str] = Field(default=None, example="John Doe")
    customer_email: Optional[str] = Field(default=None, example="john@example.com")
    customer_phone: Optional[str] = Field(default=None, example="+91 98765 43210")


class PublicDummyBookingResponse(BaseModel):
    """Booking + the mock payment record, so the app can render a full receipt."""
    booking: PublicBookingRead
    payment: PublicPaymentRead
    is_dummy: bool = True
    message: str = "Dummy booking created successfully (no real payment was processed)."
