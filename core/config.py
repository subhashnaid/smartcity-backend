# core/config.py

from dataclasses import dataclass
from typing import Dict, List, Literal, Optional
from zoneinfo import ZoneInfo
from pydantic_settings import BaseSettings, SettingsConfigDict


@dataclass(frozen=True)
class BenchmarkDefaults:
    lpcd_min: float = 135.0
    hours_min: float = 24.0
    lpcd_alert_low: float = 55.0
    supply_threshold_pct: float = 1.0
    battery_low_v: float = 3.30
    offline_after_h: float = 3.0
    stuck_min_readings: int = 6
    max_interp_gap_h: int = 3
    no_supply_min_valid_pct: float = 50.0


DEFAULT_BENCHMARKS = BenchmarkDefaults()

BENCHMARK_DESCRIPTIONS: dict[str, tuple[float, str, str]] = {
    "LPCD_MIN": (135.0, "lpcd", "CPHEEO urban norm (configurable)"),
    "HOURS_MIN": (24.0, "hours/day", "24x7 supply target (configurable)"),
    "LPCD_ALERT_LOW": (55.0, "lpcd", "Alert threshold"),
    "SUPPLY_THRESHOLD_PCT": (1.0, "% capacity/hour", "Min hourly level drop treated as supplying"),
    "BATTERY_LOW_V": (3.30, "V", "Low battery alert threshold"),
    "OFFLINE_AFTER_H": (3.0, "hours", "Device offline threshold since last reading"),
    "STUCK_MIN_READINGS": (6.0, "hours", "Min consecutive identical readings flagged STUCK"),
    "MAX_INTERP_GAP_H": (3.0, "hours", "Max invalid gap length eligible for interpolation"),
    "NO_SUPPLY_MIN_VALID_PCT": (50.0, "%", "Min valid day completeness to raise NO_SUPPLY"),
}


@dataclass(frozen=True)
class WG03Thresholds:
    repeat_window_days: int = 7
    repeat_min_count_general: int = 5
    repeat_min_count_health: int = 3
    cluster_radius_m: float = 300.0
    recurrence_window_days: int = 14
    spike_ratio_vs_baseline: float = 2.0


DEFAULT_WG03_THRESHOLDS = WG03Thresholds()


@dataclass(frozen=True)
class CategorySeed:
    category_code: str
    label: str
    issue_domain: str
    health_risk: bool
    severity_weight: float
    sla_hours: int
    default_department: str


DEFAULT_CATEGORIES: tuple[CategorySeed, ...] = (
    CategorySeed("CONTAMINATION", "Contamination / Sewage Mix", "QUALITY", True, 2.50, 6, "Water Quality Lab & Distribution"),
    CategorySeed("DIRTY_WATER", "Dirty / Turbid Water", "QUALITY", True, 2.20, 12, "Water Quality Lab & Distribution"),
    CategorySeed("NO_WATER", "No Water Supply", "QUANTITY", False, 1.60, 24, "Water Supply Operations"),
    CategorySeed("PIPE_LEAK", "Pipeline Leak / Burst Main", "INFRASTRUCTURE", False, 1.50, 12, "Pipeline Maintenance & Repair"),
    CategorySeed("LOW_PRESSURE", "Low Water Pressure", "PRESSURE", False, 1.30, 24, "Distribution Valve & Pressure Cell"),
    CategorySeed("IRREGULAR_SUPPLY", "Irregular / Delayed Supply Timing", "TIMING", False, 1.20, 36, "Water Supply Operations"),
)

DEFAULT_CATEGORY_MAP: Dict[str, CategorySeed] = {c.category_code: c for c in DEFAULT_CATEGORIES}

BENCHMARK_TO_FIELD: Dict[str, str] = {
    "WG03_REPEAT_WINDOW_DAYS": "repeat_window_days",
    "WG03_REPEAT_MIN_COUNT_GENERAL": "repeat_min_count_general",
    "WG03_REPEAT_MIN_COUNT_HEALTH": "repeat_min_count_health",
    "WG03_CLUSTER_RADIUS_M": "cluster_radius_m",
    "WG03_RECURRENCE_WINDOW_DAYS": "recurrence_window_days",
    "WG03_SPIKE_RATIO_VS_BASELINE": "spike_ratio_vs_baseline",
}


class Settings(BaseSettings):
    """
    Manages application settings by loading variables from a .env file.
    """
    # --- Project Info ---
    APP_NAME: str = "Smart City"
    DEBUG: bool = False
    ENV: str = "dev"

    # --- Database Settings (PostgreSQL) ---
    DATABASE_URL: str
    DIRECT_DATABASE_URL: str
    SUPABASE_URL: str
    SUPABASE_ANON_KEY: str
    SUPABASE_SERVICE_ROLE_KEY: str
    SUPABASE_JWT_SECRET: str          
    SUPABASE_WEBHOOK_SECRET: str = ""

    FRONTEND_URL: str = "http://localhost:5173"    

    # --- InfluxDB Settings ---
    INFLUX_URL: str
    INFLUX_TOKEN: str
    INFLUX_ORG: str
    INFLUX_BUCKET: str

    # --- CORS Settings ---
    # Setting this to "*" allows requests from any origin.
    ALLOWED_ORIGINS: str = "*"

    SECRET_KEY: str
    ALGORITHM: str
    ACCESS_TOKEN_EXPIRE_DAYS: int = 7

    # --- MQTT Broker Settings (HiveMQ Cloud / TLS) ---
    MQTT_BROKER: str = ""
    MQTT_PORT: int = 8883
    MQTT_TOPIC: str = ""
    MQTT_USERNAME: str = ""
    MQTT_PASSWORD: str = ""
    MQTT_USE_TLS: bool = True

    # --- Mapbox Settings (route optimization) ---
    MAPBOX_ACCESS_TOKEN: str = ""

    # --- Water Supply & Grievance Analytics (WG-01 / WG-03) ---
    WG01_TZ: str = "Asia/Kolkata"
    WG01_ASOF_MODE: Literal["now", "dataset-max"] = "dataset-max"
    WG01_AUTH_MODE: Literal["jwt", "dev"] = "dev"
    WG01_JWT_SECRET: str = "change-me-in-production"
    WG01_JWT_ALGORITHM: str = "HS256"
    WG01_JWT_JWKS_URL: Optional[str] = None
    WG01_JWT_AUDIENCE: Optional[str] = None
    WG01_JWT_ISSUER: Optional[str] = None
    WG01_DB_SCHEMA: Optional[str] = None
    WG01_ENABLE_JOBS: bool = True

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding='utf-8',
        extra="ignore"
    )

    @property
    def allowed_origins_list(self) -> List[str]:
        """
        Parses the comma-separated ALLOWED_ORIGINS string into a list.
        """
        if self.ALLOWED_ORIGINS == "*":
            return ["*"]
        return [origin.strip() for origin in self.ALLOWED_ORIGINS.split(",")]

    @staticmethod
    def _to_psycopg_url(url: str | None) -> str | None:
        if not url:
            return None
        cleaned = url.strip()
        for prefix in ("postgresql+asyncpg://", "postgresql+psycopg2://", "postgresql://", "postgres://"):
            if cleaned.startswith(prefix):
                return "postgresql+psycopg://" + cleaned[len(prefix):]
        return cleaned

    @property
    def env(self) -> str:
        return self.ENV

    @property
    def database_url(self) -> str | None:
        return self._to_psycopg_url(self.DATABASE_URL)

    @property
    def direct_database_url(self) -> str | None:
        return self._to_psycopg_url(self.DIRECT_DATABASE_URL)

    @property
    def effective_direct_url(self) -> str | None:
        return self.direct_database_url or self.database_url

    @property
    def wg01_db_schema(self) -> str | None:
        return (self.WG01_DB_SCHEMA or "").strip() or None

    @property
    def wg01_asof_mode(self) -> Literal["now", "dataset-max"]:
        return self.WG01_ASOF_MODE

    @property
    def wg01_auth_mode(self) -> Literal["jwt", "dev"]:
        return self.WG01_AUTH_MODE

    @property
    def wg01_enable_jobs(self) -> bool:
        return self.WG01_ENABLE_JOBS

    @property
    def tz_info(self) -> ZoneInfo:
        return ZoneInfo(self.WG01_TZ)

    def validate_security(self) -> None:
        if self.ENV.lower() == "production" and self.WG01_AUTH_MODE == "dev":
            raise RuntimeError("WG01_AUTH_MODE='dev' is forbidden when ENV='production'")


settings = Settings()


def get_settings() -> Settings:
    return settings

