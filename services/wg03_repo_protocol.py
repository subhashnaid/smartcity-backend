from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal, Protocol

from core.config import WG03Thresholds
from services.wg03_correlation import (
    CorrelatedWarning,
    TankShareRef,
    WardDailyWG01Snapshot,
    WG01AlertRef,
)
from services.wg03_detection import CategoryRule, ComplaintRecord
from schemas.water_tanks import (
    ComplaintActionSchema,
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


@dataclass(frozen=True)
class EvaluationInputs:
    as_of: datetime
    complaints: list[ComplaintRecord]
    categories: dict[str, CategoryRule]
    ward_names: dict[int, str]
    ward_daily: list[WardDailyWG01Snapshot]
    tank_shares: list[TankShareRef]
    open_wg01_alerts: list[WG01AlertRef]
    thresholds: WG03Thresholds
    lpcd_norm: float
    lpcd_alert_low: float


class WG03Repository(Protocol):
    def list_categories(self) -> list[ComplaintCategorySchema]: ...

    def resolve_ward_no(
        self, ward_no: int | None, latitude: float | None, longitude: float | None
    ) -> int | None: ...

    def get_ward_names(self) -> dict[int, str]: ...

    def create_complaint(
        self,
        req: ComplaintCreateRequest,
        ward_no: int,
        actor: str,
        now_utc: datetime,
    ) -> tuple[ComplaintSchema, bool]: ...

    def patch_complaint(
        self,
        complaint_id: int,
        req: ComplaintPatchRequest,
        actor: str,
        now_utc: datetime,
    ) -> ComplaintSchema | None: ...

    def list_complaints(
        self,
        ward_no: int | None,
        category_code: str | None,
        status: str | None,
        locality: str | None,
        from_date: date | None,
        to_date: date | None,
        limit: int,
        offset: int,
    ) -> ComplaintsPageResponse: ...

    def list_complaint_actions(self, complaint_id: int) -> list[ComplaintActionSchema]: ...

    def get_kpis(
        self, asof_mode: str, now_utc: datetime, target_as_of: datetime | None = None
    ) -> Wg03KpisResponse: ...

    def get_trends(
        self,
        granularity: Literal["day", "week", "month"],
        ward_no: int | None,
        category_code: str | None,
        from_date: date | None,
        to_date: date | None,
    ) -> list[TrendBucketSchema]: ...

    def list_alerts(
        self,
        status: str | None,
        severity: str | None,
        ward_no: int | None,
        signal_type: str | None,
        limit: int,
        cursor: str | None,
    ) -> RiskAlertsPageResponse: ...

    def ack_alert(
        self, risk_alert_id: int, actor: str, now_utc: datetime
    ) -> RiskAlertSchema | None: ...

    def resolve_alert(
        self, risk_alert_id: int, actor: str, now_utc: datetime
    ) -> RiskAlertSchema | None: ...

    def resolve_as_of(
        self, asof_mode: str, now_utc: datetime, target_as_of: datetime | None = None
    ) -> datetime: ...

    def load_evaluation_inputs(self, as_of: datetime) -> EvaluationInputs: ...

    def persist_evaluation_results(
        self,
        warnings: list[CorrelatedWarning],
        evaluated_at: datetime,
    ) -> EvaluateResponse: ...

    def get_ward_correlation(
        self,
        ward_no: int,
        days: int,
        asof_mode: str,
        now_utc: datetime,
        target_as_of: datetime | None = None,
    ) -> WardCorrelationResponse | None: ...

    def compute_hotspots(
        self,
        asof_mode: str,
        now_utc: datetime,
        ward_no: int | None = None,
        target_as_of: datetime | None = None,
    ) -> list[HotspotSchema]: ...
