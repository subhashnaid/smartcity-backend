from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from services.wg01_calc import IST, ist_date_of
from services.wg03_detection import (
    DetectedCluster,
    escalate_severity,
    make_wg03_dedupe_key,
)
from schemas.water_tanks import CorroborationStatus, RiskSeverity, SignalType

_QUALITY_CATEGORIES = frozenset({"DIRTY_WATER", "CONTAMINATION"})
_SUPPLY_ALERT_TYPES = frozenset({"NO_SUPPLY", "LOW_LPCD", "SENSOR_STUCK"})


@dataclass(frozen=True)
class WardDailyWG01Snapshot:
    ward_no: int
    tank_id: str
    day: date
    hours_of_supply: int
    lpcd: float | None


@dataclass(frozen=True)
class TankShareRef:
    tank_id: str
    ward_no: int
    share_pct: float


@dataclass(frozen=True)
class WG01AlertRef:
    alert_id: int
    tank_id: str | None
    ward_no: int | None
    alert_type: str
    status: str
    raised_at: datetime


@dataclass(frozen=True)
class CorrelatedWarning:
    cluster: DetectedCluster
    signal_type: SignalType
    severity: RiskSeverity
    tank_id: str | None
    corroboration_status: CorroborationStatus
    wg01_supply_hours_avg: float | None
    wg01_lpcd_avg: float | None
    linked_wg01_alert_id: int | None
    explanation: str
    dedupe_key: str


def resolve_primary_tank_id(
    ward_no: int,
    explicit_tank_id: str | None,
    tank_shares: list[TankShareRef],
) -> str | None:
    if explicit_tank_id:
        return explicit_tank_id
    matches = [s for s in tank_shares if s.ward_no == ward_no]
    if not matches:
        return None
    matches.sort(key=lambda s: (-s.share_pct, s.tank_id))
    return matches[0].tank_id


def correlate_cluster_with_wg01(
    cluster: DetectedCluster,
    ward_daily: list[WardDailyWG01Snapshot],
    tank_shares: list[TankShareRef],
    open_wg01_alerts: list[WG01AlertRef],
    lpcd_norm: float = 135.0,
    lpcd_alert_low: float = 55.0,
    hours_low_threshold: float = 4.0,
    tz: ZoneInfo = IST,
) -> CorrelatedWarning:
    """Correlate a WG-03 complaint cluster against WG-01 tank/ward indicators (pure)."""
    start_d = ist_date_of(cluster.window_start, tz)
    end_d = ist_date_of(cluster.window_end, tz)

    primary_tank = resolve_primary_tank_id(cluster.ward_no, cluster.tank_id, tank_shares)
    ward_tanks = {s.tank_id for s in tank_shares if s.ward_no == cluster.ward_no}
    if primary_tank:
        ward_tanks.add(primary_tank)

    matching_daily = [
        d for d in ward_daily if d.ward_no == cluster.ward_no and start_d <= d.day <= end_d
    ]
    hours_avg = (
        round(sum(d.hours_of_supply for d in matching_daily) / len(matching_daily), 2)
        if matching_daily
        else None
    )
    lpcds = [d.lpcd for d in matching_daily if d.lpcd is not None]
    lpcd_avg = round(sum(lpcds) / len(lpcds), 1) if lpcds else None

    matching_alerts = [
        a
        for a in open_wg01_alerts
        if a.status in ("OPEN", "ACK")
        and a.alert_type in _SUPPLY_ALERT_TYPES
        and (
            a.ward_no == cluster.ward_no
            or (a.ward_no is None and a.tank_id is not None and a.tank_id in ward_tanks)
        )
    ]
    matching_alerts.sort(key=lambda a: -a.alert_id)
    linked_alert_id = matching_alerts[0].alert_id if matching_alerts else None
    has_supply_alert = any(a.alert_type in ("NO_SUPPLY", "LOW_LPCD") for a in matching_alerts)

    loc_desc = (
        f"locality '{cluster.locality_key}'" if cluster.locality_key else f"Ward {cluster.ward_no}"
    )
    sig_type: SignalType = cluster.signal_type
    severity: RiskSeverity = cluster.severity

    # 1) Quality complaints cannot be detected by tank-top ultrasonic sensors
    if cluster.category_code in _QUALITY_CATEGORIES or cluster.health_risk:
        status: CorroborationStatus = "NOT_OBSERVABLE"
        extra = (
            f" WG-01 tank monitoring averages {lpcd_avg:.1f} LPCD ({hours_avg:.1f} h/day)."
            if lpcd_avg is not None and hours_avg is not None
            else ""
        )
        explanation = (
            f"{cluster.complaint_count} {cluster.category_code} complaints clustered in {loc_desc} "
            f"(Ward {cluster.ward_no}). Water quality/contamination is NOT_OBSERVABLE by WG-01 "
            f"ultrasonic tank-level sensors and requires immediate water-quality testing.{extra}"
        )
        return CorrelatedWarning(
            cluster=cluster,
            signal_type=sig_type,
            severity=severity,
            tank_id=primary_tank,
            corroboration_status=status,
            wg01_supply_hours_avg=hours_avg,
            wg01_lpcd_avg=lpcd_avg,
            linked_wg01_alert_id=linked_alert_id,
            explanation=explanation,
            dedupe_key=cluster.dedupe_key,
        )

    normal_supply = not has_supply_alert and lpcd_avg is not None and lpcd_avg >= lpcd_norm
    low_supply = (
        has_supply_alert
        or (lpcd_avg is not None and lpcd_avg < lpcd_alert_low)
        or (not normal_supply and hours_avg is not None and hours_avg <= hours_low_threshold)
    )

    if low_supply:
        status = "WG01_CORROBORATED"
        severity = escalate_severity(severity, 1)
        if sig_type not in ("RECURRENCE_AFTER_RESOLUTION", "REPEATED_WARD_SPIKE"):
            sig_type = "WG01_CORROBORATED"
        alert_note = (
            f" Open WG-01 alert #{linked_alert_id} matches." if linked_alert_id is not None else ""
        )
        metric_note = (
            f"avg {hours_avg:.1f} h/day, {lpcd_avg:.1f} LPCD"
            if hours_avg is not None and lpcd_avg is not None
            else "active WG-01 supply deficit alert"
        )
        explanation = (
            f"{cluster.complaint_count} {cluster.category_code} complaints in {loc_desc} "
            f"are corroborated by WG-01 tank data ({metric_note}).{alert_note}"
        )
    elif normal_supply:
        status = "WG01_UNCORROBORATED_GAP"
        if sig_type not in ("RECURRENCE_AFTER_RESOLUTION", "REPEATED_WARD_SPIKE"):
            sig_type = "WG01_UNCORROBORATED_GAP"
        explanation = (
            f"Hidden distribution/quality failure at tail end: {cluster.complaint_count} "
            f"{cluster.category_code} complaints repeated in {loc_desc} while WG-01 shows normal "
            f"reservoir outflow ({lpcd_avg:.1f} LPCD >= {lpcd_norm:g} norm, "
            f"{hours_avg or 0:.1f} h/day), "
            f"which ultrasonic tank-top sensors cannot observe at street level."
        )
    else:
        status = "INSUFFICIENT_DATA"
        metric_note = (
            f"WG-01 averages {hours_avg:.1f} h/day and {lpcd_avg:.1f} LPCD."
            if hours_avg is not None and lpcd_avg is not None
            else "No matching WG-01 daily records in this window."
        )
        explanation = (
            f"{cluster.complaint_count} {cluster.category_code} complaints clustered in {loc_desc} "
            f"(Ward {cluster.ward_no}). {metric_note}"
        )

    dedupe_key = make_wg03_dedupe_key(
        sig_type,
        cluster.ward_no,
        cluster.locality_key,
        cluster.category_code,
        start_d,
    )
    return CorrelatedWarning(
        cluster=cluster,
        signal_type=sig_type,
        severity=severity,
        tank_id=primary_tank,
        corroboration_status=status,
        wg01_supply_hours_avg=hours_avg,
        wg01_lpcd_avg=lpcd_avg,
        linked_wg01_alert_id=linked_alert_id,
        explanation=explanation,
        dedupe_key=dedupe_key,
    )


def correlate_all_clusters(
    clusters: list[DetectedCluster],
    ward_daily: list[WardDailyWG01Snapshot],
    tank_shares: list[TankShareRef],
    open_wg01_alerts: list[WG01AlertRef],
    lpcd_norm: float = 135.0,
    lpcd_alert_low: float = 55.0,
    hours_low_threshold: float = 4.0,
    tz: ZoneInfo = IST,
) -> list[CorrelatedWarning]:
    return [
        correlate_cluster_with_wg01(
            c,
            ward_daily=ward_daily,
            tank_shares=tank_shares,
            open_wg01_alerts=open_wg01_alerts,
            lpcd_norm=lpcd_norm,
            lpcd_alert_low=lpcd_alert_low,
            hours_low_threshold=hours_low_threshold,
            tz=tz,
        )
        for c in clusters
    ]
