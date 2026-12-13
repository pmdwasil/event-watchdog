"""ORM models (see ARCHITECTURE.md, section 3)."""

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.timeutil import utcnow

ERROR_LEVELS = ("ERROR", "CRITICAL")
WARN_LEVELS = ("WARN",)


class LogEntry(Base):
    """One parsed log line."""

    __tablename__ = "log_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, index=True)
    service: Mapped[str] = mapped_column(String(64), index=True)
    level: Mapped[str] = mapped_column(String(16), index=True)
    message: Mapped[str] = mapped_column(Text)
    response_time_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    fingerprint: Mapped[str] = mapped_column(String(16), index=True)
    template: Mapped[str] = mapped_column(Text)
    raw: Mapped[str | None] = mapped_column(Text, nullable=True)
    ingested_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    __table_args__ = (Index("ix_log_entries_service_ts", "service", "timestamp"),)


class HealthBucket(Base):
    """Per-service, per-minute roll-up. The charts and the detector read from this table."""

    __tablename__ = "health_buckets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    service: Mapped[str] = mapped_column(String(64), index=True)
    bucket_start: Mapped[datetime] = mapped_column(DateTime, index=True)
    total_count: Mapped[int] = mapped_column(Integer, default=0)
    error_count: Mapped[int] = mapped_column(Integer, default=0)
    warn_count: Mapped[int] = mapped_column(Integer, default=0)
    latency_sum: Mapped[float] = mapped_column(Float, default=0.0)
    latency_count: Mapped[int] = mapped_column(Integer, default=0)
    latency_max: Mapped[float | None] = mapped_column(Float, nullable=True)

    __table_args__ = (UniqueConstraint("service", "bucket_start", name="uq_bucket_service_minute"),)


INCIDENT_KINDS = ("error_rate_spike", "latency_spike", "new_signature", "behaviour_anomaly")
INCIDENT_STATUSES = ("open", "acknowledged", "resolved")
SEVERITIES = ("warning", "critical")


class Incident(Base):
    """One anomaly incident. Breaches of the same service and kind that arrive within the
    cooldown gap are merged into the incident instead of creating duplicates."""

    __tablename__ = "incidents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    service: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    severity: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)
    metric: Mapped[str] = mapped_column(String(32))  # error_rate | avg_latency_ms | occurrences
    value: Mapped[float] = mapped_column(Float)  # peak observed value while the incident was active
    baseline: Mapped[float | None] = mapped_column(Float, nullable=True)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)  # z-score (None when not computed)
    dedup_key: Mapped[str] = mapped_column(String(64), default="")  # fingerprint for new_signature
    summary: Mapped[str] = mapped_column(Text)
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    started_at: Mapped[datetime] = mapped_column(DateTime, index=True)  # first breached minute
    last_seen_at: Mapped[datetime] = mapped_column(DateTime)  # latest breached minute
    occurrences: Mapped[int] = mapped_column(Integer, default=1)  # breached minutes merged in
    detected_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)  # wall-clock creation time
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # set by the notifier
    ai_summary: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # optional, see services/ai_summary.py

    __table_args__ = (Index("ix_incidents_lookup", "service", "kind", "dedup_key", "status"),)


class DetectionSetting(Base):
    """Threshold overrides for one service, or for all services when ``service == "*"``."""

    __tablename__ = "detection_settings"

    service: Mapped[str] = mapped_column(String(64), primary_key=True)
    overrides: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class WebhookDelivery(Base):
    """One webhook send (with its retries) for an incident, or a test send."""

    __tablename__ = "webhook_deliveries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    incident_id: Mapped[int | None] = mapped_column(ForeignKey("incidents.id", ondelete="SET NULL"), nullable=True, index=True)
    event: Mapped[str] = mapped_column(String(32))  # incident.created | incident.escalated | test
    target_url: Mapped[str] = mapped_column(String(512))
    payload: Mapped[dict] = mapped_column(JSON)
    success: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class MockWebhookReceipt(Base):
    """What the built-in mock receiver (the stand-in for Slack or PagerDuty) was sent."""

    __tablename__ = "mock_webhook_receipts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    event: Mapped[str | None] = mapped_column(String(32), nullable=True)
    delivery_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    signature: Mapped[str | None] = mapped_column(String(128), nullable=True)
    signature_valid: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    responded_status: Mapped[int] = mapped_column(Integer, default=200)
    payload: Mapped[dict] = mapped_column(JSON)
