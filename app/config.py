"""Application settings.

Every value can be overridden with an environment variable prefixed ``WATCHDOG_``
(for example ``WATCHDOG_Z_THRESHOLD=4``) or through a ``.env`` file in the project root.
The detection thresholds here are the global defaults; per-service overrides are
stored in the ``detection_settings`` table.
"""

from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class DetectionThresholds(BaseSettings):
    """Default anomaly-detection thresholds (see ARCHITECTURE.md, section 5).

    Per-service overrides live in the ``detection_settings`` table and are layered on top
    of these defaults: defaults -> global override ("*") -> service override.
    """

    model_config = SettingsConfigDict(env_prefix="WATCHDOG_", env_file=".env", extra="ignore")

    # Shared statistical baseline
    baseline_window: int = Field(30, ge=5, le=1440, description="Minutes of history used as the baseline")
    min_baseline_points: int = Field(5, ge=2, description="Minutes of history needed before z-scoring")
    z_threshold: float = Field(
        4.0, gt=0, description="z-score that raises a warning (4.0 measured: ~1 false alert per 75h on a noisy service)"
    )
    z_critical: float = Field(5.0, gt=0, description="z-score that raises a critical")

    # A. Error-rate spike: adaptive z-score on errors/min ...
    min_errors: int = Field(5, ge=1, description="Ignore spikes smaller than this many errors/min")
    error_min_ratio: float = Field(2.0, ge=1, description="Errors/min must also be this many times the baseline mean")
    std_floor: float = Field(1.0, gt=0, description="Lower bound on error-count std (avoids divide-by-zero blowups)")
    poisson_p_max: float = Field(
        1e-5, gt=0, le=1,
        description="Error spikes must also be this unlikely under a Poisson model of the baseline "
        "(guards against small counts, where z-scores overstate rarity)",
    )
    # ... plus a static error-rate guardrail that works even before a baseline exists
    error_rate_threshold: float = Field(0.25, gt=0, le=1, description="Error ratio that raises a warning")
    error_rate_critical: float = Field(0.50, gt=0, le=1, description="Error ratio that raises a critical")
    min_volume: int = Field(10, ge=1, description="Lines/min required before the rate rule applies")

    # B. Latency spike: adaptive z-score on the minute's average response time
    latency_min_samples: int = Field(5, ge=1, description="Lines with a response time needed in the minute")
    latency_min_ratio: float = Field(1.5, ge=1, description="Average must also be this many times the baseline")
    latency_std_floor_ms: float = Field(5.0, gt=0, description="Lower bound on latency std, in ms (10% of the mean also applies)")
    latency_critical_ratio: float = Field(3.0, ge=1, description="Critical when the average is this many times the baseline")

    # C. New error signature
    signature_lookback_hours: int = Field(24, ge=1, description="A signature is new if unseen for this long")
    signature_warmup_minutes: int = Field(30, ge=0, description="History a service needs before novelty counts")

    # Alert hygiene
    cooldown_minutes: int = Field(
        5, ge=0, description="Breaches of the same service and type within this gap join the open incident"
    )

    @model_validator(mode="after")
    def _check_order(self):
        if self.z_critical < self.z_threshold:
            raise ValueError("z_critical must be greater than or equal to z_threshold")
        if self.latency_critical_ratio < self.latency_min_ratio:
            raise ValueError("latency_critical_ratio must be greater than or equal to latency_min_ratio")
        if self.error_rate_critical < self.error_rate_threshold:
            raise ValueError("error_rate_critical must be greater than or equal to error_rate_threshold")
        return self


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
    # Webhook alerts. Leave webhook_url empty to send to this server's own mock receiver
    # (/api/v1/webhooks/mock-receiver on whatever host and port it is running on).
    webhook_url: str | None = None
    webhook_enabled: bool = True
    webhook_timeout_seconds: float = Field(5.0, gt=0)
    webhook_max_attempts: int = Field(3, ge=1, le=10)
    webhook_backoff_seconds: float = Field(0.5, ge=0, description="Wait before retry n is backoff * 2**(n-1)")
    webhook_secret: str | None = Field(None, description="If set, payloads are signed with HMAC-SHA256")

    thresholds: DetectionThresholds = Field(default_factory=DetectionThresholds)


@lru_cache
def get_settings() -> Settings:
    return Settings()
