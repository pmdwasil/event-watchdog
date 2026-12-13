"""Store parsed entries and update the minute buckets in one transaction."""

from sqlalchemy import insert
from sqlalchemy.orm import Session

from app.models import LogEntry
from app.schemas import LogEntryIn
from app.services.aggregator import BucketKey, aggregate
from app.services.parser import fingerprint, make_template
from app.timeutil import utcnow


def store_entries(db: Session, items: list[tuple[LogEntryIn, str | None]]) -> set[BucketKey]:
    """Insert ``(entry, raw_line)`` pairs, roll them into buckets, commit.

    Returns the (service, minute) buckets that changed; the detector (Phase 3) re-scores these.
    """
    if not items:
        return set()
    now = utcnow()
    rows = []
    for entry, raw in items:
        template = make_template(entry.message)
        rows.append(
            {
                "timestamp": entry.timestamp,
                "service": entry.service,
                "level": entry.level,
                "message": entry.message,
                "response_time_ms": entry.response_time_ms,
                "fingerprint": fingerprint(template),
                "template": template,
                "raw": raw,
                "ingested_at": now,
            }
        )
    try:
        db.execute(insert(LogEntry), rows)
        touched = aggregate(db, [e for e, _ in items])
        db.commit()
    except Exception:
        db.rollback()
        raise
    return touched
