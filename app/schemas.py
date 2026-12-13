"""Pydantic request/response models."""

from datetime import datetime
from typing import Literal

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, field_serializer, field_validator, model_validator

from app.config import get_settings
from app.timeutil import as_aware_utc, to_naive_utc, utcnow

LEVELS = ("DEBUG", "INFO", "WARN", "ERROR", "CRITICAL")
LEVEL_ALIASES = {
    "TRACE": "DEBUG",
    "DBG": "DEBUG",
    "NOTICE": "INFO",
    "INF": "INFO",
    "WARNING": "WARN",
    "WRN": "WARN",
    "ERR": "ERROR",
    "SEVERE": "ERROR",
    "FATAL": "CRITICAL",
    "CRIT": "CRITICAL",
    "EMERG": "CRITICAL",
    "ALERT": "CRITICAL",
}
SERVICE_PATTERN = r"^[a-z0-9][a-z0-9_.\-]{0,63}$"
MAX_MESSAGE_LENGTH = 10_000
MAX_RESPONSE_TIME_MS = 3_600_000  # one hour


def normalize_level(value: str) -> str:
    """Map common level spellings onto the five canonical levels, or raise ValueError."""
    upper = value.strip().upper()
    level = LEVEL_ALIASES.get(upper, upper)
    if level not in LEVELS:
        raise ValueError(f"unknown level '{value}'; expected one of {', '.join(LEVELS)} (or an alias such as WARNING, FATAL)")
    return level


class LogEntryIn(BaseModel):
    """One structured log entry. ``timestamp`` defaults to now; naive timestamps are treated as UTC."""

    model_config = ConfigDict(
        extra="ignore",
        str_strip_whitespace=True,
        json_schema_extra={
            "example": {
                "timestamp": "2026-12-13T19:02:11Z",
                "service": "payments",
                "level": "ERROR",
                "message": "Timeout after 3012ms calling ledger",
                "response_time_ms": 3012,
            }
        },
    )

    timestamp: datetime | None = None
    service: str = Field(..., pattern=SERVICE_PATTERN, description="Lower-case service name, 1-64 chars")
    level: str = Field(..., description="DEBUG, INFO, WARN, ERROR or CRITICAL (aliases accepted)")
    message: str = Field(..., min_length=1, max_length=MAX_MESSAGE_LENGTH)
    response_time_ms: float | None = Field(None, ge=0, le=MAX_RESPONSE_TIME_MS)

    @field_validator("service", mode="before")
    @classmethod
    def _service(cls, v):
        return v.strip().lower() if isinstance(v, str) else v

    @field_validator("level", mode="before")
    @classmethod
    def _level(cls, v):
        if not isinstance(v, str):
            raise ValueError("level must be a string")
        return normalize_level(v)

    @field_validator("timestamp")
    @classmethod
    def _timestamp(cls, v):
        return to_naive_utc(v) if v is not None else None

    @model_validator(mode="after")
    def _default_timestamp(self):
        if self.timestamp is None:
            self.timestamp = utcnow()
        return self


class IngestRequest(BaseModel):
    """Send structured ``entries``, raw ``lines`` (any supported format), or both."""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "entries": [
                    {"service": "payments", "level": "ERROR", "message": "Card declined", "response_time_ms": 120}
                ],
                "lines": ["2026-12-13T19:02:11Z WARN [auth] Slow token refresh latency=850ms"],
            }
        }
    )

    entries: list[LogEntryIn] = Field(default_factory=list)
    lines: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_size(self):
        n = len(self.entries) + len(self.lines)
        if n == 0:
            raise ValueError("provide at least one item in 'entries' or 'lines'")
        limit = get_settings().max_batch_size
        if n > limit:
            raise ValueError(f"batch too large: {n} items, limit is {limit} per request")
        return self


class LineError(BaseModel):
    line: int = Field(..., description="1-based line number (or index in 'lines')")
    reason: str
    raw: str


class DetectionEventOut(BaseModel):
    incident_id: int
    service: str
    kind: str
    severity: str
    action: Literal["created", "updated", "escalated"]
    minute: datetime
    summary: str

    @field_serializer("minute")
    def _utc(self, dt: datetime):
        return as_aware_utc(dt)


class IngestResult(BaseModel):
    received: int
    stored: int
    failed: int
    buckets_updated: int
    errors: list[LineError] = Field(default_factory=list, description="First 50 rejected lines")
    anomalies: list[DetectionEventOut] = Field(
        default_factory=list, description="Incidents created, updated or escalated by this ingest"
    )


class LogEntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    timestamp: datetime
    service: str
    level: str
    message: str
    response_time_ms: float | None
    fingerprint: str
    template: str
    ingested_at: datetime

    @field_serializer("timestamp", "ingested_at")
    def _utc(self, dt: datetime):
        return as_aware_utc(dt)


class LogPage(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[LogEntryOut]


class SignatureOut(BaseModel):
    fingerprint: str
    template: str
    service: str
    count: int
    last_seen: datetime
    sample: str

    @field_serializer("last_seen")
    def _utc(self, dt: datetime):
        return as_aware_utc(dt)


class TrendPoint(BaseModel):
    window_start: datetime
    total: int
    errors: int
    warnings: int
    error_rate: float
    avg_latency_ms: float | None
    p95_latency_ms: float | None
    max_latency_ms: float | None

    @field_serializer("window_start")
    def _utc(self, dt: datetime):
        return as_aware_utc(dt)


class ServiceTrend(BaseModel):
    service: str
    points: list[TrendPoint]


class TrendsResponse(BaseModel):
    window_minutes: int
    start: datetime
    end: datetime
    services: list[ServiceTrend]

    @field_serializer("start", "end")
    def _utc(self, dt: datetime):
        return as_aware_utc(dt)


# ---------------------------------------------------------------- incidents

IncidentKind = Literal["error_rate_spike", "latency_spike", "new_signature", "behaviour_anomaly"]
IncidentStatus = Literal["open", "acknowledged", "resolved"]
Severity = Literal["warning", "critical"]


class IncidentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    service: str
    kind: IncidentKind
    severity: Severity
    status: IncidentStatus
    metric: str
    value: float
    baseline: float | None
    score: float | None
    summary: str
    details: dict
    started_at: datetime
    last_seen_at: datetime
    occurrences: int
    detected_at: datetime
    updated_at: datetime
    acknowledged_at: datetime | None
    resolved_at: datetime | None
    notified_at: datetime | None
    ai_summary: dict | None = None

    @field_serializer(
        "started_at", "last_seen_at", "detected_at", "updated_at", "acknowledged_at", "resolved_at", "notified_at"
    )
    def _utc(self, dt: datetime | None):
        return as_aware_utc(dt)


class IncidentPage(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[IncidentOut]


class IncidentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: IncidentStatus


class DetectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service: str | None = Field(None, description="Limit to one service")
    minutes: int = Field(60, ge=1, le=1440, description="How far back to re-scan")
    until: datetime | None = Field(None, description="End of the range (default: now)")


class DetectResult(BaseModel):
    buckets_scanned: int
    events: list[DetectionEventOut]


# ---------------------------------------------------------------- thresholds


class ThresholdsUpdate(BaseModel):
    """Partial update: only the fields you send are overridden."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"example": {"z_threshold": 4.0, "min_errors": 10}})

    baseline_window: int | None = Field(None, ge=5, le=1440)
    min_baseline_points: int | None = Field(None, ge=2)
    z_threshold: float | None = Field(None, gt=0)
    z_critical: float | None = Field(None, gt=0)
    min_errors: int | None = Field(None, ge=1)
    error_min_ratio: float | None = Field(None, ge=1)
    std_floor: float | None = Field(None, gt=0)
    poisson_p_max: float | None = Field(None, gt=0, le=1)
    error_rate_threshold: float | None = Field(None, gt=0, le=1)
    error_rate_critical: float | None = Field(None, gt=0, le=1)
    min_volume: int | None = Field(None, ge=1)
    latency_min_samples: int | None = Field(None, ge=1)
    latency_min_ratio: float | None = Field(None, ge=1)
    latency_std_floor_ms: float | None = Field(None, gt=0)
    latency_critical_ratio: float | None = Field(None, ge=1)
    signature_lookback_hours: int | None = Field(None, ge=1)
    signature_warmup_minutes: int | None = Field(None, ge=0)
    cooldown_minutes: int | None = Field(None, ge=0)
    ml_enabled: bool | None = None
    ml_training_minutes: int | None = Field(None, ge=30, le=10080)
    ml_min_training_minutes: int | None = Field(None, ge=20)
    ml_score_threshold: float | None = Field(None, gt=0.5, lt=1.0)
    ml_retrain_minutes: int | None = Field(None, ge=1)
    ml_window_minutes: int | None = Field(None, ge=1, le=15)
    ml_sustained_minutes: int | None = Field(None, ge=1, le=15)


class EffectiveThresholds(BaseModel):
    service: str
    effective: dict
    overrides: dict = Field(description="Values set for this key (service, or '*' for all services)")


class ThresholdsOverview(BaseModel):
    defaults: dict
    overrides: dict[str, dict]


# ---------------------------------------------------------------- webhooks


class WebhookDeliveryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    incident_id: int | None
    event: str
    target_url: str
    success: bool
    status_code: int | None
    attempts: int
    error: str | None
    duration_ms: float | None
    payload: dict
    created_at: datetime
    completed_at: datetime | None

    @field_serializer("created_at", "completed_at")
    def _utc(self, dt: datetime | None):
        return as_aware_utc(dt)


class DeliveryPage(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[WebhookDeliveryOut]


class TestWebhookRequest(BaseModel):
    # The empty example makes Swagger pre-fill "{}", which sends to the configured target.
    model_config = ConfigDict(extra="forbid", json_schema_extra={"example": {}})
    url: AnyHttpUrl | None = Field(
        None,
        description="Send here instead of the configured target, e.g. http://localhost:8001/api/v1/webhooks/mock-receiver?status=503",
    )

    @field_validator("url")
    @classmethod
    def _max_len(cls, v):
        if v is not None and len(str(v)) > 512:
            raise ValueError("url must be at most 512 characters")
        return v


class MockReceiptOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    received_at: datetime
    event: str | None
    delivery_id: str | None
    signature_valid: bool | None
    responded_status: int
    payload: dict

    @field_serializer("received_at")
    def _utc(self, dt: datetime):
        return as_aware_utc(dt)


class MockReceiptPage(BaseModel):
    total: int
    items: list[MockReceiptOut]


# ---------------------------------------------------------------- dashboard summary


class ServiceHealth(BaseModel):
    service: str
    status: Literal["critical", "degraded", "healthy", "idle"]
    logs: int
    errors: int
    warnings: int
    error_rate: float
    avg_latency_ms: float | None
    p95_latency_ms: float | None
    max_latency_ms: float | None
    open_critical: int
    open_warning: int


class SummaryResponse(BaseModel):
    start: datetime
    end: datetime
    minutes: int
    latest_log_at: datetime | None
    totals: dict
    incidents: dict
    webhooks: dict
    status_counts: dict
    thresholds: dict
    services: list[ServiceHealth]
    features: dict = {}  # optional features switched on: ml_detector, ai_summary

    @field_serializer("start", "end", "latest_log_at")
    def _utc(self, dt: datetime | None):
        return as_aware_utc(dt)
