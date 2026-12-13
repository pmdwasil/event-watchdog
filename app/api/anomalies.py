"""Anomaly incidents: list, inspect, acknowledge/resolve, re-run detection."""

from datetime import datetime, timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.security import WRITE_AUTH
from app.errors import ApiError
from app.models import Incident
from app.schemas import (
    DetectionEventOut,
    DetectRequest,
    DetectResult,
    IncidentKind,
    IncidentOut,
    IncidentPage,
    IncidentStatus,
    IncidentUpdate,
    Severity,
)
from app.services import ai_summary
from app.services.detector import detect_range
from app.services.notifier import notify_events, wants_notification, local_base_url
from app.timeutil import to_naive_utc, utcnow

router = APIRouter(prefix="/api/v1/anomalies", tags=["anomalies"])


def _get(db: Session, incident_id: int) -> Incident:
    inc = db.get(Incident, incident_id)
    if inc is None:
        raise ApiError(404, "incident_not_found", f"No incident with id {incident_id}")
    return inc


@router.get("", response_model=IncidentPage, summary="List anomaly incidents (newest first)")
def list_incidents(
    status: IncidentStatus | None = Query(None),
    service: str | None = Query(None),
    kind: IncidentKind | None = Query(None),
    severity: Severity | None = Query(None),
    since: datetime | None = Query(None, description="Incidents last seen at or after this time"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> IncidentPage:
    conds = []
    if status:
        conds.append(Incident.status == status)
    if service:
        conds.append(Incident.service == service.strip().lower())
    if kind:
        conds.append(Incident.kind == kind)
    if severity:
        conds.append(Incident.severity == severity)
    if since:
        conds.append(Incident.last_seen_at >= to_naive_utc(since))
    total = db.scalar(select(func.count()).select_from(Incident).where(*conds)) or 0
    rows = db.scalars(
        select(Incident).where(*conds).order_by(Incident.last_seen_at.desc(), Incident.id.desc()).limit(limit).offset(offset)
    ).all()
    return IncidentPage(total=total, limit=limit, offset=offset, items=[IncidentOut.model_validate(r) for r in rows])


@router.get("/{incident_id}", response_model=IncidentOut, summary="One incident")
def get_incident(incident_id: int, db: Session = Depends(get_db)) -> IncidentOut:
    return IncidentOut.model_validate(_get(db, incident_id))


@router.patch("/{incident_id}", dependencies=[WRITE_AUTH], response_model=IncidentOut, summary="Acknowledge, resolve or reopen")
def update_incident(incident_id: int, body: IncidentUpdate, db: Session = Depends(get_db)) -> IncidentOut:
    inc = _get(db, incident_id)
    now = utcnow()
    inc.status = body.status
    if body.status == "acknowledged":
        inc.acknowledged_at = inc.acknowledged_at or now
        inc.resolved_at = None
    elif body.status == "resolved":
        inc.resolved_at = now
    else:  # reopened
        inc.resolved_at = None
    inc.updated_at = now
    db.commit()
    return IncidentOut.model_validate(inc)


@router.post("/{incident_id}/summarize", dependencies=[WRITE_AUTH], response_model=IncidentOut,
             summary="Write (or rewrite) the AI summary for an incident")
def summarize_incident(incident_id: int, db: Session = Depends(get_db)) -> IncidentOut:
    """Asks Claude for a probable cause, evidence, impact and next steps, and stores it on the
    incident. Needs WATCHDOG_AI_SUMMARY_ENABLED=true and Anthropic credentials. A failed call
    is stored too (``ai_summary.status == "error"``), so this returns 200 with the reason."""
    if not ai_summary.is_enabled():
        raise ApiError(409, "ai_summary_disabled",
                       "AI summaries are off. Set WATCHDOG_AI_SUMMARY_ENABLED=true and ANTHROPIC_API_KEY, then restart.")
    inc = _get(db, incident_id)
    ai_summary.summarize(db, inc)
    return IncidentOut.model_validate(inc)


@router.post("/detect", dependencies=[WRITE_AUTH], response_model=DetectResult, summary="Re-run detection over a time range")
def run_detection(
    background: BackgroundTasks, request: Request, body: DetectRequest | None = None, db: Session = Depends(get_db)
) -> DetectResult:
    """Detection already runs on every ingest; use this after changing thresholds.
    Re-running is safe: findings merge into the existing incidents, and only new or
    escalated incidents send webhook alerts."""
    body = body or DetectRequest()
    end = to_naive_utc(body.until) if body.until else utcnow()
    start = end - timedelta(minutes=body.minutes)
    service = body.service.strip().lower() if body.service else None
    scanned, events = detect_range(db, start, end, service)
    if wants_notification(events):
        background.add_task(notify_events, events, str(request.base_url), local_base_url(request))
    return DetectResult(buckets_scanned=scanned, events=[DetectionEventOut(**e.__dict__) for e in events])
