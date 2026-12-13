"""Effective detection thresholds: config defaults -> global override ("*") -> service override."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import DetectionThresholds, get_settings
from app.models import DetectionSetting

GLOBAL_KEY = "*"
THRESHOLD_FIELDS = tuple(DetectionThresholds.model_fields)


def normalize_key(service: str) -> str:
    """Accept "*" or "default" for the global override; service names are lower-case."""
    s = service.strip().lower()
    return GLOBAL_KEY if s in ("*", "default") else s


def _clean(overrides: dict | None) -> dict:
    return {k: v for k, v in (overrides or {}).items() if k in THRESHOLD_FIELDS}


def get_overrides(db: Session) -> dict[str, dict]:
    return {row.service: _clean(row.overrides) for row in db.scalars(select(DetectionSetting))}


def merged_values(db: Session, service: str, extra: dict | None = None) -> dict:
    """Plain dict of the layered values for ``service`` (``extra`` is applied last)."""
    key = normalize_key(service)
    values = get_settings().thresholds.model_dump()
    rows = {r.service: r for r in db.scalars(select(DetectionSetting).where(DetectionSetting.service.in_({GLOBAL_KEY, key})))}
    if GLOBAL_KEY in rows:
        values.update(_clean(rows[GLOBAL_KEY].overrides))
    if key != GLOBAL_KEY and key in rows:
        values.update(_clean(rows[key].overrides))
    values.update(_clean(extra))
    return values


def effective_thresholds(db: Session, service: str) -> DetectionThresholds:
    # Stored overrides were validated when written, so a plain copy is enough here.
    return get_settings().thresholds.model_copy(update=merged_values(db, service))
