from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from services.wg01_calc import (
    IST,
    DerivedTankHour,
    DerivedWardDaily,
    DerivedWardHour,
    RawReading,
    TankSpec,
    aggregate_ward_daily,
    attribute_outflow_to_ward,
    derive_tank_hourly,
    ist_date_of,
    validate_tank_spec,
    validate_ward_shares,
)
from core.config import DEFAULT_BENCHMARKS, BenchmarkDefaults

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PipelineResult:
    tank_hourly: list[DerivedTankHour]
    ward_hourly: list[DerivedWardHour]
    ward_daily: list[DerivedWardDaily]


def run_pipeline_in_memory(
    tanks: list[TankSpec],
    readings_by_tank: dict[str, list[RawReading]],
    ward_shares_by_tank: dict[str, dict[int, float]],
    ward_populations: dict[int, int],
    start_ts: datetime,
    end_ts: datetime,
    benchmarks: BenchmarkDefaults = DEFAULT_BENCHMARKS,
    tz: ZoneInfo = IST,
    keep_from_ts: datetime | None = None,
) -> PipelineResult:
    all_tank_hourly: list[DerivedTankHour] = []
    all_ward_hourly: list[DerivedWardHour] = []
    all_ward_daily: list[DerivedWardDaily] = []

    for tank in tanks:
        raw = readings_by_tank.get(tank.tank_id, [])
        th_rows = derive_tank_hourly(
            tank=tank,
            readings=raw,
            start_ts=start_ts,
            end_ts=end_ts,
            benchmarks=benchmarks,
            tz=tz,
        )
        if keep_from_ts is not None:
            th_rows = [r for r in th_rows if r.ts >= keep_from_ts]
        all_tank_hourly.extend(th_rows)

        if validate_tank_spec(tank):
            # Tank geometry failed validation; refuse ward allocation attribution.
            continue

        share_check = validate_ward_shares(
            ward_shares_by_tank.get(tank.tank_id, {}),
            tank_id=tank.tank_id,
        )
        if not share_check.is_valid or not share_check.normalized_shares:
            logger.warning(
                "Skipping ward allocation for tank %s: %s",
                tank.tank_id,
                "; ".join(share_check.issues),
            )
            continue

        shares = share_check.normalized_shares
        by_ward_day: dict[tuple[int, date], list[DerivedWardHour]] = {}
        for row in th_rows:
            day = ist_date_of(row.ts, tz)
            for ward_no, pct in shares.items():
                pop = ward_populations.get(ward_no, 0)
                sup = attribute_outflow_to_ward(row.est_outflow_kl, pct)
                wh = DerivedWardHour(
                    ward_no=ward_no,
                    tank_id=tank.tank_id,
                    ts=row.ts,
                    supplied_kl=round(sup, 3) if sup is not None else None,
                    is_supplying=row.is_supplying,
                    confidence=row.confidence,
                    population_served=pop,
                    classification="ESTIMATED",
                )
                all_ward_hourly.append(wh)
                by_ward_day.setdefault((ward_no, day), []).append(wh)

        for (ward_no, day), wh_rows in sorted(by_ward_day.items()):
            pop = ward_populations.get(ward_no, 0)
            wd = aggregate_ward_daily(
                ward_no=ward_no,
                tank_id=tank.tank_id,
                day=day,
                population_served=pop,
                hourly_rows=wh_rows,
                benchmarks=benchmarks,
            )
            all_ward_daily.append(wd)

    all_ward_hourly.sort(key=lambda r: (r.ward_no, r.ts))
    all_ward_daily.sort(key=lambda r: (r.ward_no, r.tank_id, r.date))
    return PipelineResult(
        tank_hourly=all_tank_hourly,
        ward_hourly=all_ward_hourly,
        ward_daily=all_ward_daily,
    )
