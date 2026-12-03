from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from services.wg01_calc import IST, DerivedTankHour, DerivedWardDaily, ist_date_of
from core.config import DEFAULT_BENCHMARKS, BenchmarkDefaults


@dataclass(frozen=True)
class CandidateAlert:
    dedupe_key: str
    tank_id: str | None
    ward_no: int | None
    raised_at: datetime
    alert_type: str
    severity: str
    message: str
    kind: str  # "daily" | "realtime"
    is_clear: bool = False


def end_of_ist_day(day: date, tz: ZoneInfo = IST) -> datetime:
    return datetime.combine(day, time(23, 59, 0), tzinfo=tz)


def make_dedupe_key(
    alert_type: str,
    day_or_scope: date | str,
    tank_id: str | None = None,
    ward_no: int | None = None,
) -> str:
    if ward_no is not None and tank_id is not None:
        entity = f"{tank_id}:{ward_no}"
    elif ward_no is not None:
        entity = str(ward_no)
    else:
        entity = tank_id or "global"
    scope = day_or_scope.isoformat() if isinstance(day_or_scope, date) else day_or_scope
    return f"{alert_type}:{entity}:{scope}"


def evaluate_daily_alerts(
    tank_hourly: list[DerivedTankHour],
    ward_daily: list[DerivedWardDaily],
    completed_before_day: date | None = None,
    benchmarks: BenchmarkDefaults = DEFAULT_BENCHMARKS,
    tz: ZoneInfo = IST,
) -> list[CandidateAlert]:
    """Evaluate deterministic daily alerts for completed IST days."""
    alerts: list[CandidateAlert] = []

    by_tank_day: dict[tuple[str, date], list[DerivedTankHour]] = {}
    for row in tank_hourly:
        day = ist_date_of(row.ts, tz)
        if completed_before_day is not None and day > completed_before_day:
            continue
        by_tank_day.setdefault((row.tank_id, day), []).append(row)

    stuck_tank_days: set[tuple[str, date]] = set()

    for (tank_id, day), rows in sorted(by_tank_day.items()):
        if len(rows) < 24:
            continue  # only evaluate complete IST days

        raised_at = end_of_ist_day(day, tz)
        stuck_h = sum(1 for r in rows if r.data_quality == "STUCK")
        invalid_h = sum(1 for r in rows if r.data_quality in ("MISSING", "OUT_OF_RANGE", "STUCK"))
        valid_h = sum(1 for r in rows if r.data_quality in ("OK", "INTERPOLATED"))
        valid_pct = 100.0 * valid_h / 24.0
        sup_h = sum(1 for r in rows if r.is_supplying is True)

        if stuck_h >= benchmarks.stuck_min_readings:
            stuck_tank_days.add((tank_id, day))
            alerts.append(
                CandidateAlert(
                    dedupe_key=make_dedupe_key("SENSOR_STUCK", day, tank_id=tank_id),
                    tank_id=tank_id,
                    ward_no=None,
                    raised_at=raised_at,
                    alert_type="SENSOR_STUCK",
                    severity="HIGH",
                    message=f"Ultrasonic reading frozen for {stuck_h} h",
                    kind="daily",
                )
            )
        elif invalid_h >= 6:
            alerts.append(
                CandidateAlert(
                    dedupe_key=make_dedupe_key("SENSOR_DATA_GAP", day, tank_id=tank_id),
                    tank_id=tank_id,
                    ward_no=None,
                    raised_at=raised_at,
                    alert_type="SENSOR_DATA_GAP",
                    severity="MEDIUM",
                    message=f"{invalid_h} invalid/missing hours",
                    kind="daily",
                )
            )

        # Suppress NO_SUPPLY when the day lacks sufficient valid readings (e.g. stuck sensor)
        if sup_h == 0 and valid_pct >= benchmarks.no_supply_min_valid_pct:
            alerts.append(
                CandidateAlert(
                    dedupe_key=make_dedupe_key("NO_SUPPLY", day, tank_id=tank_id),
                    tank_id=tank_id,
                    ward_no=None,
                    raised_at=raised_at,
                    alert_type="NO_SUPPLY",
                    severity="HIGH",
                    message="No supply detected for the whole day",
                    kind="daily",
                )
            )

    for wd in sorted(ward_daily, key=lambda x: (x.date, x.tank_id, x.ward_no)):
        if completed_before_day is not None and wd.date > completed_before_day:
            continue
        if wd.lpcd is not None and wd.lpcd < benchmarks.lpcd_alert_low:
            alerts.append(
                CandidateAlert(
                    dedupe_key=make_dedupe_key(
                        "LOW_LPCD", wd.date, tank_id=wd.tank_id, ward_no=wd.ward_no
                    ),
                    tank_id=wd.tank_id,
                    ward_no=wd.ward_no,
                    raised_at=end_of_ist_day(wd.date, tz),
                    alert_type="LOW_LPCD",
                    severity="MEDIUM",
                    message=f"LPCD {wd.lpcd:.1f} below {benchmarks.lpcd_alert_low:g}",
                    kind="daily",
                )
            )

    return alerts


@dataclass(frozen=True)
class TankDeviceSnapshot:
    tank_id: str
    device_id: str
    last_seen: datetime | None
    latest_battery_v: float | None


def evaluate_realtime_alerts(
    snapshots: list[TankDeviceSnapshot],
    reference_time: datetime,
    benchmarks: BenchmarkDefaults = DEFAULT_BENCHMARKS,
) -> list[CandidateAlert]:
    """Evaluate real-time sensor health rules and return active or clear signals."""
    events: list[CandidateAlert] = []
    offline_delta = timedelta(hours=benchmarks.offline_after_h)

    for snap in snapshots:
        bat_key = make_dedupe_key("LOW_BATTERY", "realtime", tank_id=snap.tank_id)
        if snap.latest_battery_v is not None and snap.latest_battery_v < benchmarks.battery_low_v:
            events.append(
                CandidateAlert(
                    dedupe_key=bat_key,
                    tank_id=snap.tank_id,
                    ward_no=None,
                    raised_at=reference_time,
                    alert_type="LOW_BATTERY",
                    severity="MEDIUM",
                    message=(
                        f"Battery voltage {snap.latest_battery_v:.2f}V below "
                        f"{benchmarks.battery_low_v:.2f}V"
                    ),
                    kind="realtime",
                    is_clear=False,
                )
            )
        else:
            events.append(
                CandidateAlert(
                    dedupe_key=bat_key,
                    tank_id=snap.tank_id,
                    ward_no=None,
                    raised_at=reference_time,
                    alert_type="LOW_BATTERY",
                    severity="MEDIUM",
                    message="Battery voltage normal",
                    kind="realtime",
                    is_clear=True,
                )
            )

        off_key = make_dedupe_key("DEVICE_OFFLINE", "realtime", tank_id=snap.tank_id)
        is_offline = snap.last_seen is None or (reference_time - snap.last_seen) > offline_delta
        events.append(
            CandidateAlert(
                dedupe_key=off_key,
                tank_id=snap.tank_id,
                ward_no=None,
                raised_at=reference_time,
                alert_type="DEVICE_OFFLINE",
                severity="HIGH",
                message=(
                    f"No reading from {snap.device_id} for > {benchmarks.offline_after_h:g}h"
                    if is_offline
                    else "Device online"
                ),
                kind="realtime",
                is_clear=not is_offline,
            )
        )
    return events
