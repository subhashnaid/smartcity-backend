# services/water_tanks.py
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select
from typing import List, Tuple, Optional, Dict
from sqlalchemy import func, asc
from datetime import datetime, timezone, timedelta
import asyncio

# Local application imports
from models.water_tanks import WaterTank, WaterTankDailyKPI
from influx_repos.water_tanks import WaterTankInfluxRepo
from schemas.water_tanks import WaterTankDashboard, RealTimeKPIs, HistoricalKPIs, RawMetrics

ONLINE_THRESHOLD = timedelta(hours=2)

class WaterTankService:
    """
    This service class now focuses on efficiently fetching pre-calculated data
    to serve the dashboard API endpoints.
    """

    @staticmethod
    async def _get_latest_kpis_map(db: AsyncSession, device_ids: List[str]) -> Dict[str, WaterTankDailyKPI]:
        """
        Most recent water_tank_daily_kpis row per device (not strictly
        "today's" row — right after midnight, before the next hourly job
        runs, yesterday's row is still the latest known snapshot).
        """
        if not device_ids:
            return {}
        statement = (
            select(WaterTankDailyKPI)
            .where(WaterTankDailyKPI.device_id.in_(device_ids))
            .order_by(WaterTankDailyKPI.device_id, WaterTankDailyKPI.kpi_date.desc())
            .distinct(WaterTankDailyKPI.device_id)
        )
        result = await db.execute(statement)
        return {row.device_id: row for row in result.scalars().all()}

    @staticmethod
    def _split_kpis(kpi_row: Optional[WaterTankDailyKPI]) -> Tuple[RealTimeKPIs, HistoricalKPIs]:
        """Builds the dashboard's nested KPI shape from a flat daily-KPI row (or defaults if there isn't one yet)."""
        if kpi_row is None:
            return (
                RealTimeKPIs(fill_level_percent=0, is_overflow_incident=False, is_leak_incident=False),
                HistoricalKPIs(daily_water_consumption_liters=0, refill_frequency_per_week=0, battery_life_forecast_days=0),
            )
        return (
            RealTimeKPIs(
                fill_level_percent=kpi_row.fill_level_percent,
                is_overflow_incident=kpi_row.is_overflow_incident,
                is_leak_incident=kpi_row.is_leak_incident,
            ),
            HistoricalKPIs(
                daily_water_consumption_liters=kpi_row.daily_water_consumption_liters,
                refill_frequency_per_week=kpi_row.refill_frequency_per_week,
                battery_life_forecast_days=kpi_row.battery_life_forecast_days,
            ),
        )

    @staticmethod
    async def get_all_cities(db: AsyncSession) -> List[str]:
        """
        Returns all distinct city values present in the water tank table.
        """
        statement = (
            select(WaterTank.city)
            .where(WaterTank.city.is_not(None))
            .distinct()
            .order_by(asc(WaterTank.city))
        )
        result = await db.execute(statement)
        return [city for (city,) in result.all() if city]

    @staticmethod
    async def get_areas_by_city(db: AsyncSession, city: str) -> List[str]:
        """
        Returns all distinct area values for a given city in the water tank table.
        """
        statement = (
            select(WaterTank.area)
            .where(WaterTank.city == city, WaterTank.area.is_not(None))
            .distinct()
            .order_by(asc(WaterTank.area))
        )
        result = await db.execute(statement)
        return [area for (area,) in result.all() if area]

    @staticmethod
    async def get_paginated_dashboard_data(
        db: AsyncSession, city: str, area: str, limit: int, offset: int
    ) -> Tuple[List[WaterTankDashboard], int]:
        """
        Fetches paginated water tank data and the total count.
        It combines cached data from PostgreSQL with real-time data from InfluxDB.
        """
        # 1. Base query for filtering
        base_query = select(WaterTank).where(WaterTank.city == city, WaterTank.area == area)
        
        # 2. Get total count for pagination
        count_statement = select(func.count()).select_from(base_query.alias())
        total_result = await db.execute(count_statement)
        total_count = total_result.scalar_one_or_none() or 0

        # print("total records : ", total_count)
        
        # 3. Get the paginated data from PostgreSQL
        data_query = base_query.offset(offset).limit(limit)
        data_result = await db.execute(data_query)
        db_tanks: List[WaterTank] = data_result.scalars().all()
        
        if not db_tanks:
            return [], total_count

        # 4. Fetch latest raw metrics from InfluxDB in a non-blocking way, plus
        # each tank's latest cached KPI snapshot from water_tank_daily_kpis.
        device_ids = [tank.device_id for tank in db_tanks]
        latest_readings_map, kpis_map = await asyncio.gather(
            WaterTankInfluxRepo.get_latest_readings_bulk(device_ids),
            WaterTankService._get_latest_kpis_map(db, device_ids),
        )

        # 5. Assemble the final dashboard payloads
        dashboards = []
        for tank in db_tanks:
            raw_metrics = latest_readings_map.get(tank.device_id)
            if not raw_metrics:
                # FIX: Provide a complete and valid default dictionary that satisfies the RawMetrics schema
                raw_metrics = {
                    "timestamp": None,
                    "distance_cm": 0,
                    "temperature_celsius": 0,
                    "tilt_tamper": "unknown",
                    "battery_percent": 0,
                    "device_status": "offline",
                    "node_type": "unknown"
                }

            real_time_kpis, historical_kpis = WaterTankService._split_kpis(kpis_map.get(tank.device_id))
            dashboards.append(WaterTankDashboard(
                **tank.model_dump(),
                raw_metrics=RawMetrics(**raw_metrics),
                real_time_kpis=real_time_kpis,
                historical_kpis=historical_kpis,
            ))

        return dashboards, total_count

    @staticmethod
    async def get_overview_analytics(
        db: AsyncSession, city: str,
        low_water_threshold_percent: float = 20.0,
        critical_water_threshold_percent: float = 5.0,
    ) -> dict:
        """
        City-wide summary: total tanks, count of low-water tanks (below
        low_water_threshold_percent) and critical tanks (below the
        stricter critical_water_threshold_percent — a critical tank is
        also counted as low), and count of online devices (reported
        within the last 2 hours). Storage-in-liters figures live in
        get_storage_analytics (/analytics/storage) — not duplicated here.
        Tanks with no cached reading yet don't count toward either
        threshold — "unknown" isn't the same as "low"/"critical".
        """
        statement = select(WaterTank).where(WaterTank.city == city)
        result = await db.execute(statement)
        tanks: List[WaterTank] = result.scalars().all()

        total_tanks = len(tanks)

        if total_tanks == 0:
            return {
                "city": city,
                "total_tanks": 0,
                "low_water_tanks": 0,
                "low_water_threshold_percent": low_water_threshold_percent,
                "critical_water_tanks": 0,
                "critical_water_threshold_percent": critical_water_threshold_percent,
                "online_devices": 0,
                "offline_devices": 0,
            }

        device_ids = [tank.device_id for tank in tanks]
        latest_readings_map, kpis_map = await asyncio.gather(
            WaterTankInfluxRepo.get_latest_readings_bulk(device_ids),
            WaterTankService._get_latest_kpis_map(db, device_ids),
        )

        now = datetime.now(timezone.utc)
        low_water_tanks = 0
        critical_water_tanks = 0
        online_devices = 0

        for tank in tanks:
            kpi_row = kpis_map.get(tank.device_id)
            fill_level = kpi_row.fill_level_percent if kpi_row else None
            if fill_level is not None and fill_level < low_water_threshold_percent:
                low_water_tanks += 1
            if fill_level is not None and fill_level < critical_water_threshold_percent:
                critical_water_tanks += 1

            reading = latest_readings_map.get(tank.device_id)
            timestamp = reading.get("timestamp") if reading else None
            if timestamp:
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                if (now - timestamp) < ONLINE_THRESHOLD:
                    online_devices += 1

        return {
            "city": city,
            "total_tanks": total_tanks,
            "low_water_tanks": low_water_tanks,
            "low_water_threshold_percent": low_water_threshold_percent,
            "critical_water_tanks": critical_water_tanks,
            "critical_water_threshold_percent": critical_water_threshold_percent,
            "online_devices": online_devices,
            "offline_devices": total_tanks - online_devices,
        }

    # --- Shared helpers for the trend/storage analytics below ---

    @staticmethod
    def _calculate_fill_level(tank_height: float, distance: Optional[float]) -> float:
        """
        tank_height is stored in centimeters already (matches distance_cm's
        unit) — no unit conversion needed here.
        """
        if tank_height <= 0 or distance is None or distance < 0:
            return 0.0
        fill_level = ((tank_height - distance) / tank_height) * 100
        return max(0.0, min(100.0, round(fill_level, 2)))

    @staticmethod
    def _fill_level_at_or_before(
        history: List[Tuple[datetime, float]], tank_height: float, boundary: datetime
    ) -> Optional[float]:
        """
        Fill level (%) from the last reading at or before `boundary`.
        `history` must be sorted ascending by timestamp (as returned by
        get_fill_level_history_bulk). Returns None if there's no reading
        at or before the boundary at all.
        """
        candidate_distance = None
        for ts, distance in history:
            if ts <= boundary:
                candidate_distance = distance
            else:
                break
        if candidate_distance is None:
            return None
        return WaterTankService._calculate_fill_level(tank_height, candidate_distance)

    @staticmethod
    async def get_water_level_trend(db: AsyncSession, city: str, area: str, view: str = "daily") -> dict:
        """
        Calculates realistic time-series points based on the required view:
        - daily: Hourly buckets (raw-like).
        - weekly: 2-Hour buckets (mildly smoothed).
        - monthly: Aggregated daily Min/Max/Avg (calculates internal hourly buckets first).
        """
        statement = select(WaterTank).where(WaterTank.city == city, WaterTank.area == area)
        result = await db.execute(statement)
        tanks: List[WaterTank] = result.scalars().all()

        if not tanks:
            return {"city": city, "area": area, "view": view, "trend": []}

        device_ids = [t.device_id for t in tanks]
        tank_heights = {t.device_id: t.tank_height for t in tanks}

        # 1. Determine Window & Bucket Resolution based on the view
        if view == "daily":
            hours_window = 24
            bucket_delta = timedelta(hours=1)
        elif view == "weekly":
            hours_window = 24 * 7
            bucket_delta = timedelta(hours=2)
        elif view == "monthly":
            hours_window = 24 * 30
            # For monthly, calculate high-res hourly internally to extract daily min/max
            bucket_delta = timedelta(hours=1)
        else:
            hours_window = 24
            bucket_delta = timedelta(hours=1)

        # Fetch history (+24h buffer to capture readings just prior to our window)
        history_map = await WaterTankInfluxRepo.get_fill_level_history_bulk(
            device_ids, hours_window + 24
        )

        now = datetime.now().astimezone()
        start_time = (now - timedelta(hours=hours_window)).replace(minute=0, second=0, microsecond=0)

        # 2. Forward-Fill Starting Level (Establish what the water level was BEFORE the window started)
        last_known_levels = {did: None for did in device_ids}
        for did in device_ids:
            for ts, dist in history_map.get(did, []):
                if ts < start_time:
                    last_known_levels[did] = WaterTankService._calculate_fill_level(tank_heights[did], dist)
                else:
                    break  # Stop once we enter our actual time window

        # 3. Generate high-resolution time series chunks
        current_time = start_time
        high_res_trend = []

        while current_time <= now:
            bucket_end = current_time + bucket_delta
            bucket_levels = []

            for did in device_ids:
                # Find all readings for this tank inside the current time bucket
                readings = [
                    dist for ts, dist in history_map.get(did, [])
                    if current_time <= ts < bucket_end
                ]
                
                if readings:
                    # Average the raw distances in this bucket, then calculate level
                    avg_dist = sum(readings) / len(readings)
                    level = WaterTankService._calculate_fill_level(tank_heights[did], avg_dist)
                    last_known_levels[did] = level # Update forward-fill memory
                else:
                    # No readings in this bucket? Carry over the last known state
                    level = last_known_levels[did]

                if level is not None:
                    bucket_levels.append(level)

            # Average across ALL tanks in the area for this specific time slice.
            # None (not 0.0) when nothing contributed — a bucket with zero data
            # is "unknown", not "the tank was empty". Only reachable when a
            # device has never reported at all (forward-fill already covers
            # "quiet for a while"), but a real reading of 0% must stay 0%.
            avg_val = round(sum(bucket_levels) / len(bucket_levels), 2) if bucket_levels else None

            high_res_trend.append({
                "timestamp": current_time,
                "average_fill_percent": avg_val
            })
            current_time = bucket_end

        # 4. Format and Return based on required exact View
        trend = []
        if view in ["daily", "weekly"]:
            # Plot the exact points for the chart
            for item in high_res_trend:
                trend.append({
                    "timestamp": item["timestamp"].isoformat(),
                    "average_fill_percent": item["average_fill_percent"]
                })
        elif view == "monthly":
            # Group the high-res 1-hour chunks by their local date to extract
            # min/max/avg. Every date that appears gets a point even if every
            # hourly bucket in it was None — that day is a real gap, not 0%.
            daily_groups: Dict[str, list] = {}
            for item in high_res_trend:
                date_str = item["timestamp"].date().isoformat()
                if date_str not in daily_groups:
                    daily_groups[date_str] = []
                if item["average_fill_percent"] is not None:
                    daily_groups[date_str].append(item["average_fill_percent"])

            for date_str, values in daily_groups.items():
                if values:
                    trend.append({
                        "timestamp": date_str,
                        "average_fill_percent": round(sum(values) / len(values), 2),
                        "min_fill_percent": round(min(values), 2),
                        "max_fill_percent": round(max(values), 2),
                    })
                else:
                    trend.append({
                        "timestamp": date_str,
                        "average_fill_percent": None,
                        "min_fill_percent": None,
                        "max_fill_percent": None,
                    })

        return {"city": city, "area": area, "view": view, "trend": trend}

    @staticmethod
    async def get_storage_analytics(db: AsyncSession, city: str) -> dict:
        """
        City-wide storage summary: total capacity vs current storage
        (liters), plus today's and yesterday's consumption (calendar days,
        server-local time) so the frontend can show a day-over-day change.
        """
        statement = select(WaterTank).where(WaterTank.city == city)
        result = await db.execute(statement)
        tanks: List[WaterTank] = result.scalars().all()

        total_tanks = len(tanks)
        total_capacity_liters = round(sum(t.tank_capacity for t in tanks), 2)

        if total_tanks == 0:
            return {
                "city": city,
                "total_tanks": 0,
                "reporting_tanks": 0,
                "total_capacity_liters": 0.0,
                "current_storage_liters": 0.0,
                "current_storage_percent": 0.0,
                "today_consumption_liters": 0.0,
                "yesterday_consumption_liters": 0.0,
                "consumption_change_percent": 0.0,
            }

        device_ids = [t.device_id for t in tanks]
        tank_heights = {t.device_id: t.tank_height for t in tanks}
        tank_capacities = {t.device_id: t.tank_capacity for t in tanks}

        # 48h covers "now", "start of today", and "start of yesterday".
        history_map = await WaterTankInfluxRepo.get_fill_level_history_bulk(
            device_ids, 48
        )

        now = datetime.now().astimezone()
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        yesterday_start = today_start - timedelta(days=1)

        current_storage_liters = 0.0
        known_capacity_liters = 0.0  # capacity of only the tanks that actually reported — the % denominator
        reporting_tanks = 0
        today_consumption_liters = 0.0
        yesterday_consumption_liters = 0.0

        for device_id in device_ids:
            history = history_map.get(device_id, [])
            tank_height = tank_heights[device_id]
            capacity = tank_capacities[device_id]

            level_now = WaterTankService._fill_level_at_or_before(history, tank_height, now)
            level_today_start = WaterTankService._fill_level_at_or_before(history, tank_height, today_start)
            level_yesterday_start = WaterTankService._fill_level_at_or_before(history, tank_height, yesterday_start)

            if level_now is not None:
                current_storage_liters += (level_now / 100) * capacity
                known_capacity_liters += capacity
                reporting_tanks += 1

            if level_now is not None and level_today_start is not None:
                today_consumption_liters += max(0.0, level_today_start - level_now) / 100 * capacity

            if level_today_start is not None and level_yesterday_start is not None:
                yesterday_consumption_liters += max(0.0, level_yesterday_start - level_today_start) / 100 * capacity

        # Against known_capacity_liters, not total_capacity_liters — otherwise
        # a batch of tanks going quiet silently deflates this number even
        # though the tanks that ARE reporting haven't changed at all.
        current_storage_percent = (
            round((current_storage_liters / known_capacity_liters) * 100, 2) if known_capacity_liters else 0.0
        )
        consumption_change_percent = (
            round(((today_consumption_liters - yesterday_consumption_liters) / yesterday_consumption_liters) * 100, 2)
            if yesterday_consumption_liters > 0 else 0.0
        )

        return {
            "city": city,
            "total_tanks": total_tanks,
            "reporting_tanks": reporting_tanks,
            "total_capacity_liters": total_capacity_liters,
            "current_storage_liters": round(current_storage_liters, 2),
            "current_storage_percent": current_storage_percent,
            "today_consumption_liters": round(today_consumption_liters, 2),
            "yesterday_consumption_liters": round(yesterday_consumption_liters, 2),
            "consumption_change_percent": consumption_change_percent,
        }
    

    @staticmethod
    async def get_water_storage_distribution(db: AsyncSession, city: str, area: Optional[str] = None) -> dict:
        """
        Distribution of tanks across four fill-level bands, plus a separate
        "unknown" bucket for tanks with no cached reading yet. Those must
        NOT fall into "low" — a batch of newly registered or offline
        devices would otherwise look like a low-water alert.

        Scoped to city, or city+area when area is given.
        """
        statement = select(WaterTank).where(WaterTank.city == city)
        if area:
            statement = statement.where(WaterTank.area == area)
        result = await db.execute(statement)
        tanks: List[WaterTank] = result.scalars().all()

        distribution = {
            "low_level": 0,    # 0 - 25%
            "medium_level": 0, # 26 - 50%
            "normal_level": 0, # 51 - 75%
            "high_level": 0,   # 76 - 100%
            "unknown": 0,      # no cached reading yet
        }

        device_ids = [tank.device_id for tank in tanks]
        kpis_map = await WaterTankService._get_latest_kpis_map(db, device_ids)

        for tank in tanks:
            kpi_row = kpis_map.get(tank.device_id)
            fill_level = kpi_row.fill_level_percent if kpi_row else None
            if fill_level is None:
                distribution["unknown"] += 1
            elif fill_level <= 25.0:
                distribution["low_level"] += 1
            elif fill_level <= 50.0:
                distribution["medium_level"] += 1
            elif fill_level <= 75.0:
                distribution["normal_level"] += 1
            else:
                distribution["high_level"] += 1

        return {
            "city": city,
            "area": area,
            "total_tanks": len(tanks),
            "distribution": distribution
        }    

    @staticmethod
    async def get_dashboard_data(db: AsyncSession, device_id: str) -> Optional[WaterTankDashboard]:
        """
        Gets dashboard data for a single, specific water tank.
        """
        tank = await db.get(WaterTank, device_id)
        if not tank:
            return None
        
        # Fetch latest raw metrics and the cached KPI snapshot in a non-blocking way
        latest_reading, kpis_map = await asyncio.gather(
            WaterTankInfluxRepo.get_latest_readings_bulk([device_id]),
            WaterTankService._get_latest_kpis_map(db, [device_id]),
        )
        raw_metrics = latest_reading.get(device_id)
        kpi_row = kpis_map.get(device_id)

        if not raw_metrics:
            # FIX: Provide a complete and valid default dictionary here as well
            raw_metrics = {
                "timestamp": None,
                "distance_cm": 0,
                "temperature_celsius": 0,
                "tilt_tamper": "unknown",
                "battery_percent": 0,
                "device_status": "offline",
                "node_type": "unknown"
            }

        real_time_kpis, historical_kpis = WaterTankService._split_kpis(kpi_row)
        return WaterTankDashboard(
            **tank.model_dump(),
            raw_metrics=RawMetrics(**raw_metrics),
            real_time_kpis=real_time_kpis,
            historical_kpis=historical_kpis,
        )

