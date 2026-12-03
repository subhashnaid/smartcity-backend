# background_tasks/dustbins.py

import numpy as np
from typing import List
from sqlmodel import select
from sqlalchemy import delete as sa_delete
from sqlalchemy.sql import func
from sqlalchemy.dialects.postgresql import insert as pg_insert
import asyncio
from datetime import date, datetime, timedelta, timezone

# Local application imports
from models.dustbins import Dustbin, DustbinDailyKPI, DustbinCollectionEvent
from influx_repos.dustbins import DustbinInfluxRepo

KPI_RETENTION_DAYS = 60
COLLECTION_EFFICIENCY_WINDOW_DAYS = 7

# Collection-event detection thresholds (see _detect_collection_events).
OVERFLOW_THRESHOLD_PERCENT = 95.0   # matches is_overflow_alert elsewhere
COLLECTION_LOW_LEVEL_PERCENT = 10.0
COLLECTION_MIN_DROP_PERCENT = 20.0  # minimum drop from the recent peak to count as a real collection, not sensor noise

class DustbinKPIUpdater:
    """
    Contains all business logic for calculating and caching KPIs for Dustbins.
    This class is designed to be run by a background scheduler.
    """

    # --- Core Mathematical and Logical Operations ---
    @staticmethod
    def _calculate_fill_level(bin_height: float, distance: float) -> float:
        if bin_height <= 0 or distance is None or distance < 0: return 0.0
        fill_level = ((bin_height - distance) / bin_height) * 100
        return max(0.0, min(100.0, round(fill_level, 2)))

    @staticmethod
    def _detect_collection_events(fill_history: list, bin_height: float) -> List[dict]:
        """
        Walks continuous fill-level history and detects every real collection
        (a drop of at least COLLECTION_MIN_DROP_PERCENT points from the
        recent peak down to below COLLECTION_LOW_LEVEL_PERCENT), regardless
        of whether the bin ever reached the overflow threshold first.

        This replaces the old counting method, which only recognized a
        collection after the bin crossed 95% full — meaning a bin that's
        always emptied proactively (never reaching 95%) registered zero
        collections, ever. That's a real blind spot: it made well-managed
        bins invisible to collection-frequency and collection-efficiency
        metrics instead of counting in their favor.

        Returns a list of dicts: collected_at, threshold_crossed_at (None if
        the bin was collected before ever crossing the overflow threshold —
        i.e. on time), was_on_time, overflow_duration_minutes.
        """
        if len(fill_history) < 2:
            return []

        events = []
        peak_level = None
        threshold_crossed_at = None

        for ts, dist in fill_history:
            level = DustbinKPIUpdater._calculate_fill_level(bin_height, dist)

            if peak_level is None or level > peak_level:
                peak_level = level
            if threshold_crossed_at is None and level > OVERFLOW_THRESHOLD_PERCENT:
                threshold_crossed_at = ts

            if (
                level < COLLECTION_LOW_LEVEL_PERCENT
                and peak_level is not None
                and (peak_level - level) >= COLLECTION_MIN_DROP_PERCENT
            ):
                events.append({
                    "collected_at": ts,
                    "threshold_crossed_at": threshold_crossed_at,
                    "was_on_time": threshold_crossed_at is None,
                    "overflow_duration_minutes": (
                        round((ts - threshold_crossed_at).total_seconds() / 60, 1)
                        if threshold_crossed_at else None
                    ),
                })
                # Reset for the next fill/collect cycle.
                peak_level = level
                threshold_crossed_at = None

        return events

    @staticmethod
    def _calculate_avg_full_to_empty_time(fill_history: list, bin_height: float) -> float:
        if len(fill_history) < 2: return 0.0
        levels_with_time = [(time, DustbinKPIUpdater._calculate_fill_level(bin_height, dist)) for time, dist in fill_history]
        full_time, durations = None, []

        for time, level in levels_with_time:
            if full_time is None and level > 90.0:
                full_time = time
            elif full_time is not None and level < 10.0:
                duration = (time - full_time).total_seconds() / 3600
                durations.append(duration)
                full_time = None
        return round(sum(durations) / len(durations), 1) if durations else 0.0

    @staticmethod
    def _forecast_battery_life(battery_history: list) -> float:
        if len(battery_history) < 2: return -1.0

        # Ensure timestamps are timezone-aware for correct subtraction
        start_time = battery_history[0][0]
        if start_time.tzinfo is None:
            start_time = start_time.replace(tzinfo=timezone.utc)

        days = np.array([((t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t) - start_time).total_seconds() / (3600*24) for t, _ in battery_history]).reshape(-1, 1)
        levels = np.array([level for _, level in battery_history])

        # Avoid singular matrix error if all timestamps are identical
        if np.all(days == days[0]): return -1.0

        try:
            coeffs = np.polyfit(days.flatten(), levels, 1)
            daily_drain_rate = -coeffs[0]
        except np.linalg.LinAlgError:
            return -1.0 # Not enough distinct data points

        if daily_drain_rate <= 0: return 999.0
        days_remaining = levels[-1] / daily_drain_rate
        return round(days_remaining, 1)

    @staticmethod
    async def run_update(session_factory):
        """
        Standardized method called by the scheduler to update all dustbin
        KPIs. Takes a session *factory*, not an open session — the DB
        connection is only held for the brief read and write phases, not
        across the slow InfluxDB round-trips in between.
        """
        print("Starting background update for Dustbin KPIs...")

        async with session_factory() as db:
            result = await db.execute(select(Dustbin))
            dustbins: List[Dustbin] = result.scalars().all()
        # DB session released here, before the InfluxDB calls below.

        if not dustbins:
            print("No dustbins found to update.")
            return

        device_ids = [d.device_id for d in dustbins]

        # fill_30d also feeds collection-event detection (reused for
        # collection_frequency_per_week too — no separate 7-day fetch needed,
        # and 30 days gives the peak/threshold state machine proper warm-up
        # before the trailing-7-day window it reports on).
        latest_readings, fill_30d, battery_30d = await asyncio.gather(
            DustbinInfluxRepo.get_latest_readings_bulk(device_ids),
            DustbinInfluxRepo.get_fill_level_history_bulk(device_ids, 30),
            DustbinInfluxRepo.get_battery_history_bulk(device_ids, 30),
        )

        efficiency_cutoff = datetime.now().astimezone() - timedelta(days=COLLECTION_EFFICIENCY_WINDOW_DAYS)

        rows = []
        event_rows = []
        for dustbin in dustbins:
            reading = latest_readings.get(dustbin.device_id)
            if not reading: continue

            fill_level = DustbinKPIUpdater._calculate_fill_level(dustbin.bin_height, reading.get('distance_cm'))
            bin_fill_history = fill_30d.get(dustbin.device_id, [])
            events = DustbinKPIUpdater._detect_collection_events(bin_fill_history, dustbin.bin_height)

            for event in events:
                event_rows.append({"device_id": dustbin.device_id, **event})

            collection_frequency_per_week = sum(1 for e in events if e["collected_at"] >= efficiency_cutoff)

            rows.append({
                "device_id": dustbin.device_id,
                "kpi_date": date.today(),
                "fill_level_percent": fill_level,
                "is_overflow_alert": fill_level > OVERFLOW_THRESHOLD_PERCENT,
                "is_fire_alert": reading.get('temperature_celsius', 0) > dustbin.fire_alert_threshold_celsius,
                "is_toppled": reading.get('tilt_tamper', 'normal') != 'normal',
                "collection_frequency_per_week": collection_frequency_per_week,
                "avg_full_to_empty_time_hours": DustbinKPIUpdater._calculate_avg_full_to_empty_time(bin_fill_history, dustbin.bin_height),
                "battery_life_forecast_days": DustbinKPIUpdater._forecast_battery_life(battery_30d.get(dustbin.device_id, [])),
            })

        if not rows:
            print("Dustbin KPI update finished. Updated 0 dustbins.")
            return

        # Re-acquire a fresh session only for the write phase: upsert today's
        # daily-KPI row per device and any newly-detected collection events,
        # then prune anything older than the retention window.
        async with session_factory() as db:
            insert_stmt = pg_insert(DustbinDailyKPI).values(rows)
            upsert_stmt = insert_stmt.on_conflict_do_update(
                index_elements=["device_id", "kpi_date"],
                set_={
                    "fill_level_percent": insert_stmt.excluded.fill_level_percent,
                    "is_overflow_alert": insert_stmt.excluded.is_overflow_alert,
                    "is_fire_alert": insert_stmt.excluded.is_fire_alert,
                    "is_toppled": insert_stmt.excluded.is_toppled,
                    "collection_frequency_per_week": insert_stmt.excluded.collection_frequency_per_week,
                    "avg_full_to_empty_time_hours": insert_stmt.excluded.avg_full_to_empty_time_hours,
                    "battery_life_forecast_days": insert_stmt.excluded.battery_life_forecast_days,
                    "updated_at": func.now(),
                },
            )
            await db.execute(upsert_stmt)

            if event_rows:
                # Events are immutable historical facts once detected — a
                # given (device_id, collected_at) always resolves to the
                # same was_on_time/threshold_crossed_at, so re-detecting the
                # same event on a later run is a no-op, not an update.
                event_insert_stmt = pg_insert(DustbinCollectionEvent).values(event_rows)
                event_upsert_stmt = event_insert_stmt.on_conflict_do_nothing(
                    index_elements=["device_id", "collected_at"],
                )
                await db.execute(event_upsert_stmt)

            cutoff = date.today() - timedelta(days=KPI_RETENTION_DAYS)
            await db.execute(sa_delete(DustbinDailyKPI).where(DustbinDailyKPI.kpi_date < cutoff))
            event_cutoff = datetime.now().astimezone() - timedelta(days=KPI_RETENTION_DAYS)
            await db.execute(sa_delete(DustbinCollectionEvent).where(DustbinCollectionEvent.collected_at < event_cutoff))

            await db.commit()

        print(f"Dustbin KPI update finished. Updated {len(rows)} dustbins, recorded {len(event_rows)} collection events.")
