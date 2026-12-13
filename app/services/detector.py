"""Anomaly detection over per-service minute buckets.

Three detectors run on every (service, minute) bucket an ingest touched:

* **error_rate_spike**: errors/min compared with the service's own baseline (z-score),
  plus a static error-rate guardrail that also works before a baseline exists.
* **latency_spike**: the minute's average response time compared with the baseline
  of previous minutes' averages (z-score plus a minimum ratio).
* **new_signature**: an ERROR/CRITICAL message template the service hasn't produced in
  the lookback period (after a warm-up, so a brand-new service isn't all "new").

The baseline is the previous ``baseline_window`` minutes of the same service, starting
no earlier than the service's first bucket. Minutes with no logs count as zero errors.

Each finding becomes an incident. A finding joins an existing, unresolved incident of the
same service and kind (and fingerprint, for signatures) when it falls within
``cooldown_minutes`` of that incident, so an ongoing spike stays one incident.
"""

import logging
import math
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.config import DetectionThresholds
from app.models import ERROR_LEVELS, HealthBucket, Incident, LogEntry
from app.services import ml_detector
from app.services.aggregator import BucketKey
from app.services.thresholds import effective_thresholds
from app.timeutil import utcnow

log = logging.getLogger(__name__)

SEVERITY_RANK = {"warning": 1, "critical": 2}
ONE_MIN = timedelta(minutes=1)


@dataclass
class Finding:
    service: str
    kind: str
    severity: str
    metric: str
    value: float
    baseline: float | None
    score: float | None
    minute: datetime
    summary: str
    details: dict = field(default_factory=dict)
    dedup_key: str = ""


@dataclass
class DetectionEvent:
    """What happened to an incident during one detection run."""

    incident_id: int
    service: str
    kind: str
    severity: str
    action: str  # created | updated | escalated
    minute: datetime
    summary: str


@dataclass
class _Point:
    total: int = 0
    errors: int = 0
    lat_sum: float = 0.0
    lat_count: int = 0


def _r(x: float | None, nd: int = 4) -> float | None:
    return None if x is None else round(x, nd)


def _history(series: dict[datetime, HealthBucket], minute: datetime, first_seen: datetime, window: int) -> list[_Point]:
    """Zero-filled points for the minutes before ``minute`` (no earlier than ``first_seen``)."""
    start = max(first_seen, minute - timedelta(minutes=window))
    points = []
    t = start
    while t < minute:
        b = series.get(t)
        points.append(_Point(b.total_count, b.error_count, b.latency_sum, b.latency_count) if b else _Point())
        t += ONE_MIN
    return points


def _top_signatures(db: Session, service: str, minute: datetime, limit: int = 3) -> list[dict]:
    n = func.count().label("n")
    rows = db.execute(
        select(func.min(LogEntry.template), n)
        .where(
            LogEntry.service == service,
            LogEntry.level.in_(ERROR_LEVELS),
            LogEntry.timestamp >= minute,
            LogEntry.timestamp < minute + ONE_MIN,
        )
        .group_by(LogEntry.fingerprint)
        .order_by(n.desc())
        .limit(limit)
    ).all()
    return [{"template": t, "count": c} for t, c in rows]


POISSON_MIN_LAMBDA = 0.25  # a baseline of zero errors still allows the occasional one


def poisson_tail(k: int, lam: float) -> float:
    """P(X >= k) for X ~ Poisson(lam), summed in log space so large rates don't underflow."""
    if k <= 0:
        return 1.0
    if k <= lam:
        return 1.0  # at or below the expected count: not unusual (and not a spike anyway)
    total, i = 0.0, k
    while True:
        term = math.exp(i * math.log(lam) - lam - math.lgamma(i + 1))
        total += term
        if term < total * 1e-12 or i > k + 10_000:
            return min(1.0, total)
        i += 1


def check_error_rate(service: str, bucket: HealthBucket, hist: list[_Point], th: DetectionThresholds) -> Finding | None:
    errors, total = bucket.error_count, bucket.total_count
    rate = errors / total if total else 0.0
    base_total = sum(p.total for p in hist)
    base_rate = sum(p.errors for p in hist) / base_total if base_total else None

    rules: list[str] = []
    severity = None
    z = mean = std = p_value = None

    if len(hist) >= th.min_baseline_points:
        counts = [p.errors for p in hist]
        mean = statistics.fmean(counts)
        std = statistics.pstdev(counts)
        # Error counts are counts, so their natural (Poisson) spread is sqrt(mean). Using it as
        # a floor stops a baseline that happened to be unusually steady from looking too tight.
        z = (errors - mean) / max(std, mean**0.5, th.std_floor)
        # z alone overstates how rare small counts are (5 errors on a baseline of ~1/min has
        # z>4 but happens ~0.2% of minutes), so the exact Poisson tail must agree.
        p_value = poisson_tail(errors, max(mean, POISSON_MIN_LAMBDA))
        if (
            z >= th.z_threshold
            and p_value <= th.poisson_p_max
            and errors >= th.min_errors
            and errors >= th.error_min_ratio * mean
        ):
            rules.append("zscore")
            severity = "critical" if z >= th.z_critical else "warning"

    # The fixed guardrail also needs min_errors: 3 errors in 10 lines is noise, not an outage.
    if total >= th.min_volume and errors >= th.min_errors and rate >= th.error_rate_threshold:
        rules.append("rate_threshold")
        s = "critical" if rate >= th.error_rate_critical else "warning"
        severity = s if severity is None or SEVERITY_RANK[s] > SEVERITY_RANK[severity] else severity

    if not rules:
        return None

    base_txt = f"{base_rate:.1%}" if base_rate is not None else "n/a (no baseline yet)"
    z_txt = f", z={z:.1f}" if z is not None else ""
    return Finding(
        service=service,
        kind="error_rate_spike",
        severity=severity,
        metric="error_rate",
        value=round(rate, 4),
        baseline=_r(base_rate),
        score=_r(z, 2),
        minute=bucket.bucket_start,
        summary=f"{service}: error rate {rate:.1%} ({errors}/{total} lines) vs baseline {base_txt}{z_txt}",
        details={
            "rules": rules,
            "error_count": errors,
            "total_count": total,
            "baseline_errors_mean": _r(mean, 3),
            "baseline_errors_std": _r(std, 3),
            "baseline_minutes": len(hist),
            "poisson_p": None if p_value is None else float(f"{p_value:.3g}"),
            "thresholds": {
                "z_threshold": th.z_threshold,
                "poisson_p_max": th.poisson_p_max,
                "z_critical": th.z_critical,
                "min_errors": th.min_errors,
                "error_rate_threshold": th.error_rate_threshold,
                "error_rate_critical": th.error_rate_critical,
            },
        },
    )


def check_latency(service: str, bucket: HealthBucket, hist: list[_Point], th: DetectionThresholds) -> Finding | None:
    if bucket.latency_count < th.latency_min_samples:
        return None
    avgs = [p.lat_sum / p.lat_count for p in hist if p.lat_count > 0]
    if len(avgs) < th.min_baseline_points:
        return None

    avg = bucket.latency_sum / bucket.latency_count
    mean = statistics.fmean(avgs)
    std = statistics.pstdev(avgs)
    # Floor the std at 10% of the mean (and a few ms), so a very steady service doesn't
    # alert on jitter. The min-ratio check below is the second gate.
    floor = max(th.latency_std_floor_ms, 0.1 * mean)
    z = (avg - mean) / max(std, floor)
    if z < th.z_threshold or avg < th.latency_min_ratio * mean:
        return None

    return Finding(
        service=service,
        kind="latency_spike",
        severity="critical" if z >= th.z_critical and avg >= th.latency_critical_ratio * mean else "warning",
        metric="avg_latency_ms",
        value=round(avg, 2),
        baseline=round(mean, 2),
        score=round(z, 2),
        minute=bucket.bucket_start,
        summary=f"{service}: avg latency {avg:.0f}ms vs baseline {mean:.0f}ms (z={z:.1f})",
        details={
            "samples": bucket.latency_count,
            "max_latency_ms": bucket.latency_max,
            "baseline_std_ms": round(std, 2),
            "baseline_minutes": len(avgs),
            "thresholds": {
                "z_threshold": th.z_threshold,
                "z_critical": th.z_critical,
                "latency_min_ratio": th.latency_min_ratio,
                "latency_critical_ratio": th.latency_critical_ratio,
            },
        },
    )


def check_new_signatures(
    db: Session, service: str, minute: datetime, first_seen: datetime, th: DetectionThresholds
) -> list[Finding]:
    if minute - first_seen < timedelta(minutes=th.signature_warmup_minutes):
        return []
    lookback_start = minute - timedelta(hours=th.signature_lookback_hours)
    n = func.count().label("n")
    rows = db.execute(
        select(
            LogEntry.fingerprint,
            func.min(LogEntry.template),
            n,
            func.min(LogEntry.message),
            func.max(case((LogEntry.level == "CRITICAL", 1), else_=0)),
        )
        .where(
            LogEntry.service == service,
            LogEntry.level.in_(ERROR_LEVELS),
            LogEntry.timestamp >= minute,
            LogEntry.timestamp < minute + ONE_MIN,
        )
        .group_by(LogEntry.fingerprint)
    ).all()

    findings = []
    for fp, template, count, sample, has_critical in rows:
        seen_before = db.scalar(
            select(LogEntry.id)
            .where(
                LogEntry.service == service,
                LogEntry.fingerprint == fp,
                LogEntry.timestamp >= lookback_start,
                LogEntry.timestamp < minute,
            )
            .limit(1)
        )
        if seen_before:
            continue
        findings.append(
            Finding(
                service=service,
                kind="new_signature",
                severity="critical" if has_critical else "warning",
                metric="occurrences",
                value=float(count),
                baseline=0.0,
                score=None,
                minute=minute,
                summary=f"{service}: new error signature '{template[:120]}' ({count}x in first minute)",
                details={"fingerprint": fp, "template": template, "sample": sample[:500]},
                dedup_key=fp,
            )
        )
    return findings


def record(db: Session, f: Finding, cooldown_minutes: int) -> DetectionEvent | None:
    """Create an incident, or merge the finding into an active one within the cooldown gap.

    Returns None when a *resolved* incident already covers this exact minute: someone has
    dealt with it, so re-scanning or re-ingesting that minute must not raise it again.
    """
    gap = timedelta(minutes=cooldown_minutes)
    already_resolved = db.scalar(
        select(Incident.id)
        .where(
            Incident.service == f.service,
            Incident.kind == f.kind,
            Incident.dedup_key == f.dedup_key,
            Incident.status == "resolved",
            Incident.started_at <= f.minute,
            Incident.last_seen_at >= f.minute,
        )
        .limit(1)
    )
    if already_resolved:
        return None
    existing = db.scalars(
        select(Incident)
        .where(
            Incident.service == f.service,
            Incident.kind == f.kind,
            Incident.dedup_key == f.dedup_key,
            Incident.status != "resolved",
            Incident.started_at <= f.minute + gap,
            Incident.last_seen_at >= f.minute - gap,
        )
        .order_by(Incident.last_seen_at.desc())
        .limit(1)
    ).first()

    if existing is None:
        inc = Incident(
            service=f.service,
            kind=f.kind,
            severity=f.severity,
            status="open",
            metric=f.metric,
            value=f.value,
            baseline=f.baseline,
            score=f.score,
            dedup_key=f.dedup_key,
            summary=f.summary,
            details=f.details,
            started_at=f.minute,
            last_seen_at=f.minute,
            occurrences=1,
        )
        db.add(inc)
        db.flush()  # assigns the id; the session doesn't autoflush
        return DetectionEvent(inc.id, f.service, f.kind, f.severity, "created", f.minute, f.summary)

    action = "updated"
    if f.minute > existing.last_seen_at:
        existing.last_seen_at = f.minute
        existing.occurrences += 1
    elif f.minute < existing.started_at:
        existing.started_at = f.minute
        existing.occurrences += 1
    if f.value > existing.value:  # keep the peak
        existing.value, existing.baseline, existing.score = f.value, f.baseline, f.score
        existing.summary, existing.details = f.summary, f.details
    if SEVERITY_RANK[f.severity] > SEVERITY_RANK[existing.severity]:
        existing.severity = f.severity
        action = "escalated"
    existing.updated_at = utcnow()
    db.flush()
    return DetectionEvent(existing.id, existing.service, existing.kind, existing.severity, action, f.minute, f.summary)


RULE_KINDS = ("error_rate_spike", "latency_spike")


def _rule_incident_near(db: Session, service: str, minute: datetime, gap: timedelta) -> bool:
    """True when a rule incident already covers this minute: the model would only repeat it."""
    return db.scalar(
        select(Incident.id)
        .where(
            Incident.service == service,
            Incident.kind.in_(RULE_KINDS),
            Incident.started_at <= minute + gap,
            Incident.last_seen_at >= minute - gap,
        )
        .limit(1)
    ) is not None


def _ml_events(db: Session, svc: str, minutes: list[datetime], first_seen: datetime,
               th: DetectionThresholds) -> list[DetectionEvent]:
    """Run the Isolation Forest on the touched minutes that are complete.

    A minute is complete once the service has logged in a later minute. Touching the newest
    minute completes the one before it, so that one is scored too (once).
    """
    db.flush()  # rule incidents recorded in this run must be visible to the overlap check
    latest = db.scalar(select(func.max(HealthBucket.bucket_start)).where(HealthBucket.service == svc))
    if latest is None:
        return []
    todo = {m for m in minutes if m < latest}
    prev = latest - ONE_MIN
    if latest in minutes and prev >= first_seen and ml_detector.last_closed.get(svc) != prev:
        todo.add(prev)
        ml_detector.last_closed[svc] = prev
    gap = timedelta(minutes=max(th.cooldown_minutes, 1))
    events = []
    for minute in sorted(todo):
        fields = ml_detector.score_minute(db, svc, minute, first_seen, th)
        if fields is None or _rule_incident_near(db, svc, minute, gap):
            continue
        if e := record(db, Finding(**fields), th.cooldown_minutes):
            events.append(e)
    return events


def detect(db: Session, touched: set[BucketKey]) -> list[DetectionEvent]:
    """Score every touched (service, minute) bucket, record incidents, commit."""
    by_service: dict[str, set[datetime]] = defaultdict(set)
    for svc, minute in touched:
        by_service[svc].add(minute)

    events: list[DetectionEvent] = []
    for svc in sorted(by_service):
        minutes = sorted(by_service[svc])
        th = effective_thresholds(db, svc)
        first_seen = db.scalar(select(func.min(HealthBucket.bucket_start)).where(HealthBucket.service == svc))
        if first_seen is None:
            continue
        lo = minutes[0] - timedelta(minutes=th.baseline_window)
        series = {
            b.bucket_start: b
            for b in db.scalars(
                select(HealthBucket).where(
                    HealthBucket.service == svc,
                    HealthBucket.bucket_start >= lo,
                    HealthBucket.bucket_start <= minutes[-1],
                )
            )
        }
        for minute in minutes:  # oldest first, so a backfilled spike merges in time order
            bucket = series.get(minute)
            if bucket is None:
                continue
            hist = _history(series, minute, first_seen, th.baseline_window)
            findings = [f for f in (check_error_rate(svc, bucket, hist, th), check_latency(svc, bucket, hist, th)) if f]
            if findings and findings[0].kind == "error_rate_spike":
                findings[0].details["top_signatures"] = _top_signatures(db, svc, minute)
            findings += check_new_signatures(db, svc, minute, first_seen, th)
            events.extend(e for f in findings if (e := record(db, f, th.cooldown_minutes)))

        if th.ml_enabled:
            events.extend(_ml_events(db, svc, minutes, first_seen, th))

    db.commit()
    for e in events:
        if e.action != "updated":
            log.info("incident %s %s: %s", e.incident_id, e.action, e.summary)
    return events


def detect_range(db: Session, start: datetime, end: datetime, service: str | None = None) -> tuple[int, list[DetectionEvent]]:
    """Re-run detection on every stored bucket in ``[start, end)``. Returns (buckets scanned, events)."""
    q = select(HealthBucket.service, HealthBucket.bucket_start).where(
        HealthBucket.bucket_start >= start, HealthBucket.bucket_start < end
    )
    if service:
        q = q.where(HealthBucket.service == service)
    keys = {(s, m) for s, m in db.execute(q)}
    return len(keys), detect(db, keys)
