"""Runtime detection thresholds, globally ("*" or "default") or per service."""

import re

from fastapi import APIRouter, Depends, Path
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.config import DetectionThresholds, get_settings
from app.database import get_db
from app.security import WRITE_AUTH
from app.errors import ApiError
from app.models import DetectionSetting
from app.schemas import SERVICE_PATTERN, EffectiveThresholds, ThresholdsOverview, ThresholdsUpdate
from app.services.thresholds import GLOBAL_KEY, effective_thresholds, get_overrides, merged_values, normalize_key
from app.timeutil import utcnow

router = APIRouter(prefix="/api/v1/settings/detection", tags=["settings"])

ServiceKey = Path(..., description="Service name, or 'default' / '*' for all services")


def _key(service: str) -> str:
    key = normalize_key(service)
    if key != GLOBAL_KEY and not re.match(SERVICE_PATTERN, key):
        raise ApiError(422, "invalid_service", f"'{service}' is not a valid service name")
    return key


def _view(db: Session, key: str) -> EffectiveThresholds:
    return EffectiveThresholds(
        service=key,
        effective=effective_thresholds(db, key).model_dump(),
        overrides=get_overrides(db).get(key, {}),
    )


@router.get("", response_model=ThresholdsOverview, summary="Defaults and every override")
def overview(db: Session = Depends(get_db)) -> ThresholdsOverview:
    return ThresholdsOverview(defaults=get_settings().thresholds.model_dump(), overrides=get_overrides(db))


@router.get("/{service}", response_model=EffectiveThresholds, summary="Effective thresholds for a service")
def get_service(service: str = ServiceKey, db: Session = Depends(get_db)) -> EffectiveThresholds:
    return _view(db, _key(service))


@router.put("/{service}", dependencies=[WRITE_AUTH], response_model=EffectiveThresholds, summary="Override thresholds (partial)")
def put_service(body: ThresholdsUpdate, service: str = ServiceKey, db: Session = Depends(get_db)) -> EffectiveThresholds:
    key = _key(service)
    changes = body.model_dump(exclude_none=True)
    if not changes:
        raise ApiError(422, "empty_update", "Send at least one threshold to change")

    # Validate the combined result (for example, z_critical must not be below z_threshold).
    try:
        DetectionThresholds(**merged_values(db, key, changes))
    except ValidationError as exc:
        details = [{"field": ".".join(map(str, e["loc"])) or "thresholds", "message": e["msg"].removeprefix("Value error, ")} for e in exc.errors()]
        raise ApiError(422, "invalid_thresholds", "The combined thresholds are not valid", details) from None

    row = db.get(DetectionSetting, key)
    if row is None:
        row = DetectionSetting(service=key, overrides={})
        db.add(row)
    row.overrides = {**(row.overrides or {}), **changes}  # new dict so the JSON column is marked dirty
    row.updated_at = utcnow()
    db.commit()
    return _view(db, key)


@router.delete("/{service}", dependencies=[WRITE_AUTH], response_model=EffectiveThresholds, summary="Remove a service's overrides")
def delete_service(service: str = ServiceKey, db: Session = Depends(get_db)) -> EffectiveThresholds:
    key = _key(service)
    row = db.get(DetectionSetting, key)
    if row is None:
        raise ApiError(404, "override_not_found", f"No overrides are set for '{key}'")
    db.delete(row)
    db.commit()
    return _view(db, key)
