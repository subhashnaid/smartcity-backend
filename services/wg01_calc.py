from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from services.wg01_calc_types import (
    AllocationValidationResult as AllocationValidationResult,
)
from services.wg01_calc_types import (
    Confidence as Confidence,
)
from services.wg01_calc_types import (
    DataQuality as DataQuality,
)
from services.wg01_calc_types import (
    DerivedTankHour as DerivedTankHour,
)
from services.wg01_calc_types import (
    DerivedWardDaily as DerivedWardDaily,
)
from services.wg01_calc_types import (
    DerivedWardHour as DerivedWardHour,
)
from services.wg01_calc_types import (
    IndicatorClassification as IndicatorClassification,
)
from services.wg01_calc_types import (
    IndicatorValue as IndicatorValue,
)
from services.wg01_calc_types import (
    RawReading as RawReading,
)
from services.wg01_calc_types import (
    TankSpec as TankSpec,
)
from core.config import DEFAULT_BENCHMARKS, BenchmarkDefaults

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")


def parse_hour_set(raw: str | None) -> frozenset[int]:
    if not raw:
        return frozenset()
    hours = {int(p.strip()) for p in raw.split(",") if p.strip()}
    return frozenset(h for h in hours if 0 <= h <= 23)


def floor_to_ist_hour(ts: datetime, tz: ZoneInfo = IST) -> datetime:
    return ts.astimezone(tz).replace(minute=0, second=0, microsecond=0)


def ist_date_of(ts: datetime, tz: ZoneInfo = IST) -> date:
    return ts.astimezone(tz).date()


def build_hourly_grid(start_ts: datetime, end_ts: datetime, tz: ZoneInfo = IST) -> list[datetime]:
    cur, end = floor_to_ist_hour(start_ts, tz), floor_to_ist_hour(end_ts, tz)
    grid: list[datetime] = []
    while cur <= end:
        grid.append(cur)
        cur = cur + timedelta(hours=1)
    return grid


def validate_tank_spec(tank: TankSpec) -> list[str]:
    """Validate physical tank geometry & sensor range before converting distance to volume."""
    issues: list[str] = []
    if tank.capacity_kl <= 0:
        issues.append("capacity_kl must be > 0")
    if tank.max_water_depth_m <= 0:
        issues.append("max_water_depth_m must be > 0")
    if tank.tank_cross_section_m2 <= 0:
        issues.append("tank_cross_section_m2 must be > 0")
    if tank.sensor_mount_height_m < tank.max_water_depth_m:
        issues.append("sensor_mount_height_m must be >= max_water_depth_m")
    if tank.sensor_blind_zone_cm < 0 or tank.sensor_max_range_cm <= tank.sensor_blind_zone_cm:
        issues.append("invalid ultrasonic sensor range bounds")
    return issues


def distance_to_level_m(
    distance_cm: float | None, tank: TankSpec, quality_flag: str = "OK"
) -> float | None:
    if distance_cm is None or quality_flag == "OUT_OF_RANGE":
        return None
    if validate_tank_spec(tank):
        return None
    if distance_cm < tank.sensor_blind_zone_cm or distance_cm > tank.sensor_max_range_cm:
        return None
    return max(0.0, min(tank.max_water_depth_m, tank.sensor_mount_height_m - (distance_cm / 100.0)))


def level_to_volume_kl(level_m: float | None, tank: TankSpec) -> float | None:
    if level_m is None or tank.tank_cross_section_m2 <= 0:
        return None
    return level_m * tank.tank_cross_section_m2


def validate_ward_shares(
    shares: dict[int, float], tank_id: str = ""
) -> AllocationValidationResult:
    """Validate tank-to-ward percentage shares without hiding invalid or missing mappings."""
    if not shares:
        return AllocationValidationResult(
            is_valid=False,
            status="MISSING",
            normalized_shares={},
            issues=(f"No ward mapping configured for tank {tank_id or 'unknown'}",),
        )
    issues: list[str] = []
    for ward_no, pct in shares.items():
        if pct <= 0 or pct > 100:
            issues.append(f"Ward {ward_no} share_pct={pct} must be in (0, 100]")
    if issues:
        return AllocationValidationResult(
            is_valid=False,
            status="INVALID",
            normalized_shares={},
            issues=tuple(issues),
        )
    total = sum(shares.values())
    if total <= 0:
        return AllocationValidationResult(
            is_valid=False,
            status="INVALID",
            normalized_shares={},
            issues=(f"Ward shares for tank {tank_id or 'unknown'} sum to {total} <= 0",),
        )
    if abs(total - 100.0) > 0.01:
        logger.warning("Ward share_pct for tank %s sums to %.4f; normalizing", tank_id, total)
        return AllocationValidationResult(
            is_valid=True,
            status="NORMALIZED",
            normalized_shares={w: (pct * 100.0 / total) for w, pct in shares.items()},
            issues=(f"Shares summed to {total:.2f}% and were normalized to 100%",),
        )
    return AllocationValidationResult(
        is_valid=True,
        status="VALID",
        normalized_shares=dict(shares),
        issues=(),
    )


def normalize_ward_shares(shares: dict[int, float], tank_id: str = "") -> dict[int, float]:
    if not shares:
        return {}
    total = sum(shares.values())
    if total <= 0:
        raise ValueError(f"Ward shares for tank {tank_id or 'unknown'} sum to {total} <= 0")
    res = validate_ward_shares(shares, tank_id=tank_id)
    if not res.is_valid:
        raise ValueError("; ".join(res.issues))
    return res.normalized_shares


def attribute_outflow_to_ward(est_outflow_kl: float | None, share_pct: float) -> float | None:
    if est_outflow_kl is None or share_pct <= 0:
        return None
    return est_outflow_kl * share_pct / 100.0


def compute_lpcd(supplied_kl: float | None, population: int) -> float | None:
    return None if (supplied_kl is None or population <= 0) else (supplied_kl * 1000.0 / population)


def aggregate_confidence(high_hours: int, computed_hours: int, expected_hours: int) -> Confidence:
    if expected_hours <= 0 or computed_hours <= 0:
        return "NONE"
    if (100.0 * computed_hours / expected_hours) < 50.0:
        return "NONE"
    return "HIGH" if (high_hours / computed_hours) >= 0.90 else "LOW"


def _compute_hourly_flux(
    prev_vol: float | None,
    cur_vol: float | None,
    prev_quality: DataQuality | None,
    cur_quality: DataQuality,
    ts: datetime,
    tank: TankSpec,
    benchmarks: BenchmarkDefaults,
    tz: ZoneInfo,
) -> tuple[
    float | None, float | None, float | None, bool | None, int | None, Confidence, bool
]:
    if prev_vol is None or cur_vol is None:
        return None, None, None, None, None, "NONE", False
    dv = cur_vol - prev_vol
    thr = tank.capacity_kl * benchmarks.supply_threshold_pct / 100.0
    if dv < -thr:
        outflow, inflow, is_sup, sup_min = -dv, 0.0, True, 60
    elif dv > thr:
        outflow, inflow, is_sup, sup_min = 0.0, dv, False, 0
    else:
        outflow, inflow, is_sup, sup_min = 0.0, 0.0, False, 0

    local_h = ts.astimezone(tz).hour
    overlap = local_h in tank.known_fill_hours and local_h in tank.known_supply_hours
    interp = cur_quality == "INTERPOLATED" or prev_quality == "INTERPOLATED"
    return dv, outflow, inflow, is_sup, sup_min, ("LOW" if (overlap or interp) else "HIGH"), overlap


def derive_tank_hourly(
    tank: TankSpec,
    readings: list[RawReading],
    start_ts: datetime,
    end_ts: datetime,
    benchmarks: BenchmarkDefaults = DEFAULT_BENCHMARKS,
    tz: ZoneInfo = IST,
) -> list[DerivedTankHour]:
    grid = build_hourly_grid(start_ts, end_ts, tz)
    if not grid:
        return []
    geom_issues = validate_tank_spec(tank)
    geom_ok = len(geom_issues) == 0
    if not geom_ok:
        logger.warning("Invalid tank geometry for %s: %s", tank.tank_id, "; ".join(geom_issues))

    by_hour = {floor_to_ist_hour(r.ts, tz): r for r in readings}
    n = len(grid)
    distances: list[float | None] = [None] * n
    qualities: list[DataQuality] = ["MISSING"] * n

    for i, ts in enumerate(grid):
        rec = by_hour.get(ts)
        if rec is None or rec.distance_cm is None:
            continue
        if (
            rec.quality_flag == "OUT_OF_RANGE"
            or rec.distance_cm < tank.sensor_blind_zone_cm
            or rec.distance_cm > tank.sensor_max_range_cm
        ):
            qualities[i] = "OUT_OF_RANGE"
        else:
            distances[i] = float(rec.distance_cm)
            qualities[i] = "OK"

    i = 0
    while i < n:
        if qualities[i] != "OK" or distances[i] is None:
            i += 1
            continue
        j = i + 1
        while j < n and qualities[j] == "OK" and distances[j] == distances[i]:
            j += 1
        if (j - i) >= benchmarks.stuck_min_readings:
            for k in range(i, j):
                qualities[k], distances[k] = "STUCK", None
        i = j

    i = 0
    while i < n:
        if qualities[i] == "OK":
            i += 1
            continue
        j = i
        while j < n and qualities[j] != "OK":
            j += 1
        if 0 < (j - i) <= benchmarks.max_interp_gap_h and i > 0 and j < n:
            left_d, right_d = distances[i - 1], distances[j]
            if left_d is not None and right_d is not None:
                span = j - (i - 1)
                for k in range(i, j):
                    distances[k] = left_d + (right_d - left_d) * ((k - (i - 1)) / span)
                    qualities[k] = "INTERPOLATED"
        i = j

    levels = [
        distance_to_level_m(distances[idx], tank)
        if geom_ok and qualities[idx] in ("OK", "INTERPOLATED")
        else None
        for idx in range(n)
    ]
    volumes = [level_to_volume_kl(lvl, tank) for lvl in levels]
    out: list[DerivedTankHour] = []
    for idx, ts in enumerate(grid):
        vol, lvl = volumes[idx], levels[idx]
        fill_pct = (
            (100.0 * vol / tank.capacity_kl) if (vol is not None and tank.capacity_kl > 0) else None
        )
        dv, outflow, inflow, is_sup, sup_min, conf, overlap = _compute_hourly_flux(
            volumes[idx - 1] if idx > 0 else None,
            vol,
            qualities[idx - 1] if idx > 0 else None,
            qualities[idx],
            ts,
            tank,
            benchmarks,
            tz,
        )
        out.append(
            DerivedTankHour(
                tank_id=tank.tank_id,
                ts=ts,
                level_m=round(lvl, 3) if lvl is not None else None,
                volume_kl=round(vol, 2) if vol is not None else None,
                fill_pct=round(fill_pct, 1) if fill_pct is not None else None,
                net_change_kl=round(dv, 2) if dv is not None else None,
                est_outflow_kl=round(outflow, 2) if outflow is not None else None,
                est_inflow_kl=round(inflow, 2) if inflow is not None else None,
                is_supplying=is_sup,
                supply_minutes=sup_min,
                data_quality=qualities[idx],
                confidence="NONE" if not geom_ok else conf,
                concurrent_fill_overlap=overlap,
                geometry_valid=geom_ok,
            )
        )
    return out


def aggregate_ward_daily(
    ward_no: int,
    tank_id: str,
    day: date,
    population_served: int,
    hourly_rows: list[DerivedWardHour],
    benchmarks: BenchmarkDefaults = DEFAULT_BENCHMARKS,
) -> DerivedWardDaily:
    hours_sup = sum(1 for r in hourly_rows if r.is_supplying is True)
    valid_rows = [r for r in hourly_rows if r.supplied_kl is not None]
    valid_h = len(valid_rows)
    total_kl = round(sum(r.supplied_kl for r in valid_rows if r.supplied_kl is not None), 2)
    low_h = sum(1 for r in hourly_rows if r.confidence == "LOW")
    high_h = sum(1 for r in hourly_rows if r.confidence == "HIGH")
    lpcd_raw = compute_lpcd(total_kl, population_served)
    lpcd_val = round(lpcd_raw, 1) if lpcd_raw is not None else None
    return DerivedWardDaily(
        ward_no=ward_no,
        tank_id=tank_id,
        date=day,
        population_served=population_served,
        hours_of_supply=hours_sup,
        supplied_kl=total_kl,
        low_conf_hours=low_h,
        data_completeness_pct=round(100.0 * valid_h / 24.0, 1),
        lpcd=lpcd_val,
        meets_lpcd_benchmark=(lpcd_val >= benchmarks.lpcd_min) if lpcd_val is not None else None,
        meets_hours_benchmark=(hours_sup >= benchmarks.hours_min) if lpcd_val is not None else None,
        confidence=aggregate_confidence(high_h, valid_h, 24),
        classification="ESTIMATED",
    )


def compute_city_kpis(
    ward_daily_rows: list[DerivedWardDaily],
) -> tuple[IndicatorValue, IndicatorValue, float]:
    if not ward_daily_rows:
        none_ind = IndicatorValue(value=None, confidence="NONE", classification="ESTIMATED")
        return none_ind, none_ind, 0.0
    by_ward: dict[int, list[DerivedWardDaily]] = {}
    for row in ward_daily_rows:
        by_ward.setdefault(row.ward_no, []).append(row)
    total_pop, total_kl, weighted_h, valid_h, high_h, exp_h = 0, 0.0, 0.0, 0, 0, 0
    for rows in by_ward.values():
        pop = rows[0].population_served
        if pop <= 0:
            continue
        total_pop += pop
        total_kl += sum(r.supplied_kl for r in rows)
        weighted_h += min(24, max(r.hours_of_supply for r in rows)) * pop
        for r in rows:
            vh = round(r.data_completeness_pct * 24.0 / 100.0)
            valid_h += vh
            high_h += max(0, vh - r.low_conf_hours)
            exp_h += 24
    comp = round((100.0 * valid_h / exp_h), 1) if exp_h > 0 else 0.0
    conf = aggregate_confidence(high_h, valid_h, exp_h)
    if total_pop <= 0:
        none_ind = IndicatorValue(value=None, confidence="NONE", classification="ESTIMATED")
        return none_ind, none_ind, comp
    return (
        IndicatorValue(
            value=round(total_kl * 1000.0 / total_pop, 1),
            confidence=conf,
            classification="ESTIMATED",
        ),
        IndicatorValue(
            value=round(weighted_h / total_pop, 1),
            confidence=conf,
            classification="ESTIMATED",
        ),
        comp,
    )
