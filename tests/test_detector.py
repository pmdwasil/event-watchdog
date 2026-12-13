"""Detector behaviour: injected spikes are caught, normal traffic stays quiet, cooldown merges."""

import random
from datetime import timedelta

import pytest

from app.database import SessionLocal
from app.models import Incident
from app.services.detector import Finding, record
from tests.traffic import BASE, minute_of_traffic, normal_traffic, post, ts

SERVICES = ["payments", "auth", "search"]


def incidents(client, **params):
    return client.get("/api/v1/anomalies", params={"limit": 500, **params}).json()["items"]


@pytest.fixture
def warm(client):
    """60 minutes of normal traffic for three services, so every baseline is ready."""
    rng = random.Random(7)
    post(client, normal_traffic(rng, SERVICES, range(60)))
    assert incidents(client) == []
    return rng


# ------------------------------------------------------------------ no false positives


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_normal_traffic_raises_no_incidents(client, seed):
    """Three hours of steady traffic (including a noisy, high-volume service) and no alerts."""
    events = post(client, normal_traffic(random.Random(seed), SERVICES, range(180)))
    assert events == []
    assert incidents(client) == []


def test_rescanning_normal_traffic_stays_quiet(client, warm):
    resp = client.post("/api/v1/anomalies/detect", json={"minutes": 120, "until": ts(60)})
    assert resp.status_code == 200
    body = resp.json()
    assert body["buckets_scanned"] == 180  # 60 minutes x 3 services
    assert body["events"] == []


# ------------------------------------------------------------------ injected spikes


def test_error_rate_spike_detected(client, warm):
    events = post(client, minute_of_traffic(warm, "payments", 60, error_multiplier=15))
    assert [(e["service"], e["kind"], e["action"]) for e in events] == [("payments", "error_rate_spike", "created")]

    [inc] = incidents(client)
    assert inc["service"] == "payments"
    assert inc["kind"] == "error_rate_spike"
    assert inc["severity"] == "critical"
    assert inc["metric"] == "error_rate"
    assert inc["value"] > 0.25  # ~45% of lines are errors
    assert inc["baseline"] < 0.06  # normal ~3%
    assert inc["score"] >= 5
    assert inc["started_at"].startswith("2026-12-13T11:00:00")
    assert "zscore" in inc["details"]["rules"]
    assert inc["details"]["top_signatures"][0]["template"].startswith(("Timeout after", "Connection reset"))
    assert inc["status"] == "open"


def test_small_error_bump_on_noisy_service_is_ignored(client, warm):
    """search normally logs ~10 errors/min; 1.5x that is noise, not an incident."""
    assert post(client, minute_of_traffic(warm, "search", 60, error_multiplier=1.5)) == []


def test_latency_spike_detected(client, warm):
    events = post(client, minute_of_traffic(warm, "auth", 60, latency_multiplier=8))
    assert [(e["kind"], e["action"]) for e in events] == [("latency_spike", "created")]
    [inc] = incidents(client, kind="latency_spike")
    assert inc["service"] == "auth"
    assert inc["metric"] == "avg_latency_ms"
    assert inc["value"] > 300 and 35 < inc["baseline"] < 55
    assert inc["severity"] == "critical"


def test_new_error_signature_detected_once(client, warm):
    novel = "Kafka consumer group rebalanced unexpectedly, partition 7 lost"
    events = post(client, minute_of_traffic(warm, "payments", 60, extra_errors=[novel]))
    assert [(e["kind"], e["action"]) for e in events] == [("new_signature", "created")]
    [inc] = incidents(client, kind="new_signature")
    assert inc["details"]["template"] == "Kafka consumer group rebalanced unexpectedly, partition <NUM> lost"
    assert inc["severity"] == "warning"
    assert inc["value"] == 1

    # Seen again later: no longer new, so no new incident.
    later = post(client, minute_of_traffic(warm, "payments", 61, extra_errors=[novel.replace("7", "9")]))
    assert later == []
    assert len(incidents(client, kind="new_signature")) == 1


def test_cold_start_uses_error_rate_guardrail(client):
    """No baseline yet, but 60% of lines failing still raises an incident."""
    entries = [{"timestamp": ts(0, i), "service": "checkout", "level": "ERROR" if i < 12 else "INFO", "message": "boom"} for i in range(20)]
    events = post(client, entries)
    assert [(e["kind"], e["severity"]) for e in events] == [("error_rate_spike", "critical")]
    [inc] = incidents(client)
    assert inc["details"]["rules"] == ["rate_threshold"]
    assert inc["baseline"] is None and inc["score"] is None


def test_low_volume_minute_is_ignored(client):
    """2 errors out of 3 lines is 67%, but below min_volume: not enough evidence."""
    entries = [{"timestamp": ts(0, i), "service": "checkout", "level": "ERROR" if i < 2 else "INFO", "message": "x"} for i in range(3)]
    assert post(client, entries) == []


# ------------------------------------------------------------------ cooldown / dedup


def test_ongoing_spike_is_one_incident(client, warm):
    for m in range(60, 64):
        post(client, minute_of_traffic(warm, "payments", m, error_multiplier=15))
    spikes = incidents(client, kind="error_rate_spike")
    assert len(spikes) == 1
    inc = spikes[0]
    assert inc["occurrences"] == 4
    assert inc["started_at"].startswith("2026-12-13T11:00")
    assert inc["last_seen_at"].startswith("2026-12-13T11:03")


def test_same_minute_in_several_ingests_does_not_duplicate(client, warm):
    minute = minute_of_traffic(warm, "payments", 60, error_multiplier=15)
    post(client, minute[:10])
    post(client, minute[10:])
    [inc] = incidents(client, kind="error_rate_spike")
    assert inc["occurrences"] == 1


def _finding(minute_offset: int, severity="warning", value=0.3) -> Finding:
    return Finding(
        service="payments", kind="error_rate_spike", severity=severity, metric="error_rate", value=value,
        baseline=0.02, score=4.0, minute=BASE + timedelta(minutes=minute_offset), summary="s",
    )


def test_cooldown_window_merges_and_splits():
    with SessionLocal() as db:
        a = record(db, _finding(0), cooldown_minutes=5)
        b = record(db, _finding(4, value=0.5), cooldown_minutes=5)  # within 5 min: same incident
        c = record(db, _finding(8, severity="critical"), cooldown_minutes=5)  # 4 min after last: same, escalated
        d = record(db, _finding(20), cooldown_minutes=5)  # 12 min gap: new incident
        db.commit()
        assert [a.action, b.action, c.action, d.action] == ["created", "updated", "escalated", "created"]
        assert a.incident_id == b.incident_id == c.incident_id != d.incident_id
        first = db.get(Incident, a.incident_id)
        assert first.occurrences == 3
        assert first.value == 0.5  # peak kept
        assert first.severity == "critical"


def test_resolved_incident_is_not_reused(client, warm):
    post(client, minute_of_traffic(warm, "payments", 60, error_multiplier=15))
    [inc] = incidents(client)
    client.patch(f"/api/v1/anomalies/{inc['id']}", json={"status": "resolved"})
    post(client, minute_of_traffic(warm, "payments", 61, error_multiplier=15))
    spikes = incidents(client, kind="error_rate_spike")
    assert len(spikes) == 2
    assert {s["status"] for s in spikes} == {"open", "resolved"}


def test_rescan_does_not_reraise_resolved_minutes(client, warm):
    """Resolving an incident sticks: re-scanning its minutes doesn't open a new one,
    but a fresh breach after it does."""
    post(client, minute_of_traffic(warm, "payments", 60, error_multiplier=15))
    post(client, minute_of_traffic(warm, "payments", 61, error_multiplier=15))
    [inc] = incidents(client)
    client.patch(f"/api/v1/anomalies/{inc['id']}", json={"status": "resolved"})

    resp = client.post("/api/v1/anomalies/detect", json={"minutes": 90, "until": ts(62)})
    assert resp.json()["events"] == []
    assert len(incidents(client)) == 1

    post(client, minute_of_traffic(warm, "payments", 62, error_multiplier=15))
    assert {i["status"] for i in incidents(client)} == {"open", "resolved"}


def test_rerunning_detection_does_not_duplicate(client, warm):
    post(client, minute_of_traffic(warm, "payments", 60, error_multiplier=15))
    resp = client.post("/api/v1/anomalies/detect", json={"minutes": 90, "until": ts(61)})
    assert [e["action"] for e in resp.json()["events"]] == ["updated"]
    assert len(incidents(client)) == 1


# ------------------------------------------------------------------ thresholds


def test_service_override_raises_bar(client, warm):
    resp = client.put("/api/v1/settings/detection/payments", json={"z_threshold": 50, "z_critical": 60, "error_rate_threshold": 0.9, "error_rate_critical": 0.95})
    assert resp.status_code == 200, resp.text
    assert post(client, minute_of_traffic(warm, "payments", 60, error_multiplier=15)) == []
    # Other services still use the defaults.
    assert post(client, minute_of_traffic(warm, "auth", 60, error_multiplier=40)) != []


def test_global_override_applies_to_all(client, warm):
    client.put("/api/v1/settings/detection/default", json={"cooldown_minutes": 0})
    post(client, minute_of_traffic(warm, "payments", 60, error_multiplier=15))
    post(client, minute_of_traffic(warm, "payments", 62, error_multiplier=15))  # 2-minute gap > 0 cooldown
    assert len(incidents(client, kind="error_rate_spike")) == 2


# ---- Phase 6: small-count false positives found by the simulator


def _quiet_minutes(service: str, minutes: range, errors_per_min: int = 1, lines: int = 60) -> list[dict]:
    out = []
    for m in minutes:
        for i in range(lines):
            level = "ERROR" if i < errors_per_min else "INFO"
            out.append({"timestamp": ts(m, i % 60), "service": service, "level": level,
                        "message": "Timeout after 30ms" if level == "ERROR" else "ok", "response_time_ms": 50})
    return out


def test_small_count_on_low_baseline_is_not_a_spike(client):
    # Baseline ~1 error/min. Five errors has z > 4 but happens ~0.4% of minutes by chance.
    post(client, _quiet_minutes("auth", range(30)))
    events = post(client, _quiet_minutes("auth", range(30, 31), errors_per_min=5))
    assert [e for e in events if e["kind"] == "error_rate_spike"] == []
    # A real jump on the same baseline still fires.
    events = post(client, _quiet_minutes("auth", range(31, 32), errors_per_min=12))
    assert [e["kind"] for e in events] == ["error_rate_spike"]
    inc = client.get(f"/api/v1/anomalies/{events[0]['incident_id']}").json()
    assert inc["details"]["poisson_p"] < 1e-5


def test_rate_guardrail_needs_min_errors(client):
    # 3 errors in 10 lines is 30% but only 3 errors: noise at the start of a minute.
    entries = [{"timestamp": ts(0, i), "service": "tiny", "level": "ERROR" if i < 3 else "INFO", "message": "x"}
               for i in range(10)]
    assert post(client, entries) == []
    entries = [{"timestamp": ts(1, i), "service": "tiny", "level": "ERROR" if i < 5 else "INFO", "message": "x"}
               for i in range(10)]
    assert [e["kind"] for e in post(client, entries)] == ["error_rate_spike"]


def test_poisson_tail_values():
    from app.services.detector import poisson_tail

    assert poisson_tail(0, 3) == 1.0
    assert poisson_tail(2, 3) == 1.0  # below the mean
    assert abs(poisson_tail(5, 1.2) - 7.75e-3) < 1e-4
    assert 0 < poisson_tail(900, 800) < 1e-3  # large rates don't underflow
