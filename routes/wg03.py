from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from auth.security import AuthenticatedUser, require_role
from core.config import Settings, get_settings
from db.session import get_wg03_repository
from services.wg03_repo_protocol import WG03Repository
from schemas.water_tanks import (
    BatchComplaintsResponse,
    ComplaintActionSchema,
    ComplaintBatchRequest,
    ComplaintCategorySchema,
    ComplaintCreateRequest,
    ComplaintPatchRequest,
    ComplaintSchema,
    ComplaintsPageResponse,
    EvaluateResponse,
    HotspotSchema,
    RiskAlertSchema,
    RiskAlertsPageResponse,
    TrendBucketSchema,
    WardCorrelationResponse,
    Wg03KpisResponse,
)
from services.wg03_service import (
    evaluate_wg03,
    extract_multipart_csv,
    ingest_complaint_batch,
    parse_csv_complaint_rows,
)

router = APIRouter(tags=["WG-03 Complaints & Warning Signs"])


@router.get("/categories", response_model=list[ComplaintCategorySchema])
def list_complaint_categories(
    response: Response,
    _user: AuthenticatedUser = Depends(require_role("viewer")),
    repo: WG03Repository = Depends(get_wg03_repository),
) -> list[ComplaintCategorySchema]:
    response.headers["Cache-Control"] = "max-age=60"
    return repo.list_categories()


@router.post(
    "/complaints",
    response_model=ComplaintSchema,
    status_code=status.HTTP_201_CREATED,
)
def create_complaint(
    body: ComplaintCreateRequest,
    user: AuthenticatedUser = Depends(require_role("operator")),
    repo: WG03Repository = Depends(get_wg03_repository),
) -> ComplaintSchema:
    cat_code = body.category_code.strip().upper()
    valid_cats = {c.category_code for c in repo.list_categories()}
    if cat_code not in valid_cats:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "invalid_category",
                "message": f"Unknown category_code: {body.category_code}",
            },
        )
    resolved_ward = repo.resolve_ward_no(body.ward_no, body.latitude, body.longitude)
    if resolved_ward is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "unresolved_ward",
                "message": "Provide a valid ward_no or coordinates inside a known ward boundary.",
            },
        )
    req = body.model_copy(update={"category_code": cat_code})
    saved, _ = repo.create_complaint(req, resolved_ward, user.subject, datetime.now(UTC))
    return saved


@router.post("/complaints/batch", response_model=BatchComplaintsResponse)
async def create_complaints_batch(
    request: Request,
    user: AuthenticatedUser = Depends(require_role("operator")),
    repo: WG03Repository = Depends(get_wg03_repository),
) -> BatchComplaintsResponse:
    ctype = (request.headers.get("content-type") or "").lower()
    raw_bytes = await request.body()
    if not raw_bytes:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "empty_body", "message": "Request body is empty"},
        )

    raw_items: list[ComplaintCreateRequest] | list[dict[str, Any]]
    if "text/csv" in ctype or "text/plain" in ctype:
        raw_items = parse_csv_complaint_rows(raw_bytes.decode("utf-8-sig"))
    elif "multipart/form-data" in ctype:
        csv_text = extract_multipart_csv(request.headers.get("content-type") or "", raw_bytes)
        if not csv_text:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={"code": "invalid_csv", "message": "No CSV part found in multipart body"},
            )
        raw_items = parse_csv_complaint_rows(csv_text)
    else:
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={"code": "invalid_json", "message": f"Invalid JSON payload: {exc}"},
            ) from exc
        if isinstance(payload, list):
            raw_items = [ComplaintCreateRequest.model_validate(item) for item in payload]
        else:
            batch_req = ComplaintBatchRequest.model_validate(payload)
            raw_items = batch_req.complaints

    if len(raw_items) > 1000:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "batch_too_large", "message": "Max 1000 complaints per batch"},
        )
    return ingest_complaint_batch(repo, raw_items, user.subject, datetime.now(UTC))


@router.patch("/complaints/{complaint_id}", response_model=ComplaintSchema)
def update_complaint(
    complaint_id: int,
    body: ComplaintPatchRequest,
    user: AuthenticatedUser = Depends(require_role("operator")),
    repo: WG03Repository = Depends(get_wg03_repository),
) -> ComplaintSchema:
    updated = repo.patch_complaint(complaint_id, body, user.subject, datetime.now(UTC))
    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": f"Complaint {complaint_id} not found"},
        )
    return updated


@router.get("/complaints", response_model=ComplaintsPageResponse)
def list_complaints(
    response: Response,
    ward_no: int | None = Query(default=None, ge=1),
    category: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    locality: str | None = Query(default=None),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _user: AuthenticatedUser = Depends(require_role("viewer")),
    repo: WG03Repository = Depends(get_wg03_repository),
) -> ComplaintsPageResponse:
    if from_date and to_date and from_date > to_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "invalid_range", "message": "'from' must be <= 'to'"},
        )
    response.headers["Cache-Control"] = "max-age=15"
    return repo.list_complaints(
        ward_no=ward_no,
        category_code=category,
        status=status_filter,
        locality=locality,
        from_date=from_date,
        to_date=to_date,
        limit=limit,
        offset=offset,
    )


@router.get("/complaints/{complaint_id}/actions", response_model=list[ComplaintActionSchema])
def list_complaint_actions(
    complaint_id: int,
    _user: AuthenticatedUser = Depends(require_role("viewer")),
    repo: WG03Repository = Depends(get_wg03_repository),
) -> list[ComplaintActionSchema]:
    return repo.list_complaint_actions(complaint_id)


@router.get("/kpis", response_model=Wg03KpisResponse)
def get_wg03_kpis(
    response: Response,
    as_of: datetime | None = Query(default=None),
    _user: AuthenticatedUser = Depends(require_role("viewer")),
    repo: WG03Repository = Depends(get_wg03_repository),
    settings: Settings = Depends(get_settings),
) -> Wg03KpisResponse:
    response.headers["Cache-Control"] = "max-age=30"
    return repo.get_kpis(settings.wg01_asof_mode, datetime.now(UTC), target_as_of=as_of)


@router.get("/trends", response_model=list[TrendBucketSchema])
def get_complaint_trends(
    response: Response,
    granularity: Literal["day", "week", "month"] = Query(default="day"),
    ward_no: int | None = Query(default=None, ge=1),
    category: str | None = Query(default=None),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
    _user: AuthenticatedUser = Depends(require_role("viewer")),
    repo: WG03Repository = Depends(get_wg03_repository),
) -> list[TrendBucketSchema]:
    if from_date and to_date and from_date > to_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "invalid_range", "message": "'from' must be <= 'to'"},
        )
    response.headers["Cache-Control"] = "max-age=30"
    return repo.get_trends(
        granularity=granularity,
        ward_no=ward_no,
        category_code=category,
        from_date=from_date,
        to_date=to_date,
    )


@router.get("/hotspots", response_model=list[HotspotSchema])
def get_complaint_hotspots(
    response: Response,
    ward_no: int | None = Query(default=None, ge=1),
    as_of: datetime | None = Query(default=None),
    _user: AuthenticatedUser = Depends(require_role("viewer")),
    repo: WG03Repository = Depends(get_wg03_repository),
    settings: Settings = Depends(get_settings),
) -> list[HotspotSchema]:
    response.headers["Cache-Control"] = "max-age=30"
    return repo.compute_hotspots(
        asof_mode=settings.wg01_asof_mode,
        now_utc=datetime.now(UTC),
        ward_no=ward_no,
        target_as_of=as_of,
    )


@router.get("/correlation/{ward_no}", response_model=WardCorrelationResponse)
def get_ward_correlation(
    response: Response,
    ward_no: int,
    days: int = Query(default=14, ge=1, le=90),
    as_of: datetime | None = Query(default=None),
    _user: AuthenticatedUser = Depends(require_role("viewer")),
    repo: WG03Repository = Depends(get_wg03_repository),
    settings: Settings = Depends(get_settings),
) -> WardCorrelationResponse:
    res = repo.get_ward_correlation(
        ward_no=ward_no,
        days=days,
        asof_mode=settings.wg01_asof_mode,
        now_utc=datetime.now(UTC),
        target_as_of=as_of,
    )
    if res is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": f"Ward {ward_no} not found"},
        )
    response.headers["Cache-Control"] = "max-age=30"
    return res


@router.get("/alerts", response_model=RiskAlertsPageResponse)
def list_risk_alerts(
    response: Response,
    status_filter: str | None = Query(default=None, alias="status"),
    severity: str | None = Query(default=None),
    ward_no: int | None = Query(default=None, ge=1),
    signal_type: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None),
    _user: AuthenticatedUser = Depends(require_role("viewer")),
    repo: WG03Repository = Depends(get_wg03_repository),
) -> RiskAlertsPageResponse:
    response.headers["Cache-Control"] = "max-age=15"
    return repo.list_alerts(
        status=status_filter or None,
        severity=severity,
        ward_no=ward_no,
        signal_type=signal_type,
        limit=limit,
        cursor=cursor,
    )


@router.post("/alerts/{risk_alert_id}/ack", response_model=RiskAlertSchema)
def ack_risk_alert(
    risk_alert_id: int,
    user: AuthenticatedUser = Depends(require_role("operator")),
    repo: WG03Repository = Depends(get_wg03_repository),
) -> RiskAlertSchema:
    updated = repo.ack_alert(risk_alert_id, user.subject, datetime.now(UTC))
    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": f"Risk alert {risk_alert_id} not found"},
        )
    return updated


@router.post("/alerts/{risk_alert_id}/resolve", response_model=RiskAlertSchema)
def resolve_risk_alert(
    risk_alert_id: int,
    user: AuthenticatedUser = Depends(require_role("operator")),
    repo: WG03Repository = Depends(get_wg03_repository),
) -> RiskAlertSchema:
    updated = repo.resolve_alert(risk_alert_id, user.subject, datetime.now(UTC))
    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": f"Risk alert {risk_alert_id} not found"},
        )
    return updated


@router.post("/evaluate", response_model=EvaluateResponse)
def run_evaluation(
    as_of: datetime | None = Query(default=None),
    _user: AuthenticatedUser = Depends(require_role("admin")),
    repo: WG03Repository = Depends(get_wg03_repository),
    settings: Settings = Depends(get_settings),
) -> EvaluateResponse:
    return evaluate_wg03(
        repo=repo,
        asof_mode=settings.wg01_asof_mode,
        now_utc=datetime.now(UTC),
        target_as_of=as_of,
    )
