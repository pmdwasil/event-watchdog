"""Isolation Forest behaviour detector: catches a brownout the rules miss, stays quiet otherwise."""

import random

import pytest

from app.services import ml_detector
from tests.traffic import minute_of_traffic, normal_traffic, post

SERVICES = ["payments", "auth", "search"]
BROWNOUT = dict(volume_multiplier=0.5, latency_multiplier=1.3, error_multiplier=1.5, warn_rate=0.12)


def incidents(client, **params):
    return client.get("/api/v1/anomalies", params={"limit": 500, **params}).json()["items"]


@pytest.fixture
def history(client):
    """Two hours of normal traffic: enough for the model (it needs 60 minutes)."""
    rng = random.Random(11)
    post(client, normal_traffic(rng, SERVICES, range(120)))
    assert incidents(client) == []
    return rng


def brownout(rng, minutes: range, service: str = "search", **overrides) -> list[dict]:
    """`service` degrades a little on every signal; the others stay normal."""
    entries = []
    for m in minutes:
        for s in SERVICES:
            entries += minute_of_traffic(rng, s, m, **(({**BROWNOUT, **overrides}) if s == service else {}))
    return entries


def test_brownout_caught_by_model_not_rules(client, history):
    # 10 degraded minutes, then normal traffic again (which also closes the last degraded minute).
    post(client, brownout(history, range(120, 130)) + normal_traffic(history, SERVICES, range(130, 132)))

    found = incidents(client)
    assert [(i["service"], i["kind"]) for i in found] == [("search", "behaviour_anomaly")]
    [inc] = found
    assert inc["severity"] == "warning"
    assert inc["metric"] == "anomaly_score" and inc["value"] >= 0.65
    assert "unusual behaviour" in inc["summary"]
    assert "volume 0.5x normal" in inc["summary"]  # the explanation names what changed
    d = inc["details"]
    assert d["model"] == "isolation_forest"
    assert {x["feature"] for x in d["drivers"]} & {"volume", "warn_rate", "avg_latency_ms"}
    assert all(x >= 0.65 for x in d["recent_scores"]) and len(d["recent_scores"]) == 3
    assert d["training_minutes"] >= 60
    # it was announced like any other incident
    receipts = client.get("/api/v1/webhooks/mock-receiver").json()["items"]
    assert any(r["payload"]["incident"]["kind"] == "behaviour_anomaly" for r in receipts)


def test_disabled_per_service(client, history):
    assert client.put("/api/v1/settings/detection/search", json={"ml_enabled": False}).status_code == 200
    post(client, brownout(history, range(120, 130)) + normal_traffic(history, SERVICES, range(130, 132)))
    assert incidents(client) == []


def test_disabled_globally_by_env(monkeypatch, client, history):
    from app.config import get_settings

    monkeypatch.setattr(get_settings().thresholds, "ml_enabled", False)
    post(client, brownout(history, range(120, 130)) + normal_traffic(history, SERVICES, range(130, 132)))
    assert incidents(client) == []


def test_healthier_than_normal_is_not_an_incident(client, history):
    """No errors or warnings at all for 10 minutes is unusual, but it's good news."""
    post(client, brownout(history, range(120, 130), volume_multiplier=1.0, latency_multiplier=1.0,
                          error_multiplier=0.0, warn_rate=0.0) + normal_traffic(history, SERVICES, range(130, 132)))
    assert incidents(client) == []


def test_single_bad_minute_is_not_behaviour(client, history):
    post(client, brownout(history, range(120, 121)) + normal_traffic(history, SERVICES, range(121, 126)))
    assert [i for i in incidents(client) if i["kind"] == "behaviour_anomaly"] == []


def test_current_minute_is_not_scored_until_complete(client, history):
    """The newest minute is still filling up: its low volume must not look like an outage."""
    assert client.put("/api/v1/settings/detection/search", json={"ml_sustained_minutes": 1}).status_code == 200
    minute = normal_traffic(history, ["search"], range(120, 121))
    first_tenth = [e for e in minute if e["timestamp"][17:19] < "06"]
    post(client, first_tenth)  # minute 120 is open: only minute 119 (complete, normal) is scored
    assert incidents(client) == []
    post(client, [e for e in minute if e not in first_tenth] + normal_traffic(history, ["search"], range(121, 122)))
    assert incidents(client) == []  # once complete, minute 120 is ordinary


def test_explanation_ranks_harmful_features():
    model = ml_detector._Model(
        forest=None, trained_until=None, minutes=60,
        medians=ml_detector._transform([{"volume": 100, "error_rate": 0.02, "warn_rate": 0.03, "avg_latency_ms": 200,
                                         "max_latency_ms": 400, "error_templates": 2}]).ravel(),
        scales=__import__("numpy").array([0.05, 0.01, 0.01, 0.05, 0.05, 0.05]),
        raw_medians={"volume": 100, "error_rate": 0.02, "warn_rate": 0.03, "avg_latency_ms": 200,
                     "max_latency_ms": 400, "error_templates": 2},
        median_train_score=0.45, config=(),
    )
    raw = {"volume": 40, "error_rate": 0.01, "warn_rate": 0.10, "avg_latency_ms": 210, "max_latency_ms": 400,
           "error_templates": 2}
    ranked = ml_detector.explain(model, raw)
    worse = [d["feature"] for d in ranked if ml_detector.is_worse(d)]
    assert worse == ["volume", "warn_rate"]  # fewer errors is not "worse"; +5% latency is too small
    vol = next(d for d in ranked if d["feature"] == "volume")
    assert vol["ratio"] == 0.4 and ml_detector._describe(vol) == "volume 0.4x normal (40 vs 100)"


def test_needs_enough_history(client):
    rng = random.Random(3)
    post(client, normal_traffic(rng, SERVICES, range(30)))
    post(client, brownout(rng, range(30, 40)) + normal_traffic(rng, SERVICES, range(40, 42)))
    assert [i for i in incidents(client) if i["kind"] == "behaviour_anomaly"] == []
