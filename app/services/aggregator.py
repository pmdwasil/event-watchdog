"""Minute-bucket roll-ups (write side) and windowed trends (read side)."""

import math
from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.models import ERROR_LEVELS, WARN_LEVELS, HealthBucket, LogEntry
from app.schemas import LogEntryIn
from app.timeutil import floor_minute, floor_window

BucketKey = tuple[str, datetime]


def aggregate(db: Session, entries: list[LogEntryIn]) -> set[BucketKey]:
    """Add the entries' counts to their (service, minute) buckets. Returns the buckets touched.

    Uses SQLite ``INSERT ... ON CONFLICT DO UPDATE`` so repeated ingests into the same
    minute add up instead of overwriting each other. The caller commits.
    """
    acc: dict[BucketKey, dict] = defaultdict(
        lambda: {"total": 0, "err": 0, "warn": 0, "lsum": 0.0, "lcnt": 0, "lmax": None}
    )
    for e in entries:
        a = acc[(e.service, floor_minute(e.timestamp))]
        a["total"] += 1
        if e.level in ERROR_LEVELS:
            a["err"] += 1
        elif e.level in WARN_LEVELS:
            a["warn"] += 1
        if e.response_time_ms is not None:
            a["lsum"] += e.response_time_ms
            a["lcnt"] += 1
            a["lmax"] = e.response_time_ms if a["lmax"] is None else max(a["lmax"], e.response_time_ms)

    if not acc:
        return set()

    rows = [
        {
            "service": svc,
            "bucket_start": minute,
            "total_count": a["total"],
            "error_count": a["err"],
            "warn_count": a["warn"],
            "latency_sum": a["lsum"],
            "latency_count": a["lcnt"],
            "latency_max": a["lmax"],
        }
        for (svc, minute), a in acc.items()
    ]
    stmt = sqlite_insert(HealthBucket)
    ex = stmt.excluded
    stmt = stmt.on_conflict_do_update(
        index_elements=["service", "bucket_start"],
        set_={
            "total_count": HealthBucket.total_count + ex.total_count,
            "error_count": HealthBucket.error_count + ex.error_count,
            "warn_count": HealthBucket.warn_count + ex.warn_count,
            "latency_sum": HealthBucket.latency_sum + ex.latency_sum,
            "latency_count": HealthBucket.latency_count + ex.latency_count,
            # SQLite's two-argument max() returns NULL if either side is NULL, hence the coalesce.
            "latency_max": func.max(
                func.coalesce(HealthBucket.latency_max, ex.latency_max),
                func.coalesce(ex.latency_max, HealthBucket.latency_max),
            ),
        },
    )
    db.execute(stmt, rows)
    return set(acc.keys())


def _p95(values: list[float]) -> float | None:
    """Nearest-rank 95th percentile."""
    if not values:
        return None
    s = sorted(values)
    return s[max(0, math.ceil(0.95 * len(s)) - 1)]


def compute_trends(
    db: Session,
    end: datetime,
    minutes: int,
    window: int,
    service: str | None = None,
) -> tuple[datetime, datetime, dict[str, list[dict]]]:
    """Roll minute buckets into ``window``-minute points covering the last ``minutes`` up to ``end``.

    Every service gets the same, gap-free list of windows (empty windows are zeros), so
    charts line up. p95 latency is computed from the raw log entries in each window.
    """
    last = floor_window(end, window)
    n = max(1, math.ceil(minutes / window))
    first = last - timedelta(minutes=window * (n - 1))
    stop = last + timedelta(minutes=window)
    starts = [first + timedelta(minutes=window * i) for i in range(n)]

    q = select(HealthBucket).where(HealthBucket.bucket_start >= first, HealthBucket.bucket_start < stop)
    if service:
        q = q.where(HealthBucket.service == service)

    blank = lambda: {"total": 0, "err": 0, "warn": 0, "lsum": 0.0, "lcnt": 0, "lmax": None}  # noqa: E731
    acc: dict[str, dict[datetime, dict]] = defaultdict(dict)
    for b in db.scalars(q):
        w = acc[b.service].setdefault(floor_window(b.bucket_start, window), blank())
        w["total"] += b.total_count
        w["err"] += b.error_count
        w["warn"] += b.warn_count
        w["lsum"] += b.latency_sum
        w["lcnt"] += b.latency_count
        if b.latency_max is not None:
            w["lmax"] = b.latency_max if w["lmax"] is None else max(w["lmax"], b.latency_max)

    if service and service not in acc:
        acc[service] = {}

    lat_q = select(LogEntry.service, LogEntry.timestamp, LogEntry.response_time_ms).where(
        LogEntry.timestamp >= first,
        LogEntry.timestamp < stop,
        LogEntry.response_time_ms.is_not(None),
    )
    if service:
        lat_q = lat_q.where(LogEntry.service == service)
    samples: dict[tuple[str, datetime], list[float]] = defaultdict(list)
    for svc, ts, rt in db.execute(lat_q):
        samples[(svc, floor_window(ts, window))].append(rt)

    result: dict[str, list[dict]] = {}
    for svc in sorted(acc):
        points = []
        for ws in starts:
            w = acc[svc].get(ws, blank())
            points.append(
                {
                    "window_start": ws,
                    "total": w["total"],
                    "errors": w["err"],
                    "warnings": w["warn"],
                    "error_rate": round(w["err"] / w["total"], 4) if w["total"] else 0.0,
                    "avg_latency_ms": round(w["lsum"] / w["lcnt"], 2) if w["lcnt"] else None,
                    "p95_latency_ms": _p95(samples.get((svc, ws), [])),
                    "max_latency_ms": w["lmax"],
                }
            )
        result[svc] = points
    return first, stop, result
