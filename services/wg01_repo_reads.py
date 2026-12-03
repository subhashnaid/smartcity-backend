from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal, cast

from sqlalchemy import and_, desc, func, select
from sqlalchemy.orm import Session

from core.config import BenchmarkDefaults
from models.water_tanks import (
    SensorReadingHourly,
    Tank,
    TankHourly,
    TankWardService,
    WardMaster,
)
from schemas.water_tanks import TankSummarySchema
from services.wg01_calc import IST


class PostgresWG01TankReadMixin:
    db: Session

    def get_benchmark_defaults(self) -> BenchmarkDefaults:  # pragma: no cover
        raise NotImplementedError

    def _ref_time(self, asof_mode: str, now_utc: datetime) -> datetime:
        if asof_mode == "dataset-max":
            max_ts = self.db.execute(select(func.max(SensorReadingHourly.ts))).scalar_one_or_none()
            if max_ts is not None:
                return max_ts
        return now_utc

    def list_tanks(self, asof_mode: str, now_utc: datetime) -> list[TankSummarySchema]:
        bm = self.get_benchmark_defaults()
        ref_time = self._ref_time(asof_mode, now_utc)
        ward_stats_by_tank: dict[str, tuple[int, int]] = {}
        svc_rows = self.db.execute(
            select(
                TankWardService.tank_id,
                func.count(WardMaster.ward_no),
                func.sum(WardMaster.population),
            )
            .join(WardMaster, WardMaster.ward_no == TankWardService.ward_no)
            .group_by(TankWardService.tank_id)
        ).all()
        for tid, w_cnt, w_pop in svc_rows:
            ward_stats_by_tank[str(tid)] = (int(w_cnt or 0), int(w_pop or 0))
        out: list[TankSummarySchema] = []
        for t in self.db.execute(select(Tank).order_by(Tank.tank_id)).scalars():
            raw = self.db.execute(
                select(SensorReadingHourly)
                .where(SensorReadingHourly.tank_id == t.tank_id)
                .order_by(desc(SensorReadingHourly.ts))
                .limit(1)
            ).scalar_one_or_none()
            der = self.db.execute(
                select(TankHourly)
                .where(TankHourly.tank_id == t.tank_id)
                .order_by(desc(TankHourly.ts))
                .limit(1)
            ).scalar_one_or_none()
            der_valid = self.db.execute(
                select(TankHourly)
                .where(and_(TankHourly.tank_id == t.tank_id, TankHourly.volume_kl.is_not(None)))
                .order_by(desc(TankHourly.ts))
                .limit(1)
            ).scalar_one_or_none()
            last_seen = raw.ts.astimezone(IST) if raw else None
            if not t.is_active:
                status = "INACTIVE"
            elif der and der.data_quality == "STUCK":
                status = "STUCK"
            elif last_seen is None or (ref_time - last_seen) > timedelta(hours=bm.offline_after_h):
                status = "OFFLINE"
            else:
                status = "ONLINE"
            w_cnt, w_pop = ward_stats_by_tank.get(t.tank_id, (0, 0))
            out.append(
                TankSummarySchema(
                    tank_id=t.tank_id,
                    tank_name=t.tank_name,
                    tank_type=t.tank_type,
                    capacity_kl=float(t.capacity_kl),
                    max_water_depth_m=float(t.max_water_depth_m),
                    tank_cross_section_m2=float(t.tank_cross_section_m2),
                    sensor_mount_height_m=float(t.sensor_mount_height_m),
                    sensor_blind_zone_cm=float(t.sensor_blind_zone_cm),
                    sensor_max_range_cm=float(t.sensor_max_range_cm),
                    latitude=t.latitude,
                    longitude=t.longitude,
                    device_id=t.device_id,
                    deveui=t.deveui,
                    commissioned_on=t.commissioned_on,
                    known_fill_hours=t.known_fill_hours,
                    known_supply_hours=t.known_supply_hours,
                    is_active=t.is_active,
                    latest_fill_pct=float(der_valid.fill_pct)
                    if der_valid and der_valid.fill_pct is not None
                    else None,
                    latest_level_m=float(der_valid.level_m)
                    if der_valid and der_valid.level_m is not None
                    else None,
                    latest_volume_kl=float(der_valid.volume_kl)
                    if der_valid and der_valid.volume_kl is not None
                    else None,
                    latest_distance_cm=float(raw.distance_cm)
                    if raw and raw.distance_cm is not None
                    else None,
                    latest_temperature_c=float(raw.temperature_c)
                    if raw and raw.temperature_c is not None
                    else None,
                    latest_data_quality=der.data_quality
                    if der
                    else (raw.quality_flag if raw else None),
                    wards_count=w_cnt,
                    population_served=w_pop,
                    last_seen=last_seen,
                    battery_v=float(raw.battery_v) if raw and raw.battery_v is not None else None,
                    battery_percent=(
                        float(raw.battery_percent)
                        if raw and raw.battery_percent is not None
                        else None
                    ),
                    rssi_dbm=raw.rssi_dbm if raw else None,
                    status=cast(Literal["ONLINE", "OFFLINE", "STUCK", "INACTIVE"], status),
                )
            )
        return out
