# background_tasks/drainages.py

import numpy as np
import asyncio
from datetime import date, timedelta, timezone
from typing import List
from sqlmodel import select
from sqlalchemy import delete as sa_delete
from sqlalchemy.sql import func
from sqlalchemy.dialects.postgresql import insert as pg_insert

from models.drainages import Drainage, DrainageDailyKPI, DrainConditionAlert
from influx_repos.drainages import DrainageInfluxRepo

KPI_RETENTION_DAYS = 60


class DrainageKPIUpdater:
    """
    Calculates and caches KPIs for drainage sensors.
    Called by the central scheduler via scheduler.py.
    """

    @staticmethod
    def _calculate_water_level(drain_height: float, distance: float) -> float:
        if drain_height <= 0 or distance is None or distance < 0:
            return 0.0
        level = ((drain_height - distance) / drain_height) * 100
        return max(0.0, min(100.0, round(level, 2)))

    @staticmethod
    def _calculate_rate_of_rise(level_history: list, drain_height: float) -> float:
        """Rate of rise in %/min over the last hour."""
        if len(level_history) < 2:
            return 0.0
        recent = [
            item for item in level_history
            if (level_history[-1][0] - item[0]).total_seconds() <= 3600
        ]
        if len(recent) < 2:
            return 0.0
        start_level = DrainageKPIUpdater._calculate_water_level(drain_height, recent[0][1])
        end_level   = DrainageKPIUpdater._calculate_water_level(drain_height, recent[-1][1])
        time_diff_min = (recent[-1][0] - recent[0][0]).total_seconds() / 60
        if time_diff_min <= 0:
            return 0.0
        return round((end_level - start_level) / time_diff_min, 2)

    @staticmethod
    def _detect_blockage(level_history: list, drain_height: float) -> bool:
        """
        UF-03 Blockage Pattern Detection:
        1. Sustained high level (>75%) with low variance (<5), OR
        2. Persistent stagnant accumulation (>=6 readings >=55% with <3% drop across window).
        """
        if len(level_history) < 6:
            return False
        levels = [
            DrainageKPIUpdater._calculate_water_level(drain_height, dist)
            for _, dist in level_history
        ]
        if len(levels) >= 10 and np.mean(levels) > 75.0 and np.var(levels) < 5.0:
            return True
        if np.mean(levels) >= 55.0 and (levels[0] - levels[-1]) < 3.0 and np.var(levels) < 4.0:
            return True
        return False

    @staticmethod
    def _forecast_battery_life(battery_history: list) -> float:
        """
        Forecast remaining battery life (days) via linear regression.
        Handles: too-little data, zero drain, all-identical timestamps.
        """
        if len(battery_history) < 2:
            return -1.0

        # Normalise timestamps to UTC so subtraction always works
        def _to_utc(t):
            return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)

        t0 = _to_utc(battery_history[0][0])
        days   = np.array([(_to_utc(t) - t0).total_seconds() / 86400 for t, _ in battery_history])
        levels = np.array([lvl for _, lvl in battery_history])

        # Not enough time spread → can't fit a meaningful line
        if days[-1] <= 0:
            return -1.0

        # All levels identical → no measurable drain
        if np.all(levels == levels[0]):
            return 9999.0

        try:
            coeffs = np.polyfit(days, levels, 1)
        except np.linalg.LinAlgError:
            return -1.0

        daily_drain_rate = -coeffs[0]
        if daily_drain_rate <= 0:
            return 9999.0

        days_remaining = levels[-1] / daily_drain_rate
        return round(min(days_remaining, 3650.0), 1)   # cap at 10 years

    # ─────────────────────────────────────────────────────────────────────────
    @staticmethod
    async def run_update(session_factory):
        """
        Main entry point called by the scheduler. Takes a session *factory*,
        not an open session — the DB connection is only held for the brief
        read and write phases, not across the slow InfluxDB round-trips in
        between.
        """
        print("Starting drainage KPI update process...")

        async with session_factory() as db:
            result = await db.execute(select(Drainage))
            drainages: List[Drainage] = result.scalars().all()
        # DB session released here, before the InfluxDB calls below.

        if not drainages:
            print("No drainage sensors found to update.")
            return

        device_ids = [d.device_id for d in drainages]

        # Fetch all InfluxDB data concurrently using native async Influx queries
        level_history_24h_map, battery_history_30d_map, latest_readings_map = (
            await asyncio.gather(
                DrainageInfluxRepo.get_water_level_history_bulk(device_ids, 24),
                DrainageInfluxRepo.get_battery_history_bulk(device_ids, 30),
                DrainageInfluxRepo.get_latest_readings_bulk(device_ids),
            )
        )

        rows = []
        for drain in drainages:
            latest_reading = latest_readings_map.get(drain.device_id)
            if not latest_reading:
                continue

            level_history_24h   = level_history_24h_map.get(drain.device_id, [])
            battery_history_30d = battery_history_30d_map.get(drain.device_id, [])

            water_level  = DrainageKPIUpdater._calculate_water_level(
                drain.drain_height, latest_reading.get("distance_cm")
            )
            rate_of_rise = DrainageKPIUpdater._calculate_rate_of_rise(
                level_history_24h, drain.drain_height
            )

            rows.append({
                "device_id": drain.device_id,
                "kpi_date": date.today(),
                "water_level_percent": water_level,
                "is_critical_breach": water_level > drain.critical_level_percent,
                "is_flood_warning": rate_of_rise > 4.0,
                "rate_of_rise_percent_per_min": rate_of_rise,
                "is_blockage_detected": DrainageKPIUpdater._detect_blockage(level_history_24h, drain.drain_height),
                "battery_life_forecast_days": DrainageKPIUpdater._forecast_battery_life(battery_history_30d),
            })

        if not rows:
            print("Drainage KPI update finished. Updated 0 devices.")
            return

        # Re-acquire a fresh session only for the write phase: upsert today's
        # row per device, then prune anything older than the retention window.
        async with session_factory() as db:
            insert_stmt = pg_insert(DrainageDailyKPI).values(rows)
            upsert_stmt = insert_stmt.on_conflict_do_update(
                index_elements=["device_id", "kpi_date"],
                set_={
                    "water_level_percent": insert_stmt.excluded.water_level_percent,
                    "is_critical_breach": insert_stmt.excluded.is_critical_breach,
                    "is_flood_warning": insert_stmt.excluded.is_flood_warning,
                    "rate_of_rise_percent_per_min": insert_stmt.excluded.rate_of_rise_percent_per_min,
                    "is_blockage_detected": insert_stmt.excluded.is_blockage_detected,
                    "battery_life_forecast_days": insert_stmt.excluded.battery_life_forecast_days,
                    "updated_at": func.now(),
                },
            )
            await db.execute(upsert_stmt)

            cutoff = date.today() - timedelta(days=KPI_RETENTION_DAYS)
            await db.execute(sa_delete(DrainageDailyKPI).where(DrainageDailyKPI.kpi_date < cutoff))

            # UF-03 Alert Generation: create active condition alerts for blockage, critical breach, or rapid rise
            device_map = {d.device_id: d for d in drainages}
            active_res = await db.execute(
                select(DrainConditionAlert).where(DrainConditionAlert.is_active == True)  # noqa: E712
            )
            existing_pairs = {(a.device_id, a.alert_type) for a in active_res.scalars().all()}

            for row in rows:
                dev_id = row["device_id"]
                drain_obj = device_map.get(dev_id)
                label = (drain_obj.title or dev_id) if drain_obj else dev_id

                if row["is_blockage_detected"] and (dev_id, "blockage_suspected") not in existing_pairs:
                    db.add(DrainConditionAlert(
                        device_id=dev_id,
                        alert_type="blockage_suspected",
                        severity="Critical",
                        title=f"Suspected Blockage: {label}",
                        description=f"Sustained stagnant water pattern at {row['water_level_percent']:.1f}% suggests partial or complete blockage.",
                        is_active=True,
                    ))
                if row["is_critical_breach"] and (dev_id, "critical_water_level") not in existing_pairs:
                    db.add(DrainConditionAlert(
                        device_id=dev_id,
                        alert_type="critical_water_level",
                        severity="Critical",
                        title=f"Critical Water Level: {label}",
                        description=f"Ultrasonic water level reached {row['water_level_percent']:.1f}%, exceeding critical threshold.",
                        is_active=True,
                    ))
                if row["is_flood_warning"] and (dev_id, "rapid_rise") not in existing_pairs:
                    db.add(DrainConditionAlert(
                        device_id=dev_id,
                        alert_type="rapid_rise",
                        severity="Warning",
                        title=f"Rapid Water Rise: {label}",
                        description=f"Water level rising at {row['rate_of_rise_percent_per_min']:.2f}%/min; inspect downstream flow.",
                        is_active=True,
                    ))

            await db.commit()

        print(f"Drainage KPI update finished. Updated {len(rows)} devices.")