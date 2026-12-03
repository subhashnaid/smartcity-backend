# services/parking.py

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import asc, delete as sa_delete
from sqlmodel import select, func, Float
from typing import List, Dict, Optional
from collections import defaultdict
from datetime import datetime, date, timedelta
from fastapi import HTTPException, status
import asyncio
import numpy as np

from models.parking import ParkingSlot, ParkingBooking, ParkingDailyKPI
from schemas.parking import BookingCreate
from influx_repos.parking import ParkingInfluxRepo

class ParkingSlotService:
    # --- Filter Lookup Methods ---

    @staticmethod
    async def _get_latest_kpis_map(db: AsyncSession, device_ids: List[str]) -> Dict[str, ParkingDailyKPI]:
        """Most recent parking_daily_kpis row per device (not strictly today's — see WaterTankService for why)."""
        if not device_ids:
            return {}
        statement = (
            select(ParkingDailyKPI)
            .where(ParkingDailyKPI.device_id.in_(device_ids))
            .order_by(ParkingDailyKPI.device_id, ParkingDailyKPI.kpi_date.desc())
            .distinct(ParkingDailyKPI.device_id)
        )
        result = await db.execute(statement)
        return {row.device_id: row for row in result.scalars().all()}

    @staticmethod
    async def get_all_cities(db: AsyncSession) -> List[str]:
        """
        Returns all distinct city values present in the parking slots table.
        """
        statement = (
            select(ParkingSlot.city)
            .where(ParkingSlot.city.is_not(None))
            .distinct()
            .order_by(asc(ParkingSlot.city))
        )
        result = await db.execute(statement)
        return [city for (city,) in result.all() if city]

    @staticmethod
    async def get_areas_by_city(db: AsyncSession, city: str) -> List[str]:
        """
        Returns all distinct area values for a given city in the parking slots table.
        """
        statement = (
            select(ParkingSlot.area)
            .where(ParkingSlot.city == city, ParkingSlot.area.is_not(None))
            .distinct()
            .order_by(asc(ParkingSlot.area))
        )
        result = await db.execute(statement)
        return [area for (area,) in result.all() if area]

    @staticmethod
    async def get_zones_by_area(db: AsyncSession, city: str, area: str) -> List[str]:
        """
        Returns all distinct zone values for a given city/area, so the UI can
        offer existing zones or let the user type a new one.
        """
        statement = (
            select(ParkingSlot.zone)
            .where(ParkingSlot.city == city, ParkingSlot.area == area, ParkingSlot.zone.is_not(None))
            .distinct()
            .order_by(asc(ParkingSlot.zone))
        )
        result = await db.execute(statement)
        return [zone for (zone,) in result.all() if zone]

    @staticmethod
    async def get_zones_locations_by_area(db: AsyncSession, city: str, area: str):
        """
        Groups by zone and calculates the central latitude and longitude 
        by extracting and averaging coordinates from the JSONB location column.
        """
        query = (
            select(
                ParkingSlot.zone,
                # Extract 'latitude' from the JSONB location dict, cast to Float, and average
                func.avg(
                    ParkingSlot.location['latitude'].astext.cast(Float)
                ).label('latitude'),
                # Extract 'longitude' from the JSONB location dict, cast to Float, and average
                func.avg(
                    ParkingSlot.location['longitude'].astext.cast(Float)
                ).label('longitude')
            )
            .where(ParkingSlot.city == city)
            .where(ParkingSlot.area == area)
            .group_by(ParkingSlot.zone)
        )
        
        result = await db.execute(query)
        rows = result.all()
        
        # Map the SQLAlchemy rows to our Pydantic schema format
        return [
            {
                "zone": row.zone, 
                "latitude": float(row.latitude) if row.latitude is not None else 0.0, 
                "longitude": float(row.longitude) if row.longitude is not None else 0.0
            }
            for row in rows
        ]    

    @staticmethod
    async def delete_zone(db: AsyncSession, city: str, area: str, zone: str) -> List[str]:
        """
        Deletes every parking slot device belonging to the given zone.
        Returns the device_ids that were deleted (also needed by the route
        layer to best-effort clean up their LORIOT registrations).
        """
        statement = select(ParkingSlot.device_id).where(
            ParkingSlot.city == city, ParkingSlot.area == area, ParkingSlot.zone == zone
        )
        result = await db.execute(statement)
        device_ids = [device_id for (device_id,) in result.all()]
        if not device_ids:
            return []

        await db.execute(sa_delete(ParkingSlot).where(ParkingSlot.device_id.in_(device_ids)))
        await db.commit()
        return device_ids

    # --- Booking Methods ---

    @staticmethod
    async def get_zone_availability(db: AsyncSession, city: str, area: str, zone: str, booking_date: date) -> dict:
        """
        Lists every slot device in a zone with its bookings for the given
        date, classified for the booking UI:
        - green:  nothing booked that date — free all 24 hours
        - orange: some hours booked, some still free
        - red:    booked_hours >= 24 — no free time left that date

        Since overlapping bookings for the same device/date are rejected at
        creation time (see create_booking), summing each device's confirmed
        bookings' durations for the date is an accurate "hours taken" figure
        — no interval-merging needed.
        """
        statement = (
            select(ParkingSlot)
            .where(ParkingSlot.city == city, ParkingSlot.area == area, ParkingSlot.zone == zone)
            .order_by(ParkingSlot.device_id)
        )
        result = await db.execute(statement)
        slots = result.scalars().all()

        device_ids = [s.device_id for s in slots]
        bookings_by_device: Dict[str, List[ParkingBooking]] = defaultdict(list)
        if device_ids:
            b_statement = (
                select(ParkingBooking)
                .where(
                    ParkingBooking.device_id.in_(device_ids),
                    ParkingBooking.status == "confirmed",
                    ParkingBooking.booking_date == booking_date,
                )
                .order_by(ParkingBooking.from_time)
            )
            b_result = await db.execute(b_statement)
            for booking in b_result.scalars().all():
                bookings_by_device[booking.device_id].append(booking)

        slot_payloads = []
        for slot in slots:
            device_bookings = bookings_by_device.get(slot.device_id, [])
            booked_hours = sum(
                (
                    datetime.combine(date.min, b.to_time) - datetime.combine(date.min, b.from_time)
                ).total_seconds() / 3600
                for b in device_bookings
            )
            if booked_hours <= 0:
                availability_status = "green"
            elif booked_hours >= 24:
                availability_status = "red"
            else:
                availability_status = "orange"

            slot_payloads.append({
                "device_id": slot.device_id,
                "title": slot.title,
                "parking_tariff_per_hour": slot.parking_tariff_per_hour,
                "bookings_for_date": device_bookings,
                "booked_hours": round(booked_hours, 2),
                "availability_status": availability_status,
            })

        return {
            "city": city,
            "area": area,
            "zone": zone,
            "booking_date": booking_date,
            "slots": slot_payloads,
        }

    @staticmethod
    async def create_booking(db: AsyncSession, device_id: str, booking_in: BookingCreate) -> ParkingBooking:
        """
        Reserves the given slot device for the requested date/time window.
        Raises 404 if the device doesn't exist, 409 if it has a confirmed
        booking overlapping that same date/time.

        The overlap check against `parking_bookings` — not the coarse
        `booking_status` flag — is the authoritative conflict guard. The
        flag can drift (e.g. a slot deleted and recreated while an old
        booking row still exists) and would otherwise let two overlapping
        bookings through, as it did in production. The flag is now only a
        live "in use right now" indicator, recomputed by the expiry job.
        """
        if booking_in.to_time <= booking_in.from_time:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="to_time must be after from_time."
            )

        statement = select(ParkingSlot).where(ParkingSlot.device_id == device_id).with_for_update()
        result = await db.execute(statement)
        slot = result.scalars().first()
        if not slot:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Parking slot '{device_id}' not found.")

        overlap_statement = select(ParkingBooking).where(
            ParkingBooking.device_id == device_id,
            ParkingBooking.status == "confirmed",
            ParkingBooking.booking_date == booking_in.booking_date,
            ParkingBooking.from_time < booking_in.to_time,
            ParkingBooking.to_time > booking_in.from_time,
        )
        overlap_result = await db.execute(overlap_statement)
        if overlap_result.scalars().first():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Slot '{device_id}' already has a booking overlapping that time on {booking_in.booking_date}."
            )

        duration_hours = (
            datetime.combine(date.min, booking_in.to_time) - datetime.combine(date.min, booking_in.from_time)
        ).total_seconds() / 3600
        total_amount = round(duration_hours * slot.parking_tariff_per_hour, 2)

        booking = ParkingBooking(
            device_id=slot.device_id,
            city=slot.city,
            area=slot.area,
            zone=slot.zone,
            customer_name=booking_in.customer_name,
            customer_email=booking_in.customer_email,
            customer_phone=booking_in.customer_phone,
            vehicle_number=booking_in.vehicle_number,
            booking_date=booking_in.booking_date,
            from_time=booking_in.from_time,
            to_time=booking_in.to_time,
            rate_per_hour=slot.parking_tariff_per_hour,
            total_amount=total_amount,
            status="confirmed",
        )

        # Only flip the live flag if this booking's window covers right now —
        # a booking for later today or a future date shouldn't make the slot
        # show as unavailable for immediate use. The expiry job keeps this
        # in sync as time passes.
        now = datetime.now()
        booking_start_dt = datetime.combine(booking_in.booking_date, booking_in.from_time)
        booking_end_dt = datetime.combine(booking_in.booking_date, booking_in.to_time)
        if booking_start_dt <= now <= booking_end_dt:
            slot.booking_status = "booked"
            db.add(slot)

        db.add(booking)
        await db.commit()
        await db.refresh(booking)
        return booking

    @staticmethod
    async def get_zone_bookings(db: AsyncSession, city: str, area: str, zone: str) -> List[ParkingBooking]:
        """
        Lists bookings for a given zone, most recent first.
        """
        statement = (
            select(ParkingBooking)
            .where(ParkingBooking.city == city, ParkingBooking.area == area, ParkingBooking.zone == zone)
            .order_by(ParkingBooking.booking_date.desc(), ParkingBooking.from_time.desc())
        )
        result = await db.execute(statement)
        return result.scalars().all()

    # --- All private helper methods (_forecast_battery_life, etc.) are unchanged ---
    @staticmethod
    def _forecast_battery_life(battery_history: list) -> float:
        if len(battery_history) < 2: return -1.0
        days = np.array([(t - battery_history[0][0]).total_seconds() / (3600*24) for t, _ in battery_history]).reshape(-1, 1)
        levels = np.array([level for _, level in battery_history])
        coeffs = np.polyfit(days.flatten(), levels, 1)
        daily_drain_rate = -coeffs[0]
        if daily_drain_rate <= 0: return 999.0
        current_battery = levels[-1]
        days_remaining = current_battery / daily_drain_rate
        return round(days_remaining, 1)

    @staticmethod
    def _format_hour_to_ampm(hour: int) -> str:
        if hour == 0: return "12 AM"
        if hour == 12: return "12 PM"
        if hour < 12: return f"{hour} AM"
        return f"{hour - 12} PM"

    @staticmethod
    def _calculate_peak_hour_range(history_map: Dict[str, list]) -> str:
        if not history_map: return "N/A"
        hourly_occupancy_counts = [0] * 24
        for device_history in history_map.values():
            for timestamp, occupied in device_history:
                if occupied:
                    hour = timestamp.hour
                    hourly_occupancy_counts[hour] += 1
        if not any(hourly_occupancy_counts): return "No Occupancy Data"
        peak_hour = hourly_occupancy_counts.index(max(hourly_occupancy_counts))
        start_hour_str = ParkingSlotService._format_hour_to_ampm(peak_hour)
        end_hour_str = ParkingSlotService._format_hour_to_ampm((peak_hour + 1) % 24)
        return f"{start_hour_str} - {end_hour_str}"

    @staticmethod
    def _calculate_average_dwell_time(history: list) -> float:
        if not history: return 0.0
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
        if not history or duration_days == 0: return 0.0
        new_sessions = 0
        currently_occupied = False
        for _, occupied in history:
            if occupied and not currently_occupied:
                new_sessions += 1
            currently_occupied = occupied
        return round(new_sessions / duration_days, 1)

    # --- City-wide overview analytics ---

    @staticmethod
    async def get_overview_analytics(db: AsyncSession, city: str, turnover_window_days: int = 7) -> dict:
        """
        City-wide summary for the parking dashboard: total zones (distinct
        zone values), total slots, and current available/occupied counts —
        occupied means physically occupied right now (sensor) OR booked the
        full 24h today, the exact same rule get_zone_dashboard_data uses,
        so this overview and the zone cards always agree. Turnover rate is
        the average of each slot's own turnover rate (new occupancy
        sessions / day, via the existing _calculate_turnover_rate helper)
        over the trailing turnover_window_days.
        """
        statement = select(ParkingSlot).where(ParkingSlot.city == city)
        result = await db.execute(statement)
        slots: List[ParkingSlot] = result.scalars().all()

        total_slots = len(slots)
        total_zones = len({slot.zone for slot in slots})

        if total_slots == 0:
            return {
                "city": city,
                "total_zones": 0,
                "total_slots": 0,
                "available_slots": 0,
                "occupied_slots": 0,
                "average_occupancy_rate_percent": 0.0,
                "turnover_window_days": turnover_window_days,
                "turnover_rate_per_day": 0.0,
            }

        device_ids = [slot.device_id for slot in slots]
        today = date.today()

        # Same "booked_hours today" computation as get_zone_dashboard_data.
        booked_hours_by_device: Dict[str, float] = defaultdict(float)
        booking_statement = select(ParkingBooking).where(
            ParkingBooking.device_id.in_(device_ids),
            ParkingBooking.status == "confirmed",
            ParkingBooking.booking_date == today,
        )
        booking_result = await db.execute(booking_statement)
        for booking in booking_result.scalars().all():
            hours = (
                datetime.combine(date.min, booking.to_time) - datetime.combine(date.min, booking.from_time)
            ).total_seconds() / 3600
            booked_hours_by_device[booking.device_id] += hours

        latest_readings_map, occupancy_history_map = await asyncio.gather(
            ParkingInfluxRepo.get_latest_readings_bulk(device_ids),
            ParkingInfluxRepo.get_occupancy_history_bulk(device_ids, turnover_window_days),
        )

        occupied_slots = 0
        for device_id in device_ids:
            physically_occupied = bool(latest_readings_map.get(device_id, {}).get('occupied'))
            booked_hours = booked_hours_by_device.get(device_id, 0.0)
            if physically_occupied or booked_hours >= 24:
                occupied_slots += 1

        average_occupancy_rate_percent = round((occupied_slots / total_slots) * 100, 2)

        device_turnover_rates = [
            ParkingSlotService._calculate_turnover_rate(occupancy_history_map.get(device_id, []), turnover_window_days)
            for device_id in device_ids
        ]
        turnover_rate_per_day = round(sum(device_turnover_rates) / len(device_turnover_rates), 2)

        return {
            "city": city,
            "total_zones": total_zones,
            "total_slots": total_slots,
            "available_slots": total_slots - occupied_slots,
            "occupied_slots": occupied_slots,
            "average_occupancy_rate_percent": average_occupancy_rate_percent,
            "turnover_window_days": turnover_window_days,
            "turnover_rate_per_day": turnover_rate_per_day,
        }

    # Every view returns one point per calendar day — parking_daily_kpis is
    # already daily-granularity, same reasoning as DustbinService.get_trend.
    TREND_VIEW_DAYS = {"daily": 1, "weekly": 7, "monthly": 30}

    @staticmethod
    async def get_trend(db: AsyncSession, city: str, area: Optional[str], view: str = "daily") -> dict:
        """
        Daily average occupancy % across a city (optionally narrowed to one
        area), one point per calendar day over the window implied by
        `view`. Computed straight from parking_daily_kpis (already one row
        per slot per day) — no InfluxDB query needed.
        """
        days = ParkingSlotService.TREND_VIEW_DAYS.get(view, 7)

        statement = select(ParkingSlot.device_id).where(ParkingSlot.city == city)
        if area:
            statement = statement.where(ParkingSlot.area == area)
        result = await db.execute(statement)
        device_ids = [device_id for (device_id,) in result.all()]

        if not device_ids:
            return {"city": city, "area": area, "view": view, "trend": []}

        cutoff = date.today() - timedelta(days=days - 1)
        statement = select(ParkingDailyKPI).where(
            ParkingDailyKPI.device_id.in_(device_ids),
            ParkingDailyKPI.kpi_date >= cutoff,
        )
        result = await db.execute(statement)
        rows_by_date: Dict[date, List[ParkingDailyKPI]] = {}
        for row in result.scalars().all():
            rows_by_date.setdefault(row.kpi_date, []).append(row)

        trend = []
        for day_offset in range(days - 1, -1, -1):
            day = date.today() - timedelta(days=day_offset)
            day_rows = rows_by_date.get(day, [])
            levels = [r.occupancy_percent for r in day_rows]
            trend.append({
                "timestamp": day.isoformat(),
                "average_occupancy_percent": round(sum(levels) / len(levels), 2) if levels else None,
            })

        return {"city": city, "area": area, "view": view, "trend": trend}

    @staticmethod
    def _classify_availability_band(availability_percent: float) -> str:
        if availability_percent <= 0:
            return "zero_percent"
        if availability_percent < 25:
            return "lt_25_percent"
        if availability_percent <= 50:
            return "between_25_and_50_percent"
        return "gt_50_percent"

    @staticmethod
    async def _get_zone_occupancy_rates(db: AsyncSession, city: str, area: Optional[str] = None) -> Dict[str, float]:
        """
        Current occupancy rate (%) per zone in a city (optionally narrowed
        to one area): (occupied slots in zone / total slots in zone) * 100.
        Occupied comes from each slot's latest parking_daily_kpis row — a
        slot with no KPI row yet counts as not-occupied (available),
        matching the "unknown isn't low/high" convention used everywhere
        else, since a brand-new slot is genuinely more likely free than
        occupied.
        """
        statement = select(ParkingSlot.device_id, ParkingSlot.zone).where(ParkingSlot.city == city)
        if area:
            statement = statement.where(ParkingSlot.area == area)
        result = await db.execute(statement)
        rows = result.all()

        slots_by_zone: Dict[str, List[str]] = defaultdict(list)
        for device_id, zone in rows:
            slots_by_zone[zone].append(device_id)

        all_device_ids = [device_id for device_id, _ in rows]
        kpis_map = await ParkingSlotService._get_latest_kpis_map(db, all_device_ids)

        zone_occupancy_rates: Dict[str, float] = {}
        for zone, device_ids in slots_by_zone.items():
            total_in_zone = len(device_ids)
            occupied_in_zone = sum(1 for device_id in device_ids if kpis_map.get(device_id) and kpis_map[device_id].is_occupied)
            zone_occupancy_rates[zone] = round((occupied_in_zone / total_in_zone) * 100, 2) if total_in_zone else 0.0

        return zone_occupancy_rates

    @staticmethod
    async def get_availability_distribution(db: AsyncSession, city: str, area: Optional[str] = None) -> dict:
        """
        Buckets each zone (not each slot) by its current availability rate
        — >50% / 25-50% / <25% / 0% — so the donut answers "how many zones
        are crowded vs. underutilized" (per the analytics spec), computed
        from each zone's occupancy rate via _get_zone_occupancy_rates.
        Optionally narrowed to one area.
        """
        zone_occupancy_rates = await ParkingSlotService._get_zone_occupancy_rates(db, city, area)

        distribution = {"gt_50_percent": 0, "between_25_and_50_percent": 0, "lt_25_percent": 0, "zero_percent": 0}
        for occupancy_percent in zone_occupancy_rates.values():
            availability_percent = 100.0 - occupancy_percent
            distribution[ParkingSlotService._classify_availability_band(availability_percent)] += 1

        return {
            "city": city,
            "area": area,
            "total_zones": len(zone_occupancy_rates),
            "distribution": distribution,
        }

    @staticmethod
    async def get_average_occupancy(db: AsyncSession, city: str, area: Optional[str] = None) -> dict:
        """
        Mean of each zone's own occupancy rate — (sum of per-zone occupancy
        rates / number of zones), per the analytics spec. This is a
        zone-weighted average, distinct from get_overview_analytics'
        slot-weighted average_occupancy_rate_percent (a zone with few slots
        counts the same as a zone with many here). Optionally narrowed to
        one area.
        """
        zone_occupancy_rates = await ParkingSlotService._get_zone_occupancy_rates(db, city, area)

        total_zones = len(zone_occupancy_rates)
        average_occupancy_percent = (
            round(sum(zone_occupancy_rates.values()) / total_zones, 2) if total_zones else 0.0
        )

        return {
            "city": city,
            "area": area,
            "total_zones": total_zones,
            "average_occupancy_percent": average_occupancy_percent,
        }

    # --- Public Service Methods ---

    @staticmethod
    async def get_zone_dashboard_data(db: AsyncSession, city: str, area: str) -> List[dict]:
        today = date.today()

        query = select(ParkingSlot).where(ParkingSlot.city == city, ParkingSlot.area == area)
        result = await db.execute(query)
        all_slots_in_area = result.scalars().all()
        if not all_slots_in_area:
            return []

        slots_by_zone = defaultdict(list)
        for slot in all_slots_in_area:
            slots_by_zone[slot.zone].append(slot)

        all_device_ids = [slot.device_id for slot in all_slots_in_area]
        latest_readings_map, occupancy_history_map = await asyncio.gather(
            ParkingInfluxRepo.get_latest_readings_bulk(all_device_ids),
            ParkingInfluxRepo.get_occupancy_history_bulk(all_device_ids, duration_days=7),
        )

        # Sum of confirmed booked hours today, per device — same computation
        # as get_zone_availability, reused here so the zone summary and the
        # booking dialog's slot picker always agree: a slot with a couple of
        # booked hours still has free time and must NOT read as "occupied".
        booked_hours_by_device: Dict[str, float] = defaultdict(float)
        if all_device_ids:
            booking_statement = select(ParkingBooking).where(
                ParkingBooking.device_id.in_(all_device_ids),
                ParkingBooking.status == "confirmed",
                ParkingBooking.booking_date == today,
            )
            booking_result = await db.execute(booking_statement)
            for booking in booking_result.scalars().all():
                hours = (
                    datetime.combine(date.min, booking.to_time) - datetime.combine(date.min, booking.from_time)
                ).total_seconds() / 3600
                booked_hours_by_device[booking.device_id] += hours

        dashboards = []
        for zone, slots_in_zone in slots_by_zone.items():
            total_slots = len(slots_in_zone)

            # Same green/orange/red rule as the booking dialog's slot picker:
            # red = physically occupied right now OR booked the full 24h,
            # orange = some hours booked but some still free,
            # green = nothing booked today.
            available_slots = 0
            partially_booked_slots = 0
            occupied_slots = 0
            for slot in slots_in_zone:
                physically_occupied = bool(latest_readings_map.get(slot.device_id, {}).get('occupied'))
                booked_hours = booked_hours_by_device.get(slot.device_id, 0.0)
                if physically_occupied or booked_hours >= 24:
                    occupied_slots += 1
                elif booked_hours > 0:
                    partially_booked_slots += 1
                else:
                    available_slots += 1

            current_occupancy_percent = round((occupied_slots / total_slots) * 100, 2) if total_slots > 0 else 0.0
            zone_device_ids = [slot.device_id for slot in slots_in_zone]
            zone_history = {dev_id: occupancy_history_map.get(dev_id, []) for dev_id in zone_device_ids}
            peak_hour = ParkingSlotService._calculate_peak_hour_range(zone_history)

            # FIX: Assume location and tariff are consistent across a zone
            first_slot = slots_in_zone[0]
            dashboards.append({
                "city": city,
                "area": area,
                "zone": zone,
                "location": first_slot.location,
                "parking_tariff_per_hour": first_slot.parking_tariff_per_hour,
                "date": today,
                "kpis": {
                    "total_slots": total_slots,
                    "available_slots": available_slots,
                    "partially_booked_slots": partially_booked_slots,
                    "occupied_slots": occupied_slots,
                    "current_occupancy_percent": current_occupancy_percent,
                    "peak_hour_utilization": peak_hour,
                }
            })
        return dashboards

    @staticmethod
    async def get_zone_detail_data(db: AsyncSession, city: str, area: str, zone: str) -> List[dict]:
        """
        Orchestrates fetching a FULL dashboard for every device in a specific zone.
        """
        query = select(ParkingSlot).where(
            ParkingSlot.city == city, ParkingSlot.area == area, ParkingSlot.zone == zone
        )
        result = await db.execute(query)
        slots_in_zone = result.scalars().all()
        if not slots_in_zone: return []
            
        device_ids = [slot.device_id for slot in slots_in_zone]
        latest_readings_map, battery_history_map = await asyncio.gather(
            ParkingInfluxRepo.get_latest_readings_bulk(device_ids),
            ParkingInfluxRepo.get_battery_history_bulk(device_ids, duration_days=30),
        )
        
        detailed_dashboards = []
        for slot in slots_in_zone:
            latest_reading = latest_readings_map.get(slot.device_id)
            if not latest_reading:
                # Device registered but hasn't reported any telemetry yet —
                # show it with placeholder values instead of dropping it,
                # matching the dustbins/water_tanks dashboard pattern.
                latest_reading = {
                    "timestamp": None,
                    "occupied": False,
                    "battery_percent": 0.0,
                    "device_status": "unknown",
                    "node_type": "unknown",
                }

            # occupancy_history = occupancy_history_map.get(slot.device_id, [])
            battery_history = battery_history_map.get(slot.device_id, [])

            is_occupied = latest_reading.get('occupied', False)
            battery_forecast = ParkingSlotService._forecast_battery_life(battery_history)
            # dwell_time = ParkingSlotService._calculate_average_dwell_time(occupancy_history)
            # turnover = ParkingSlotService._calculate_turnover_rate(occupancy_history, 7)

            detailed_dashboards.append({
                **slot.model_dump(),
                "raw_metrics": latest_reading,
                "real_time_kpis": {"is_occupied": is_occupied},
                "historical_kpis": {
                    # "average_dwell_time_minutes": dwell_time,
                    # "turnover_rate_per_day": turnover,
                    "battery_life_forecast_days": battery_forecast,
                }
            })
        return detailed_dashboards

    @staticmethod
    async def get_dashboard_data(db: AsyncSession, device_id: str) -> Optional[dict]:
        """
        Full dashboard payload for a single parking slot device — device
        info, latest raw reading, and computed KPIs. Same shape as one
        entry from get_zone_detail_data, and the same pattern as the
        single-device GET /dashboard/{device_id} already on water_tanks,
        dustbins, and drainages.
        """
        slot = await db.get(ParkingSlot, device_id)
        if not slot:
            return None

        latest_readings_map, battery_history_map = await asyncio.gather(
            ParkingInfluxRepo.get_latest_readings_bulk([device_id]),
            ParkingInfluxRepo.get_battery_history_bulk([device_id], duration_days=30),
        )

        latest_reading = latest_readings_map.get(device_id)
        if not latest_reading:
            # Device registered but hasn't reported any telemetry yet —
            # show it with placeholder values instead of a 404, matching
            # the dustbins/water_tanks dashboard pattern.
            latest_reading = {
                "timestamp": None,
                "occupied": False,
                "battery_percent": 0.0,
                "device_status": "unknown",
                "node_type": "unknown",
            }

        battery_history = battery_history_map.get(device_id, [])
        is_occupied = latest_reading.get('occupied', False)
        battery_forecast = ParkingSlotService._forecast_battery_life(battery_history)

        return {
            **slot.model_dump(),
            "raw_metrics": latest_reading,
            "real_time_kpis": {"is_occupied": is_occupied},
            "historical_kpis": {"battery_life_forecast_days": battery_forecast},
        }


