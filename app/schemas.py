"""Pydantic request/response models."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator, model_validator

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


class IngestResult(BaseModel):
    received: int
    stored: int
    failed: int
    buckets_updated: int
    errors: list[LineError] = Field(default_factory=list, description="First 50 rejected lines")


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
