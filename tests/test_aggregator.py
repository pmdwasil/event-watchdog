from datetime import datetime

from sqlalchemy import select

from app.database import SessionLocal
from app.models import HealthBucket


def _entry(ts, level="INFO", service="payments", rt=None):
    e = {"timestamp": ts, "service": service, "level": level, "message": "m"}
    if rt is not None:
        e["response_time_ms"] = rt
    return e


def _buckets():
    with SessionLocal() as db:
        return {(b.service, b.bucket_start): b for b in db.scalars(select(HealthBucket))}


def test_entries_roll_up_into_minute_buckets(client):
    client.post(
        "/api/v1/logs/ingest",
        json={
            "entries": [
                _entry("2026-12-13T19:00:05Z", "INFO", rt=100),
                _entry("2026-12-13T19:00:50Z", "ERROR", rt=300),
                _entry("2026-12-13T19:00:59Z", "WARN"),
                _entry("2026-12-13T19:01:00Z", "CRITICAL", rt=50),
                _entry("2026-12-13T19:00:30Z", "INFO", service="auth"),
            ]
        },
    )
    b = _buckets()
    assert len(b) == 3
    m0 = b[("payments", datetime(2026, 12, 13, 19, 0))]
    assert (m0.total_count, m0.error_count, m0.warn_count) == (3, 1, 1)
    assert (m0.latency_sum, m0.latency_count, m0.latency_max) == (400, 2, 300)
    m1 = b[("payments", datetime(2026, 12, 13, 19, 1))]
    assert (m1.total_count, m1.error_count) == (1, 1)  # CRITICAL counts as an error


def test_repeated_ingest_into_same_minute_adds_up(client):
    client.post("/api/v1/logs/ingest", json={"entries": [_entry("2026-12-13T19:00:05Z", "ERROR", rt=200)]})
    client.post("/api/v1/logs/ingest", json={"entries": [_entry("2026-12-13T19:00:40Z", "INFO")]})
    client.post("/api/v1/logs/ingest", json={"entries": [_entry("2026-12-13T19:00:41Z", "INFO", rt=900)]})
    m0 = _buckets()[("payments", datetime(2026, 12, 13, 19, 0))]
    assert (m0.total_count, m0.error_count) == (3, 1)
    assert (m0.latency_sum, m0.latency_count, m0.latency_max) == (1100, 2, 900)


def test_trends_windows_error_rate_and_latency(client):
    entries = [_entry(f"2026-12-13T19:0{m}:10Z", "INFO", rt=10 * (m + 1)) for m in range(4)]  # 19:00-19:03
    entries += [_entry("2026-12-13T19:06:00Z", "ERROR", rt=1000), _entry("2026-12-13T19:07:00Z", "INFO", rt=20)]
    client.post("/api/v1/logs/ingest", json={"entries": entries})

    resp = client.get(
        "/api/v1/health/trends", params={"minutes": 15, "window": 5, "until": "2026-12-13T19:14:00Z"}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["window_minutes"] == 5
    pts = body["services"][0]["points"]
    assert [p["window_start"][11:16] for p in pts] == ["19:00", "19:05", "19:10"]

    w0, w1, w2 = pts
    assert (w0["total"], w0["errors"], w0["error_rate"]) == (4, 0, 0.0)
    assert w0["avg_latency_ms"] == 25.0  # (10+20+30+40)/4
    assert w0["p95_latency_ms"] == 40 and w0["max_latency_ms"] == 40
    assert (w1["total"], w1["errors"], w1["error_rate"]) == (2, 1, 0.5)
    assert w1["avg_latency_ms"] == 510.0 and w1["p95_latency_ms"] == 1000
    assert w2["total"] == 0 and w2["avg_latency_ms"] is None  # gap filled with zeros


def test_trends_filter_by_service_and_validation(client):
    client.post(
        "/api/v1/logs/ingest",
        json={"entries": [_entry("2026-12-13T19:00:10Z", service="auth"), _entry("2026-12-13T19:00:10Z")]},
    )
    params = {"minutes": 10, "window": 5, "until": "2026-12-13T19:05:00Z"}
    body = client.get("/api/v1/health/trends", params={**params, "service": "AUTH"}).json()
    assert [s["service"] for s in body["services"]] == ["auth"]

    all_services = client.get("/api/v1/health/trends", params=params).json()
    assert [s["service"] for s in all_services["services"]] == ["auth", "payments"]

    bad = client.get("/api/v1/health/trends", params={"minutes": 5, "window": 10})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "invalid_window"
