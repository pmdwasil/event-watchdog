"""Log ingest, upload and query endpoints."""

import logging
from datetime import datetime
from pathlib import PurePath

from fastapi import APIRouter, BackgroundTasks, Depends, File, Query, Request, UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.security import WRITE_AUTH
from app.errors import ApiError
from app.models import ERROR_LEVELS, LogEntry
from app.schemas import (
    DetectionEventOut,
    IngestRequest,
    IngestResult,
    LineError,
    LogEntryOut,
    LogPage,
    SignatureOut,
    normalize_level,
)
from app.services.detector import DetectionEvent, detect
from app.services.ingest import store_entries
from app.services.notifier import notify_events, wants_notification, local_base_url
from app.services.parser import parse_lines
from app.timeutil import to_naive_utc

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/logs", tags=["logs"])

MAX_REPORTED_ERRORS = 50
READ_CHUNK = 64 * 1024


def _detect(db: Session, touched: set, background: BackgroundTasks, request: Request) -> list[DetectionEvent]:
    """Run detection on the buckets an ingest touched, then queue webhook alerts for new or
    escalated incidents (sent after the response). The logs are already committed, so a
    detector failure is logged and reported as "no anomalies" instead of failing the ingest."""
    try:
        events = detect(db, touched)
    except Exception:  # pragma: no cover - defensive
        db.rollback()
        log.exception("anomaly detection failed for %d bucket(s)", len(touched))
        return []
    if wants_notification(events):
        background.add_task(notify_events, events, str(request.base_url), local_base_url(request))
    return events


def _result(received: int, stored: int, errors: list[dict], touched: set, events: list[DetectionEvent]) -> IngestResult:
    return IngestResult(
        received=received,
        stored=stored,
        failed=len(errors),
        buckets_updated=len(touched),
        errors=[LineError(**e) for e in errors[:MAX_REPORTED_ERRORS]],
        anomalies=[DetectionEventOut(**e.__dict__) for e in events],
    )


@router.post("/ingest", dependencies=[WRITE_AUTH], response_model=IngestResult, summary="Ingest structured entries and/or raw lines")
def ingest(
    body: IngestRequest, background: BackgroundTasks, request: Request, db: Session = Depends(get_db)
) -> IngestResult:
    """Structured ``entries`` are validated strictly: one bad entry rejects the request with 422.
    Raw ``lines`` are parsed one by one: bad lines are reported in ``errors`` and the rest are stored.
    """
    parsed, errors = parse_lines(body.lines, start=0)
    items = [(e, None) for e in body.entries] + parsed
    received = len(body.entries) + sum(1 for line in body.lines if line.strip())

    if not items:
        raise ApiError(
            422, "no_valid_lines", "None of the submitted lines could be parsed", errors[:MAX_REPORTED_ERRORS]
        )
    touched = store_entries(db, items)
    return _result(received, len(items), errors, touched, _detect(db, touched, background, request))


@router.post("/upload", dependencies=[WRITE_AUTH], response_model=IngestResult, summary="Upload a log file (JSON lines or plain text)")
async def upload(
    request: Request,
    background: BackgroundTasks,
    file: UploadFile = File(..., description="UTF-8 log file: .log, .txt, .jsonl, .ndjson or .json"),
    db: Session = Depends(get_db),
) -> IngestResult:
    settings = get_settings()
    limit = settings.max_upload_bytes
    limit_text = f"{limit / (1024 * 1024):.1f} MB" if limit >= 1024 * 1024 else f"{limit} bytes"

    # Fast reject from the header; the streamed byte count below is the real guard.
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit + READ_CHUNK:
        raise ApiError(413, "file_too_large", f"File exceeds the {limit_text} upload limit")

    suffix = PurePath(file.filename or "").suffix.lower()
    if suffix and suffix not in settings.allowed_upload_extensions:
        raise ApiError(
            415,
            "unsupported_file_type",
            f"'{suffix}' files are not accepted; use one of {', '.join(settings.allowed_upload_extensions)}",
        )

    data = bytearray()
    while chunk := await file.read(READ_CHUNK):
        data += chunk
        if len(data) > limit:
            raise ApiError(413, "file_too_large", f"File exceeds the {limit_text} upload limit")
    if not data.strip():
        raise ApiError(422, "empty_file", "The uploaded file is empty")

    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ApiError(
            422, "invalid_encoding", f"File is not valid UTF-8 text (bad byte at position {exc.start})"
        ) from None

    lines = text.splitlines()
    parsed, errors = parse_lines(lines, start=1)
    if not parsed:
        raise ApiError(
            422, "no_valid_lines", "None of the lines in the file could be parsed", errors[:MAX_REPORTED_ERRORS]
        )
    if len(parsed) > settings.max_batch_size * 20:  # ~100k lines at the default batch size
        raise ApiError(413, "too_many_lines", "File has too many lines; split it into smaller files")

    touched = store_entries(db, [(e, raw) for e, raw in parsed])
    return _result(len(parsed) + len(errors), len(parsed), errors, touched, _detect(db, touched, background, request))


@router.get("", response_model=LogPage, summary="Query stored logs")
def list_logs(
    service: str | None = Query(None, description="Exact service name"),
    level: str | None = Query(None, description="Exact level (aliases such as WARNING accepted)"),
    since: datetime | None = Query(None, description="ISO timestamp, inclusive"),
    until: datetime | None = Query(None, description="ISO timestamp, exclusive"),
    q: str | None = Query(None, min_length=1, max_length=200, description="Substring match on message"),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> LogPage:
    conds = []
    if service:
        conds.append(LogEntry.service == service.strip().lower())
    if level:
        try:
            conds.append(LogEntry.level == normalize_level(level))
        except ValueError as exc:
            raise ApiError(422, "invalid_level", str(exc)) from None
    if since:
        conds.append(LogEntry.timestamp >= to_naive_utc(since))
    if until:
        conds.append(LogEntry.timestamp < to_naive_utc(until))
    if q:
        conds.append(LogEntry.message.contains(q, autoescape=True))

    total = db.scalar(select(func.count()).select_from(LogEntry).where(*conds)) or 0
    rows = db.scalars(
        select(LogEntry).where(*conds).order_by(LogEntry.timestamp.desc(), LogEntry.id.desc()).limit(limit).offset(offset)
    ).all()
    return LogPage(total=total, limit=limit, offset=offset, items=[LogEntryOut.model_validate(r) for r in rows])


@router.get("/signatures", response_model=list[SignatureOut], summary="Top error signatures")
def signatures(
    service: str | None = Query(None),
    since: datetime | None = Query(None, description="Only count errors at or after this time"),
    limit: int = Query(20, ge=1, le=200),
    db: Session = Depends(get_db),
) -> list[SignatureOut]:
    """Groups ERROR and CRITICAL lines by their masked message template."""
    conds = [LogEntry.level.in_(ERROR_LEVELS)]
    if service:
        conds.append(LogEntry.service == service.strip().lower())
    if since:
        conds.append(LogEntry.timestamp >= to_naive_utc(since))

    count = func.count().label("count")
    rows = db.execute(
        select(
            LogEntry.fingerprint,
            LogEntry.service,
            func.min(LogEntry.template),
            count,
            func.max(LogEntry.timestamp),
            func.max(LogEntry.message),
        )
        .where(*conds)
        .group_by(LogEntry.fingerprint, LogEntry.service)
        .order_by(count.desc())
        .limit(limit)
    ).all()
    return [
        SignatureOut(fingerprint=fp, service=svc, template=tpl, count=n, last_seen=last, sample=sample)
        for fp, svc, tpl, n, last, sample in rows
    ]
