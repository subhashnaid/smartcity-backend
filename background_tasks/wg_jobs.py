from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from services.wg01_alerts import (
    CandidateAlert,
    TankDeviceSnapshot,
    evaluate_daily_alerts,
    evaluate_realtime_alerts,
)
from services.wg01_calc import IST, RawReading, TankSpec, ist_date_of, parse_hour_set
from core.config import Settings, get_settings
from db.session import release_advisory_lock, session_scope, try_advisory_lock
from models.water_tanks import (
    AlertRecord,
    PipelineState,
    SensorReadingHourly,
    Tank,
    TankWardService,
    WardMaster,
)
from services.wg01_pipeline import run_pipeline_in_memory
from services.wg01_repository import PostgresWG01Repository

logger = logging.getLogger(__name__)
LAST_PIPELINE_DURATION_S: float = 0.0


def _persist_alerts(session: Session, candidates: list[CandidateAlert]) -> None:
    for cand in candidates:
        existing = session.execute(
            select(AlertRecord).where(AlertRecord.dedupe_key == cand.dedupe_key)
        ).scalar_one_or_none()
        if cand.is_clear:
            if existing is not None and existing.status in ("OPEN", "ACK"):
                existing.status = "RESOLVED"
                existing.resolved_at = cand.raised_at
            continue
        if existing is not None:
            # Dedupe active alerts and never reopen RESOLVED alerts for same dedupe_key
            continue
        rec = AlertRecord(
            tank_id=cand.tank_id,
            ward_no=cand.ward_no,
            raised_at=cand.raised_at,
            alert_type=cand.alert_type,
            severity=cand.severity,
            message=cand.message,
            status="OPEN",
            dedupe_key=cand.dedupe_key,
            source="wg01",
        )
        session.add(rec)
    session.commit()


def run_backfill_job(
    from_ts: datetime,
    to_ts: datetime,
    tank_id: str | None = None,
    settings: Settings | None = None,
) -> None:
    global LAST_PIPELINE_DURATION_S
    t0 = time.perf_counter()
    cfg = settings or get_settings()

    with session_scope(cfg) as session:
        if not try_advisory_lock(session):
            logger.info("WG-01 job skipped: advisory lock held by another worker")
            return
        try:
            repo = PostgresWG01Repository(session)
            bm = repo.get_benchmark_defaults()
            tank_q = select(Tank).where(Tank.is_active.is_(True))
            if tank_id:
                tank_q = tank_q.where(Tank.tank_id == tank_id)
            tank_rows = session.execute(tank_q).scalars().all()
            if not tank_rows:
                return

            specs = [
                TankSpec(
                    tank_id=t.tank_id,
                    capacity_kl=float(t.capacity_kl),
                    max_water_depth_m=float(t.max_water_depth_m),
                    tank_cross_section_m2=float(t.tank_cross_section_m2),
                    sensor_mount_height_m=float(t.sensor_mount_height_m),
                    sensor_blind_zone_cm=float(t.sensor_blind_zone_cm),
                    sensor_max_range_cm=float(t.sensor_max_range_cm),
                    known_fill_hours=parse_hour_set(t.known_fill_hours),
                    known_supply_hours=parse_hour_set(t.known_supply_hours),
                )
                for t in tank_rows
            ]

            lookback_start = from_ts.astimezone(IST) - timedelta(hours=1)
            end_ist = to_ts.astimezone(IST)
            readings_by_tank: dict[str, list[RawReading]] = {t.tank_id: [] for t in tank_rows}
            raw_rows = session.execute(
                select(SensorReadingHourly).where(
                    and_(
                        SensorReadingHourly.tank_id.in_([t.tank_id for t in tank_rows]),
                        SensorReadingHourly.ts >= lookback_start,
                        SensorReadingHourly.ts <= end_ist,
                    )
                )
            ).scalars()
            for r in raw_rows:
                readings_by_tank[r.tank_id].append(
                    RawReading(
                        ts=r.ts,
                        distance_cm=float(r.distance_cm) if r.distance_cm is not None else None,
                        quality_flag=r.quality_flag,
                    )
                )

            shares: dict[str, dict[int, float]] = {}
            for svc in session.execute(select(TankWardService)).scalars():
                shares.setdefault(svc.tank_id, {})[svc.ward_no] = float(svc.share_pct)
            pops = {w.ward_no: w.population for w in session.execute(select(WardMaster)).scalars()}

            res = run_pipeline_in_memory(
                specs,
                readings_by_tank,
                shares,
                pops,
                lookback_start,
                end_ist,
                bm,
                cfg.tz_info,
                keep_from_ts=from_ts.astimezone(IST),
            )
            repo.upsert_derived_tables(res.tank_hourly, res.ward_hourly, res.ward_daily)

            now_utc = datetime.now(UTC)
            completed_day = ist_date_of(now_utc, cfg.tz_info) - timedelta(days=1)
            daily_alerts = evaluate_daily_alerts(
                res.tank_hourly,
                res.ward_daily,
                completed_before_day=completed_day,
                benchmarks=bm,
                tz=cfg.tz_info,
            )
            _persist_alerts(session, daily_alerts)

            tanks_summary = repo.list_tanks(cfg.wg01_asof_mode, now_utc)
            snaps = [
                TankDeviceSnapshot(t.tank_id, t.device_id, t.last_seen, t.battery_v)
                for t in tanks_summary
            ]
            rt_alerts = evaluate_realtime_alerts(snaps, now_utc, bm)
            _persist_alerts(session, rt_alerts)

            for t in tank_rows:
                stmt = pg_insert(PipelineState).values(
                    job="wg01_hourly",
                    tank_id=t.tank_id,
                    watermark_ts=end_ist,
                    last_run_at=now_utc,
                    status="OK",
                    error=None,
                )
                session.execute(
                    stmt.on_conflict_do_update(
                        index_elements=["job", "tank_id"],
                        set_={
                            "watermark_ts": end_ist,
                            "last_run_at": now_utc,
                            "status": "OK",
                            "error": None,
                        },
                    )
                )
            session.commit()
        finally:
            release_advisory_lock(session)
            LAST_PIPELINE_DURATION_S = time.perf_counter() - t0


def run_hourly_job(settings: Settings | None = None) -> None:
    cfg = settings or get_settings()
    now_utc = datetime.now(UTC)
    from_ts = now_utc - timedelta(hours=48)
    if cfg.wg01_asof_mode == "dataset-max" and cfg.database_url:
        with session_scope(cfg) as session:
            max_raw = session.execute(select(func.max(SensorReadingHourly.ts))).scalar_one_or_none()
            if max_raw is not None and now_utc > max_raw + timedelta(hours=1):
                logger.info(
                    "WG-01 hourly job skipped in dataset-max mode (latest sensor reading=%s)",
                    max_raw.isoformat(),
                )
                return
    run_backfill_job(from_ts=from_ts, to_ts=now_utc, settings=cfg)


WG03_ADVISORY_LOCK_KEY = 901003


def run_wg03_job(settings: Settings | None = None) -> None:
    from services.wg03_repository import PostgresWG03Repository
    from services.wg03_service import evaluate_wg03

    cfg = settings or get_settings()
    with session_scope(cfg) as session:
        if not try_advisory_lock(session, WG03_ADVISORY_LOCK_KEY):
            logger.info("WG-03 job skipped: advisory lock held by another worker")
            return
        try:
            repo = PostgresWG03Repository(session)
            evaluate_wg03(repo=repo, asof_mode=cfg.wg01_asof_mode, now_utc=datetime.now(UTC))
        finally:
            release_advisory_lock(session, WG03_ADVISORY_LOCK_KEY)


def create_scheduler(settings: Settings) -> BackgroundScheduler:
    scheduler = BackgroundScheduler(timezone=settings.tz_info)
    scheduler.add_job(
        run_hourly_job,
        trigger=CronTrigger(minute=5, timezone=settings.tz_info),
        id="wg01_hourly_pipeline",
        replace_existing=True,
    )
    scheduler.add_job(
        run_wg03_job,
        trigger=CronTrigger(minute="*/30", timezone=settings.tz_info),
        id="wg03_complaint_evaluation",
        replace_existing=True,
    )
    return scheduler
