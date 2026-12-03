# services/drainages.py
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select
from typing import Dict, List, Tuple, Optional
from sqlalchemy import func, asc
from datetime import date, datetime, timezone, timedelta
import asyncio

from models.drainages import Drainage, DrainageDailyKPI, DrainInspection, DrainConditionAlert
from models.wards import MTMCWard
from influx_repos.drainages import DrainageInfluxRepo
from schemas.drainages import (
    DrainageDashboard, RealTimeKPIs, HistoricalKPIs, RawMetrics,
    DrainInspectionCreate, DrainInspectionUpdate,
)

ONLINE_THRESHOLD = timedelta(minutes=5)


class DrainageService:

    @staticmethod
    async def _get_latest_kpis_map(db: AsyncSession, device_ids: List[str]) -> Dict[str, DrainageDailyKPI]:
        """Most recent drainage_daily_kpis row per device (not strictly today's — see WaterTankService for why)."""
        if not device_ids:
            return {}
        statement = (
            select(DrainageDailyKPI)
            .where(DrainageDailyKPI.device_id.in_(device_ids))
            .order_by(DrainageDailyKPI.device_id, DrainageDailyKPI.kpi_date.desc())
            .distinct(DrainageDailyKPI.device_id)
        )
        result = await db.execute(statement)
        return {row.device_id: row for row in result.scalars().all()}

    @staticmethod
    def _split_kpis(kpi_row: Optional[DrainageDailyKPI]) -> Tuple[RealTimeKPIs, HistoricalKPIs]:
        """Builds the dashboard's nested KPI shape from a flat daily-KPI row (or defaults if there isn't one yet)."""
        if kpi_row is None:
            return (
                RealTimeKPIs(water_level_percent=0, is_critical_breach=False, is_flood_warning=False),
                HistoricalKPIs(rate_of_rise_percent_per_min=0, is_blockage_detected=False, battery_life_forecast_days=0),
            )
        return (
            RealTimeKPIs(
                water_level_percent=kpi_row.water_level_percent,
                is_critical_breach=kpi_row.is_critical_breach,
                is_flood_warning=kpi_row.is_flood_warning,
            ),
            HistoricalKPIs(
                rate_of_rise_percent_per_min=kpi_row.rate_of_rise_percent_per_min,
                is_blockage_detected=kpi_row.is_blockage_detected,
                battery_life_forecast_days=kpi_row.battery_life_forecast_days,
            ),
        )

    @staticmethod
    async def get_all_cities(db: AsyncSession) -> List[str]:
        """
        Returns all distinct city values present in the drainage table.
        """
        statement = (
            select(Drainage.city)
            .where(Drainage.city.is_not(None))
            .distinct()
            .order_by(asc(Drainage.city))
        )
        result = await db.execute(statement)
        return [city for (city,) in result.all() if city]

    @staticmethod
    async def get_areas_by_city(
        db: AsyncSession, city: str, include_all_wards: bool = False
    ) -> List[str]:
        """
        Returns distinct drainage areas for a city. When include_all_wards is True,
        includes the complete list of municipal wards for the selected city from
        mtmc_wards (ordered by ward_no), merged with any extra drainage areas.
        """
        areas: List[str] = []
        seen = set()

        if include_all_wards:
            ward_stmt = (
                select(MTMCWard.ward_name)
                .where(func.lower(MTMCWard.municipality) == city.strip().lower())
                .order_by(asc(MTMCWard.ward_no))
            )
            ward_res = await db.execute(ward_stmt)
            for (ward_name,) in ward_res.all():
                if ward_name and ward_name not in seen:
                    seen.add(ward_name)
                    areas.append(ward_name)

        statement = (
            select(Drainage.area)
            .where(Drainage.city == city, Drainage.area.is_not(None))
            .distinct()
            .order_by(asc(Drainage.area))
        )
        result = await db.execute(statement)
        for (area,) in result.all():
            if area and area not in seen:
                seen.add(area)
                areas.append(area)
        return areas

    @staticmethod
    async def get_paginated_dashboard_data(
        db: AsyncSession, city: str, area: str, limit: int, offset: int
    ) -> Tuple[List[DrainageDashboard], int]:

        base_query = select(Drainage).where(Drainage.city == city, Drainage.area == area)

        count_statement = select(func.count()).select_from(base_query.alias())
        total_result = await db.execute(count_statement)
        total_count = total_result.scalar_one_or_none() or 0

        data_query = base_query.offset(offset).limit(limit)
        data_result = await db.execute(data_query)
        db_drainages: List[Drainage] = data_result.scalars().all()

        if not db_drainages:
            return [], total_count

        device_ids = [d.device_id for d in db_drainages]
        latest_readings_map, kpis_map = await asyncio.gather(
            DrainageInfluxRepo.get_latest_readings_bulk(device_ids),
            DrainageService._get_latest_kpis_map(db, device_ids),
        )

        dashboards = []
        for drain in db_drainages:
            raw_metrics = latest_readings_map.get(drain.device_id)
            if not raw_metrics:
                raw_metrics = {
                    "timestamp": None,
                    "distance_cm": None,
                    "temperature_celsius": 0,
                    "tilt_tamper": "unknown",
                    "battery_percent": 0,
                    "device_status": "online",   # show online until first real reading arrives
                    "node_type": "unknown"
                }

            real_time_kpis, historical_kpis = DrainageService._split_kpis(kpis_map.get(drain.device_id))
            dashboards.append(DrainageDashboard(
                **drain.model_dump(),
                raw_metrics=RawMetrics(**raw_metrics),
                real_time_kpis=real_time_kpis,
                historical_kpis=historical_kpis,
            ))

        return dashboards, total_count

    @staticmethod
    async def get_dashboard_data(db: AsyncSession, device_id: str) -> Optional[DrainageDashboard]:

        drain = await db.get(Drainage, device_id)
        if not drain:
            return None

        latest_reading, kpis_map = await asyncio.gather(
            DrainageInfluxRepo.get_latest_readings_bulk([device_id]),
            DrainageService._get_latest_kpis_map(db, [device_id]),
        )
        raw_metrics = latest_reading.get(device_id)
        if not raw_metrics:
            raw_metrics = {
                "timestamp": None,
                "distance_cm": None,
                "temperature_celsius": 0,
                "tilt_tamper": "unknown",
                "battery_percent": 0,
                "device_status": "online",   # show online until first real reading arrives
                "node_type": "unknown"
            }

        real_time_kpis, historical_kpis = DrainageService._split_kpis(kpis_map.get(device_id))
        return DrainageDashboard(
            **drain.model_dump(),
            raw_metrics=RawMetrics(**raw_metrics),
            real_time_kpis=real_time_kpis,
            historical_kpis=historical_kpis,
        )

    # --- City-wide overview analytics ---

    @staticmethod
    async def get_overview_analytics(
        db: AsyncSession, city: str,
        warning_threshold_percent: float = 70.0,
        critical_threshold_percent: float = 90.0,
    ) -> dict:
        """
        City-wide summary: total drainage sensors, active vs. offline
        (reported within the last 5 minutes — per the dashboard spec for
        this endpoint), and Warning/Critical alert counts by water level.
        Critical also includes is_flood_warning (rapid rise) as an "other
        critical condition" alongside the level threshold, since a
        fast-rising drain is dangerous even before it's nearly full.
        Devices with no cached reading yet don't count toward either alert
        tier — "unknown" isn't the same as "normal".
        """
        statement = select(Drainage).where(Drainage.city == city)
        result = await db.execute(statement)
        drainages: List[Drainage] = result.scalars().all()

        total_drainages = len(drainages)
        if total_drainages == 0:
            return {
                "city": city,
                "total_drainages": 0,
                "active_devices": 0,
                "offline_devices": 0,
                "warning_threshold_percent": warning_threshold_percent,
                "critical_threshold_percent": critical_threshold_percent,
                "warning_alerts": 0,
                "critical_alerts": 0,
            }

        device_ids = [d.device_id for d in drainages]
        now = datetime.now(timezone.utc)

        latest_readings_map, kpis_map = await asyncio.gather(
            DrainageInfluxRepo.get_latest_readings_bulk(device_ids),
            DrainageService._get_latest_kpis_map(db, device_ids),
        )

        active_devices = 0
        for device_id in device_ids:
            reading = latest_readings_map.get(device_id)
            timestamp = reading.get("timestamp") if reading else None
            if timestamp:
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                if (now - timestamp) < ONLINE_THRESHOLD:
                    active_devices += 1

        warning_alerts = 0
        critical_alerts = 0
        for kpi_row in kpis_map.values():
            level = kpi_row.water_level_percent
            if level >= critical_threshold_percent or kpi_row.is_flood_warning:
                critical_alerts += 1
            elif level >= warning_threshold_percent:
                warning_alerts += 1

        return {
            "city": city,
            "total_drainages": total_drainages,
            "active_devices": active_devices,
            "offline_devices": total_drainages - active_devices,
            "warning_threshold_percent": warning_threshold_percent,
            "critical_threshold_percent": critical_threshold_percent,
            "warning_alerts": warning_alerts,
            "critical_alerts": critical_alerts,
        }

    @staticmethod
    async def get_status_distribution(
        db: AsyncSession, city: str, area: str,
        warning_threshold_percent: float = 70.0,
        critical_threshold_percent: float = 90.0,
    ) -> dict:
        """
        Drain status distribution for a city/area, for the donut-chart
        widget: Normal / Warning / Critical / Blocked. Critical is checked
        before Blocked — a blocked drain that's also critically full is the
        worse condition and shouldn't be split off into its own bucket.
        Devices with no cached KPI row yet count as Normal — the only edge
        case where "no data" isn't broken out separately, since a 4-bucket
        donut needs bucket counts to sum to the total.
        """
        statement = select(Drainage).where(Drainage.city == city, Drainage.area == area)
        result = await db.execute(statement)
        drainages: List[Drainage] = result.scalars().all()

        total_drainages = len(drainages)
        distribution = {"normal": 0, "warning": 0, "critical": 0, "blocked": 0}

        if total_drainages == 0:
            return {
                "city": city,
                "area": area,
                "total_drainages": 0,
                "warning_threshold_percent": warning_threshold_percent,
                "critical_threshold_percent": critical_threshold_percent,
                "distribution": distribution,
            }

        device_ids = [d.device_id for d in drainages]
        kpis_map = await DrainageService._get_latest_kpis_map(db, device_ids)

        for device_id in device_ids:
            kpi_row = kpis_map.get(device_id)
            if kpi_row is None:
                distribution["normal"] += 1
                continue

            level = kpi_row.water_level_percent
            if level >= critical_threshold_percent or kpi_row.is_flood_warning:
                distribution["critical"] += 1
            elif kpi_row.is_blockage_detected:
                distribution["blocked"] += 1
            elif level >= warning_threshold_percent:
                distribution["warning"] += 1
            else:
                distribution["normal"] += 1

        return {
            "city": city,
            "area": area,
            "total_drainages": total_drainages,
            "warning_threshold_percent": warning_threshold_percent,
            "critical_threshold_percent": critical_threshold_percent,
            "distribution": distribution,
        }

    # Every view returns one point per calendar day — drainage_daily_kpis
    # is already daily-granularity, same reasoning as DustbinService.get_trend.
    TREND_VIEW_DAYS = {"daily": 1, "weekly": 7, "monthly": 30}

    @staticmethod
    async def get_trend(db: AsyncSession, city: str, area: str, view: str = "daily") -> dict:
        """
        Daily average water level % for a city/area, one point per
        calendar day over the window implied by `view`. Computed straight
        from drainage_daily_kpis (already one row per device per day) — no
        InfluxDB query needed.
        """
        days = DrainageService.TREND_VIEW_DAYS.get(view, 7)

        statement = select(Drainage.device_id).where(Drainage.city == city, Drainage.area == area)
        result = await db.execute(statement)
        device_ids = [device_id for (device_id,) in result.all()]

        if not device_ids:
            return {"city": city, "area": area, "view": view, "trend": []}

        cutoff = date.today() - timedelta(days=days - 1)
        statement = select(DrainageDailyKPI).where(
            DrainageDailyKPI.device_id.in_(device_ids),
            DrainageDailyKPI.kpi_date >= cutoff,
        )
        result = await db.execute(statement)
        rows_by_date: Dict[date, List[DrainageDailyKPI]] = {}
        for row in result.scalars().all():
            rows_by_date.setdefault(row.kpi_date, []).append(row)

        trend = []
        for day_offset in range(days - 1, -1, -1):
            day = date.today() - timedelta(days=day_offset)
            day_rows = rows_by_date.get(day, [])
            levels = [r.water_level_percent for r in day_rows]
            trend.append({
                "timestamp": day.isoformat(),
                "average_water_level_percent": round(sum(levels) / len(levels), 2) if levels else None,
            })

        return {"city": city, "area": area, "view": view, "trend": trend}


# -----------------------------------------------------------------------------
# UF-03: Drain Condition Classification, Inspections, Alerts & Maintenance Queue
# -----------------------------------------------------------------------------

SILT_WASTE_SCORES = {
    "none": 0,
    "low": 8,
    "moderate": 18,
    "high": 30,
    "severe": 42,
}


class DrainConditionService:
    """
    Combines ultrasonic telemetry (water level, rate of rise, stagnation/blockage)
    with physical field inspection records (silt depth, solid waste, cleaning history)
    to classify drain conditions, raise alerts, and rank maintenance priorities.
    """

    @staticmethod
    def classify_drain_condition(
        *,
        water_level_percent: float,
        critical_level_percent: float,
        rate_of_rise: float,
        is_flood_warning: bool,
        sensor_blockage: bool,
        latest_inspection: Optional[DrainInspection],
    ) -> Tuple[str, int, Optional[str], str]:
        """
        Returns (condition_class, risk_score_0_100, blockage_reason, recommended_action).
        """
        score = 0
        reasons: List[str] = []

        # 1. Ultrasonic water-level contribution (up to 40 pts)
        if water_level_percent >= critical_level_percent:
            score += 40
            reasons.append(f"Water level at {water_level_percent:.1f}% (critical threshold {critical_level_percent:.0f}%)")
        elif water_level_percent >= 70.0:
            score += 24
            reasons.append(f"Elevated water level at {water_level_percent:.1f}%")
        elif water_level_percent >= 50.0:
            score += 12

        # 2. Rapid rise / flood behavior (up to 20 pts)
        if is_flood_warning or rate_of_rise > 4.0:
            score += 20
            reasons.append(f"Rapid water rise ({rate_of_rise:.2f}%/min)")
        elif rate_of_rise > 1.0:
            score += 10
            reasons.append(f"Rising water trend ({rate_of_rise:.2f}%/min)")

        # 3. Sensor-inferred & field-observed blockage (up to 35 pts)
        insp_active = (
            latest_inspection is not None
            and not (latest_inspection.cleaning_performed and latest_inspection.maintenance_status == "completed")
        )
        observed_blockage = bool(insp_active and latest_inspection.blockage_observed)

        if sensor_blockage and observed_blockage:
            score += 35
            loc = f" at {latest_inspection.blockage_location}" if latest_inspection.blockage_location else ""
            reasons.append(f"Confirmed blockage{loc} with stagnant high water telemetry")
        elif sensor_blockage:
            score += 28
            reasons.append("Sustained high water level with low drainage variance (suspected blockage)")
        elif observed_blockage:
            score += 30
            loc = f" at {latest_inspection.blockage_location}" if latest_inspection.blockage_location else ""
            reasons.append(f"Physical blockage observed during inspection{loc}")

        # 4. Physical silt & solid-waste accumulation (up to 30 pts)
        if insp_active and latest_inspection is not None:
            silt_pts = SILT_WASTE_SCORES.get(latest_inspection.silt_level, 0)
            waste_pts = SILT_WASTE_SCORES.get(latest_inspection.solid_waste_level, 0)
            accum_pts = min(30, round((silt_pts + waste_pts) * 0.5))
            score += accum_pts

            if latest_inspection.silt_level in ("high", "severe"):
                reasons.append(f"{latest_inspection.silt_level.title()} silt deposit ({latest_inspection.silt_depth_cm:.0f} cm)")
            elif latest_inspection.silt_level == "moderate":
                reasons.append(f"Moderate silt deposit ({latest_inspection.silt_depth_cm:.0f} cm)")

            if latest_inspection.solid_waste_level in ("high", "severe"):
                reasons.append(f"{latest_inspection.solid_waste_level.title()} solid-waste accumulation")
            elif latest_inspection.solid_waste_level == "moderate":
                reasons.append("Moderate solid-waste accumulation")

        score = max(0, min(100, score))

        # Classification into Normal | Warning | Critical
        is_critical = (
            water_level_percent >= critical_level_percent
            or is_flood_warning
            or (sensor_blockage and observed_blockage)
            or (insp_active and latest_inspection is not None and (
                latest_inspection.silt_level == "severe"
                or latest_inspection.solid_waste_level == "severe"
                or (observed_blockage and water_level_percent >= 50.0)
                or observed_blockage
            ))
            or score >= 65
        )
        is_warning = (
            not is_critical
            and (
                water_level_percent >= 70.0
                or sensor_blockage
                or rate_of_rise > 1.0
                or (insp_active and latest_inspection is not None and (
                    latest_inspection.silt_level in ("moderate", "high")
                    or latest_inspection.solid_waste_level in ("moderate", "high")
                ))
                or score >= 30
            )
        )

        if is_critical:
            condition_class = "Critical"
            action = "Dispatch desilting & jetting crew immediately to clear blockage."
        elif is_warning:
            condition_class = "Warning"
            action = "Schedule preventive silt & solid-waste cleaning within 48 hours."
        else:
            condition_class = "Normal"
            action = "No immediate intervention required; continue routine monitoring."

        blockage_reason = "; ".join(reasons) if reasons else None
        return condition_class, score, blockage_reason, action

    @staticmethod
    async def _ensure_active_alert(
        db: AsyncSession,
        *,
        device_id: str,
        alert_type: str,
        severity: str,
        title: str,
        description: str,
    ) -> None:
        existing_q = select(DrainConditionAlert).where(
            DrainConditionAlert.device_id == device_id,
            DrainConditionAlert.alert_type == alert_type,
            DrainConditionAlert.is_active == True,  # noqa: E712
        )
        res = await db.execute(existing_q)
        if res.scalar_one_or_none() is None:
            db.add(DrainConditionAlert(
                device_id=device_id,
                alert_type=alert_type,
                severity=severity,
                title=title,
                description=description,
                is_active=True,
            ))

    @staticmethod
    async def _resolve_device_alerts(db: AsyncSession, device_id: str, alert_types: List[str]) -> None:
        q = select(DrainConditionAlert).where(
            DrainConditionAlert.device_id == device_id,
            DrainConditionAlert.alert_type.in_(alert_types),
            DrainConditionAlert.is_active == True,  # noqa: E712
        )
        res = await db.execute(q)
        now = datetime.now(timezone.utc)
        for alert in res.scalars().all():
            alert.is_active = False
            alert.resolved_at = now
            db.add(alert)

    @staticmethod
    async def get_condition_assessments_and_priorities(
        db: AsyncSession,
        city: str,
        area: Optional[str] = None,
    ) -> dict:
        query = select(Drainage)
        if city and city != "All Cities":
            query = query.where(func.lower(Drainage.city) == city.strip().lower())
        if area and area != "All Areas":
            query = query.where(func.lower(Drainage.area) == area.strip().lower())
        drain_res = await db.execute(query)
        drains: List[Drainage] = drain_res.scalars().all()

        if not drains:
            return {
                "city": city,
                "area": area,
                "overview": {
                    "total_drains": 0,
                    "normal_count": 0,
                    "warning_count": 0,
                    "critical_count": 0,
                    "suspected_blockages": 0,
                    "pending_maintenance": 0,
                    "active_condition_alerts": 0,
                },
                "assessments": [],
            }

        device_ids = [d.device_id for d in drains]

        # Fetch latest KPIs, latest raw Influx readings, latest inspections, and active alerts
        latest_readings_map, kpis_map = await asyncio.gather(
            DrainageInfluxRepo.get_latest_readings_bulk(device_ids),
            DrainageService._get_latest_kpis_map(db, device_ids),
        )

        insp_q = (
            select(DrainInspection)
            .where(DrainInspection.device_id.in_(device_ids))
            .order_by(DrainInspection.inspected_at.desc())
        )
        insp_res = await db.execute(insp_q)
        latest_insp_map: Dict[str, DrainInspection] = {}
        last_cleaned_map: Dict[str, datetime] = {}
        for row in insp_res.scalars().all():
            if row.device_id not in latest_insp_map:
                latest_insp_map[row.device_id] = row
            if row.cleaned_at and row.device_id not in last_cleaned_map:
                last_cleaned_map[row.device_id] = row.cleaned_at

        alerts_q = select(DrainConditionAlert).where(
            DrainConditionAlert.device_id.in_(device_ids),
            DrainConditionAlert.is_active == True,  # noqa: E712
        )
        alerts_res = await db.execute(alerts_q)
        active_alert_counts: Dict[str, int] = {}
        total_active_alerts = 0
        for alert in alerts_res.scalars().all():
            active_alert_counts[alert.device_id] = active_alert_counts.get(alert.device_id, 0) + 1
            total_active_alerts += 1

        assessments = []
        normal_count = warning_count = critical_count = 0
        suspected_blockages = pending_maintenance = 0

        for drain in drains:
            kpi = kpis_map.get(drain.device_id)
            raw = latest_readings_map.get(drain.device_id)
            latest_insp = latest_insp_map.get(drain.device_id)

            # Prefer live ultrasonic reading if present, otherwise cached KPI
            water_level = kpi.water_level_percent if kpi else 0.0
            if raw and raw.get("distance_cm") is not None and drain.drain_height > 0:
                calc = ((drain.drain_height - float(raw["distance_cm"])) / drain.drain_height) * 100.0
                water_level = round(max(0.0, min(100.0, calc)), 2)

            rate_of_rise = kpi.rate_of_rise_percent_per_min if kpi else 0.0
            is_flood = kpi.is_flood_warning if kpi else False
            sensor_blockage = kpi.is_blockage_detected if kpi else False

            condition_class, risk_score, blockage_reason, recommended_action = DrainConditionService.classify_drain_condition(
                water_level_percent=water_level,
                critical_level_percent=drain.critical_level_percent,
                rate_of_rise=rate_of_rise,
                is_flood_warning=is_flood,
                sensor_blockage=sensor_blockage,
                latest_inspection=latest_insp,
            )

            insp_active = (
                latest_insp is not None
                and not (latest_insp.cleaning_performed and latest_insp.maintenance_status == "completed")
            )
            blockage_flag = bool(sensor_blockage or (insp_active and latest_insp.blockage_observed))
            maint_status = latest_insp.maintenance_status if latest_insp else "none"

            if condition_class == "Critical":
                critical_count += 1
            elif condition_class == "Warning":
                warning_count += 1
            else:
                normal_count += 1

            if blockage_flag:
                suspected_blockages += 1
            if maint_status in ("scheduled", "in_progress") or (condition_class != "Normal" and maint_status != "completed"):
                pending_maintenance += 1

            assessments.append({
                "device_id": drain.device_id,
                "title": drain.title or drain.device_id,
                "city": drain.city,
                "area": drain.area,
                "location": drain.location,
                "condition_class": condition_class,
                "risk_score": risk_score,
                "priority_rank": 0,
                "water_level_percent": water_level,
                "drain_height": drain.drain_height,
                "critical_level_percent": drain.critical_level_percent,
                "rate_of_rise_percent_per_min": rate_of_rise,
                "is_blockage_detected": blockage_flag,
                "blockage_reason": blockage_reason,
                "silt_level": latest_insp.silt_level if latest_insp else "none",
                "silt_depth_cm": latest_insp.silt_depth_cm if latest_insp else 0.0,
                "solid_waste_level": latest_insp.solid_waste_level if latest_insp else "none",
                "maintenance_status": maint_status,
                "last_inspected_at": latest_insp.inspected_at if latest_insp else None,
                "last_cleaned_at": last_cleaned_map.get(drain.device_id),
                "active_alerts_count": active_alert_counts.get(drain.device_id, 0),
                "recommended_action": recommended_action,
            })

        # Sort highest risk score first for maintenance prioritisation
        assessments.sort(key=lambda x: (-x["risk_score"], -x["water_level_percent"], x["title"]))
        for idx, item in enumerate(assessments, start=1):
            item["priority_rank"] = idx

        return {
            "city": city,
            "area": area,
            "overview": {
                "total_drains": len(drains),
                "normal_count": normal_count,
                "warning_count": warning_count,
                "critical_count": critical_count,
                "suspected_blockages": suspected_blockages,
                "pending_maintenance": pending_maintenance,
                "active_condition_alerts": total_active_alerts,
            },
            "assessments": assessments,
        }

    @staticmethod
    async def create_inspection(
        db: AsyncSession,
        drain: Drainage,
        payload: DrainInspectionCreate,
        default_inspector: str,
    ) -> dict:
        now = datetime.now(timezone.utc)
        cleaned_at = now if payload.cleaning_performed else None
        maint_status = "completed" if payload.cleaning_performed else payload.maintenance_status

        temp_insp = DrainInspection(
            device_id=drain.device_id,
            inspector_name=payload.inspector_name or default_inspector,
            inspected_at=now,
            silt_level=payload.silt_level,
            silt_depth_cm=payload.silt_depth_cm,
            solid_waste_level=payload.solid_waste_level,
            blockage_observed=payload.blockage_observed,
            blockage_location=payload.blockage_location,
            maintenance_status=maint_status,
            cleaning_performed=payload.cleaning_performed,
            cleaned_at=cleaned_at,
            cleaned_by=payload.cleaned_by or (default_inspector if payload.cleaning_performed else None),
            notes=payload.notes,
        )

        kpis_map = await DrainageService._get_latest_kpis_map(db, [drain.device_id])
        kpi = kpis_map.get(drain.device_id)
        condition_class, _, reason, _ = DrainConditionService.classify_drain_condition(
            water_level_percent=kpi.water_level_percent if kpi else 0.0,
            critical_level_percent=drain.critical_level_percent,
            rate_of_rise=kpi.rate_of_rise_percent_per_min if kpi else 0.0,
            is_flood_warning=kpi.is_flood_warning if kpi else False,
            sensor_blockage=kpi.is_blockage_detected if kpi else False,
            latest_inspection=temp_insp,
        )
        temp_insp.observed_condition = condition_class

        db.add(temp_insp)

        if payload.cleaning_performed and maint_status == "completed":
            await DrainConditionService._resolve_device_alerts(
                db, drain.device_id, ["blockage_suspected", "severe_silt_waste"]
            )
        else:
            if payload.blockage_observed:
                await DrainConditionService._ensure_active_alert(
                    db,
                    device_id=drain.device_id,
                    alert_type="blockage_suspected",
                    severity="Critical",
                    title=f"Observed Blockage: {drain.title or drain.device_id}",
                    description=reason or f"Physical blockage observed at {payload.blockage_location or drain.area}.",
                )
            elif payload.silt_level in ("high", "severe") or payload.solid_waste_level in ("high", "severe"):
                sev = "Critical" if ("severe" in (payload.silt_level, payload.solid_waste_level)) else "Warning"
                await DrainConditionService._ensure_active_alert(
                    db,
                    device_id=drain.device_id,
                    alert_type="severe_silt_waste",
                    severity=sev,
                    title=f"Silt/Waste Buildup: {drain.title or drain.device_id}",
                    description=reason or f"Inspection logged {payload.silt_level} silt and {payload.solid_waste_level} solid waste.",
                )

        await db.commit()
        await db.refresh(temp_insp)
        return {
            **temp_insp.model_dump(),
            "drain_title": drain.title or drain.device_id,
            "city": drain.city,
            "area": drain.area,
        }

    @staticmethod
    async def list_inspections(
        db: AsyncSession,
        city: Optional[str] = None,
        area: Optional[str] = None,
        device_id: Optional[str] = None,
        limit: int = 50,
    ) -> List[dict]:
        query = (
            select(DrainInspection, Drainage)
            .join(Drainage, DrainInspection.device_id == Drainage.device_id)
            .order_by(DrainInspection.inspected_at.desc())
            .limit(limit)
        )
        if city and city != "All Cities":
            query = query.where(func.lower(Drainage.city) == city.strip().lower())
        if area and area != "All Areas":
            query = query.where(func.lower(Drainage.area) == area.strip().lower())
        if device_id:
            query = query.where(DrainInspection.device_id == device_id)

        res = await db.execute(query)
        items = []
        for insp, drain in res.all():
            items.append({
                **insp.model_dump(),
                "drain_title": drain.title or drain.device_id,
                "city": drain.city,
                "area": drain.area,
            })
        return items

    @staticmethod
    async def update_inspection_maintenance(
        db: AsyncSession,
        inspection_id: str,
        payload: DrainInspectionUpdate,
        operator_name: str,
    ) -> Optional[dict]:
        insp = await db.get(DrainInspection, inspection_id)
        if not insp:
            return None

        drain = await db.get(Drainage, insp.device_id)
        update_data = payload.model_dump(exclude_unset=True)
        for k, v in update_data.items():
            setattr(insp, k, v)

        if payload.cleaning_performed or payload.maintenance_status == "completed":
            if payload.cleaning_performed:
                insp.maintenance_status = "completed"
                insp.cleaned_at = insp.cleaned_at or datetime.now(timezone.utc)
                insp.cleaned_by = insp.cleaned_by or operator_name
                insp.blockage_observed = False
                insp.observed_condition = "Normal"
                await DrainConditionService._resolve_device_alerts(
                    db, insp.device_id, ["blockage_suspected", "severe_silt_waste"]
                )

        db.add(insp)
        await db.commit()
        await db.refresh(insp)
        return {
            **insp.model_dump(),
            "drain_title": drain.title if drain else insp.device_id,
            "city": drain.city if drain else None,
            "area": drain.area if drain else None,
        }

    @staticmethod
    async def list_condition_alerts(
        db: AsyncSession,
        city: Optional[str] = None,
        area: Optional[str] = None,
        active_only: bool = True,
    ) -> List[dict]:
        query = (
            select(DrainConditionAlert, Drainage)
            .join(Drainage, DrainConditionAlert.device_id == Drainage.device_id)
            .order_by(DrainConditionAlert.is_active.desc(), DrainConditionAlert.created_at.desc())
        )
        if active_only:
            query = query.where(DrainConditionAlert.is_active == True)  # noqa: E712
        if city and city != "All Cities":
            query = query.where(func.lower(Drainage.city) == city.strip().lower())
        if area and area != "All Areas":
            query = query.where(func.lower(Drainage.area) == area.strip().lower())

        res = await db.execute(query)
        return [
            {
                **alert.model_dump(),
                "drain_title": drain.title or drain.device_id,
                "city": drain.city,
                "area": drain.area,
            }
            for alert, drain in res.all()
        ]

    @staticmethod
    async def acknowledge_alert(db: AsyncSession, alert_id: str, operator_name: str) -> Optional[dict]:
        alert = await db.get(DrainConditionAlert, alert_id)
        if not alert:
            return None
        alert.acknowledged_at = datetime.now(timezone.utc)
        alert.acknowledged_by = operator_name
        db.add(alert)
        await db.commit()
        await db.refresh(alert)
        drain = await db.get(Drainage, alert.device_id)
        return {
            **alert.model_dump(),
            "drain_title": drain.title if drain else alert.device_id,
            "city": drain.city if drain else None,
            "area": drain.area if drain else None,
        }

    @staticmethod
    async def resolve_alert(db: AsyncSession, alert_id: str) -> Optional[dict]:
        alert = await db.get(DrainConditionAlert, alert_id)
        if not alert:
            return None
        alert.is_active = False
        alert.resolved_at = datetime.now(timezone.utc)
        db.add(alert)
        await db.commit()
        await db.refresh(alert)
        drain = await db.get(Drainage, alert.device_id)
        return {
            **alert.model_dump(),
            "drain_title": drain.title if drain else alert.device_id,
            "city": drain.city if drain else None,
            "area": drain.area if drain else None,
        }