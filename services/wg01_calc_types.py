from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal

DataQuality = Literal["OK", "MISSING", "OUT_OF_RANGE", "STUCK", "INTERPOLATED"]
Confidence = Literal["HIGH", "LOW", "NONE"]
IndicatorClassification = Literal[
    "MEASURED",
    "CALCULATED",
    "ESTIMATED",
    "PREDICTED",
    "NOT_AVAILABLE",
]


@dataclass(frozen=True)
class TankSpec:
    tank_id: str
    capacity_kl: float
    max_water_depth_m: float
    tank_cross_section_m2: float
    sensor_mount_height_m: float
    device_id: str = ""
    sensor_blind_zone_cm: float = 25.0
    sensor_max_range_cm: float = 450.0
    known_fill_hours: frozenset[int] = frozenset()
    known_supply_hours: frozenset[int] = frozenset()


@dataclass(frozen=True)
class RawReading:
    ts: datetime
    distance_cm: float | None
    quality_flag: str = "OK"


@dataclass(frozen=True)
class DerivedTankHour:
    tank_id: str
    ts: datetime
    level_m: float | None
    volume_kl: float | None
    fill_pct: float | None
    net_change_kl: float | None
    est_outflow_kl: float | None
    est_inflow_kl: float | None
    is_supplying: bool | None
    supply_minutes: int | None
    data_quality: DataQuality
    confidence: Confidence
    concurrent_fill_overlap: bool = False
    geometry_valid: bool = True


@dataclass(frozen=True)
class DerivedWardHour:
    ward_no: int
    tank_id: str
    ts: datetime
    supplied_kl: float | None
    is_supplying: bool | None
    confidence: Confidence
    population_served: int
    classification: IndicatorClassification = "ESTIMATED"


@dataclass(frozen=True)
class DerivedWardDaily:
    ward_no: int
    tank_id: str
    date: date
    population_served: int
    hours_of_supply: int
    supplied_kl: float
    low_conf_hours: int
    data_completeness_pct: float
    lpcd: float | None
    meets_lpcd_benchmark: bool | None
    meets_hours_benchmark: bool | None
    confidence: Confidence
    classification: IndicatorClassification = "ESTIMATED"


@dataclass(frozen=True)
class IndicatorValue:
    value: float | None
    confidence: Confidence
    classification: IndicatorClassification = "ESTIMATED"


@dataclass(frozen=True)
class AllocationValidationResult:
    is_valid: bool
    status: Literal["VALID", "NORMALIZED", "MISSING", "INVALID"]
    normalized_shares: dict[int, float] = field(default_factory=dict)
    issues: tuple[str, ...] = ()
