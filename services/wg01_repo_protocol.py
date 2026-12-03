from __future__ import annotations

from datetime import date, datetime
from typing import Protocol

from core.config import BenchmarkDefaults
from schemas.water_tanks import (
    KpisResponse,
    TankSummarySchema,
    WardHourlySchema,
    WardSummarySchema,
)


class WG01Repository(Protocol):
    def get_benchmark_defaults(self) -> BenchmarkDefaults: ...
    def get_kpis(
        self, target_date: date | None, asof_mode: str, now_utc: datetime
    ) -> KpisResponse | None: ...
    def list_wards(self) -> list[WardSummarySchema]: ...
    def get_ward_hourly(self, ward_no: int, target_date: date) -> list[WardHourlySchema]: ...
    def list_tanks(self, asof_mode: str, now_utc: datetime) -> list[TankSummarySchema]: ...
