"""Webhook alerts: sent on new/escalated incidents, retried, logged, received by the mock."""

import json

import httpx
import pytest

from app.config import get_settings
from app.services import notifier
from app.services.notifier import sign
from tests.traffic import ts


def _minute(client, minute: int, errors: int, total: int = 20, service: str = "checkout"):
    """Ingest one minute where ``errors`` of ``total`` lines fail; returns the anomaly events."""
    entries = [
        {"timestamp": ts(minute, i), "service": service, "level": "ERROR" if i < errors else "INFO", "message": f"boom {i}"}
        for i in range(total)
    ]
    resp = client.post("/api/v1/logs/ingest", json={"entries": entries})
    assert resp.status_code == 200, resp.text
    return resp.json()["anomalies"]


def _deliveries(client, **params):
    return client.get("/api/v1/webhooks/deliveries", params=params).json()


def _inbox(client):
    return client.get("/api/v1/webhooks/mock-receiver").json()


def test_new_incident_sends_one_webhook(client):
    [event] = _minute(client, 0, errors=12)  # 60% errors: critical incident
    deliveries = _deliveries(client)
    assert deliveries["total"] == 1
    d = deliveries["items"][0]
    assert d["event"] == "incident.created"
    assert d["incident_id"] == event["incident_id"]
    assert d["success"] is True and d["status_code"] == 200 and d["attempts"] == 1
    assert d["target_url"] == "http://testserver/api/v1/webhooks/mock-receiver"

    inbox = _inbox(client)
    assert inbox["total"] == 1
    receipt = inbox["items"][0]
    assert receipt["event"] == "incident.created"
    assert receipt["delivery_id"] == str(d["id"])
    payload = receipt["payload"]
    assert payload["incident"]["service"] == "checkout"
    assert payload["incident"]["kind"] == "error_rate_spike"
    assert payload["incident"]["severity"] == "critical"
    assert payload["incident"]["value"] == 0.6
    assert payload["text"].startswith("\U0001f534 [CRITICAL] checkout: error rate 60.0%")
    assert payload["links"]["incident"].endswith(f"/api/v1/anomalies/{event['incident_id']}")

    inc = client.get(f"/api/v1/anomalies/{event['incident_id']}").json()
    assert inc["notified_at"] is not None


def test_ongoing_spike_does_not_resend(client):
    _minute(client, 0, errors=12)
    [e2] = _minute(client, 1, errors=12)
    [e3] = _minute(client, 2, errors=12)
    assert (e2["action"], e3["action"]) == ("updated", "updated")
    assert _deliveries(client)["total"] == 1
    assert _inbox(client)["total"] == 1


def test_escalation_sends_again_inside_cooldown(client):
    [e1] = _minute(client, 0, errors=6)  # 30%: warning
    [e2] = _minute(client, 1, errors=15)  # 75%: same incident, now critical
    assert (e1["severity"], e2["action"], e2["severity"]) == ("warning", "escalated", "critical")
    events = [d["event"] for d in _deliveries(client)["items"]]
    assert events == ["incident.escalated", "incident.created"]  # newest first
    assert [r["payload"]["incident"]["severity"] for r in _inbox(client)["items"]] == ["critical", "warning"]


def test_no_webhook_when_nothing_is_detected(client):
    assert _minute(client, 0, errors=1) == []
    assert _deliveries(client)["total"] == 0


def test_webhooks_can_be_disabled(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "webhook_enabled", False)
    assert _minute(client, 0, errors=12) != []  # the incident is still recorded
    assert _deliveries(client)["total"] == 0


def _scripted_client(monkeypatch, responses: list):
    """Replace the HTTP client with one that answers from ``responses`` (status codes or exceptions)."""
    calls = []

    def handler(request: httpx.Request):
        calls.append(request)
        r = responses[min(len(calls), len(responses)) - 1]
        if isinstance(r, Exception):
            raise r
        return httpx.Response(r, json={"ok": r < 300})

    monkeypatch.setattr(notifier, "http_client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    return calls


def test_retries_until_success(client, monkeypatch):
    calls = _scripted_client(monkeypatch, [503, 500, 200])
    [event] = _minute(client, 0, errors=12)
    [d] = _deliveries(client)["items"]
    assert (d["success"], d["attempts"], d["status_code"], d["error"]) == (True, 3, 200, None)
    assert len(calls) == 3
    assert client.get(f"/api/v1/anomalies/{event['incident_id']}").json()["notified_at"] is not None


def test_gives_up_after_max_attempts(client, monkeypatch):
    calls = _scripted_client(monkeypatch, [503])
    [event] = _minute(client, 0, errors=12)
    [d] = _deliveries(client, success=False)["items"]
    assert (d["success"], d["attempts"], d["status_code"]) == (False, 3, 503)
    assert d["error"].startswith("HTTP 503")
    assert len(calls) == get_settings().webhook_max_attempts
    assert client.get(f"/api/v1/anomalies/{event['incident_id']}").json()["notified_at"] is None


def test_network_error_is_recorded(client, monkeypatch):
    _scripted_client(monkeypatch, [httpx.ConnectError("connection refused")])
    _minute(client, 0, errors=12)
    [d] = _deliveries(client)["items"]
    assert d["success"] is False and d["status_code"] is None
    assert d["error"] == "ConnectError: connection refused"


def test_payload_is_signed_when_secret_set(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "webhook_secret", "s3cret")
    calls = _scripted_client(monkeypatch, [200])
    _minute(client, 0, errors=12)
    [req] = calls
    assert req.headers["X-Watchdog-Signature"] == sign(req.content, "s3cret")
    assert req.headers["X-Watchdog-Event"] == "incident.created"
    assert json.loads(req.content)["incident"]["service"] == "checkout"


def test_mock_receiver_checks_signature(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "webhook_secret", "s3cret")
    _minute(client, 0, errors=12)  # signed by the notifier, received by the mock
    assert _inbox(client)["items"][0]["signature_valid"] is True

    body = b'{"event": "forged"}'
    client.post("/api/v1/webhooks/mock-receiver", content=body, headers={"X-Watchdog-Signature": "sha256=bad"})
    assert _inbox(client)["items"][0]["signature_valid"] is False


def test_mock_receiver_can_simulate_failures(client):
    resp = client.post("/api/v1/webhooks/mock-receiver", params={"status": 503}, json={"event": "x"})
    assert resp.status_code == 503
    assert _inbox(client)["items"][0]["responded_status"] == 503
    bad = client.post("/api/v1/webhooks/mock-receiver", content=b"not json")
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_payload"
    assert client.delete("/api/v1/webhooks/mock-receiver").json() == {"deleted": 1}


def test_test_endpoint(client):
    ok = client.post("/api/v1/webhooks/test").json()
    assert (ok["event"], ok["success"], ok["incident_id"]) == ("test", True, None)
    assert _inbox(client)["items"][0]["payload"]["event"] == "test"

    failing = client.post("/api/v1/webhooks/test", json={"url": "http://testserver/api/v1/webhooks/mock-receiver?status=500"}).json()
    assert (failing["success"], failing["attempts"], failing["status_code"]) == (False, 3, 500)

    bad_url = client.post("/api/v1/webhooks/test", json={"url": "ftp://nope"})
    assert bad_url.status_code == 422


def test_rescan_alerts_only_for_new_incidents(client):
    _minute(client, 0, errors=12)
    resp = client.post("/api/v1/anomalies/detect", json={"minutes": 30, "until": ts(5)})
    assert [e["action"] for e in resp.json()["events"]] == ["updated"]
    assert _deliveries(client)["total"] == 1


def test_delivery_lookup(client):
    _minute(client, 0, errors=12)
    d = _deliveries(client)["items"][0]
    assert client.get(f"/api/v1/webhooks/deliveries/{d['id']}").json()["id"] == d["id"]
    assert client.get("/api/v1/webhooks/deliveries/999").json()["error"]["code"] == "delivery_not_found"
    assert _deliveries(client, event="test")["total"] == 0


@pytest.mark.parametrize("configured", [None, "https://hooks.example.com/abc"])
def test_target_resolution(monkeypatch, configured):
    monkeypatch.setattr(get_settings(), "webhook_url", configured)
    target = notifier.resolve_target("http://127.0.0.1:8001/")
    assert target == (configured or "http://127.0.0.1:8001/api/v1/webhooks/mock-receiver")


@pytest.mark.parametrize("bad", ["https://", "string", "ftp://host/x", "http://"])
def test_test_endpoint_rejects_malformed_urls(client, bad):
    resp = client.post("/api/v1/webhooks/test", json={"url": bad})
    assert resp.status_code == 422
    assert resp.json()["error"]["details"][0]["field"] == "body.url"
    assert _deliveries(client)["total"] == 0  # nothing was attempted


def test_swagger_prefills_empty_test_body(client):
    schema = client.get("/openapi.json").json()["components"]["schemas"]["TestWebhookRequest"]
    assert schema["example"] == {}


@pytest.mark.parametrize(
    "responses, attempts, success",
    [
        ([404], 1, False),  # client error: permanent, no retry
        ([400], 1, False),
        ([429, 200], 2, True),  # rate limited: worth retrying
        ([408, 200], 2, True),
        ([502, 503, 200], 3, True),
        ([httpx.UnsupportedProtocol("bad scheme")], 1, False),  # malformed target: no retry
        ([httpx.ReadTimeout("slow"), 200], 2, True),  # network trouble: retry
    ],
)
def test_retry_policy(client, monkeypatch, responses, attempts, success):
    calls = _scripted_client(monkeypatch, responses)
    _minute(client, 0, errors=12)
    [d] = _deliveries(client)["items"]
    assert (d["attempts"], d["success"]) == (attempts, success)
    assert len(calls) == attempts
