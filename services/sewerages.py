# services/sewerages.py

import asyncio
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from sqlalchemy import asc, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.sewerages import SewerManhole, SewerDailyKPI, SewerInspection, SewerAlert
from models.wards import MTMCWard
from influx_repos.sewerages import SewerageInfluxRepo
from schemas.sewerages import (
    SewerManholeDashboard,
    SewerRawMetrics,
    SewerRealTimeKPIs,
    SewerHistoricalKPIs,
    SewerInspectionCreate,
    SewerInspectionUpdate,
)

ONLINE_THRESHOLD = timedelta(minutes=5)

ACCUMULATION_SCORES = {
    "none": 0,
    "low": 8,
    "moderate": 18,
    "high": 30,
    "severe": 42,
}

MANHOLE_CONDITION_SCORES = {
    "Good": 0,
    "Fair": 8,
    "Damaged": 20,
    "Structural Defect": 32,
}


class SewerageService:
    """
    Core async service for manhole-level monitoring, abnormal level identification,
    blockage analysis, overflow risk classification, inspections, and maintenance tracking.
    """

    @staticmethod
    def _filter_city_area(query, city: Optional[str], area: Optional[str]):
        if city and city != "All Cities":
            query = query.where(func.lower(SewerManhole.city) == city.strip().lower())
        if area and area != "All Areas":
            query = query.where(func.lower(SewerManhole.area) == area.strip().lower())
        return query

    @staticmethod
    async def _get_latest_kpis_map(db: AsyncSession, device_ids: List[str]) -> Dict[str, SewerDailyKPI]:
        if not device_ids:
            return {}
        statement = (
            select(SewerDailyKPI)
            .where(SewerDailyKPI.device_id.in_(device_ids))
            .order_by(SewerDailyKPI.device_id, SewerDailyKPI.kpi_date.desc())
            .distinct(SewerDailyKPI.device_id)
        )
        res = await db.execute(statement)
        return {row.device_id: row for row in res.scalars().all()}

    @staticmethod
    def _compute_live_metrics(
        manhole: SewerManhole,
        raw: Optional[dict],
        kpi: Optional[SewerDailyKPI],
    ) -> Tuple[SewerRawMetrics, SewerRealTimeKPIs, SewerHistoricalKPIs]:
        sewage_level = round(float(kpi.sewage_level_percent), 2) if kpi else 0.0
        distance_cm: Optional[float] = None

        if raw and raw.get("distance_cm") is not None and manhole.manhole_depth > 0:
            distance_cm = float(raw["distance_cm"])
            calc = ((manhole.manhole_depth - distance_cm) / manhole.manhole_depth) * 100.0
            sewage_level = round(max(0.0, min(100.0, calc)), 2)
        elif kpi and manhole.manhole_depth > 0:
            distance_cm = round(manhole.manhole_depth * (1.0 - sewage_level / 100.0), 1)

        rate_of_rise = round(float(kpi.rate_of_rise_percent_per_min), 2) if kpi else 0.0
        is_abnormal_rise = bool((kpi and kpi.is_abnormal_rise) or rate_of_rise > 3.0)
        is_blockage = bool(kpi.is_blockage_detected) if kpi else False
        is_critical = sewage_level >= manhole.critical_level_percent
        is_warning = not is_critical and sewage_level >= manhole.warning_level_percent

        if is_critical or ((is_abnormal_rise or is_blockage) and sewage_level >= manhole.warning_level_percent):
            risk_class = "Critical"
        elif is_warning or is_abnormal_rise or is_blockage:
            risk_class = "Warning"
        else:
            risk_class = "Normal"

        raw_metrics = SewerRawMetrics(
            distance_cm=distance_cm,
            temperature_celsius=raw.get("temperature_celsius") if raw else 28.5,
            tilt_tamper=raw.get("tilt_tamper", "NORMAL") if raw else "NORMAL",
            battery_percent=raw.get("battery_percent", 94.0) if raw else 94.0,
            device_status=raw.get("device_status", manhole.status or "online") if raw else (manhole.status or "online"),
            node_type=raw.get("node_type", "sewer_manhole") if raw else "sewer_manhole",
            timestamp=raw.get("timestamp") if raw else None,
        )

        real_time = SewerRealTimeKPIs(
            sewage_level_percent=sewage_level,
            is_critical_overflow=is_critical,
            is_overflow_warning=is_warning,
            is_abnormal_rise=is_abnormal_rise,
            overflow_risk_class=risk_class,
        )

        historical = SewerHistoricalKPIs(
            rate_of_rise_percent_per_min=rate_of_rise,
            is_blockage_detected=is_blockage,
            battery_life_forecast_days=float(kpi.battery_life_forecast_days) if kpi else 360.0,
        )
        return raw_metrics, real_time, historical

    @staticmethod
    def classify_manhole_condition(
        *,
        sewage_level_percent: float,
        warning_level_percent: float,
        critical_level_percent: float,
        rate_of_rise: float,
        is_abnormal_rise: bool,
        sensor_blockage: bool,
        latest_inspection: Optional[SewerInspection],
    ) -> Tuple[str, int, Optional[str], str]:
        """
        Combines ultrasonic manhole telemetry, blockage indicators, and physical
        inspection findings into (overflow_risk_class, risk_score_0_100, reason, action).
        """
        score = 0
        reasons: List[str] = []

        # 1. Sewage level against manhole thresholds (up to 40 pts)
        if sewage_level_percent >= critical_level_percent:
            score += 40
            reasons.append(
                f"Sewage level at {sewage_level_percent:.1f}% (exceeds critical limit {critical_level_percent:.0f}%)"
            )
        elif sewage_level_percent >= warning_level_percent:
            score += 24
            reasons.append(f"Elevated sewage level at {sewage_level_percent:.1f}%")
        elif sewage_level_percent >= 50.0:
            score += 12

        # 2. Abnormal rising pattern (up to 22 pts)
        if is_abnormal_rise or rate_of_rise > 3.0:
            score += 22
            reasons.append(f"Abnormal rising rate ({rate_of_rise:.2f}%/min)")
        elif rate_of_rise > 1.0:
            score += 10
            reasons.append(f"Rising sewage trend ({rate_of_rise:.2f}%/min)")

        # 3. Sensor & physical blockage indicators (up to 35 pts)
        insp_active = (
            latest_inspection is not None
            and not (latest_inspection.cleaning_performed and latest_inspection.maintenance_status == "completed")
        )
        observed_blockage = bool(insp_active and latest_inspection.blockage_observed)

        if sensor_blockage and observed_blockage:
            score += 35
            loc = f" at {latest_inspection.blockage_location}" if latest_inspection.blockage_location else ""
            reasons.append(f"Confirmed sewer blockage{loc} with stagnant high sewage flow")
        elif sensor_blockage:
            score += 28
            reasons.append("Suspected blockage from stagnant elevated sewage flow pattern")
        elif observed_blockage:
            score += 30
            loc = f" at {latest_inspection.blockage_location}" if latest_inspection.blockage_location else ""
            reasons.append(f"Physical blockage observed during manhole inspection{loc}")

        # 4. Physical manhole structure, silt, & grease/debris buildup (up to 30 pts)
        if insp_active and latest_inspection is not None:
            cond_pts = MANHOLE_CONDITION_SCORES.get(latest_inspection.manhole_condition, 0)
            silt_pts = ACCUMULATION_SCORES.get(latest_inspection.silt_level, 0)
            grease_pts = ACCUMULATION_SCORES.get(latest_inspection.grease_debris_level, 0)
            score += min(30, round(cond_pts * 0.5 + (silt_pts + grease_pts) * 0.45))

            if latest_inspection.manhole_condition in ("Damaged", "Structural Defect"):
                reasons.append(f"Manhole structure: {latest_inspection.manhole_condition}")
            if latest_inspection.silt_level in ("high", "severe"):
                reasons.append(f"{latest_inspection.silt_level.title()} silt buildup ({latest_inspection.silt_depth_cm:.0f} cm)")
            if latest_inspection.grease_debris_level in ("high", "severe"):
                reasons.append(f"{latest_inspection.grease_debris_level.title()} grease & debris obstruction")

        score = max(0, min(100, score))

        is_critical = (
            sewage_level_percent >= critical_level_percent
            or (is_abnormal_rise and sewage_level_percent >= warning_level_percent)
            or (sensor_blockage and observed_blockage)
            or (insp_active and latest_inspection is not None and (
                observed_blockage
                or latest_inspection.manhole_condition == "Structural Defect"
                or latest_inspection.silt_level == "severe"
                or latest_inspection.grease_debris_level == "severe"
            ))
            or score >= 65
        )
        is_warning = (
            not is_critical
            and (
                sewage_level_percent >= warning_level_percent
                or is_abnormal_rise
                or sensor_blockage
                or (insp_active and latest_inspection is not None and (
                    latest_inspection.manhole_condition in ("Fair", "Damaged")
                    or latest_inspection.silt_level in ("moderate", "high")
                    or latest_inspection.grease_debris_level in ("moderate", "high")
                ))
                or score >= 30
            )
        )

        if is_critical:
            risk_class = "Critical"
            if observed_blockage or sensor_blockage:
                action = "Dispatch high-pressure jetting & suction unit immediately to clear blockage."
            elif insp_active and latest_inspection and latest_inspection.manhole_condition == "Structural Defect":
                action = "Schedule urgent structural manhole repair and bypass pumping."
            else:
                action = "Deploy emergency desilting & overflow prevention crew immediately."
        elif is_warning:
            risk_class = "Warning"
            action = "Schedule preventive manhole inspection, desilting, and grease removal within 48 hours."
        else:
            risk_class = "Normal"
            action = "Normal sewage flow; continue automated ultrasonic monitoring."

        return risk_class, score, ("; ".join(reasons) if reasons else None), action

    @staticmethod
    async def get_all_cities(db: AsyncSession) -> List[str]:
        stmt = (
            select(SewerManhole.city)
            .where(SewerManhole.city.is_not(None))
            .distinct()
            .order_by(asc(SewerManhole.city))
        )
        res = await db.execute(stmt)
        cities = [c for (c,) in res.all() if c]
        return cities or ["Mangalagiri-Tadepalli"]

    @staticmethod
    async def get_areas_by_city(
        db: AsyncSession, city: str, include_all_wards: bool = False
    ) -> List[str]:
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

        stmt = (
            select(SewerManhole.area)
            .where(func.lower(SewerManhole.city) == city.strip().lower(), SewerManhole.area.is_not(None))
            .distinct()
            .order_by(asc(SewerManhole.area))
        )
        res = await db.execute(stmt)
        for (area,) in res.all():
            if area and area not in seen:
                seen.add(area)
                areas.append(area)
        return areas

    @staticmethod
    async def get_paginated_dashboard_data(
        db: AsyncSession,
        city: str,
        area: Optional[str],
        limit: int,
        offset: int,
    ) -> Tuple[List[SewerManholeDashboard], int]:
        base_query = SewerageService._filter_city_area(select(SewerManhole), city, area)

        count_res = await db.execute(select(func.count()).select_from(base_query.alias()))
        total_count = count_res.scalar_one_or_none() or 0

        data_res = await db.execute(
            base_query.order_by(asc(SewerManhole.title)).offset(offset).limit(limit)
        )
        manholes: List[SewerManhole] = data_res.scalars().all()
        if not manholes:
            return [], total_count

        device_ids = [m.device_id for m in manholes]
        latest_readings_map, kpis_map = await asyncio.gather(
            SewerageInfluxRepo.get_latest_readings_bulk(device_ids),
            SewerageService._get_latest_kpis_map(db, device_ids),
        )

        dashboards: List[SewerManholeDashboard] = []
        for manhole in manholes:
            raw_metrics, real_time, historical = SewerageService._compute_live_metrics(
                manhole,
                latest_readings_map.get(manhole.device_id),
                kpis_map.get(manhole.device_id),
            )
            dashboards.append(
                SewerManholeDashboard(
                    **manhole.model_dump(),
                    raw_metrics=raw_metrics,
                    real_time_kpis=real_time,
                    historical_kpis=historical,
                )
            )
        return dashboards, total_count

    @staticmethod
    async def get_dashboard_data(db: AsyncSession, device_id: str) -> Optional[SewerManholeDashboard]:
        manhole = await db.get(SewerManhole, device_id)
        if not manhole:
            return None
        latest_readings_map, kpis_map = await asyncio.gather(
            SewerageInfluxRepo.get_latest_readings_bulk([device_id]),
            SewerageService._get_latest_kpis_map(db, [device_id]),
        )
        raw_metrics, real_time, historical = SewerageService._compute_live_metrics(
            manhole,
            latest_readings_map.get(device_id),
            kpis_map.get(device_id),
        )
        return SewerManholeDashboard(
            **manhole.model_dump(),
            raw_metrics=raw_metrics,
            real_time_kpis=real_time,
            historical_kpis=historical,
        )

    @staticmethod
    async def get_overview_analytics(
        db: AsyncSession, city: str, area: Optional[str] = None
    ) -> dict:
        prio = await SewerageService.get_maintenance_priorities(db, city, area)
        assessments = prio["assessments"]
        ov = prio["overview"]

        total = ov["total_manholes"]
        if total == 0:
            return {
                "city": city,
                "area": area,
                **ov,
                "active_devices": 0,
                "offline_devices": 0,
                "avg_sewage_level_percent": 0.0,
            }

        active = sum(1 for a in assessments if a["sensor_status"] == "online")
        avg_level = round(
            sum(float(a["sewage_level_percent"]) for a in assessments) / total, 1
        )
        return {
            "city": city,
            "area": area,
            **ov,
            "active_devices": active,
            "offline_devices": total - active,
            "avg_sewage_level_percent": avg_level,
        }

    @staticmethod
    async def get_status_distribution(
        db: AsyncSession, city: str, area: Optional[str] = None
    ) -> dict:
        prio = await SewerageService.get_maintenance_priorities(db, city, area)
        assessments = prio["assessments"]
        dist = {"normal": 0, "warning": 0, "critical": 0, "blocked": 0}
        for item in assessments:
            if item["overflow_risk_class"] == "Critical":
                dist["critical"] += 1
            elif item["is_blockage_detected"]:
                dist["blocked"] += 1
            elif item["overflow_risk_class"] == "Warning":
                dist["warning"] += 1
            else:
                dist["normal"] += 1

        return {
            "city": city,
            "area": area,
            "total_manholes": len(assessments),
            "distribution": dist,
        }

    TREND_VIEW_DAYS = {"daily": 1, "weekly": 7, "monthly": 30}

    @staticmethod
    async def get_trend(
        db: AsyncSession, city: str, area: Optional[str] = None, view: str = "weekly"
    ) -> dict:
        days = SewerageService.TREND_VIEW_DAYS.get(view, 7)
        stmt = SewerageService._filter_city_area(select(SewerManhole.device_id), city, area)
        res = await db.execute(stmt)
        device_ids = [dev_id for (dev_id,) in res.all()]
        if not device_ids:
            return {"city": city, "area": area, "view": view, "trend": []}

        cutoff = date.today() - timedelta(days=days - 1)
        kpi_stmt = select(SewerDailyKPI).where(
            SewerDailyKPI.device_id.in_(device_ids),
            SewerDailyKPI.kpi_date >= cutoff,
        )
        kpi_res = await db.execute(kpi_stmt)
        rows_by_date: Dict[date, List[SewerDailyKPI]] = {}
        for row in kpi_res.scalars().all():
            rows_by_date.setdefault(row.kpi_date, []).append(row)

        trend = []
        for day_offset in range(days - 1, -1, -1):
            day = date.today() - timedelta(days=day_offset)
            day_rows = rows_by_date.get(day, [])
            levels = [r.sewage_level_percent for r in day_rows]
            trend.append({
                "timestamp": day.isoformat(),
                "average_sewage_level_percent": round(sum(levels) / len(levels), 2) if levels else None,
            })

        return {"city": city, "area": area, "view": view, "trend": trend}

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
        existing_q = select(SewerAlert).where(
            SewerAlert.device_id == device_id,
            SewerAlert.alert_type == alert_type,
            SewerAlert.is_active == True,  # noqa: E712
        )
        res = await db.execute(existing_q)
        if res.scalar_one_or_none() is None:
            db.add(SewerAlert(
                device_id=device_id,
                alert_type=alert_type,
                severity=severity,
                title=title,
                description=description,
                is_active=True,
            ))

    @staticmethod
    async def _resolve_device_alerts(db: AsyncSession, device_id: str, alert_types: List[str]) -> None:
        q = select(SewerAlert).where(
            SewerAlert.device_id == device_id,
            SewerAlert.alert_type.in_(alert_types),
            SewerAlert.is_active == True,  # noqa: E712
        )
        res = await db.execute(q)
        now = datetime.now(timezone.utc)
        for alert in res.scalars().all():
            alert.is_active = False
            alert.resolved_at = now
            db.add(alert)

    @staticmethod
    async def get_maintenance_priorities(
        db: AsyncSession, city: str, area: Optional[str] = None
    ) -> dict:
        query = SewerageService._filter_city_area(select(SewerManhole), city, area)
        res = await db.execute(query)
        manholes: List[SewerManhole] = res.scalars().all()

        if not manholes:
            return {
                "city": city,
                "area": area,
                "overview": {
                    "total_manholes": 0,
                    "normal_count": 0,
                    "warning_count": 0,
                    "critical_count": 0,
                    "suspected_blockages": 0,
                    "abnormal_rising_count": 0,
                    "pending_maintenance": 0,
                },
                "assessments": [],
            }

        device_ids = [m.device_id for m in manholes]
        latest_readings_map, kpis_map = await asyncio.gather(
            SewerageInfluxRepo.get_latest_readings_bulk(device_ids),
            SewerageService._get_latest_kpis_map(db, device_ids),
        )

        insp_q = (
            select(SewerInspection)
            .where(SewerInspection.device_id.in_(device_ids))
            .order_by(SewerInspection.inspected_at.desc())
        )
        insp_res = await db.execute(insp_q)
        latest_insp_map: Dict[str, SewerInspection] = {}
        last_cleaned_map: Dict[str, datetime] = {}
        for row in insp_res.scalars().all():
            if row.device_id not in latest_insp_map:
                latest_insp_map[row.device_id] = row
            if row.cleaned_at and row.device_id not in last_cleaned_map:
                last_cleaned_map[row.device_id] = row.cleaned_at

        assessments = []
        normal_count = warning_count = critical_count = 0
        suspected_blockages = abnormal_rising_count = pending_maintenance = 0

        for manhole in manholes:
            kpi = kpis_map.get(manhole.device_id)
            raw = latest_readings_map.get(manhole.device_id)
            latest_insp = latest_insp_map.get(manhole.device_id)

            raw_metrics, real_time, historical = SewerageService._compute_live_metrics(
                manhole, raw, kpi
            )

            risk_class, risk_score, blockage_reason, action = SewerageService.classify_manhole_condition(
                sewage_level_percent=real_time.sewage_level_percent,
                warning_level_percent=manhole.warning_level_percent,
                critical_level_percent=manhole.critical_level_percent,
                rate_of_rise=historical.rate_of_rise_percent_per_min,
                is_abnormal_rise=real_time.is_abnormal_rise,
                sensor_blockage=historical.is_blockage_detected,
                latest_inspection=latest_insp,
            )

            insp_active = (
                latest_insp is not None
                and not (latest_insp.cleaning_performed and latest_insp.maintenance_status == "completed")
            )
            blockage_flag = bool(historical.is_blockage_detected or (insp_active and latest_insp.blockage_observed))
            maint_status = latest_insp.maintenance_status if latest_insp else "none"
            maint_activity = latest_insp.maintenance_activity if latest_insp else "inspection"

            if risk_class == "Critical":
                critical_count += 1
            elif risk_class == "Warning":
                warning_count += 1
            else:
                normal_count += 1

            if blockage_flag:
                suspected_blockages += 1
            if real_time.is_abnormal_rise:
                abnormal_rising_count += 1
            if maint_status in ("scheduled", "in_progress") or (risk_class != "Normal" and maint_status != "completed"):
                pending_maintenance += 1

            assessments.append({
                "device_id": manhole.device_id,
                "title": manhole.title or manhole.device_id,
                "city": manhole.city,
                "area": manhole.area,
                "location": manhole.location,
                "sensor_status": raw_metrics.device_status or manhole.status or "online",
                "overflow_risk_class": risk_class,
                "risk_score": risk_score,
                "priority_rank": 0,
                "sewage_level_percent": real_time.sewage_level_percent,
                "manhole_depth": manhole.manhole_depth,
                "warning_level_percent": manhole.warning_level_percent,
                "critical_level_percent": manhole.critical_level_percent,
                "rate_of_rise_percent_per_min": historical.rate_of_rise_percent_per_min,
                "is_abnormal_rise": real_time.is_abnormal_rise,
                "is_blockage_detected": blockage_flag,
                "blockage_reason": blockage_reason,
                "manhole_condition": latest_insp.manhole_condition if latest_insp else "Good",
                "silt_level": latest_insp.silt_level if latest_insp else "none",
                "silt_depth_cm": latest_insp.silt_depth_cm if latest_insp else 0.0,
                "grease_debris_level": latest_insp.grease_debris_level if latest_insp else "none",
                "maintenance_activity": maint_activity,
                "maintenance_status": maint_status,
                "last_inspected_at": latest_insp.inspected_at if latest_insp else None,
                "last_cleaned_at": last_cleaned_map.get(manhole.device_id),
                "recommended_action": action,
            })

        assessments.sort(key=lambda x: (-x["risk_score"], -x["sewage_level_percent"], x["title"]))
        for idx, item in enumerate(assessments, start=1):
            item["priority_rank"] = idx

        return {
            "city": city,
            "area": area,
            "overview": {
                "total_manholes": len(manholes),
                "normal_count": normal_count,
                "warning_count": warning_count,
                "critical_count": critical_count,
                "suspected_blockages": suspected_blockages,
                "abnormal_rising_count": abnormal_rising_count,
                "pending_maintenance": pending_maintenance,
            },
            "assessments": assessments,
        }

    @staticmethod
    async def list_inspections(
        db: AsyncSession,
        city: Optional[str] = None,
        area: Optional[str] = None,
        device_id: Optional[str] = None,
        limit: int = 60,
    ) -> List[dict]:
        query = (
            select(SewerInspection, SewerManhole)
            .join(SewerManhole, SewerInspection.device_id == SewerManhole.device_id)
            .order_by(SewerInspection.inspected_at.desc())
            .limit(limit)
        )
        query = SewerageService._filter_city_area(query, city, area)
        if device_id:
            query = query.where(SewerInspection.device_id == device_id)

        res = await db.execute(query)
        return [
            {
                **insp.model_dump(),
                "manhole_title": manhole.title or manhole.device_id,
                "city": manhole.city,
                "area": manhole.area,
            }
            for insp, manhole in res.all()
        ]

    @staticmethod
    async def create_inspection(
        db: AsyncSession,
        manhole: SewerManhole,
        payload: SewerInspectionCreate,
        default_inspector: str,
    ) -> dict:
        now = datetime.now(timezone.utc)
        cleaned_at = now if payload.cleaning_performed else None
        maint_status = "completed" if payload.cleaning_performed else payload.maintenance_status

        insp = SewerInspection(
            device_id=manhole.device_id,
            inspector_name=payload.inspector_name or default_inspector,
            inspected_at=now,
            manhole_condition=payload.manhole_condition,
            silt_level=payload.silt_level,
            silt_depth_cm=payload.silt_depth_cm,
            grease_debris_level=payload.grease_debris_level,
            blockage_observed=payload.blockage_observed,
            blockage_location=payload.blockage_location,
            maintenance_activity=payload.maintenance_activity,
            maintenance_status=maint_status,
            cleaning_performed=payload.cleaning_performed,
            cleaned_at=cleaned_at,
            cleaned_by=payload.cleaned_by or (default_inspector if payload.cleaning_performed else None),
            notes=payload.notes,
        )

        kpis_map = await SewerageService._get_latest_kpis_map(db, [manhole.device_id])
        kpi = kpis_map.get(manhole.device_id)
        risk_class, _, reason, _ = SewerageService.classify_manhole_condition(
            sewage_level_percent=kpi.sewage_level_percent if kpi else 0.0,
            warning_level_percent=manhole.warning_level_percent,
            critical_level_percent=manhole.critical_level_percent,
            rate_of_rise=kpi.rate_of_rise_percent_per_min if kpi else 0.0,
            is_abnormal_rise=kpi.is_abnormal_rise if kpi else False,
            sensor_blockage=kpi.is_blockage_detected if kpi else False,
            latest_inspection=insp,
        )
        insp.observed_risk_class = risk_class
        db.add(insp)

        if payload.cleaning_performed and maint_status == "completed":
            await SewerageService._resolve_device_alerts(
                db, manhole.device_id, ["blockage_suspected", "inspection_critical"]
            )
        else:
            if payload.blockage_observed:
                await SewerageService._ensure_active_alert(
                    db,
                    device_id=manhole.device_id,
                    alert_type="blockage_suspected",
                    severity="Critical",
                    title=f"Sewer Blockage Observed: {manhole.title or manhole.device_id}",
                    description=reason or f"Physical blockage observed at {payload.blockage_location or manhole.area}.",
                )
            elif (
                payload.manhole_condition in ("Damaged", "Structural Defect")
                or payload.silt_level in ("high", "severe")
                or payload.grease_debris_level in ("high", "severe")
            ):
                sev = "Critical" if (
                    payload.manhole_condition == "Structural Defect"
                    or "severe" in (payload.silt_level, payload.grease_debris_level)
                ) else "Warning"
                await SewerageService._ensure_active_alert(
                    db,
                    device_id=manhole.device_id,
                    alert_type="inspection_critical",
                    severity=sev,
                    title=f"Manhole Maintenance Alert: {manhole.title or manhole.device_id}",
                    description=reason or f"Manhole inspection flagged {payload.manhole_condition} condition / silt buildup.",
                )

        await db.commit()
        await db.refresh(insp)
        return {
            **insp.model_dump(),
            "manhole_title": manhole.title or manhole.device_id,
            "city": manhole.city,
            "area": manhole.area,
        }

    @staticmethod
    async def update_inspection_maintenance(
        db: AsyncSession,
        inspection_id: str,
        payload: SewerInspectionUpdate,
        operator_name: str,
    ) -> Optional[dict]:
        insp = await db.get(SewerInspection, inspection_id)
        if not insp:
            return None

        manhole = await db.get(SewerManhole, insp.device_id)
        for k, v in payload.model_dump(exclude_unset=True).items():
            setattr(insp, k, v)

        if payload.cleaning_performed or payload.maintenance_status == "completed":
            insp.maintenance_status = "completed"
            insp.cleaning_performed = True
            insp.cleaned_at = insp.cleaned_at or datetime.now(timezone.utc)
            insp.cleaned_by = insp.cleaned_by or operator_name
            insp.blockage_observed = False
            insp.observed_risk_class = "Normal"
            await SewerageService._resolve_device_alerts(
                db, insp.device_id, ["blockage_suspected", "inspection_critical"]
            )

        db.add(insp)
        await db.commit()
        await db.refresh(insp)
        return {
            **insp.model_dump(),
            "manhole_title": manhole.title if manhole else insp.device_id,
            "city": manhole.city if manhole else None,
            "area": manhole.area if manhole else None,
        }
