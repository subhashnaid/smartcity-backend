from __future__ import annotations

import csv
import io
from collections.abc import Sequence
from datetime import UTC, datetime
from email.parser import BytesParser
from email.policy import default as email_default
from typing import Any

from services.wg01_calc import IST
from services.wg03_correlation import CorrelatedWarning, correlate_all_clusters
from services.wg03_detection import detect_complaint_warnings
from services.wg03_repo_protocol import WG03Repository
from schemas.water_tanks import (
    BatchComplaintItemResult,
    BatchComplaintsResponse,
    ComplaintCreateRequest,
    EvaluateResponse,
    HotspotSchema,
)


def _as_float(raw: str | None) -> float | None:
    if raw is None or not raw.strip():
        return None
    return float(raw.strip())


def _as_int(raw: str | None) -> int | None:
    if raw is None or not raw.strip():
        return None
    return int(raw.strip())


def parse_csv_complaint_rows(csv_text: str) -> list[dict[str, Any]]:
    reader = csv.DictReader(io.StringIO(csv_text))
    rows: list[dict[str, Any]] = []
    for raw in reader:
        cleaned = {
            str(k).strip(): (v.strip() if isinstance(v, str) else v) for k, v in raw.items() if k
        }
        rows.append(cleaned)
    return rows


def extract_multipart_csv(content_type: str, body_bytes: bytes) -> str:
    """Parse multipart/form-data CSV payload using Python stdlib without python-multipart."""
    raw_msg = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body_bytes
    msg = BytesParser(policy=email_default).parsebytes(raw_msg)
    for part in msg.iter_parts():
        payload = part.get_payload(decode=True)
        if isinstance(payload, (bytes, bytearray)) and payload:
            return payload.decode("utf-8-sig")
    return ""


def _build_create_req(raw: dict[str, Any]) -> ComplaintCreateRequest:
    reported_raw = raw.get("reported_at")
    if isinstance(reported_raw, str):
        ts = datetime.fromisoformat(reported_raw.replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=IST)
    elif isinstance(reported_raw, datetime):
        ts = reported_raw if reported_raw.tzinfo else reported_raw.replace(tzinfo=IST)
    else:
        raise ValueError("reported_at is required")

    return ComplaintCreateRequest(
        external_ref=(raw.get("external_ref") or None),
        reported_at=ts,
        ward_no=_as_int(str(raw["ward_no"])) if raw.get("ward_no") not in (None, "") else None,
        locality=(raw.get("locality") or None),
        category_code=str(raw.get("category_code") or "").strip().upper(),
        description=(raw.get("description") or None),
        latitude=_as_float(str(raw["latitude"])) if raw.get("latitude") not in (None, "") else None,
        longitude=(
            _as_float(str(raw["longitude"])) if raw.get("longitude") not in (None, "") else None
        ),
        department=(raw.get("department") or None),
        assigned_officer_id=(raw.get("assigned_officer_id") or None),
        assigned_officer_name=(raw.get("assigned_officer_name") or None),
        tank_id=(raw.get("tank_id") or None),
        source=str(raw.get("source") or "batch"),
    )


def ingest_complaint_batch(
    repo: WG03Repository,
    raw_items: Sequence[ComplaintCreateRequest | dict[str, Any]],
    actor: str,
    now_utc: datetime | None = None,
) -> BatchComplaintsResponse:
    ts_now = now_utc or datetime.now(UTC)
    valid_cats = {c.category_code for c in repo.list_categories()}
    results: list[BatchComplaintItemResult] = []
    created_count = 0
    duplicate_count = 0
    rejected_count = 0

    for idx, item in enumerate(raw_items):
        ext_ref: str | None = (
            item.external_ref
            if isinstance(item, ComplaintCreateRequest)
            else item.get("external_ref")
        )
        try:
            req = item if isinstance(item, ComplaintCreateRequest) else _build_create_req(item)
            cat_code = req.category_code.strip().upper()
            if cat_code not in valid_cats:
                rejected_count += 1
                results.append(
                    BatchComplaintItemResult(
                        row_index=idx,
                        external_ref=req.external_ref,
                        outcome="rejected",
                        reason=f"Unknown category_code: {req.category_code}",
                    )
                )
                continue
            req = req.model_copy(update={"category_code": cat_code})
            ward_no = repo.resolve_ward_no(req.ward_no, req.latitude, req.longitude)
            if ward_no is None:
                rejected_count += 1
                results.append(
                    BatchComplaintItemResult(
                        row_index=idx,
                        external_ref=req.external_ref,
                        outcome="rejected",
                        reason="Could not resolve ward_no directly or from coordinates",
                    )
                )
                continue
            saved, is_created = repo.create_complaint(req, ward_no, actor, ts_now)
            if is_created:
                created_count += 1
                results.append(
                    BatchComplaintItemResult(
                        row_index=idx,
                        external_ref=saved.external_ref,
                        outcome="created",
                        complaint_id=saved.complaint_id,
                        ward_no=saved.ward_no,
                    )
                )
            else:
                duplicate_count += 1
                results.append(
                    BatchComplaintItemResult(
                        row_index=idx,
                        external_ref=saved.external_ref,
                        outcome="duplicate",
                        complaint_id=saved.complaint_id,
                        ward_no=saved.ward_no,
                        reason="Duplicate external_ref",
                    )
                )
        except Exception as exc:
            rejected_count += 1
            results.append(
                BatchComplaintItemResult(
                    row_index=idx,
                    external_ref=ext_ref,
                    outcome="rejected",
                    reason=str(exc),
                )
            )

    return BatchComplaintsResponse(
        created_count=created_count,
        duplicate_count=duplicate_count,
        rejected_count=rejected_count,
        results=results,
    )


def build_hotspot_schemas(
    warnings: list[CorrelatedWarning],
    ward_names: dict[int, str],
) -> list[HotspotSchema]:
    return [
        HotspotSchema(
            ward_no=w.cluster.ward_no,
            ward_name=ward_names.get(w.cluster.ward_no),
            locality_key=w.cluster.locality_key,
            category_code=w.cluster.category_code,
            category_label=w.cluster.category_label,
            signal_type=w.signal_type,
            severity=w.severity,
            health_risk=w.cluster.health_risk,
            is_emerging=w.cluster.is_emerging,
            has_recurrence=w.cluster.has_recurrence,
            complaint_count=w.cluster.complaint_count,
            distinct_days=w.cluster.distinct_days,
            last_3d_count=w.cluster.last_3d_count,
            prev_3d_count=w.cluster.prev_3d_count,
            risk_score=w.cluster.risk_score,
            centroid_lat=w.cluster.centroid_lat,
            centroid_lon=w.cluster.centroid_lon,
            tank_id=w.tank_id,
            corroboration_status=w.corroboration_status,
            wg01_supply_hours_avg=w.wg01_supply_hours_avg,
            wg01_lpcd_avg=w.wg01_lpcd_avg,
            linked_wg01_alert_id=w.linked_wg01_alert_id,
            explanation=w.explanation,
            window_start=w.cluster.window_start,
            window_end=w.cluster.window_end,
        )
        for w in warnings
    ]


def evaluate_wg03(
    repo: WG03Repository,
    asof_mode: str,
    now_utc: datetime | None = None,
    target_as_of: datetime | None = None,
) -> EvaluateResponse:
    ts_now = now_utc or datetime.now(UTC)
    eval_as_of = repo.resolve_as_of(asof_mode, ts_now, target_as_of)
    inputs = repo.load_evaluation_inputs(eval_as_of)
    clusters = detect_complaint_warnings(
        complaints=inputs.complaints,
        as_of=inputs.as_of,
        categories=inputs.categories,
        thresholds=inputs.thresholds,
        tz=IST,
    )
    warnings = correlate_all_clusters(
        clusters=clusters,
        ward_daily=inputs.ward_daily,
        tank_shares=inputs.tank_shares,
        open_wg01_alerts=inputs.open_wg01_alerts,
        lpcd_norm=inputs.lpcd_norm,
        lpcd_alert_low=inputs.lpcd_alert_low,
        tz=IST,
    )
    return repo.persist_evaluation_results(
        warnings=warnings,
        evaluated_at=ts_now,
    )
