"""Dashboard summary: KPIs and a health status per service for a time range."""

import math
from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.security import auth_enabled
from app.models import HealthBucket, Incident, LogEntry, WebhookDelivery
from app.timeutil import floor_minute

# A service with no unresolved incident is still "degraded" when this share of its lines fail.
DEGRADED_ERROR_RATE = 0.05
STATUS_ORDER = {"critical": 0, "degraded": 1, "healthy": 2, "idle": 3}


def _p95(values: list[float]) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return s[max(0, math.ceil(0.95 * len(s)) - 1)]


def _rate(err: int, total: int) -> float:
    return round(err / total, 4) if total else 0.0


def compute_summary(db: Session, end: datetime, minutes: int, service: str | None = None) -> dict:
    start = end - timedelta(minutes=minutes)
    bucket_start = floor_minute(start)

    q = select(
        HealthBucket.service,
        func.sum(HealthBucket.total_count),
        func.sum(HealthBucket.error_count),
        func.sum(HealthBucket.warn_count),
        func.sum(HealthBucket.latency_sum),
        func.sum(HealthBucket.latency_count),
        func.max(HealthBucket.latency_max),
    ).where(HealthBucket.bucket_start >= bucket_start, HealthBucket.bucket_start < end)
    if service:
        q = q.where(HealthBucket.service == service)
    agg = {row[0]: row[1:] for row in db.execute(q.group_by(HealthBucket.service))}

    lat_q = select(LogEntry.service, LogEntry.response_time_ms).where(
        LogEntry.timestamp >= bucket_start, LogEntry.timestamp < end, LogEntry.response_time_ms.is_not(None)
    )
    if service:
        lat_q = lat_q.where(LogEntry.service == service)
    samples: dict[str, list[float]] = defaultdict(list)
    for svc, rt in db.execute(lat_q):
        samples[svc].append(rt)

    inc_q = select(Incident.service, Incident.severity, func.count()).where(Incident.status != "resolved")
    if service:
        inc_q = inc_q.where(Incident.service == service)
    unresolved: dict[str, dict[str, int]] = defaultdict(lambda: {"critical": 0, "warning": 0})
    for svc, sev, n in db.execute(inc_q.group_by(Incident.service, Incident.severity)):
        unresolved[svc][sev] = n

    known_q = select(HealthBucket.service).distinct()
    if service:
        known_q = known_q.where(HealthBucket.service == service)
    names = set(db.scalars(known_q)) | set(agg) | set(unresolved)

    services = []
    for name in names:
        total, err, warn, lsum, lcnt, lmax = agg.get(name, (0, 0, 0, 0.0, 0, None))
        total, err, warn, lcnt = int(total or 0), int(err or 0), int(warn or 0), int(lcnt or 0)
        inc = unresolved.get(name, {"critical": 0, "warning": 0})
        rate = _rate(err, total)
        if inc["critical"]:
            status = "critical"
        elif inc["warning"] or rate >= DEGRADED_ERROR_RATE:
            status = "degraded"
        elif total:
            status = "healthy"
        else:
            status = "idle"
        services.append(
            {
                "service": name,
                "status": status,
                "logs": total,
                "errors": err,
                "warnings": warn,
                "error_rate": rate,
                "avg_latency_ms": round(lsum / lcnt, 1) if lcnt else None,
                "p95_latency_ms": _p95(samples.get(name, [])),
                "max_latency_ms": lmax,
                "open_critical": inc["critical"],
                "open_warning": inc["warning"],
            }
        )
    services.sort(key=lambda s: (STATUS_ORDER[s["status"]], s["service"]))

    tot = sum(s["logs"] for s in services)
    errs = sum(s["errors"] for s in services)
    all_lat = [v for vals in samples.values() for v in vals]
    lsum_all = sum((agg[s][3] or 0.0) for s in agg)
    lcnt_all = sum(int(agg[s][4] or 0) for s in agg)

    wh_q = select(WebhookDelivery.success, func.count()).group_by(WebhookDelivery.success)
    wh = {bool(ok): n for ok, n in db.execute(wh_q)}

    return {
        "start": bucket_start,
        "end": end,
        "minutes": minutes,
        "latest_log_at": db.scalar(select(func.max(LogEntry.timestamp))),
        "totals": {
            "logs": tot,
            "errors": errs,
            "error_rate": _rate(errs, tot),
            "avg_latency_ms": round(lsum_all / lcnt_all, 1) if lcnt_all else None,
            "p95_latency_ms": _p95(all_lat),
        },
        "incidents": {
            "open_critical": sum(s["open_critical"] for s in services),
            "open_warning": sum(s["open_warning"] for s in services),
        },
        "webhooks": {"sent": wh.get(True, 0), "failed": wh.get(False, 0)},
        "status_counts": {k: sum(1 for s in services if s["status"] == k) for k in STATUS_ORDER},
        "thresholds": {
            "error_rate_threshold": get_settings().thresholds.error_rate_threshold,
            "degraded_error_rate": DEGRADED_ERROR_RATE,
        },
        "services": services,
        "features": {
            "ml_detector": get_settings().thresholds.ml_enabled,
            "ai_summary": get_settings().ai_summary_enabled,
            "write_auth": auth_enabled(),
        },
    }
