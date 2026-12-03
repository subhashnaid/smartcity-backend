# background_tasks/water_tanks.py

import numpy as np
from typing import List
from sqlmodel import select
from sqlalchemy import delete as sa_delete
from sqlalchemy.sql import func
from sqlalchemy.dialects.postgresql import insert as pg_insert
import asyncio
from datetime import timedelta, date

# Local application imports
from models.water_tanks import WaterTank, WaterTankDailyKPI
from influx_repos.water_tanks import WaterTankInfluxRepo

KPI_RETENTION_DAYS = 60

class WaterTankKPIUpdater:
    """
    Contains all business logic for calculating and caching KPIs for Water Tanks.
    """

    # --- Core Mathematical and Logical Operations ---
    @staticmethod
    def _calculate_fill_level(tank_height: float, distance: float) -> float:
        # tank_height is stored in centimeters already (matches distance_cm's
        # unit) — no unit conversion needed here.
        if tank_height <= 0 or distance is None or distance < 0: return 0.0
        fill_level = ((tank_height - distance) / tank_height) * 100
        return max(0.0, min(100.0, round(fill_level, 2)))

    @staticmethod
    def _calculate_leak_incident(fill_level_history: list, tank_height: float) -> bool:
        if len(fill_level_history) < 5: return False
        levels = [WaterTankKPIUpdater._calculate_fill_level(tank_height, dist) for _, dist in fill_level_history]
        recent_levels = levels[-4:]
        if len(recent_levels) > 1 and (recent_levels[0] - recent_levels[-1] > 10): return True
        return False

    @staticmethod
    def _calculate_daily_consumption(fill_level_history: list, tank_height: float, tank_capacity: float) -> float:
        if len(fill_level_history) < 2: return 0.0
        start_level = WaterTankKPIUpdater._calculate_fill_level(tank_height, fill_level_history[0][1])
        end_level = WaterTankKPIUpdater._calculate_fill_level(tank_height, fill_level_history[-1][1])
        consumption_percentage = max(0, start_level - end_level)
        return round((consumption_percentage / 100) * tank_capacity, 2)

    @staticmethod
    def _calculate_refill_frequency(fill_level_history: list, tank_height: float) -> int:
        if not fill_level_history: return 0
        levels = [WaterTankKPIUpdater._calculate_fill_level(tank_height, dist) for _, dist in fill_level_history]
        refill_count, is_filling = 0, False
        for i in range(1, len(levels)):
            if levels[i] - levels[i - 1] > 15 and not is_filling:
                refill_count += 1
                is_filling = True
            elif levels[i] <= levels[i - 1]:
                is_filling = False
        return refill_count

    @staticmethod
    def _forecast_battery_life(battery_history: list) -> float:
        """
        Forecasts remaining battery life.
        FIX: Handles very slow drains correctly for long-lasting batteries.
        """
        if len(battery_history) < 2:
            return -1.0  # Not enough data

        time_span = battery_history[-1][0] - battery_history[0][0]
        if time_span < timedelta(hours=1):
            return -1.0 # Not enough data over a meaningful period

        days = np.array([(t - battery_history[0][0]).total_seconds() / (3600*24) for t, _ in battery_history]).reshape(-1, 1)
        levels = np.array([level for _, level in battery_history])
        
        # If all battery levels are identical, the drain is zero.
        if np.all(levels == levels[0]):
            return 99999.0 # Indicates no measurable drain, effectively infinite life

        coeffs = np.polyfit(days.flatten(), levels, 1)
        daily_drain_rate = -coeffs[0]
        
        # If the rate is negative or zero, it's charging or not draining.
        if daily_drain_rate <= 0:
            return 99999.0 
        
        current_battery = levels[-1]
        days_remaining = current_battery / daily_drain_rate

        # Cap the forecast at a reasonable maximum (e.g., 10 years) 
        # to prevent absurdly large numbers in the UI.
        return round(min(days_remaining, 3650.0), 1)

    @staticmethod
    async def run_update(session_factory):
        """
        Standardized method called by the scheduler to update all water tank
        KPIs. Takes a session *factory*, not an open session — the DB
        connection is only held for the brief read and write phases, not
        across the slow InfluxDB round-trips in between, so it isn't
        needlessly occupying a pool slot while waiting on Influx.
        """
        print("Starting background update for Water Tank KPIs...")

        async with session_factory() as db:
            result = await db.execute(select(WaterTank))
            tanks: List[WaterTank] = result.scalars().all()
        # DB session released here, before the InfluxDB calls below.

        if not tanks:
            print("No water tanks found to update.")
            return

        device_ids = [tank.device_id for tank in tanks]
        latest_readings, fill_24h, fill_7d, battery_30d = await asyncio.gather(
            WaterTankInfluxRepo.get_latest_readings_bulk(device_ids),
            WaterTankInfluxRepo.get_fill_level_history_bulk(device_ids, 24),
            WaterTankInfluxRepo.get_fill_level_history_bulk(device_ids, 24 * 7),
            WaterTankInfluxRepo.get_battery_history_bulk(device_ids, 30),
        )

        rows = []
        for tank in tanks:
            reading = latest_readings.get(tank.device_id)
            if not reading: continue

            fill_level = WaterTankKPIUpdater._calculate_fill_level(tank.tank_height, reading.get('distance_cm'))

            rows.append({
                "device_id": tank.device_id,
                "kpi_date": date.today(),
                "fill_level_percent": fill_level,
                "is_overflow_incident": fill_level > 95.0,
                "is_leak_incident": WaterTankKPIUpdater._calculate_leak_incident(fill_24h.get(tank.device_id, []), tank.tank_height),
                "daily_water_consumption_liters": WaterTankKPIUpdater._calculate_daily_consumption(fill_24h.get(tank.device_id, []), tank.tank_height, tank.tank_capacity),
                "refill_frequency_per_week": WaterTankKPIUpdater._calculate_refill_frequency(fill_7d.get(tank.device_id, []), tank.tank_height),
                "battery_life_forecast_days": WaterTankKPIUpdater._forecast_battery_life(battery_30d.get(tank.device_id, [])),
            })

        if not rows:
            print("Water Tank KPI update finished. Updated 0 tanks.")
            return

        # Re-acquire a fresh session only for the write phase: upsert today's
        # row per device (one row per device per day, refreshed hourly), then
        # prune anything older than the retention window.
        async with session_factory() as db:
            insert_stmt = pg_insert(WaterTankDailyKPI).values(rows)
            upsert_stmt = insert_stmt.on_conflict_do_update(
                index_elements=["device_id", "kpi_date"],
                set_={
                    "fill_level_percent": insert_stmt.excluded.fill_level_percent,
                    "is_overflow_incident": insert_stmt.excluded.is_overflow_incident,
                    "is_leak_incident": insert_stmt.excluded.is_leak_incident,
                    "daily_water_consumption_liters": insert_stmt.excluded.daily_water_consumption_liters,
                    "refill_frequency_per_week": insert_stmt.excluded.refill_frequency_per_week,
                    "battery_life_forecast_days": insert_stmt.excluded.battery_life_forecast_days,
                    "updated_at": func.now(),
                },
            )
            await db.execute(upsert_stmt)

            cutoff = date.today() - timedelta(days=KPI_RETENTION_DAYS)
            await db.execute(sa_delete(WaterTankDailyKPI).where(WaterTankDailyKPI.kpi_date < cutoff))

            await db.commit()

        print(f"Water Tank KPI update finished. Updated {len(rows)} tanks.")

