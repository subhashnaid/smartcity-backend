# services/dustbins.py
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select
from typing import Dict, List, Tuple, Optional
from sqlalchemy import func, asc
from datetime import date, datetime, timezone, timedelta
import asyncio

from models.dustbins import Dustbin, DustbinDailyKPI, DustbinCollectionEvent
from influx_repos.dustbins import DustbinInfluxRepo
from schemas.dustbins import DustbinDashboard, RealTimeKPIs, HistoricalKPIs, RawMetrics

ONLINE_THRESHOLD = timedelta(hours=6)
COLLECTION_EFFICIENCY_WINDOW_DAYS = 7

class DustbinService:
    """
    This service class now focuses on efficiently fetching pre-calculated data
    to serve the dashboard API endpoints.
    """

    @staticmethod
    async def _get_latest_kpis_map(db: AsyncSession, device_ids: List[str]) -> Dict[str, DustbinDailyKPI]:
        """Most recent dustbin_daily_kpis row per device (not strictly today's — see WaterTankService for why)."""
        if not device_ids:
            return {}
        statement = (
            select(DustbinDailyKPI)
            .where(DustbinDailyKPI.device_id.in_(device_ids))
            .order_by(DustbinDailyKPI.device_id, DustbinDailyKPI.kpi_date.desc())
            .distinct(DustbinDailyKPI.device_id)
        )
        result = await db.execute(statement)
        return {row.device_id: row for row in result.scalars().all()}

    @staticmethod
    def _split_kpis(kpi_row: Optional[DustbinDailyKPI]) -> Tuple[RealTimeKPIs, HistoricalKPIs]:
        """Builds the dashboard's nested KPI shape from a flat daily-KPI row (or defaults if there isn't one yet)."""
        if kpi_row is None:
            return (
                RealTimeKPIs(fill_level_percent=0, is_overflow_alert=False, is_fire_alert=False, is_toppled=False),
                HistoricalKPIs(collection_frequency_per_week=0, avg_full_to_empty_time_hours=0, battery_life_forecast_days=0),
            )
        return (
            RealTimeKPIs(
                fill_level_percent=kpi_row.fill_level_percent,
                is_overflow_alert=kpi_row.is_overflow_alert,
                is_fire_alert=kpi_row.is_fire_alert,
                is_toppled=kpi_row.is_toppled,
            ),
            HistoricalKPIs(
                collection_frequency_per_week=kpi_row.collection_frequency_per_week,
                avg_full_to_empty_time_hours=kpi_row.avg_full_to_empty_time_hours,
                battery_life_forecast_days=kpi_row.battery_life_forecast_days,
            ),
        )

    @staticmethod
    async def get_all_cities(db: AsyncSession) -> List[str]:
        """
        Returns all distinct city values present in the dustbin table.
        """
        statement = (
            select(Dustbin.city)
            .where(Dustbin.city.is_not(None))
            .distinct()
            .order_by(asc(Dustbin.city))
        )
        result = await db.execute(statement)
        return [city for (city,) in result.all() if city]

    @staticmethod
    async def get_areas_by_city(db: AsyncSession, city: str) -> List[str]:
        """
        Returns all distinct area values for a given city in the dustbin table.
        """
        statement = (
            select(Dustbin.area)
            .where(Dustbin.city == city, Dustbin.area.is_not(None))
            .distinct()
            .order_by(asc(Dustbin.area))
        )
        result = await db.execute(statement)
        return [area for (area,) in result.all() if area]

    @staticmethod
    async def get_paginated_dashboard_data(
        db: AsyncSession, city: str, area: str, limit: int, offset: int
    ) -> Tuple[List[DustbinDashboard], int]:
        """
        Fetches paginated dustbin data and the total count.
        It combines cached data from PostgreSQL with real-time data from InfluxDB.
        """
        base_query = select(Dustbin).where(Dustbin.city == city, Dustbin.area == area)
        
        count_statement = select(func.count()).select_from(base_query.alias())
        total_result = await db.execute(count_statement)
        total_count = total_result.scalar_one_or_none() or 0
        
        data_query = base_query.offset(offset).limit(limit)
        data_result = await db.execute(data_query)
        db_dustbins: List[Dustbin] = data_result.scalars().all()
        
        if not db_dustbins:
            return [], total_count

        device_ids = [d.device_id for d in db_dustbins]
        latest_readings_map, kpis_map = await asyncio.gather(
            DustbinInfluxRepo.get_latest_readings_bulk(device_ids),
            DustbinService._get_latest_kpis_map(db, device_ids),
        )

        dashboards = []
        for dustbin in db_dustbins:
            raw_metrics = latest_readings_map.get(dustbin.device_id)
            if not raw_metrics:
                # FIX: Provide a complete and valid default dictionary that satisfies the RawMetrics schema
                raw_metrics = {
                    "timestamp": None,
                    "distance_cm": None,
                    "temperature_celsius": 0,
                    "tilt_tamper": "unknown",
                    "battery_percent": 0,
                    "device_status": "offline",
                    "node_type": "unknown"
                }

            real_time_kpis, historical_kpis = DustbinService._split_kpis(kpis_map.get(dustbin.device_id))
            dashboards.append(DustbinDashboard(
                **dustbin.model_dump(),
                raw_metrics=RawMetrics(**raw_metrics),
                real_time_kpis=real_time_kpis,
                historical_kpis=historical_kpis,
            ))

        return dashboards, total_count

    @staticmethod
    async def get_dashboard_data(db: AsyncSession, device_id: str) -> Optional[DustbinDashboard]:
        """
        Gets dashboard data for a single, specific dustbin.
        """
        dustbin = await db.get(Dustbin, device_id)
        if not dustbin:
            return None
        
        latest_reading, kpis_map = await asyncio.gather(
            DustbinInfluxRepo.get_latest_readings_bulk([device_id]),
            DustbinService._get_latest_kpis_map(db, [device_id]),
        )
        raw_metrics = latest_reading.get(device_id)
        if not raw_metrics:
            # FIX: Provide a complete and valid default dictionary here as well
            raw_metrics = {
                "timestamp": None,
                "distance_cm": None,
                "temperature_celsius": 0,
                "tilt_tamper": "unknown",
                "battery_percent": 0,
                "device_status": "offline",
                "node_type": "unknown"
            }

        real_time_kpis, historical_kpis = DustbinService._split_kpis(kpis_map.get(device_id))
        return DustbinDashboard(
            **dustbin.model_dump(),
            raw_metrics=RawMetrics(**raw_metrics),
            real_time_kpis=real_time_kpis,
            historical_kpis=historical_kpis,
        )

    # --- City-wide overview analytics ---

    @staticmethod
    async def _get_recent_collection_events(
        db: AsyncSession, device_ids: List[str], window_days: int = COLLECTION_EFFICIENCY_WINDOW_DAYS
    ) -> List[DustbinCollectionEvent]:
        """Every detected collection event in the trailing window_days, city-wide."""
        if not device_ids:
            return []
        cutoff = datetime.now().astimezone() - timedelta(days=window_days)
        statement = select(DustbinCollectionEvent).where(
            DustbinCollectionEvent.device_id.in_(device_ids),
            DustbinCollectionEvent.collected_at >= cutoff,
        )
        result = await db.execute(statement)
        return result.scalars().all()

    @staticmethod
    async def get_overview_analytics(db: AsyncSession, city: str, collection_threshold_percent: float = 80.0) -> dict:
        """
        City-wide summary: total bins, active vs. offline (reported within
        the last 2 hours), average fill level, bins currently overflowing
        (is_overflow_alert, the same >95% flag used everywhere else), and
        bins at/above the collection threshold. Collection efficiency has
        its own dedicated endpoint — GET /analytics/collection-efficiency —
        since it needed a response shape (window_days, on-time/late counts)
        that didn't fit this overview.
        """
        statement = select(Dustbin).where(Dustbin.city == city)
        result = await db.execute(statement)
        dustbins: List[Dustbin] = result.scalars().all()

        total_smart_bins = len(dustbins)
        if total_smart_bins == 0:
            return {
                "city": city,
                "total_smart_bins": 0,
                "active_smart_bins": 0,
                "offline_smart_bins": 0,
                "average_fill_level_percent": None,
                "overflow_bins": 0,
                "collection_threshold_percent": collection_threshold_percent,
                "bins_requiring_collection": 0,
            }

        device_ids = [d.device_id for d in dustbins]
        now = datetime.now(timezone.utc)

        latest_readings_map, kpis_map = await asyncio.gather(
            DustbinInfluxRepo.get_latest_readings_bulk(device_ids),
            DustbinService._get_latest_kpis_map(db, device_ids),
        )

        active_smart_bins = 0
        for device_id in device_ids:
            reading = latest_readings_map.get(device_id)
            timestamp = reading.get("timestamp") if reading else None
            if timestamp:
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                if (now - timestamp) < ONLINE_THRESHOLD:
                    active_smart_bins += 1

        # "Unknown" (no cached reading yet) bins don't drag the average down
        # or count as needing collection/overflowing — same rule used
        # everywhere else.
        fill_levels = [row.fill_level_percent for row in kpis_map.values()]
        average_fill_level_percent = round(sum(fill_levels) / len(fill_levels), 2) if fill_levels else None
        overflow_bins = sum(1 for row in kpis_map.values() if row.is_overflow_alert)
        bins_requiring_collection = sum(
            1 for row in kpis_map.values() if row.fill_level_percent >= collection_threshold_percent
        )

        return {
            "city": city,
            "total_smart_bins": total_smart_bins,
            "active_smart_bins": active_smart_bins,
            "offline_smart_bins": total_smart_bins - active_smart_bins,
            "average_fill_level_percent": average_fill_level_percent,
            "overflow_bins": overflow_bins,
            "collection_threshold_percent": collection_threshold_percent,
            "bins_requiring_collection": bins_requiring_collection,
        }

    @staticmethod
    async def get_collection_efficiency(db: AsyncSession, city: str, window_days: int = COLLECTION_EFFICIENCY_WINDOW_DAYS) -> dict:
        """
        City-wide collection-efficiency summary: on-time/late/total
        collection counts and the resulting percentage, plus a count of
        bins with zero collections in the window — those don't count
        against the efficiency ratio (nothing to grade), but are surfaced
        separately so a neglected bin isn't simply invisible.
        """
        statement = select(Dustbin).where(Dustbin.city == city)
        result = await db.execute(statement)
        dustbins: List[Dustbin] = result.scalars().all()

        total_bins_in_city = len(dustbins)
        if total_bins_in_city == 0:
            return {
                "city": city,
                "window_days": window_days,
                "total_collections": 0,
                "on_time_collections": 0,
                "late_collections": 0,
                "collection_efficiency_percent": None,
                "total_bins_in_city": 0,
                "bins_never_collected_in_window": 0,
            }

        device_ids = [d.device_id for d in dustbins]
        events = await DustbinService._get_recent_collection_events(db, device_ids, window_days)

        bins_with_collections = {event.device_id for event in events}
        total_collections = len(events)
        on_time_collections = sum(1 for e in events if e.was_on_time)
        late_collections = total_collections - on_time_collections
        collection_efficiency_percent = (
            round((on_time_collections / total_collections) * 100, 2) if total_collections else None
        )

        return {
            "city": city,
            "window_days": window_days,
            "total_collections": total_collections,
            "on_time_collections": on_time_collections,
            "late_collections": late_collections,
            "collection_efficiency_percent": collection_efficiency_percent,
            "total_bins_in_city": total_bins_in_city,
            "bins_never_collected_in_window": total_bins_in_city - len(bins_with_collections),
        }

    @staticmethod
    async def get_status_distribution(
        db: AsyncSession, city: str, area: str,
        warning_threshold_percent: float = 50.0,
        collection_threshold_percent: float = 80.0,
    ) -> dict:
        """
        Bin status distribution for a city/area, for the donut-chart widget:
        Normal / Warning / Full by current fill level, plus Offline for bins
        that haven't reported within ONLINE_THRESHOLD (2 hours).

        Offline is checked BEFORE fill level — a bin that's gone quiet keeps
        whatever fill level it last reported, and classifying it by that
        stale number would misrepresent it as Normal/Warning/Full instead of
        flagging the real problem (it's not reporting at all).

        An online bin with no cached KPI row yet (brand new device, before
        the hourly job's first run) counts as Normal — the only edge case
        where "no data" isn't broken out separately, since a 4-bucket donut
        needs bucket counts to sum to the total.
        """
        statement = select(Dustbin).where(Dustbin.city == city, Dustbin.area == area)
        result = await db.execute(statement)
        dustbins: List[Dustbin] = result.scalars().all()

        total_bins = len(dustbins)
        distribution = {"normal": 0, "warning": 0, "full": 0, "offline": 0}

        if total_bins == 0:
            return {
                "city": city,
                "area": area,
                "total_bins": 0,
                "warning_threshold_percent": warning_threshold_percent,
                "collection_threshold_percent": collection_threshold_percent,
                "distribution": distribution,
            }

        device_ids = [d.device_id for d in dustbins]
        now = datetime.now(timezone.utc)

        latest_readings_map, kpis_map = await asyncio.gather(
            DustbinInfluxRepo.get_latest_readings_bulk(device_ids),
            DustbinService._get_latest_kpis_map(db, device_ids),
        )

        for device_id in device_ids:
            reading = latest_readings_map.get(device_id)
            timestamp = reading.get("timestamp") if reading else None
            is_online = False
            if timestamp:
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                is_online = (now - timestamp) < ONLINE_THRESHOLD

            if not is_online:
                distribution["offline"] += 1
                continue

            kpi_row = kpis_map.get(device_id)
            fill_level = kpi_row.fill_level_percent if kpi_row else None
            if fill_level is not None and fill_level >= collection_threshold_percent:
                distribution["full"] += 1
            elif fill_level is not None and fill_level >= warning_threshold_percent:
                distribution["warning"] += 1
            else:
                distribution["normal"] += 1

        return {
            "city": city,
            "area": area,
            "total_bins": total_bins,
            "warning_threshold_percent": warning_threshold_percent,
            "collection_threshold_percent": collection_threshold_percent,
            "distribution": distribution,
        }

    # view -> window length in days. Unlike get_water_level_trend (water
    # tanks), every view here returns one point per calendar day — there's
    # no cached hourly/2h resolution to draw on (dustbin_daily_kpis is
    # already daily-granularity), so "daily" is a 1-day window, not 24
    # hourly points. See DustbinTrend.view.
    TREND_VIEW_DAYS = {"daily": 1, "weekly": 7, "monthly": 30}

    @staticmethod
    async def get_trend(db: AsyncSession, city: str, area: str, view: str = "daily") -> dict:
        """
        Daily Average Fill Level % and Overflow Bins count for a city/area,
        one point per calendar day over the window implied by `view`.
        Computed straight from dustbin_daily_kpis (already one row per bin
        per day) — no InfluxDB query needed, since that table is exactly
        this granularity already.
        """
        days = DustbinService.TREND_VIEW_DAYS.get(view, 7)

        statement = select(Dustbin.device_id).where(Dustbin.city == city, Dustbin.area == area)
        result = await db.execute(statement)
        device_ids = [device_id for (device_id,) in result.all()]

        if not device_ids:
            return {"city": city, "area": area, "view": view, "trend": []}

        cutoff = date.today() - timedelta(days=days - 1)
        statement = select(DustbinDailyKPI).where(
            DustbinDailyKPI.device_id.in_(device_ids),
            DustbinDailyKPI.kpi_date >= cutoff,
        )
        result = await db.execute(statement)
        rows_by_date: Dict[date, List[DustbinDailyKPI]] = {}
        for row in result.scalars().all():
            rows_by_date.setdefault(row.kpi_date, []).append(row)

        trend = []
        for day_offset in range(days - 1, -1, -1):
            day = date.today() - timedelta(days=day_offset)
            day_rows = rows_by_date.get(day, [])
            fill_levels = [r.fill_level_percent for r in day_rows]
            trend.append({
                "timestamp": day.isoformat(),
                "average_fill_level_percent": round(sum(fill_levels) / len(fill_levels), 2) if fill_levels else None,
                "overflow_bins_count": sum(1 for r in day_rows if r.is_overflow_alert),
            })

        return {"city": city, "area": area, "view": view, "trend": trend}

