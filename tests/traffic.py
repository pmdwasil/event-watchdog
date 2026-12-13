"""Deterministic synthetic traffic for detector tests."""

import random
from datetime import datetime, timedelta

BASE = datetime(2026, 12, 13, 10, 0)

# Normal errors come from a small set of recurring templates (numbers vary, templates don't).
NORMAL_ERRORS = [
    "Timeout after {n}ms calling upstream",
    "Connection reset by peer on socket {n}",
]

# name: (lines per minute, error probability, mean latency ms, latency std ms)
PROFILES = {
    "payments": (20, 0.03, 120.0, 30.0),
    "auth": (40, 0.01, 45.0, 10.0),
    "search": (200, 0.05, 300.0, 80.0),  # high volume, noisy: ~10 errors/min is normal here
}


def ts(minute: int, second: int = 0) -> str:
    return (BASE + timedelta(minutes=minute, seconds=second)).strftime("%Y-%m-%dT%H:%M:%SZ")


def minute_of_traffic(
    rng: random.Random,
    service: str,
    minute: int,
    *,
    error_multiplier: float = 1.0,
    latency_multiplier: float = 1.0,
    extra_errors: list[str] | None = None,
    volume_multiplier: float = 1.0,
    warn_rate: float = 0.03,
) -> list[dict]:
    rate, p_err, lat_mean, lat_std = PROFILES[service]
    rate = max(1, round(rate * volume_multiplier))
    out = []
    for i in range(rate):
        second = int(i * 60 / rate)
        is_err = rng.random() < min(1.0, p_err * error_multiplier)
        level = "ERROR" if is_err else ("WARN" if rng.random() < warn_rate else "INFO")
        msg = rng.choice(NORMAL_ERRORS).format(n=rng.randint(1, 9999)) if is_err else f"GET /api/item/{rng.randint(1, 500)} 200"
        latency = max(1.0, rng.gauss(lat_mean, lat_std)) * latency_multiplier
        out.append(
            {"timestamp": ts(minute, second), "service": service, "level": level, "message": msg, "response_time_ms": round(latency, 1)}
        )
    for j, msg in enumerate(extra_errors or []):
        out.append({"timestamp": ts(minute, 59 - (j % 30)), "service": service, "level": "ERROR", "message": msg, "response_time_ms": lat_mean})
    return out


def normal_traffic(rng: random.Random, services: list[str], minutes: range) -> list[dict]:
    entries = []
    for m in minutes:
        for s in services:
            entries += minute_of_traffic(rng, s, m)
    return entries


def post(client, entries: list[dict], chunk: int = 4000) -> list[dict]:
    """Ingest through the API in chunks; returns all anomaly events reported."""
    events = []
    for i in range(0, len(entries), chunk):
        resp = client.post("/api/v1/logs/ingest", json={"entries": entries[i : i + chunk]})
        assert resp.status_code == 200, resp.text
        events += resp.json()["anomalies"]
    return events
