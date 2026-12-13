"""Behaviour-anomaly detector: an Isolation Forest per service, trained on per-minute features.

The rule detectors in ``detector.py`` each watch one signal against a threshold. This model
looks at all of a service's signals together and learns what an ordinary minute looks like
from the service's own recent history (no labels needed). It catches combined, moderate
changes that stay under every individual threshold, for example latency up 2x while volume
halves.

How it works
------------
* Features per minute: request volume, error rate, warning rate, average latency, max
  latency and the number of distinct error templates. Counts and latencies are log-scaled
  so that "twice as slow" means the same thing on a fast and a slow service.
* Training: the last ``ml_training_minutes`` minutes before the minute being scored, once at
  least ``ml_min_training_minutes`` exist. A trained model is reused until
  ``ml_retrain_minutes`` newer minutes have arrived.
* Scoring: a minute is only scored once it is complete (the service has logged in a later
  minute), so a half-filled current minute isn't mistaken for a traffic drop.
* Features are smoothed: each minute is described by the ``ml_window_minutes`` minutes that
  end with it, so a handful of extra errors in a quiet minute isn't "new behaviour".
* An alert needs ``ml_sustained_minutes`` consecutive minutes whose Isolation Forest score
  (0.5 = ordinary, towards 1 = easy to isolate) is at least ``ml_score_threshold``.
  Measured on simulated traffic: normal minutes never stayed above 0.57 for 3 minutes, while
  a brownout held 0.69 or more.
* Explanation and a second gate: each feature is compared to its training median with a
  robust z-score (median / MAD). At least one feature must be clearly worse (z >= 3 upwards,
  or either way for volume), so a minute that is unusual only because it is *healthier*
  than normal doesn't alert. Up to three such features are named in the summary, for
  example "volume 0.5x normal (38 vs 75), warning rate 12.4% vs 3.1% normal".
"""

from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

import numpy as np
from sklearn.ensemble import IsolationForest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import DetectionThresholds
from app.models import ERROR_LEVELS, HealthBucket, LogEntry

log = logging.getLogger(__name__)

ONE_MIN = timedelta(minutes=1)
FEATURES = ("volume", "error_rate", "warn_rate", "avg_latency_ms", "max_latency_ms", "error_templates")
LABELS = {
    "volume": "volume",
    "error_rate": "error rate",
    "warn_rate": "warning rate",
    "avg_latency_ms": "avg latency",
    "max_latency_ms": "max latency",
    "error_templates": "distinct errors",
}
_LOG_SCALED = {"volume", "avg_latency_ms", "max_latency_ms", "error_templates"}
_RATES = {"error_rate", "warn_rate"}
EXPLAIN_MIN_Z = 3.0  # a feature is named in the explanation when its robust z reaches this
N_TREES = 200


@dataclass
class _Model:
    forest: IsolationForest
    trained_until: datetime  # last minute included in training
    minutes: int  # how many minutes it learned from
    medians: np.ndarray  # per feature, transformed scale
    scales: np.ndarray  # robust std (1.4826 * MAD, floored), transformed scale
    raw_medians: dict[str, float]  # per feature, original units
    median_train_score: float
    config: tuple


_models: dict[str, _Model] = {}
_lock = threading.Lock()
last_closed: dict[str, datetime] = {}  # newest complete minute already scored, per service (see detector)


def reset_models() -> None:
    """Forget every trained model (used by tests and when the database is replaced)."""
    with _lock:
        _models.clear()
        last_closed.clear()


def _config_key(th: DetectionThresholds) -> tuple:
    return (th.ml_training_minutes, th.ml_min_training_minutes, th.ml_retrain_minutes, th.ml_window_minutes)


def _minute_stats(db: Session, service: str, start: datetime, end: datetime) -> dict[datetime, tuple]:
    """Per-minute counts for [start, end]: (total, errors, warns, lat_sum, lat_count, lat_max, templates)."""
    stats: dict[datetime, list] = {
        b.bucket_start: [b.total_count, b.error_count, b.warn_count, b.latency_sum, b.latency_count, b.latency_max, 0]
        for b in db.scalars(
            select(HealthBucket).where(
                HealthBucket.service == service,
                HealthBucket.bucket_start >= start,
                HealthBucket.bucket_start <= end,
            )
        )
    }
    minute_expr = func.strftime("%Y-%m-%d %H:%M", LogEntry.timestamp)
    for m, n in db.execute(
        select(minute_expr, func.count(func.distinct(LogEntry.fingerprint)))
        .where(
            LogEntry.service == service,
            LogEntry.level.in_(ERROR_LEVELS),
            LogEntry.timestamp >= start,
            LogEntry.timestamp < end + ONE_MIN,
        )
        .group_by(minute_expr)
    ):
        t = datetime.strptime(m, "%Y-%m-%d %H:%M")
        if t in stats:
            stats[t][6] = n
    return {t: tuple(v) for t, v in stats.items()}


def _raw_features(db: Session, service: str, start: datetime, end: datetime, first_seen: datetime,
                  window: int) -> dict[datetime, dict[str, float | None]]:
    """Raw features for every minute in [start, end]. Each minute's features summarise the
    ``window`` minutes ending with it (no earlier than ``first_seen``), which smooths out the
    noise of small per-minute counts; minutes with no traffic count as zero."""
    stats = _minute_stats(db, service, start - timedelta(minutes=window - 1), end)
    empty = (0, 0, 0, 0.0, 0, None, 0)
    out: dict[datetime, dict[str, float | None]] = {}
    t = start
    while t <= end:
        mins = [stats.get(t - timedelta(minutes=k), empty) for k in range(window)
                if t - timedelta(minutes=k) >= first_seen] or [empty]
        total = sum(m[0] for m in mins)
        lat_count = sum(m[4] for m in mins)
        maxes = [m[5] for m in mins if m[4]]
        out[t] = {
            "volume": total / len(mins),
            "error_rate": sum(m[1] for m in mins) / total if total else 0.0,
            "warn_rate": sum(m[2] for m in mins) / total if total else 0.0,
            "avg_latency_ms": sum(m[3] for m in mins) / lat_count if lat_count else None,
            "max_latency_ms": sum(maxes) / len(maxes) if maxes else None,
            "error_templates": sum(m[6] for m in mins) / len(mins),
        }
        t += ONE_MIN
    return out


def _transform(rows: list[dict[str, float | None]], fill: dict[str, float] | None = None) -> np.ndarray:
    """Feature matrix on the model's scale. Missing latencies take the ``fill`` value
    (the training median), so a quiet minute isn't treated as infinitely fast."""
    m = np.empty((len(rows), len(FEATURES)))
    for i, r in enumerate(rows):
        for j, f in enumerate(FEATURES):
            v = r[f]
            if v is None:
                v = (fill or {}).get(f, 0.0)
            m[i, j] = math.log1p(v) if f in _LOG_SCALED else v
    return m


def _train(db: Session, service: str, until: datetime, first_seen: datetime, th: DetectionThresholds) -> _Model | None:
    start = max(first_seen, until - timedelta(minutes=th.ml_training_minutes - 1))
    raw = _raw_features(db, service, start, until, first_seen, th.ml_window_minutes)
    rows = list(raw.values())
    if len(rows) < th.ml_min_training_minutes:
        return None
    raw_medians = {}
    for f in FEATURES:
        vals = [r[f] for r in rows if r[f] is not None]
        raw_medians[f] = float(np.median(vals)) if vals else 0.0
    X = _transform(rows, raw_medians)
    forest = IsolationForest(n_estimators=N_TREES, max_samples=min(256, len(rows)), random_state=0)
    forest.fit(X)
    train_scores = -forest.score_samples(X)
    medians = np.median(X, axis=0)
    mad = np.median(np.abs(X - medians), axis=0) * 1.4826
    # Floors keep a perfectly steady feature from turning tiny changes into huge z-scores:
    # 0.05 on the log scale is about 5%, and one percentage point for rates.
    floors = np.array([0.01 if f in _RATES else 0.05 for f in FEATURES])
    return _Model(
        forest=forest,
        trained_until=until,
        minutes=len(rows),
        medians=medians,
        scales=np.maximum(mad, floors),
        raw_medians=raw_medians,
        median_train_score=float(np.median(train_scores)),
        config=_config_key(th),
    )


def _model_for(db: Session, service: str, minute: datetime, first_seen: datetime, th: DetectionThresholds) -> _Model | None:
    """A model trained on history strictly before ``minute``; reused while it's fresh."""
    until = minute - ONE_MIN
    with _lock:
        m = _models.get(service)
    fresh = (
        m is not None
        and m.config == _config_key(th)
        and m.trained_until <= until  # never score a minute the model trained on
        and until - m.trained_until < timedelta(minutes=th.ml_retrain_minutes)
    )
    if fresh:
        return m
    m = _train(db, service, until, first_seen, th)
    if m is not None:
        with _lock:
            _models[service] = m
    return m


def _fmt(f: str, v: float) -> str:
    if f in _RATES:
        return f"{v * 100:.1f}%"
    if f in ("avg_latency_ms", "max_latency_ms"):
        return f"{v:.0f}ms"
    return f"{v:.0f}"


def explain(model: _Model, raw: dict[str, float | None]) -> list[dict]:
    """Features ranked by how far they are from normal, most deviant first."""
    x = _transform([raw], model.raw_medians)[0]
    z = (x - model.medians) / model.scales
    out = []
    for j, f in enumerate(FEATURES):
        v = raw[f] if raw[f] is not None else model.raw_medians[f]
        normal = model.raw_medians[f]
        ratio = (v / normal) if normal > 0 else None
        out.append({
            "feature": f,
            "value": round(v, 4),
            "normal": round(normal, 4),
            "ratio": round(ratio, 2) if ratio is not None else None,
            "z": round(float(z[j]), 2),
        })
    out.sort(key=lambda d: abs(d["z"]), reverse=True)
    return out


def is_worse(d: dict) -> bool:
    """A feature counts against the service when it moved at least EXPLAIN_MIN_Z robust
    standard deviations in the harmful direction: any big change in volume (a drop can mean
    clients can't reach it, a surge can mean retries), otherwise only upwards."""
    if d["feature"] == "volume":
        return abs(d["z"]) >= EXPLAIN_MIN_Z
    return d["z"] >= EXPLAIN_MIN_Z


def _describe(d: dict) -> str:
    f, label = d["feature"], LABELS[d["feature"]]
    if f in _RATES or d["ratio"] is None:
        return f"{label} {_fmt(f, d['value'])} vs {_fmt(f, d['normal'])} normal"
    return f"{label} {d['ratio']:.1f}x normal ({_fmt(f, d['value'])} vs {_fmt(f, d['normal'])})"


def score_minute(
    db: Session, service: str, minute: datetime, first_seen: datetime, th: DetectionThresholds
) -> dict | None:
    """Score one complete minute. Returns the fields of a detector ``Finding`` when the minute
    is anomalous, otherwise None."""
    if not th.ml_enabled:
        return None
    model = _model_for(db, service, minute, first_seen, th)
    if model is None:
        return None
    k = th.ml_sustained_minutes
    first = minute - timedelta(minutes=k - 1)
    if first < first_seen:
        return None
    rows = _raw_features(db, service, first, minute, first_seen, th.ml_window_minutes)
    scores = -model.forest.score_samples(_transform(list(rows.values()), model.raw_medians))
    if scores.min() < th.ml_score_threshold:  # one noisy minute isn't a change in behaviour
        return None
    raw, score = rows[minute], float(scores[-1])

    ranked = explain(model, raw)
    drivers = [d for d in ranked if is_worse(d)][:3]
    if not drivers:  # unusual, but not in a harmful direction (e.g. fewer errors than usual)
        return None
    why = ", ".join(_describe(d) for d in drivers)
    return {
        "service": service,
        "kind": "behaviour_anomaly",
        "severity": "warning",
        "metric": "anomaly_score",
        "value": round(score, 3),
        "baseline": round(model.median_train_score, 3),
        "score": round(score, 3),
        "minute": minute,
        "summary": f"{service}: unusual behaviour (anomaly score {score:.2f}): {why}",
        "details": {
            "model": "isolation_forest",
            "drivers": drivers,
            "features": ranked,
            "training_minutes": model.minutes,
            "trained_until": model.trained_until.isoformat() + "Z",
            "recent_scores": [round(float(x), 3) for x in scores],
            "thresholds": {
                "ml_score_threshold": th.ml_score_threshold,
                "ml_sustained_minutes": k,
                "ml_window_minutes": th.ml_window_minutes,
            },
        },
    }
