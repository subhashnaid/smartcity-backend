# routes/parking.py — Parking Zone Availability & Slot Reservation Endpoints

from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from auth.security import get_current_user, get_shared_user
from db.session import get_db
from models.users import User
from schemas.parking import BookingCreate, BookingRead, ZoneAvailability
from services.parking import ParkingSlotService

router = APIRouter()


@router.get("/zones/availability", response_model=ZoneAvailability)
async def get_parking_zone_availability(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_shared_user),
    city: str = Query(..., example="Mangalagiri-Tadepalli"),
    area: str = Query(..., example="Rajarajeswari Nagar"),
    zone: str = Query(..., example="Zone 1"),
    booking_date: Optional[date] = Query(default=None, description="Defaults to today if omitted."),
):
    return await ParkingSlotService.get_zone_availability(
        db, city, area, zone, booking_date or date.today()
    )


@router.post("/{device_id}/book", response_model=BookingRead, status_code=status.HTTP_201_CREATED)
async def book_parking_slot(
    *,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    device_id: str,
    booking_in: BookingCreate,
):
    return await ParkingSlotService.create_booking(db, device_id, booking_in)
