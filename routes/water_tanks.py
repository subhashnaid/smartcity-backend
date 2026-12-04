# routes/water_tanks.py — WG-01 Service-Level Supply & Tank/Ward Endpoints (/wg01)

from datetime import UTC, date, datetime

from fastapi import APIRouter, Depends, Query, Response

from auth.security import AuthenticatedUser, require_role
from core.config import Settings, get_settings
from db.session import get_wg01_repository
from schemas.water_tanks import WardHourlySchema, Wg01OverviewResponse
from services.wg01_repository import WG01Repository

wg01_router = APIRouter(tags=["Water Supply Service Level (WG-01)"])


@wg01_router.get("/overview", response_model=Wg01OverviewResponse)
def get_wg01_overview(
    response: Response,
    date_param: date | None = Query(default=None, alias="date"),
    _user: AuthenticatedUser = Depends(require_role("viewer")),
    repo: WG01Repository = Depends(get_wg01_repository),
    cfg: Settings = Depends(get_settings),
) -> Wg01OverviewResponse:
    """Unified WG-01 overview returning KPIs, tanks, and ward supply summaries in 1 call."""
    response.headers["Cache-Control"] = "max-age=30"
    now_utc = datetime.now(UTC)
    return Wg01OverviewResponse(
        kpis=repo.get_kpis(date_param, cfg.wg01_asof_mode, now_utc),
        tanks=repo.list_tanks(cfg.wg01_asof_mode, now_utc),
        wards=repo.list_wards(),
    )


@wg01_router.get("/wards/{ward_no}/hourly", response_model=list[WardHourlySchema])
def get_wg01_ward_hourly(
    response: Response,
    ward_no: int,
    date_param: date = Query(..., alias="date"),
    _user: AuthenticatedUser = Depends(require_role("viewer")),
    repo: WG01Repository = Depends(get_wg01_repository),
) -> list[WardHourlySchema]:
    response.headers["Cache-Control"] = "max-age=30"
    return repo.get_ward_hourly(ward_no, date_param)
