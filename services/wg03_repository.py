from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Literal, cast

from sqlalchemy import and_, desc, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from services.wg01_calc import IST, ist_date_of
from core.config import (
    BENCHMARK_TO_FIELD,
    DEFAULT_BENCHMARKS,
    DEFAULT_WG03_THRESHOLDS,
    BenchmarkDefaults,
    WG03Thresholds,
)
from models.water_tanks import (
    AlertRecord,
    Benchmark,
    ComplaintActionHistory,
    ComplaintCategory,
    ComplaintRiskAlert,
    TankWardService,
    WardDaily,
    WardMaster,
    WaterComplaint,
)
from services.wg03_correlation import (
    CorrelatedWarning,
    TankShareRef,
    WardDailyWG01Snapshot,
    WG01AlertRef,
    correlate_all_clusters,
    resolve_primary_tank_id,
)
from services.wg03_detection import (
    CategoryRule,
    ComplaintRecord,
    detect_complaint_warnings,
    normalize_locality_key,
)
from services.wg03_repo_protocol import EvaluationInputs
from utils.wg03_geo import resolve_ward_from_geojson
from schemas.water_tanks import (
    AlertStatus,
    ComplaintActionSchema,
    ComplaintCategorySchema,
    ComplaintCreateRequest,
    ComplaintPatchRequest,
    ComplaintSchema,
    ComplaintsPageResponse,
    ComplaintStatus,
    CorroborationStatus,
    EvaluateResponse,
    HotspotSchema,
    RiskAlertSchema,
    RiskAlertsPageResponse,
    RiskSeverity,
    SignalType,
    TrendBucketSchema,
    WardCorrelationDayPoint,
    WardCorrelationResponse,
    Wg03KpisResponse,
)
from services.wg03_service import build_hotspot_schemas


def _trend_bucket_label(dt_ist: datetime, granularity: Literal["day", "week", "month"]) -> str:
    d = dt_ist.date()
    if granularity == "day":
        return d.isoformat()
    if granularity == "week":
        monday = d - timedelta(days=d.weekday())
        return monday.isoformat()
    return f"{d.year:04d}-{d.month:02d}"


class PostgresWG03Repository:
    """PostgreSQL repository for WG-03 repeated-complaints detection and WG-01 correlation."""

    def __init__(self, session: Session) -> None:
        self.db = session
        self._ward_polygons_cache: dict[int, dict[str, Any]] | None = None

    def list_categories(self) -> list[ComplaintCategorySchema]:
        rows = (
            self.db.execute(
                select(ComplaintCategory)
                .where(ComplaintCategory.is_active.is_(True))
                .order_by(ComplaintCategory.severity_weight.desc(), ComplaintCategory.category_code)
            )
            .scalars()
            .all()
        )
        return [
            ComplaintCategorySchema(
                category_code=r.category_code,
                label=r.label,
                issue_domain=r.issue_domain,
                health_risk=bool(r.health_risk),
                severity_weight=float(r.severity_weight),
                sla_hours=int(r.sla_hours),
                default_department=r.default_department,
                is_active=bool(r.is_active),
            )
            for r in rows
        ]

    def _category_map(self) -> dict[str, CategoryRule]:
        return {
            c.category_code: CategoryRule(
                category_code=c.category_code,
                label=c.label,
                issue_domain=c.issue_domain,
                health_risk=c.health_risk,
                severity_weight=c.severity_weight,
                sla_hours=c.sla_hours,
                default_department=c.default_department,
            )
            for c in self.list_categories()
        }

    def get_ward_names(self) -> dict[int, str]:
        rows = self.db.execute(select(WardMaster.ward_no, WardMaster.ward_name)).all()
        return {int(r[0]): str(r[1]) for r in rows}

    def _load_ward_polygons(self) -> dict[int, dict[str, Any]]:
        if self._ward_polygons_cache is not None:
            return self._ward_polygons_cache
        polys: dict[int, dict[str, Any]] = {}
        try:
            rows = self.db.execute(
                text("SELECT ward_no, boundary_geojson FROM mtmc_wards")
            ).fetchall()
            for wno, geom in rows:
                if isinstance(geom, dict):
                    polys[int(wno)] = geom
        except SQLAlchemyError:
            polys = {}
        self._ward_polygons_cache = polys
        return polys

    def resolve_ward_no(
        self, ward_no: int | None, latitude: float | None, longitude: float | None
    ) -> int | None:
        if ward_no is not None:
            exists = self.db.execute(
                select(WardMaster.ward_no).where(WardMaster.ward_no == ward_no)
            ).scalar_one_or_none()
            return int(exists) if exists is not None else None
        if latitude is not None and longitude is not None:
            resolved = resolve_ward_from_geojson(latitude, longitude, self._load_ward_polygons())
            if resolved is not None:
                exists = self.db.execute(
                    select(WardMaster.ward_no).where(WardMaster.ward_no == resolved)
                ).scalar_one_or_none()
                return int(exists) if exists is not None else None
        return None

    def _tank_shares(self) -> list[TankShareRef]:
        rows = self.db.execute(select(TankWardService)).scalars().all()
        return [
            TankShareRef(
                tank_id=r.tank_id,
                ward_no=int(r.ward_no),
                share_pct=float(r.share_pct),
            )
            for r in rows
        ]

    def _get_thresholds_and_lpcd(self) -> tuple[WG03Thresholds, float, float]:
        rows = self.db.execute(select(Benchmark)).scalars().all()
        bmap = {r.code: float(r.value) for r in rows if r.value is not None}
        kwargs: dict[str, Any] = {}
        for bm_code, field_name in BENCHMARK_TO_FIELD.items():
            if bm_code in bmap:
                default_val = getattr(DEFAULT_WG03_THRESHOLDS, field_name)
                kwargs[field_name] = (
                    int(bmap[bm_code]) if isinstance(default_val, int) else float(bmap[bm_code])
                )
        thresholds = WG03Thresholds(**kwargs)
        lpcd_norm = bmap.get("LPCD_MIN", BenchmarkDefaults.lpcd_min)
        lpcd_alert_low = bmap.get("LPCD_ALERT_LOW", DEFAULT_BENCHMARKS.lpcd_alert_low)
        return thresholds, lpcd_norm, lpcd_alert_low

    def _to_complaint_schema(
        self,
        r: WaterComplaint,
        ward_names: dict[int, str],
        cats: dict[str, CategoryRule],
    ) -> ComplaintSchema:
        cat = cats.get(r.category_code)
        return ComplaintSchema(
            complaint_id=int(r.complaint_id),
            external_ref=r.external_ref,
            reported_at=r.reported_at.astimezone(IST),
            ward_no=int(r.ward_no),
            ward_name=ward_names.get(int(r.ward_no)),
            locality=r.locality,
            locality_key=r.locality_key,
            category_code=r.category_code,
            category_label=cat.label if cat else r.category_code,
            health_risk=cat.health_risk if cat else False,
            description=r.description,
            status=cast(ComplaintStatus, r.status),
            latitude=r.latitude,
            longitude=r.longitude,
            department=r.department,
            assigned_officer_id=r.assigned_officer_id,
            assigned_officer_name=r.assigned_officer_name,
            tank_id=r.tank_id,
            resolved_at=r.resolved_at.astimezone(IST) if r.resolved_at else None,
            closed_at=r.closed_at.astimezone(IST) if r.closed_at else None,
            reopened_count=int(r.reopened_count),
            source=r.source,
            created_at=r.created_at.astimezone(IST),
            updated_at=r.updated_at.astimezone(IST),
        )

    def create_complaint(
        self,
        req: ComplaintCreateRequest,
        ward_no: int,
        actor: str,
        now_utc: datetime,
    ) -> tuple[ComplaintSchema, bool]:
        ward_names = self.get_ward_names()
        cats = self._category_map()
        if req.external_ref:
            existing = self.db.execute(
                select(WaterComplaint).where(WaterComplaint.external_ref == req.external_ref)
            ).scalar_one_or_none()
            if existing is not None:
                return self._to_complaint_schema(existing, ward_names, cats), False

        tank_id = req.tank_id or resolve_primary_tank_id(ward_no, None, self._tank_shares())
        cat = cats.get(req.category_code)
        dept = req.department or (cat.default_department if cat else None)
        loc_key = normalize_locality_key(req.locality)
        reported_ts = (
            req.reported_at if req.reported_at.tzinfo else req.reported_at.replace(tzinfo=IST)
        )
        init_status = (
            "ASSIGNED" if (req.assigned_officer_id or req.assigned_officer_name) else "OPEN"
        )

        rec = WaterComplaint(
            external_ref=req.external_ref,
            reported_at=reported_ts,
            ward_no=ward_no,
            locality=req.locality,
            locality_key=loc_key,
            category_code=req.category_code,
            description=req.description,
            status=init_status,
            latitude=req.latitude,
            longitude=req.longitude,
            department=dept,
            assigned_officer_id=req.assigned_officer_id,
            assigned_officer_name=req.assigned_officer_name,
            tank_id=tank_id,
            source=req.source,
            created_at=now_utc,
            updated_at=now_utc,
        )
        self.db.add(rec)
        self.db.flush()
        self.db.add(
            ComplaintActionHistory(
                complaint_id=rec.complaint_id,
                action_type="CREATED",
                from_status=None,
                to_status=init_status,
                department=dept,
                actor_user_id=actor,
                actor_name=actor,
                notes=f"Complaint logged via {req.source}",
                acted_at=now_utc,
            )
        )
        self.db.commit()
        self.db.refresh(rec)
        return self._to_complaint_schema(rec, ward_names, cats), True

    def patch_complaint(
        self,
        complaint_id: int,
        req: ComplaintPatchRequest,
        actor: str,
        now_utc: datetime,
    ) -> ComplaintSchema | None:
        rec = self.db.execute(
            select(WaterComplaint).where(WaterComplaint.complaint_id == complaint_id)
        ).scalar_one_or_none()
        if rec is None:
            return None

        old_status = rec.status
        new_status = req.status or old_status
        action_type = "UPDATED"

        if req.department is not None:
            rec.department = req.department
        if req.assigned_officer_id is not None:
            rec.assigned_officer_id = req.assigned_officer_id
            action_type = "ASSIGNED"
        if req.assigned_officer_name is not None:
            rec.assigned_officer_name = req.assigned_officer_name
            action_type = "ASSIGNED"

        if req.status is not None and req.status != old_status:
            if old_status in ("RESOLVED", "CLOSED") and req.status == "OPEN":
                rec.reopened_count += 1
                rec.resolved_at = None
                rec.closed_at = None
                action_type = "REOPENED"
            elif req.status == "RESOLVED":
                rec.resolved_at = rec.resolved_at or now_utc
                action_type = "RESOLVED"
            elif req.status == "CLOSED":
                rec.resolved_at = rec.resolved_at or now_utc
                rec.closed_at = now_utc
                action_type = "CLOSED"
            else:
                action_type = "STATUS_CHANGE"
            rec.status = new_status

        rec.updated_at = now_utc
        self.db.add(
            ComplaintActionHistory(
                complaint_id=rec.complaint_id,
                action_type=action_type,
                from_status=old_status,
                to_status=rec.status,
                department=rec.department,
                actor_user_id=actor,
                actor_name=actor,
                notes=req.notes,
                acted_at=now_utc,
            )
        )
        self.db.commit()
        self.db.refresh(rec)
        return self._to_complaint_schema(rec, self.get_ward_names(), self._category_map())

    def list_complaints(
        self,
        ward_no: int | None,
        category_code: str | None,
        status: str | None,
        locality: str | None,
        from_date: date | None,
        to_date: date | None,
        limit: int,
        offset: int,
    ) -> ComplaintsPageResponse:
        stmt = select(WaterComplaint)
        count_stmt = select(func.count(WaterComplaint.complaint_id))
        filters: list[Any] = []
        if ward_no is not None:
            filters.append(WaterComplaint.ward_no == ward_no)
        if category_code:
            filters.append(WaterComplaint.category_code == category_code.upper())
        if status:
            filters.append(WaterComplaint.status == status.upper())
        if locality:
            key = normalize_locality_key(locality)
            if key:
                filters.append(WaterComplaint.locality_key.ilike(f"%{key}%"))
        if from_date is not None:
            start_dt = datetime.combine(from_date, datetime.min.time(), tzinfo=IST)
            filters.append(WaterComplaint.reported_at >= start_dt)
        if to_date is not None:
            end_dt = datetime.combine(to_date, datetime.max.time(), tzinfo=IST)
            filters.append(WaterComplaint.reported_at <= end_dt)

        if filters:
            stmt = stmt.where(and_(*filters))
            count_stmt = count_stmt.where(and_(*filters))

        total = int(self.db.execute(count_stmt).scalar_one() or 0)
        rows = (
            self.db.execute(
                stmt.order_by(desc(WaterComplaint.reported_at), desc(WaterComplaint.complaint_id))
                .limit(limit)
                .offset(offset)
            )
            .scalars()
            .all()
        )
        ward_names = self.get_ward_names()
        cats = self._category_map()
        return ComplaintsPageResponse(
            items=[self._to_complaint_schema(r, ward_names, cats) for r in rows],
            total=total,
            limit=limit,
            offset=offset,
        )

    def list_complaint_actions(self, complaint_id: int) -> list[ComplaintActionSchema]:
        rows = (
            self.db.execute(
                select(ComplaintActionHistory)
                .where(ComplaintActionHistory.complaint_id == complaint_id)
                .order_by(
                    desc(ComplaintActionHistory.acted_at), desc(ComplaintActionHistory.action_id)
                )
            )
            .scalars()
            .all()
        )
        return [
            ComplaintActionSchema(
                action_id=int(r.action_id),
                complaint_id=int(r.complaint_id),
                action_type=r.action_type,
                from_status=r.from_status,
                to_status=r.to_status,
                department=r.department,
                actor_user_id=r.actor_user_id,
                actor_name=r.actor_name,
                notes=r.notes,
                acted_at=r.acted_at.astimezone(IST),
            )
            for r in rows
        ]

    def resolve_as_of(
        self, asof_mode: str, now_utc: datetime, target_as_of: datetime | None = None
    ) -> datetime:
        if target_as_of is not None:
            return target_as_of if target_as_of.tzinfo else target_as_of.replace(tzinfo=IST)
        if asof_mode == "dataset-max":
            max_ts = self.db.execute(
                select(func.max(WaterComplaint.reported_at))
            ).scalar_one_or_none()
            if max_ts is not None:
                return max_ts
        return now_utc

    def get_kpis(
        self, asof_mode: str, now_utc: datetime, target_as_of: datetime | None = None
    ) -> Wg03KpisResponse:
        ref = self.resolve_as_of(asof_mode, now_utc, target_as_of).astimezone(IST)
        cats = self._category_map()
        rows = self.db.execute(select(WaterComplaint)).scalars().all()
        total = len(rows)
        open_cnt = sum(1 for r in rows if r.status in ("OPEN", "ASSIGNED", "IN_PROGRESS"))
        res_cnt = sum(1 for r in rows if r.status in ("RESOLVED", "CLOSED"))
        reopened_cnt = sum(1 for r in rows if r.reopened_count > 0)

        res_hours: list[float] = []
        breaches = 0
        for r in rows:
            cat = cats.get(r.category_code)
            sla = cat.sla_hours if cat is not None else 24
            if r.resolved_at is not None:
                hrs = max(0.0, (r.resolved_at - r.reported_at).total_seconds() / 3600.0)
                res_hours.append(hrs)
                if hrs > sla:
                    breaches += 1
            elif r.status in ("OPEN", "ASSIGNED", "IN_PROGRESS"):
                age = max(0.0, (ref - r.reported_at.astimezone(IST)).total_seconds() / 3600.0)
                if age > sla:
                    breaches += 1

        open_alerts = (
            self.db.execute(
                select(ComplaintRiskAlert).where(ComplaintRiskAlert.status.in_(("OPEN", "ACK")))
            )
            .scalars()
            .all()
        )
        crit_high = sum(1 for a in open_alerts if a.severity in ("HIGH", "CRITICAL"))
        health_clusters = sum(1 for a in open_alerts if a.health_risk)

        return Wg03KpisResponse(
            as_of=ref,
            total_complaints=total,
            open_complaints=open_cnt,
            resolved_complaints=res_cnt,
            avg_resolution_hours=round(sum(res_hours) / len(res_hours), 1) if res_hours else None,
            sla_breach_pct=round(100.0 * breaches / total, 1) if total > 0 else 0.0,
            open_risk_alerts=len(open_alerts),
            critical_or_high_alerts=crit_high,
            health_risk_clusters=health_clusters,
            reopened_complaints=reopened_cnt,
        )

    def get_trends(
        self,
        granularity: Literal["day", "week", "month"],
        ward_no: int | None,
        category_code: str | None,
        from_date: date | None,
        to_date: date | None,
    ) -> list[TrendBucketSchema]:
        cats = self._category_map()
        stmt = select(WaterComplaint)
        filters: list[Any] = []
        if ward_no is not None:
            filters.append(WaterComplaint.ward_no == ward_no)
        if category_code:
            filters.append(WaterComplaint.category_code == category_code.upper())
        if from_date is not None:
            filters.append(
                WaterComplaint.reported_at
                >= datetime.combine(from_date, datetime.min.time(), tzinfo=IST)
            )
        if to_date is not None:
            filters.append(
                WaterComplaint.reported_at
                <= datetime.combine(to_date, datetime.max.time(), tzinfo=IST)
            )
        if filters:
            stmt = stmt.where(and_(*filters))

        rows = self.db.execute(stmt).scalars().all()
        buckets: dict[str, list[int]] = {}
        for r in rows:
            lbl = _trend_bucket_label(r.reported_at.astimezone(IST), granularity)
            agg = buckets.setdefault(lbl, [0, 0, 0])
            agg[0] += 1
            if r.status in ("OPEN", "ASSIGNED", "IN_PROGRESS"):
                agg[1] += 1
            if r.category_code in cats and cats[r.category_code].health_risk:
                agg[2] += 1

        return [
            TrendBucketSchema(
                bucket=b,
                ward_no=ward_no,
                category_code=category_code.upper() if category_code else None,
                total_complaints=vals[0],
                open_complaints=vals[1],
                health_risk_complaints=vals[2],
            )
            for b, vals in sorted(buckets.items())
        ]

    def _to_alert_schema(
        self, r: ComplaintRiskAlert, ward_names: dict[int, str]
    ) -> RiskAlertSchema:
        return RiskAlertSchema(
            risk_alert_id=int(r.risk_alert_id),
            ward_no=int(r.ward_no),
            ward_name=ward_names.get(int(r.ward_no)),
            locality_key=r.locality_key,
            category_code=r.category_code,
            tank_id=r.tank_id,
            signal_type=cast(SignalType, r.signal_type),
            severity=cast(RiskSeverity, r.severity),
            health_risk=bool(r.health_risk),
            window_start=r.window_start.astimezone(IST),
            window_end=r.window_end.astimezone(IST),
            complaint_count=int(r.complaint_count),
            distinct_days=int(r.distinct_days),
            distinct_reporters_proxy=r.distinct_reporters_proxy,
            threshold_used=int(r.threshold_used),
            risk_score=float(r.risk_score),
            wg01_supply_hours_avg=(
                float(r.wg01_supply_hours_avg) if r.wg01_supply_hours_avg is not None else None
            ),
            wg01_lpcd_avg=float(r.wg01_lpcd_avg) if r.wg01_lpcd_avg is not None else None,
            linked_wg01_alert_id=r.linked_wg01_alert_id,
            status=cast(AlertStatus, r.status),
            dedupe_key=r.dedupe_key,
            payload=r.payload,
            raised_at=r.raised_at.astimezone(IST),
            acknowledged_by=r.acknowledged_by,
            acknowledged_at=r.acknowledged_at.astimezone(IST) if r.acknowledged_at else None,
            resolved_at=r.resolved_at.astimezone(IST) if r.resolved_at else None,
        )

    def list_alerts(
        self,
        status: str | None,
        severity: str | None,
        ward_no: int | None,
        signal_type: str | None,
        limit: int,
        cursor: str | None,
    ) -> RiskAlertsPageResponse:
        stmt = select(ComplaintRiskAlert)
        if status:
            stmt = stmt.where(ComplaintRiskAlert.status == status.upper())
        if severity:
            stmt = stmt.where(ComplaintRiskAlert.severity == severity.upper())
        if ward_no is not None:
            stmt = stmt.where(ComplaintRiskAlert.ward_no == ward_no)
        if signal_type:
            stmt = stmt.where(ComplaintRiskAlert.signal_type == signal_type.upper())
        if cursor is not None and cursor.isdigit():
            stmt = stmt.where(ComplaintRiskAlert.risk_alert_id < int(cursor))

        rows = list(
            self.db.execute(
                stmt.order_by(
                    desc(ComplaintRiskAlert.raised_at), desc(ComplaintRiskAlert.risk_alert_id)
                ).limit(limit + 1)
            ).scalars()
        )
        next_cursor = str(rows[limit - 1].risk_alert_id) if len(rows) > limit else None
        sev_rank = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
        page = sorted(
            rows[:limit],
            key=lambda a: (
                sev_rank.get(a.severity, 9),
                -float(a.risk_score),
                -a.raised_at.timestamp(),
            ),
        )
        ward_names = self.get_ward_names()
        return RiskAlertsPageResponse(
            items=[self._to_alert_schema(r, ward_names) for r in page],
            next_cursor=next_cursor,
        )

    def ack_alert(
        self, risk_alert_id: int, actor: str, now_utc: datetime
    ) -> RiskAlertSchema | None:
        rec = self.db.execute(
            select(ComplaintRiskAlert).where(ComplaintRiskAlert.risk_alert_id == risk_alert_id)
        ).scalar_one_or_none()
        if rec is None:
            return None
        if rec.status == "OPEN":
            rec.status = "ACK"
            rec.acknowledged_by = actor
            rec.acknowledged_at = now_utc
            self.db.commit()
            self.db.refresh(rec)
        return self._to_alert_schema(rec, self.get_ward_names())

    def resolve_alert(
        self, risk_alert_id: int, actor: str, now_utc: datetime
    ) -> RiskAlertSchema | None:
        rec = self.db.execute(
            select(ComplaintRiskAlert).where(ComplaintRiskAlert.risk_alert_id == risk_alert_id)
        ).scalar_one_or_none()
        if rec is None:
            return None
        if rec.status != "RESOLVED":
            rec.status = "RESOLVED"
            rec.acknowledged_by = rec.acknowledged_by or actor
            rec.acknowledged_at = rec.acknowledged_at or now_utc
            rec.resolved_at = now_utc
            if rec.dedupe_key:
                mirrored = self.db.execute(
                    select(AlertRecord).where(
                        and_(
                            AlertRecord.source == "wg03",
                            AlertRecord.dedupe_key == f"WG03:{rec.dedupe_key}",
                            AlertRecord.status.in_(("OPEN", "ACK")),
                        )
                    )
                ).scalar_one_or_none()
                if mirrored is not None:
                    mirrored.status = "RESOLVED"
                    mirrored.resolved_at = now_utc
            self.db.commit()
            self.db.refresh(rec)
        return self._to_alert_schema(rec, self.get_ward_names())

    def load_evaluation_inputs(self, as_of: datetime) -> EvaluationInputs:
        thresholds, lpcd_norm, lpcd_alert_low = self._get_thresholds_and_lpcd()
        as_of_ist = as_of.astimezone(IST)
        lookback_start = as_of_ist - timedelta(
            days=max(thresholds.repeat_window_days * 3, thresholds.recurrence_window_days) + 1
        )
        complaint_rows = (
            self.db.execute(
                select(WaterComplaint).where(WaterComplaint.reported_at >= lookback_start)
            )
            .scalars()
            .all()
        )
        complaints = [
            ComplaintRecord(
                complaint_id=int(r.complaint_id),
                reported_at=r.reported_at,
                ward_no=int(r.ward_no),
                locality=r.locality,
                locality_key=r.locality_key,
                category_code=r.category_code,
                status=r.status,
                latitude=r.latitude,
                longitude=r.longitude,
                resolved_at=r.resolved_at,
                closed_at=r.closed_at,
                source=r.source,
                reopened_count=int(r.reopened_count),
                tank_id=r.tank_id,
            )
            for r in complaint_rows
        ]

        start_d = (as_of_ist - timedelta(days=thresholds.repeat_window_days + 1)).date()
        end_d = as_of_ist.date()
        daily_rows = (
            self.db.execute(
                select(WardDaily).where(and_(WardDaily.date >= start_d, WardDaily.date <= end_d))
            )
            .scalars()
            .all()
        )
        ward_daily = [
            WardDailyWG01Snapshot(
                ward_no=int(d.ward_no),
                tank_id=d.tank_id,
                day=d.date,
                hours_of_supply=int(d.hours_of_supply),
                lpcd=float(d.lpcd) if d.lpcd is not None else None,
            )
            for d in daily_rows
        ]
        open_alerts = [
            WG01AlertRef(
                alert_id=int(a.alert_id),
                tank_id=a.tank_id,
                ward_no=int(a.ward_no) if a.ward_no is not None else None,
                alert_type=a.alert_type,
                status=a.status,
                raised_at=a.raised_at,
            )
            for a in self.db.execute(
                select(AlertRecord).where(
                    and_(AlertRecord.source == "wg01", AlertRecord.status.in_(("OPEN", "ACK")))
                )
            )
            .scalars()
            .all()
        ]
        return EvaluationInputs(
            as_of=as_of_ist,
            complaints=complaints,
            categories=self._category_map(),
            ward_names=self.get_ward_names(),
            ward_daily=ward_daily,
            tank_shares=self._tank_shares(),
            open_wg01_alerts=open_alerts,
            thresholds=thresholds,
            lpcd_norm=lpcd_norm,
            lpcd_alert_low=lpcd_alert_low,
        )

    def persist_evaluation_results(
        self,
        warnings: list[CorrelatedWarning],
        evaluated_at: datetime,
    ) -> EvaluateResponse:
        active_alerts = (
            self.db.execute(
                select(ComplaintRiskAlert).where(ComplaintRiskAlert.status.in_(("OPEN", "ACK")))
            )
            .scalars()
            .all()
        )
        active_by_key = {a.dedupe_key: a for a in active_alerts if a.dedupe_key}
        incoming_keys = {w.dedupe_key for w in warnings}

        auto_resolved = 0
        for key, existing in active_by_key.items():
            if key not in incoming_keys:
                existing.status = "RESOLVED"
                existing.resolved_at = evaluated_at
                auto_resolved += 1
                mirrored = self.db.execute(
                    select(AlertRecord).where(
                        and_(
                            AlertRecord.source == "wg03",
                            AlertRecord.dedupe_key == f"WG03:{key}",
                            AlertRecord.status.in_(("OPEN", "ACK")),
                        )
                    )
                ).scalar_one_or_none()
                if mirrored is not None:
                    mirrored.status = "RESOLVED"
                    mirrored.resolved_at = evaluated_at

        created = 0
        mirrored_count = 0
        for w in warnings:
            payload = {
                "explanation": w.explanation,
                "corroboration_status": w.corroboration_status,
                "is_emerging": w.cluster.is_emerging,
                "has_recurrence": w.cluster.has_recurrence,
                "last_3d_count": w.cluster.last_3d_count,
                "prev_3d_count": w.cluster.prev_3d_count,
                "centroid_lat": w.cluster.centroid_lat,
                "centroid_lon": w.cluster.centroid_lon,
                "complaint_ids": list(w.cluster.complaint_ids),
            }
            existing_opt = active_by_key.get(w.dedupe_key)
            if existing_opt is not None:
                existing_opt.severity = w.severity
                existing_opt.tank_id = w.tank_id
                existing_opt.complaint_count = w.cluster.complaint_count
                existing_opt.distinct_days = w.cluster.distinct_days
                existing_opt.distinct_reporters_proxy = w.cluster.distinct_reporters_proxy
                existing_opt.risk_score = w.cluster.risk_score
                existing_opt.wg01_supply_hours_avg = w.wg01_supply_hours_avg
                existing_opt.wg01_lpcd_avg = w.wg01_lpcd_avg
                existing_opt.linked_wg01_alert_id = w.linked_wg01_alert_id
                existing_opt.window_end = w.cluster.window_end
                existing_opt.payload = payload
                continue

            rec = ComplaintRiskAlert(
                ward_no=w.cluster.ward_no,
                locality_key=w.cluster.locality_key,
                category_code=w.cluster.category_code,
                tank_id=w.tank_id,
                signal_type=w.signal_type,
                severity=w.severity,
                health_risk=w.cluster.health_risk,
                window_start=w.cluster.window_start,
                window_end=w.cluster.window_end,
                complaint_count=w.cluster.complaint_count,
                distinct_days=w.cluster.distinct_days,
                distinct_reporters_proxy=w.cluster.distinct_reporters_proxy,
                threshold_used=w.cluster.threshold_used,
                risk_score=w.cluster.risk_score,
                wg01_supply_hours_avg=w.wg01_supply_hours_avg,
                wg01_lpcd_avg=w.wg01_lpcd_avg,
                linked_wg01_alert_id=w.linked_wg01_alert_id,
                status="OPEN",
                dedupe_key=w.dedupe_key,
                payload=payload,
                raised_at=evaluated_at,
            )
            self.db.add(rec)
            created += 1

            if w.severity in ("HIGH", "CRITICAL"):
                mirror_key = f"WG03:{w.dedupe_key}"
                exists_mirror = self.db.execute(
                    select(AlertRecord).where(
                        and_(
                            AlertRecord.dedupe_key == mirror_key,
                            AlertRecord.status.in_(("OPEN", "ACK")),
                        )
                    )
                ).scalar_one_or_none()
                if exists_mirror is None:
                    wg_rec = AlertRecord(
                        tank_id=w.tank_id,
                        ward_no=w.cluster.ward_no,
                        raised_at=evaluated_at,
                        alert_type=f"WG03_{w.signal_type}",
                        severity=w.severity,
                        message=w.explanation,
                        status="OPEN",
                        dedupe_key=mirror_key,
                        source="wg03",
                        payload=payload,
                    )
                    self.db.add(wg_rec)
                    mirrored_count += 1

        self.db.commit()
        return EvaluateResponse(
            evaluated_at=evaluated_at.astimezone(IST),
            clusters_detected=len(warnings),
            alerts_created=created,
            alerts_auto_resolved=auto_resolved,
            mirrored_to_wg01=mirrored_count,
        )

    def compute_hotspots(
        self,
        asof_mode: str,
        now_utc: datetime,
        ward_no: int | None = None,
        target_as_of: datetime | None = None,
    ) -> list[HotspotSchema]:
        as_of = self.resolve_as_of(asof_mode, now_utc, target_as_of)
        inputs = self.load_evaluation_inputs(as_of)
        clusters = detect_complaint_warnings(
            complaints=inputs.complaints,
            as_of=inputs.as_of,
            categories=inputs.categories,
            thresholds=inputs.thresholds,
            tz=IST,
        )
        if ward_no is not None:
            clusters = [c for c in clusters if c.ward_no == ward_no]
        warnings = correlate_all_clusters(
            clusters=clusters,
            ward_daily=inputs.ward_daily,
            tank_shares=inputs.tank_shares,
            open_wg01_alerts=inputs.open_wg01_alerts,
            lpcd_norm=inputs.lpcd_norm,
            lpcd_alert_low=inputs.lpcd_alert_low,
            tz=IST,
        )
        return build_hotspot_schemas(warnings, inputs.ward_names)

    def get_ward_correlation(
        self,
        ward_no: int,
        days: int,
        asof_mode: str,
        now_utc: datetime,
        target_as_of: datetime | None = None,
    ) -> WardCorrelationResponse | None:
        ward = self.db.execute(
            select(WardMaster).where(WardMaster.ward_no == ward_no)
        ).scalar_one_or_none()
        if ward is None:
            return None

        as_of = self.resolve_as_of(asof_mode, now_utc, target_as_of).astimezone(IST)
        end_d = as_of.date()
        start_d = end_d - timedelta(days=max(1, days) - 1)
        start_dt = datetime.combine(start_d, datetime.min.time(), tzinfo=IST)
        end_dt = datetime.combine(end_d, datetime.max.time(), tzinfo=IST)

        cats = self._category_map()
        c_rows = (
            self.db.execute(
                select(WaterComplaint).where(
                    and_(
                        WaterComplaint.ward_no == ward_no,
                        WaterComplaint.reported_at >= start_dt,
                        WaterComplaint.reported_at <= end_dt,
                    )
                )
            )
            .scalars()
            .all()
        )
        c_by_day: dict[date, list[int]] = {}
        for r in c_rows:
            d_ist = ist_date_of(r.reported_at, IST)
            agg = c_by_day.setdefault(d_ist, [0, 0])
            agg[0] += 1
            if r.category_code in cats and cats[r.category_code].health_risk:
                agg[1] += 1

        wd_rows = (
            self.db.execute(
                select(WardDaily).where(
                    and_(
                        WardDaily.ward_no == ward_no,
                        WardDaily.date >= start_d,
                        WardDaily.date <= end_d,
                    )
                )
            )
            .scalars()
            .all()
        )
        wd_by_day: dict[date, list[WardDaily]] = {}
        for wd in wd_rows:
            wd_by_day.setdefault(wd.date, []).append(wd)

        tank_id = resolve_primary_tank_id(ward_no, None, self._tank_shares())
        al_rows = (
            self.db.execute(
                select(AlertRecord).where(
                    and_(
                        AlertRecord.source == "wg01",
                        AlertRecord.raised_at >= start_dt,
                        AlertRecord.raised_at <= end_dt,
                    )
                )
            )
            .scalars()
            .all()
        )
        al_by_day: dict[date, list[str]] = {}
        for a in al_rows:
            if a.ward_no == ward_no or (a.ward_no is None and tank_id and a.tank_id == tank_id):
                d_ist = ist_date_of(a.raised_at, IST)
                al_by_day.setdefault(d_ist, []).append(a.alert_type)

        timeline: list[WardCorrelationDayPoint] = []
        cur = start_d
        while cur <= end_d:
            c_cnt, h_cnt = c_by_day.get(cur, [0, 0])
            day_wd = wd_by_day.get(cur, [])
            hrs = round(sum(x.hours_of_supply for x in day_wd) / len(day_wd), 1) if day_wd else None
            lpcds = [float(x.lpcd) for x in day_wd if x.lpcd is not None]
            lpcd_val = round(sum(lpcds) / len(lpcds), 1) if lpcds else None
            timeline.append(
                WardCorrelationDayPoint(
                    date=cur,
                    complaint_count=c_cnt,
                    health_risk_complaints=h_cnt,
                    wg01_hours_of_supply=hrs,
                    wg01_lpcd=lpcd_val,
                    wg01_alert_types=sorted(set(al_by_day.get(cur, []))),
                )
            )
            cur += timedelta(days=1)

        hotspots = self.compute_hotspots(asof_mode, now_utc, ward_no=ward_no, target_as_of=as_of)
        open_risk = int(
            self.db.execute(
                select(func.count(ComplaintRiskAlert.risk_alert_id)).where(
                    and_(
                        ComplaintRiskAlert.ward_no == ward_no,
                        ComplaintRiskAlert.status.in_(("OPEN", "ACK")),
                    )
                )
            ).scalar_one()
            or 0
        )
        summary: CorroborationStatus = (
            hotspots[0].corroboration_status if hotspots else "INSUFFICIENT_DATA"
        )
        explanation = (
            hotspots[0].explanation
            if hotspots
            else f"No active repeated-complaint clusters detected in Ward {ward_no}."
        )
        return WardCorrelationResponse(
            ward_no=ward_no,
            ward_name=ward.ward_name,
            tank_id=tank_id,
            corroboration_summary=summary,
            explanation=explanation,
            open_risk_alerts=open_risk,
            timeline=timeline,
            hotspots=hotspots,
        )
