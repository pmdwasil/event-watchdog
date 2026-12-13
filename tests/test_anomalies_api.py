from tests.traffic import ts


def _spike(client, service="checkout", minute=0):
    entries = [
        {"timestamp": ts(minute, i), "service": service, "level": "ERROR" if i < 15 else "INFO", "message": "boom"}
        for i in range(20)
    ]
    events = client.post("/api/v1/logs/ingest", json={"entries": entries}).json()["anomalies"]
    return events[0]["incident_id"]


def test_list_filter_and_get(client):
    a = _spike(client, "checkout")
    b = _spike(client, "cart")
    page = client.get("/api/v1/anomalies").json()
    assert page["total"] == 2
    assert client.get("/api/v1/anomalies", params={"service": "cart"}).json()["items"][0]["id"] == b
    assert client.get("/api/v1/anomalies", params={"severity": "critical"}).json()["total"] == 2
    assert client.get("/api/v1/anomalies", params={"kind": "latency_spike"}).json()["total"] == 0

    inc = client.get(f"/api/v1/anomalies/{a}").json()
    for key in ("service", "kind", "severity", "metric", "value", "baseline", "started_at", "summary"):
        assert key in inc
    assert inc["started_at"].endswith("+00:00") or inc["started_at"].endswith("Z")


def test_acknowledge_resolve_reopen(client):
    inc_id = _spike(client)
    ack = client.patch(f"/api/v1/anomalies/{inc_id}", json={"status": "acknowledged"}).json()
    assert ack["status"] == "acknowledged" and ack["acknowledged_at"]
    res = client.patch(f"/api/v1/anomalies/{inc_id}", json={"status": "resolved"}).json()
    assert res["status"] == "resolved" and res["resolved_at"]
    assert client.get("/api/v1/anomalies", params={"status": "open"}).json()["total"] == 0
    reopened = client.patch(f"/api/v1/anomalies/{inc_id}", json={"status": "open"}).json()
    assert reopened["status"] == "open" and reopened["resolved_at"] is None


def test_bad_requests(client):
    assert client.get("/api/v1/anomalies/999").json()["error"]["code"] == "incident_not_found"
    inc_id = _spike(client)
    bad = client.patch(f"/api/v1/anomalies/{inc_id}", json={"status": "closed"})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "validation_error"
    assert client.get("/api/v1/anomalies", params={"kind": "nope"}).status_code == 422


def test_thresholds_api(client):
    overview = client.get("/api/v1/settings/detection").json()
    assert overview["defaults"]["z_threshold"] == 4.0
    assert overview["overrides"] == {}

    put = client.put("/api/v1/settings/detection/Payments", json={"z_threshold": 4.0, "min_errors": 10})
    assert put.status_code == 200
    body = put.json()
    assert body["service"] == "payments"
    assert body["overrides"] == {"z_threshold": 4.0, "min_errors": 10}
    assert body["effective"]["z_threshold"] == 4.0 and body["effective"]["error_rate_threshold"] == 0.25

    # Global override is layered underneath service overrides.
    client.put("/api/v1/settings/detection/default", json={"z_threshold": 3.5, "cooldown_minutes": 10})
    eff = client.get("/api/v1/settings/detection/payments").json()["effective"]
    assert (eff["z_threshold"], eff["cooldown_minutes"]) == (4.0, 10)
    assert client.get("/api/v1/settings/detection/auth").json()["effective"]["z_threshold"] == 3.5

    deleted = client.delete("/api/v1/settings/detection/payments").json()
    assert deleted["effective"]["z_threshold"] == 3.5 and deleted["overrides"] == {}


def test_thresholds_validation(client):
    inverted = client.put("/api/v1/settings/detection/payments", json={"z_critical": 2.0})
    assert inverted.status_code == 422
    err = inverted.json()["error"]
    assert err["code"] == "invalid_thresholds"
    assert "z_critical must be greater than or equal to z_threshold" in err["details"][0]["message"]

    assert client.put("/api/v1/settings/detection/payments", json={"z_threshold": -1}).status_code == 422
    assert client.put("/api/v1/settings/detection/payments", json={"bogus": 1}).status_code == 422
    assert client.put("/api/v1/settings/detection/payments", json={}).json()["error"]["code"] == "empty_update"
    assert client.get("/api/v1/settings/detection/bad name!").json()["error"]["code"] == "invalid_service"
    assert client.delete("/api/v1/settings/detection/nobody").status_code == 404
