"""Health trend endpoints (error rate and latency per service over time)."""

from datetime import datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.errors import ApiError
from app.schemas import ServiceTrend, SummaryResponse, TrendPoint, TrendsResponse
from app.services.aggregator import compute_trends
from app.services.summary import compute_summary
from app.timeutil import to_naive_utc, utcnow

router = APIRouter(prefix="/api/v1/health", tags=["health"])


@router.get("/trends", response_model=TrendsResponse, summary="Error rate and latency per service per window")
def trends(
    service: str | None = Query(None, description="Limit to one service"),
    minutes: int = Query(60, ge=1, le=1440, description="How far back to look"),
    window: int = Query(5, ge=1, le=60, description="Window size in minutes"),
    until: datetime | None = Query(None, description="End of the range (default: now)"),
    db: Session = Depends(get_db),
) -> TrendsResponse:
    if window > minutes:
        raise ApiError(422, "invalid_window", f"window ({window}m) cannot be larger than minutes ({minutes}m)")
    end = to_naive_utc(until) if until else utcnow()
    svc = service.strip().lower() if service else None
    start, stop, series = compute_trends(db, end=end, minutes=minutes, window=window, service=svc)
    return TrendsResponse(
        window_minutes=window,
        start=start,
        end=stop,
        services=[ServiceTrend(service=s, points=[TrendPoint(**p) for p in pts]) for s, pts in series.items()],
    )


@router.get("/summary", response_model=SummaryResponse, summary="KPIs and health status per service")
def summary(
    service: str | None = Query(None, description="Limit to one service"),
    minutes: int = Query(60, ge=1, le=1440, description="Range to summarise"),
    until: datetime | None = Query(None, description="End of the range (default: now)"),
    db: Session = Depends(get_db),
) -> SummaryResponse:
    """Status per service: **critical** with an unresolved critical incident; **degraded** with an
    unresolved warning or an error rate of 5% or more in the range; **healthy** with traffic and
    neither; **idle** with no logs in the range. Incidents count whatever their time, until resolved."""
    end = to_naive_utc(until) if until else utcnow()
    svc = service.strip().lower() if service else None
    return SummaryResponse(**compute_summary(db, end=end, minutes=minutes, service=svc))
