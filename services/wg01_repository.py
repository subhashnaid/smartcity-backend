from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from services.wg01_calc import (
    IST,
    DerivedWardDaily,
    aggregate_confidence,
    compute_city_kpis,
    validate_ward_shares,
)
from core.config import DEFAULT_BENCHMARKS, BenchmarkDefaults
from models.water_tanks import (
    Benchmark,
    Tank,
    TankWardService,
    WardDaily,
    WardHourly,
    WardMaster,
)
from services.wg01_repo_protocol import WG01Repository
from services.wg01_repo_reads import PostgresWG01TankReadMixin
from services.wg01_repo_writes import PostgresWG01WriteMixin
from schemas.water_tanks import (
    IndicatorSchema,
    KpisResponse,
    MetTotalSchema,
    OnlineTotalSchema,
    WardHourlySchema,
    WardSummarySchema,
)

__all__ = ["PostgresWG01Repository", "WG01Repository"]


class PostgresWG01Repository(PostgresWG01TankReadMixin, PostgresWG01WriteMixin):
    """PostgreSQL read + write repository for WG-01 endpoints and jobs."""

    def __init__(self, session: Session) -> None:
        self.db = session

    def get_benchmark_defaults(self) -> BenchmarkDefaults:
        rows = self.db.execute(select(Benchmark)).scalars().all()
        m = {r.code: float(r.value) for r in rows if r.value is not None}
        return BenchmarkDefaults(
            lpcd_min=m.get("LPCD_MIN", DEFAULT_BENCHMARKS.lpcd_min),
            hours_min=m.get("HOURS_MIN", DEFAULT_BENCHMARKS.hours_min),
            lpcd_alert_low=m.get("LPCD_ALERT_LOW", DEFAULT_BENCHMARKS.lpcd_alert_low),
            supply_threshold_pct=m.get(
                "SUPPLY_THRESHOLD_PCT", DEFAULT_BENCHMARKS.supply_threshold_pct
            ),
            battery_low_v=m.get("BATTERY_LOW_V", DEFAULT_BENCHMARKS.battery_low_v),
            offline_after_h=m.get("OFFLINE_AFTER_H", DEFAULT_BENCHMARKS.offline_after_h),
            stuck_min_readings=int(
                m.get("STUCK_MIN_READINGS", DEFAULT_BENCHMARKS.stuck_min_readings)
            ),
            max_interp_gap_h=int(m.get("MAX_INTERP_GAP_H", DEFAULT_BENCHMARKS.max_interp_gap_h)),
            no_supply_min_valid_pct=m.get(
                "NO_SUPPLY_MIN_VALID_PCT", DEFAULT_BENCHMARKS.no_supply_min_valid_pct
            ),
        )

    def get_kpis(
        self, target_date: date | None, asof_mode: str, now_utc: datetime
    ) -> KpisResponse | None:
        day = target_date or self.db.execute(select(func.max(WardDaily.date))).scalar_one_or_none()
        if day is None:
            return None
        bm = self.get_benchmark_defaults()
        daily_rows = self.db.execute(select(WardDaily).where(WardDaily.date == day)).scalars().all()
        calc_rows = [
            DerivedWardDaily(
                ward_no=r.ward_no,
                tank_id=r.tank_id,
                date=r.date,
                population_served=r.population_served or 0,
                hours_of_supply=r.hours_of_supply,
                supplied_kl=float(r.supplied_kl or 0.0),
                low_conf_hours=r.low_conf_hours or 0,
                data_completeness_pct=float(r.data_completeness_pct or 0.0),
                lpcd=float(r.lpcd) if r.lpcd is not None else None,
                meets_lpcd_benchmark=r.meets_lpcd_benchmark,
                meets_hours_benchmark=r.meets_hours_benchmark,
                confidence="HIGH",
            )
            for r in daily_rows
        ]
        city_lpcd, pop_hours, completeness = compute_city_kpis(calc_rows)
        tanks = self.list_tanks(asof_mode, now_utc)
        total_wards = self.db.execute(select(func.count(WardMaster.ward_no))).scalar_one()
        return KpisResponse(
            date=day,
            city_lpcd=IndicatorSchema(value=city_lpcd.value, confidence=city_lpcd.confidence),
            pop_weighted_hours=IndicatorSchema(
                value=pop_hours.value, confidence=pop_hours.confidence
            ),
            wards_meeting_lpcd=MetTotalSchema(
                met=sum(1 for r in daily_rows if r.meets_lpcd_benchmark),
                total=int(total_wards),
            ),
            wards_meeting_hours=MetTotalSchema(
                met=sum(1 for r in daily_rows if r.meets_hours_benchmark),
                total=int(total_wards),
            ),
            sensors_online=OnlineTotalSchema(
                online=sum(1 for t in tanks if t.status == "ONLINE"),
                total=len(tanks),
            ),
            data_completeness_pct=completeness,
            benchmarks={
                "LPCD_MIN": bm.lpcd_min,
                "HOURS_MIN": bm.hours_min,
                "LPCD_ALERT_LOW": bm.lpcd_alert_low,
                "SUPPLY_THRESHOLD_PCT": bm.supply_threshold_pct,
            },
            as_of=self._ref_time(asof_mode, now_utc).astimezone(IST),
        )

    def list_wards(self) -> list[WardSummarySchema]:
        latest_day = self.db.execute(select(func.max(WardDaily.date))).scalar_one_or_none()
        wards = self.db.execute(select(WardMaster).order_by(WardMaster.ward_no)).scalars().all()
        daily_by_ward: dict[int, list[WardDaily]] = {}
        if latest_day is not None:
            for d in self.db.execute(
                select(WardDaily).where(WardDaily.date == latest_day)
            ).scalars():
                daily_by_ward.setdefault(d.ward_no, []).append(d)
        svc_rows = self.db.execute(select(TankWardService)).scalars().all()
        tank_by_ward = {s.ward_no: s.tank_id for s in svc_rows}
        share_by_ward = {s.ward_no: float(s.share_pct) for s in svc_rows}
        shares_by_tank: dict[str, dict[int, float]] = {}
        for s in svc_rows:
            shares_by_tank.setdefault(s.tank_id, {})[s.ward_no] = float(s.share_pct)
        tank_share_checks = {
            tid: validate_ward_shares(sh, tank_id=tid) for tid, sh in shares_by_tank.items()
        }
        tank_names = {t.tank_id: t.tank_name for t in self.db.execute(select(Tank)).scalars().all()}
        out: list[WardSummarySchema] = []
        for w in wards:
            d_list = daily_by_ward.get(w.ward_no, [])
            tid = d_list[0].tank_id if d_list else tank_by_ward.get(w.ward_no)
            share_pct = share_by_ward.get(w.ward_no)
            t_check = tank_share_checks.get(tid) if tid else None
            alloc_valid = bool(
                tid and share_pct is not None and share_pct > 0 and t_check and t_check.is_valid
            )
            alloc_note = (
                "No tank mapping configured for this ward"
                if not tid or share_pct is None
                else ("; ".join(t_check.issues) if t_check and t_check.issues else None)
            )
            lpcd = (
                round(sum(float(x.supplied_kl or 0.0) for x in d_list) * 1000.0 / w.population, 1)
                if d_list and w.population > 0 and alloc_valid
                else (
                    float(d_list[0].lpcd)
                    if d_list and d_list[0].lpcd is not None and alloc_valid
                    else None
                )
            )
            low_h = sum(x.low_conf_hours or 0 for x in d_list)
            valid_h = sum(round(float(x.data_completeness_pct or 0) * 24 / 100.0) for x in d_list)
            conf = aggregate_confidence(max(0, valid_h - low_h), valid_h, 24 * max(1, len(d_list)))
            out.append(
                WardSummarySchema(
                    ward_no=w.ward_no,
                    ward_name=w.ward_name,
                    ward_area_km2=float(w.ward_area_km2) if w.ward_area_km2 is not None else None,
                    population=w.population,
                    households=w.households,
                    water_connections=w.water_connections,
                    water_pipeline_length_km=(
                        float(w.water_pipeline_length_km)
                        if w.water_pipeline_length_km is not None
                        else None
                    ),
                    centroid_lat=w.centroid_lat,
                    centroid_lon=w.centroid_lon,
                    data_year=w.data_year,
                    tank_id=tid,
                    tank_name=tank_names.get(tid) if tid else None,
                    share_pct=share_pct,
                    latest_date=latest_day,
                    lpcd=lpcd,
                    hours_of_supply=max((x.hours_of_supply for x in d_list), default=None),
                    data_completeness_pct=(
                        round(
                            sum(float(x.data_completeness_pct or 0) for x in d_list) / len(d_list),
                            1,
                        )
                        if d_list
                        else None
                    ),
                    confidence=conf if (d_list and alloc_valid) else "NONE",
                    meets_lpcd_benchmark=d_list[0].meets_lpcd_benchmark if d_list else None,
                    meets_hours_benchmark=d_list[0].meets_hours_benchmark if d_list else None,
                    classification="ESTIMATED" if alloc_valid else "NOT_AVAILABLE",
                    allocation_valid=alloc_valid,
                    allocation_note=alloc_note,
                )
            )
        return out

    def get_ward_hourly(self, ward_no: int, target_date: date) -> list[WardHourlySchema]:
        start_ist = datetime.combine(target_date, datetime.min.time(), tzinfo=IST)
        rows = self.db.execute(
            select(WardHourly)
            .where(
                and_(
                    WardHourly.ward_no == ward_no,
                    WardHourly.ts >= start_ist,
                    WardHourly.ts <= start_ist + timedelta(hours=23),
                )
            )
            .order_by(WardHourly.ts)
        ).scalars()
        return [
            WardHourlySchema(
                ward_no=r.ward_no,
                tank_id=r.tank_id,
                ts=r.ts.astimezone(IST),
                supplied_kl=float(r.supplied_kl) if r.supplied_kl is not None else None,
                is_supplying=r.is_supplying,
                confidence=r.confidence,
                population_served=r.population_served,
            )
            for r in rows
        ]
