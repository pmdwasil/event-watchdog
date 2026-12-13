"""Time helpers. All datetimes are stored in SQLite as naive UTC."""

from datetime import datetime, timedelta, timezone

EPOCH = datetime(1970, 1, 1)


def utcnow() -> datetime:
    """Current time as naive UTC."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_naive_utc(dt: datetime) -> datetime:
    """Convert an aware datetime to naive UTC; naive datetimes are assumed to be UTC already."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def as_aware_utc(dt: datetime | None) -> datetime | None:
    """Attach UTC to a stored naive datetime for API output."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def floor_minute(dt: datetime) -> datetime:
    return dt.replace(second=0, microsecond=0)


def floor_window(dt: datetime, window_minutes: int) -> datetime:
    """Align a naive-UTC datetime down to a multiple of ``window_minutes`` since the epoch."""
    step = window_minutes * 60
    seconds = int((dt - EPOCH).total_seconds())
    return EPOCH + timedelta(seconds=(seconds // step) * step)
