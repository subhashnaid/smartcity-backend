from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from services.wg01_calc import IST, ist_date_of
from core.config import DEFAULT_CATEGORIES, DEFAULT_WG03_THRESHOLDS, WG03Thresholds
from schemas.water_tanks import RiskSeverity, SignalType

_SEVERITY_ORDER: tuple[RiskSeverity, ...] = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
_SUFFIX_TOKENS = frozenset({"road", "rd", "street", "st", "lane", "ln", "colony"})
_PUNCT_RE = re.compile(r"[^a-z0-9\s]+")
_SPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class CategoryRule:
    category_code: str
    label: str
    issue_domain: str
    health_risk: bool
    severity_weight: float
    sla_hours: int
    default_department: str


@dataclass(frozen=True)
class ComplaintRecord:
    complaint_id: int
    reported_at: datetime
    ward_no: int
    locality: str | None
    locality_key: str | None
    category_code: str
    status: str
    latitude: float | None
    longitude: float | None
    resolved_at: datetime | None = None
    closed_at: datetime | None = None
    source: str = "manual"
    reopened_count: int = 0
    tank_id: str | None = None


@dataclass(frozen=True)
class DetectedCluster:
    ward_no: int
    locality_key: str | None
    category_code: str
    category_label: str
    signal_type: SignalType
    severity: RiskSeverity
    health_risk: bool
    is_emerging: bool
    has_recurrence: bool
    window_start: datetime
    window_end: datetime
    complaint_count: int
    distinct_days: int
    distinct_reporters_proxy: int
    last_3d_count: int
    prev_3d_count: int
    threshold_used: int
    risk_score: float
    centroid_lat: float | None
    centroid_lon: float | None
    tank_id: str | None
    dedupe_key: str
    complaint_ids: tuple[int, ...]


def default_category_rules() -> dict[str, CategoryRule]:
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
        for c in DEFAULT_CATEGORIES
    }


def normalize_locality_key(text: str | None) -> str | None:
    """Normalize free-text locality into a clusterable key without emptying short names."""
    if text is None:
        return None
    cleaned = _PUNCT_RE.sub(" ", text.lower().strip())
    tokens = [tok for tok in _SPACE_RE.split(cleaned.strip()) if tok]
    if not tokens:
        return None
    stripped = [tok for tok in tokens if tok not in _SUFFIX_TOKENS]
    chosen = stripped if stripped else tokens
    return " ".join(chosen)


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def escalate_severity(sev: RiskSeverity, steps: int = 1) -> RiskSeverity:
    idx = _SEVERITY_ORDER.index(sev)
    return _SEVERITY_ORDER[min(len(_SEVERITY_ORDER) - 1, idx + max(0, steps))]


def make_wg03_dedupe_key(
    signal_type: str,
    ward_no: int,
    locality_key: str | None,
    category_code: str,
    window_start_ist: date,
) -> str:
    loc = locality_key or "-"
    return f"{signal_type}:{ward_no}:{loc}:{category_code}:{window_start_ist.isoformat()}"


def _base_severity(
    risk_score: float, count: int, threshold: int, health_risk: bool
) -> RiskSeverity:
    if risk_score >= 12.0 or count >= math.ceil(threshold * 2.5):
        sev: RiskSeverity = "CRITICAL"
    elif risk_score >= 7.0 or count >= math.ceil(threshold * 1.5):
        sev = "HIGH"
    elif risk_score >= 4.0:
        sev = "MEDIUM"
    else:
        sev = "LOW"
    if health_risk and _SEVERITY_ORDER.index(sev) < _SEVERITY_ORDER.index("HIGH"):
        return "HIGH"
    return sev


def _cluster_indices_within_group(
    items: list[ComplaintRecord],
    radius_m: float,
) -> list[list[int]]:
    n = len(items)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    by_loc: dict[str, int] = {}
    for i, item in enumerate(items):
        loc = (
            item.locality_key
            if item.locality_key is not None
            else normalize_locality_key(item.locality)
        )
        if loc:
            if loc in by_loc:
                union(by_loc[loc], i)
            else:
                by_loc[loc] = i

    for i in range(n):
        ci = items[i]
        if ci.latitude is None or ci.longitude is None:
            continue
        for j in range(i + 1, n):
            cj = items[j]
            if cj.latitude is None or cj.longitude is None:
                continue
            if haversine_meters(ci.latitude, ci.longitude, cj.latitude, cj.longitude) <= radius_m:
                union(i, j)

    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    return list(groups.values())


def _canonical_locality_key(
    cluster_items: list[ComplaintRecord],
    lat_c: float | None,
    lon_c: float | None,
) -> str | None:
    counts: dict[str, int] = {}
    for it in cluster_items:
        k = it.locality_key if it.locality_key is not None else normalize_locality_key(it.locality)
        if k:
            counts[k] = counts.get(k, 0) + 1
    if counts:
        return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
    if lat_c is not None and lon_c is not None:
        return f"geo:{lat_c:.4f},{lon_c:.4f}"
    return None


def _matches_cluster(
    prior: ComplaintRecord,
    loc_key: str | None,
    lat_c: float | None,
    lon_c: float | None,
    radius_m: float,
) -> bool:
    p_loc = (
        prior.locality_key
        if prior.locality_key is not None
        else normalize_locality_key(prior.locality)
    )
    if loc_key and p_loc and loc_key == p_loc:
        return True
    if (
        lat_c is not None
        and lon_c is not None
        and prior.latitude is not None
        and prior.longitude is not None
        and haversine_meters(lat_c, lon_c, prior.latitude, prior.longitude) <= radius_m
    ):
        return True
    return loc_key is None and p_loc is None


def detect_complaint_warnings(
    complaints: list[ComplaintRecord],
    as_of: datetime,
    categories: dict[str, CategoryRule] | None = None,
    thresholds: WG03Thresholds = DEFAULT_WG03_THRESHOLDS,
    tz: ZoneInfo = IST,
) -> list[DetectedCluster]:
    """Pure detection engine for repeated clusters, recurrence after resolution, and ward spikes."""
    cat_map = categories or default_category_rules()
    end_ist = as_of.astimezone(tz)
    window_start = end_ist - timedelta(days=thresholds.repeat_window_days)
    window_start_date = window_start.date()
    recent_3d_cutoff = end_ist - timedelta(days=3)
    prev_3d_cutoff = end_ist - timedelta(days=6)
    recurrence_horizon = timedelta(days=thresholds.recurrence_window_days)
    baseline_start = window_start - timedelta(days=2 * thresholds.repeat_window_days)

    in_window = [c for c in complaints if window_start <= c.reported_at.astimezone(tz) <= end_ist]

    by_ward_cat: dict[tuple[int, str], list[ComplaintRecord]] = {}
    history_by_ward_cat: dict[tuple[int, str], list[ComplaintRecord]] = {}
    for c in complaints:
        history_by_ward_cat.setdefault((c.ward_no, c.category_code), []).append(c)
    for c in in_window:
        by_ward_cat.setdefault((c.ward_no, c.category_code), []).append(c)

    detected: list[DetectedCluster] = []

    for (ward_no, cat_code), items in sorted(by_ward_cat.items()):
        cat = cat_map.get(
            cat_code,
            CategoryRule(cat_code, cat_code, "QUANTITY", False, 1.0, 24, "Water Supply Operations"),
        )
        threshold = (
            thresholds.repeat_min_count_health
            if cat.health_risk
            else thresholds.repeat_min_count_general
        )
        subclusters = _cluster_indices_within_group(items, thresholds.cluster_radius_m)
        hist_pool = history_by_ward_cat.get((ward_no, cat_code), [])

        for idxs in subclusters:
            sub = [items[i] for i in idxs]
            coords = [
                (c.latitude, c.longitude)
                for c in sub
                if c.latitude is not None and c.longitude is not None
            ]
            lat_c = sum(p[0] for p in coords) / len(coords) if coords else None
            lon_c = sum(p[1] for p in coords) / len(coords) if coords else None
            loc_key = _canonical_locality_key(sub, lat_c, lon_c)

            # Recurrence after resolution: any prior RESOLVED/CLOSED complaint in matching cluster
            # followed within recurrence_window_days by new complaint(s)
            resolved_events = [
                p
                for p in hist_pool
                if p.status in ("RESOLVED", "CLOSED")
                and _matches_cluster(p, loc_key, lat_c, lon_c, thresholds.cluster_radius_m)
            ]
            has_recurrence = False
            sub_ids = {c.complaint_id for c in sub}
            for new_c in sub:
                new_ts = new_c.reported_at.astimezone(tz)
                for res_c in resolved_events:
                    if res_c.complaint_id == new_c.complaint_id and res_c.reopened_count == 0:
                        continue
                    ref_res_ts = (
                        res_c.resolved_at or res_c.closed_at or res_c.reported_at
                    ).astimezone(tz)
                    if ref_res_ts <= new_ts and (new_ts - ref_res_ts) <= recurrence_horizon:
                        has_recurrence = True
                        break
                if has_recurrence:
                    break
            # Also honor reopened complaints directly inside the cluster window
            if not has_recurrence and any(c.reopened_count > 0 for c in sub):
                has_recurrence = True

            # Threshold gate: regular repeat threshold OR recurrence-after-resolution
            if len(sub) < threshold and not has_recurrence:
                continue

            decay_half = max(1.0, thresholds.repeat_window_days / 2.0)
            weighted = 0.0
            for c in sub:
                age_days = max(
                    0.0, (end_ist - c.reported_at.astimezone(tz)).total_seconds() / 86400.0
                )
                weighted += max(0.25, math.exp(-age_days / decay_half))

            risk_score = round(
                weighted * cat.severity_weight * (1.25 if has_recurrence else 1.0), 2
            )
            sev = _base_severity(risk_score, len(sub), threshold, cat.health_risk)
            if has_recurrence:
                sev = escalate_severity(sev, 1)

            if has_recurrence:
                sig_type: SignalType = "RECURRENCE_AFTER_RESOLUTION"
            elif cat.health_risk:
                sig_type = "QUALITY_CLUSTER"
            elif cat_code == "LOW_PRESSURE":
                sig_type = "CHRONIC_LOW_PRESSURE"
            else:
                sig_type = "LOCALITY_CLUSTER"

            last_3d = sum(1 for c in sub if c.reported_at.astimezone(tz) >= recent_3d_cutoff)
            prev_3d = sum(
                1 for c in sub if prev_3d_cutoff <= c.reported_at.astimezone(tz) < recent_3d_cutoff
            )
            distinct_days = len({ist_date_of(c.reported_at, tz) for c in sub})
            proxy_keys = {
                (
                    c.source,
                    round(c.latitude, 3) if c.latitude is not None else None,
                    round(c.longitude, 3) if c.longitude is not None else None,
                    ist_date_of(c.reported_at, tz),
                )
                for c in sub
            }
            tank_counts: dict[str, int] = {}
            for c in sub:
                if c.tank_id:
                    tank_counts[c.tank_id] = tank_counts.get(c.tank_id, 0) + 1
            best_tank = (
                sorted(tank_counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
                if tank_counts
                else None
            )

            detected.append(
                DetectedCluster(
                    ward_no=ward_no,
                    locality_key=loc_key,
                    category_code=cat_code,
                    category_label=cat.label,
                    signal_type=sig_type,
                    severity=sev,
                    health_risk=cat.health_risk,
                    is_emerging=last_3d > prev_3d,
                    has_recurrence=has_recurrence,
                    window_start=window_start,
                    window_end=end_ist,
                    complaint_count=len(sub),
                    distinct_days=distinct_days,
                    distinct_reporters_proxy=max(1, len(proxy_keys)),
                    last_3d_count=last_3d,
                    prev_3d_count=prev_3d,
                    threshold_used=threshold,
                    risk_score=risk_score,
                    centroid_lat=round(lat_c, 6) if lat_c is not None else None,
                    centroid_lon=round(lon_c, 6) if lon_c is not None else None,
                    tank_id=best_tank,
                    dedupe_key=make_wg03_dedupe_key(
                        sig_type, ward_no, loc_key, cat_code, window_start_date
                    ),
                    complaint_ids=tuple(sorted(sub_ids)),
                )
            )

    # Ward-level spike detection vs trailing 2x baseline window
    ward_cur: dict[int, list[ComplaintRecord]] = {}
    ward_base: dict[int, int] = {}
    for c in complaints:
        ts_i = c.reported_at.astimezone(tz)
        if window_start <= ts_i <= end_ist:
            ward_cur.setdefault(c.ward_no, []).append(c)
        elif baseline_start <= ts_i < window_start:
            ward_base[c.ward_no] = ward_base.get(c.ward_no, 0) + 1

    for ward_no, cur_items in sorted(ward_cur.items()):
        cur_count = len(cur_items)
        if cur_count < thresholds.repeat_min_count_general:
            continue
        baseline_avg = ward_base.get(ward_no, 0) / 2.0
        is_spike = (
            baseline_avg > 0 and (cur_count / baseline_avg) >= thresholds.spike_ratio_vs_baseline
        ) or (
            baseline_avg == 0 and cur_count >= math.ceil(thresholds.repeat_min_count_general * 1.5)
        )
        if not is_spike:
            continue

        # Dominant category for FK integrity in wg_complaint_risk_alerts
        cat_counts: dict[str, int] = {}
        for c in cur_items:
            cat_counts[c.category_code] = cat_counts.get(c.category_code, 0) + 1
        dom_cat_code = sorted(cat_counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        dom_cat = cat_map.get(
            dom_cat_code,
            CategoryRule(
                dom_cat_code, dom_cat_code, "QUANTITY", False, 1.0, 24, "Water Supply Operations"
            ),
        )
        has_health = any(cat_map.get(c.category_code, dom_cat).health_risk for c in cur_items)
        last_3d = sum(1 for c in cur_items if c.reported_at.astimezone(tz) >= recent_3d_cutoff)
        prev_3d = sum(
            1
            for c in cur_items
            if prev_3d_cutoff <= c.reported_at.astimezone(tz) < recent_3d_cutoff
        )
        coords = [
            (c.latitude, c.longitude)
            for c in cur_items
            if c.latitude is not None and c.longitude is not None
        ]
        lat_c = sum(p[0] for p in coords) / len(coords) if coords else None
        lon_c = sum(p[1] for p in coords) / len(coords) if coords else None
        ratio = round(cur_count / baseline_avg, 2) if baseline_avg > 0 else float(cur_count)
        score = round(cur_count * dom_cat.severity_weight * min(3.0, max(1.0, ratio / 2.0)), 2)
        sev = _base_severity(score, cur_count, thresholds.repeat_min_count_general, has_health)

        detected.append(
            DetectedCluster(
                ward_no=ward_no,
                locality_key=None,
                category_code=dom_cat_code,
                category_label=dom_cat.label,
                signal_type="REPEATED_WARD_SPIKE",
                severity=sev,
                health_risk=has_health,
                is_emerging=last_3d > prev_3d,
                has_recurrence=any(c.reopened_count > 0 for c in cur_items),
                window_start=window_start,
                window_end=end_ist,
                complaint_count=cur_count,
                distinct_days=len({ist_date_of(c.reported_at, tz) for c in cur_items}),
                distinct_reporters_proxy=cur_count,
                last_3d_count=last_3d,
                prev_3d_count=prev_3d,
                threshold_used=thresholds.repeat_min_count_general,
                risk_score=score,
                centroid_lat=round(lat_c, 6) if lat_c is not None else None,
                centroid_lon=round(lon_c, 6) if lon_c is not None else None,
                tank_id=None,
                dedupe_key=make_wg03_dedupe_key(
                    "REPEATED_WARD_SPIKE", ward_no, None, dom_cat_code, window_start_date
                ),
                complaint_ids=tuple(sorted(c.complaint_id for c in cur_items)),
            )
        )

    detected.sort(key=lambda d: (-d.risk_score, -d.complaint_count, d.ward_no, d.category_code))
    return detected
