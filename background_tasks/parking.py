# background_tasks/parking.py

import asyncio
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Dict, List

from sqlmodel import select
from sqlalchemy import delete as sa_delete
from sqlalchemy.sql import func
from sqlalchemy.dialects.postgresql import insert as pg_insert

from models.parking import ParkingBooking, ParkingSlot, ParkingDailyKPI
from influx_repos.parking import ParkingInfluxRepo

KPI_RETENTION_DAYS = 60
TURNOVER_WINDOW_DAYS = 7  # matches ParkingSlotService.get_overview_analytics' default


class ParkingBookingExpiryUpdater:
    """
    Keeps parking_slots.booking_status in sync with reality. Run frequently
    by the scheduler — bookings start/end mid-day, not just once an hour.

    Two independent things happen per sweep:
    1. Any confirmed booking whose window has fully ended is marked
       "expired" (history bookkeeping — doesn't drive the live flag).
    2. Every slot with at least one confirmed booking gets its
       booking_status *recomputed from scratch*: "booked" if any confirmed
       booking currently covers `now`, else "available". Recomputing
       instead of one-shot flipping means a slot correctly flips to
       "booked" the moment a future booking's window starts, and back to
       "available" the moment it ends — without needing separate
       activation logic.
    """

    @staticmethod
    async def run_update(session_factory):
        """
        No InfluxDB calls here — everything is a quick Postgres read/write,
        so a single short-lived session for the whole sweep is fine (unlike
        the tank/dustbin/drainage updaters, there's no slow I/O in between
        to release the connection around).
        """
        print("Starting background update for Parking booking expiry...")

        async with session_factory() as db:
            now = datetime.now()

            result = await db.execute(
                select(ParkingBooking).where(ParkingBooking.status == "confirmed")
            )
            confirmed_bookings = result.scalars().all()
            if not confirmed_bookings:
                print("No confirmed parking bookings found.")
                return

            currently_active_device_ids = set()
            for booking in confirmed_bookings:
                booking_start = datetime.combine(booking.booking_date, booking.from_time)
                booking_end = datetime.combine(booking.booking_date, booking.to_time)
                if booking_end < now:
                    booking.status = "expired"
                    db.add(booking)
                elif booking_start <= now <= booking_end:
                    currently_active_device_ids.add(booking.device_id)

            device_ids = {b.device_id for b in confirmed_bookings}
            result = await db.execute(
                select(ParkingSlot).where(ParkingSlot.device_id.in_(device_ids))
            )
            slots = result.scalars().all()

            changed = 0
            for slot in slots:
                desired_status = "booked" if slot.device_id in currently_active_device_ids else "available"
                if slot.booking_status != desired_status:
                    slot.booking_status = desired_status
                    db.add(slot)
                    changed += 1

            await db.commit()
            print(f"Parking booking expiry sweep: {changed} slot(s) updated.")


class ParkingKPIUpdater:
    """
    Calculates and caches daily KPIs for parking slots, into
    parking_daily_kpis. Called by the central scheduler via scheduler.py.
    """

    # --- Duplicated from ParkingSlotService (see models/parking.py's
    # ParkingDailyKPI docstring for why) ---

    @staticmethod
    def _calculate_average_dwell_time(history: list) -> float:
        if not history:
            return 0.0
        session_durations_minutes = []
        session_start_time = None
        for timestamp, occupied in history:
            if occupied and session_start_time is None:
                session_start_time = timestamp
            elif not occupied and session_start_time is not None:
                duration = (timestamp - session_start_time).total_seconds() / 60
                session_durations_minutes.append(duration)
                session_start_time = None
        return round(sum(session_durations_minutes) / len(session_durations_minutes), 1) if session_durations_minutes else 0.0

    @staticmethod
    def _calculate_turnover_rate(history: list, duration_days: int) -> float:
        if not history or duration_days == 0:
            return 0.0
        new_sessions = 0
        currently_occupied = False
        for _, occupied in history:
            if occupied and not currently_occupied:
                new_sessions += 1
            currently_occupied = occupied
        return round(new_sessions / duration_days, 1)

    # ─────────────────────────────────────────────────────────────────────────
    @staticmethod
    async def run_update(session_factory):
        """
        Same read/InfluxDB/write session-splitting pattern as
        DrainageKPIUpdater — see that file for the full rationale.
        """
        print("Starting parking KPI update process...")

        async with session_factory() as db:
            result = await db.execute(select(ParkingSlot))
            slots: List[ParkingSlot] = result.scalars().all()
            if not slots:
                print("No parking slots found to update.")
                return

            device_ids = [s.device_id for s in slots]
            today = date.today()

            booking_result = await db.execute(
                select(ParkingBooking).where(
                    ParkingBooking.device_id.in_(device_ids),
                    ParkingBooking.status == "confirmed",
                    ParkingBooking.booking_date == today,
                )
            )
            booked_hours_by_device: Dict[str, float] = defaultdict(float)
            for booking in booking_result.scalars().all():
                hours = (
                    datetime.combine(date.min, booking.to_time) - datetime.combine(date.min, booking.from_time)
                ).total_seconds() / 3600
                booked_hours_by_device[booking.device_id] += hours
        # DB session released here, before the InfluxDB calls below.

        latest_readings_map, occupancy_history_map = await asyncio.gather(
            ParkingInfluxRepo.get_latest_readings_bulk(device_ids),
            ParkingInfluxRepo.get_occupancy_history_bulk(device_ids, TURNOVER_WINDOW_DAYS),
        )

        rows = []
        for device_id in device_ids:
            physically_occupied = bool(latest_readings_map.get(device_id, {}).get('occupied'))
            booked_hours = booked_hours_by_device.get(device_id, 0.0)
            is_occupied = physically_occupied or booked_hours >= 24

            history = occupancy_history_map.get(device_id, [])

            rows.append({
                "device_id": device_id,
                "kpi_date": today,
                "is_occupied": is_occupied,
                "occupancy_percent": 100.0 if is_occupied else 0.0,
                "avg_dwell_time_minutes": ParkingKPIUpdater._calculate_average_dwell_time(history),
                "turnover_rate_per_day": ParkingKPIUpdater._calculate_turnover_rate(history, TURNOVER_WINDOW_DAYS),
            })

        if not rows:
            print("Parking KPI update finished. Updated 0 devices.")
            return

        async with session_factory() as db:
            insert_stmt = pg_insert(ParkingDailyKPI).values(rows)
            upsert_stmt = insert_stmt.on_conflict_do_update(
                index_elements=["device_id", "kpi_date"],
                set_={
                    "is_occupied": insert_stmt.excluded.is_occupied,
                    "occupancy_percent": insert_stmt.excluded.occupancy_percent,
                    "avg_dwell_time_minutes": insert_stmt.excluded.avg_dwell_time_minutes,
                    "turnover_rate_per_day": insert_stmt.excluded.turnover_rate_per_day,
                    "updated_at": func.now(),
                },
            )
            await db.execute(upsert_stmt)

            cutoff = date.today() - timedelta(days=KPI_RETENTION_DAYS)
            await db.execute(sa_delete(ParkingDailyKPI).where(ParkingDailyKPI.kpi_date < cutoff))

            await db.commit()

        print(f"Parking KPI update finished. Updated {len(rows)} devices.")
