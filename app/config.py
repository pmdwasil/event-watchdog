"""Application settings.

Every value can be overridden with an environment variable prefixed ``WATCHDOG_``
(for example ``WATCHDOG_Z_THRESHOLD=4``) or through a ``.env`` file in the project root.
The detection thresholds here are the global defaults; per-service overrides are
stored in the ``detection_settings`` table (added in Phase 3).
"""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class DetectionThresholds(BaseSettings):
    """Default anomaly-detection thresholds (see ARCHITECTURE.md, section 5)."""

    model_config = SettingsConfigDict(env_prefix="WATCHDOG_", env_file=".env", extra="ignore")

    # A. Error-spike detector (adaptive z-score)
    z_threshold: float = Field(3.0, gt=0, description="z-score that raises a warning")
    z_critical: float = Field(5.0, gt=0, description="z-score that raises a critical")
    min_errors: int = Field(5, ge=1, description="Ignore spikes smaller than this many errors/min")
    baseline_window: int = Field(30, ge=5, description="Minutes of history used as the baseline")
    min_baseline_points: int = Field(5, ge=1, description="Minutes of history needed before z-scoring")
    std_floor: float = Field(1.0, gt=0, description="Lower bound on std to avoid divide-by-zero blowups")

    # B. Error-rate guardrail
    error_rate_threshold: float = Field(0.25, gt=0, le=1, description="Error ratio that raises a warning")
    error_rate_critical: float = Field(0.50, gt=0, le=1, description="Error ratio that raises a critical")
    min_volume: int = Field(10, ge=1, description="Lines/min required before the rate rule applies")

    # C. New-signature detector
    signature_lookback_hours: int = Field(24, ge=1)

    # Alert hygiene
    cooldown_minutes: int = Field(5, ge=0, description="Min minutes between webhooks per service+kind")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="WATCHDOG_", env_file=".env", extra="ignore")

    app_name: str = "Event Watchdog"
    version: str = "0.1.0"
    database_url: str = "sqlite:///./data/watchdog.db"
    base_url: str = "http://localhost:8000"

    # Ingest limits
    max_upload_bytes: int = Field(5 * 1024 * 1024, ge=1, description="Max log file upload size")
    max_batch_size: int = Field(5000, ge=1, description="Max entries + lines per ingest request")
    allowed_upload_extensions: tuple[str, ...] = (".log", ".txt", ".jsonl", ".ndjson", ".json")

    # Webhook: defaults to the app's own mock receiver so alerts work out of the box.
    webhook_url: str = "http://localhost:8000/api/v1/webhooks/mock-receiver"
    webhook_enabled: bool = True
    webhook_timeout_seconds: float = 5.0
    webhook_max_attempts: int = 3

    thresholds: DetectionThresholds = Field(default_factory=DetectionThresholds)


@lru_cache
def get_settings() -> Settings:
    return Settings()
