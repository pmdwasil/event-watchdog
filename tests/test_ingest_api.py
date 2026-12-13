from app.config import get_settings

ENTRY = {
    "timestamp": "2026-12-13T19:00:10Z",
    "service": "payments",
    "level": "ERROR",
    "message": "Timeout after 3012ms",
    "response_time_ms": 3012,
}


def test_ingest_structured_entries(client):
    resp = client.post("/api/v1/logs/ingest", json={"entries": [ENTRY, {**ENTRY, "level": "INFO", "message": "ok"}]})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body == {"received": 2, "stored": 2, "failed": 0, "buckets_updated": 1, "errors": [], "anomalies": []}

    logs = client.get("/api/v1/logs", params={"service": "payments"}).json()
    assert logs["total"] == 2
    item = next(i for i in logs["items"] if i["level"] == "ERROR")
    assert item["response_time_ms"] == 3012
    assert item["template"] == "Timeout after <NUM>ms"
    assert item["timestamp"].startswith("2026-12-13T19:00:10")


def test_ingest_raw_lines_partial_success(client):
    resp = client.post(
        "/api/v1/logs/ingest",
        json={"lines": ["2026-12-13T19:00:00Z WARN [auth] slow latency=900ms", "not a log line", "   "]},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert (body["received"], body["stored"], body["failed"]) == (2, 1, 1)
    assert body["errors"][0]["line"] == 1  # index within 'lines'
    assert "unrecognized format" in body["errors"][0]["reason"]


def test_ingest_rejects_invalid_entry_with_clear_error(client):
    resp = client.post("/api/v1/logs/ingest", json={"entries": [{**ENTRY, "level": "LOUD", "response_time_ms": -1}]})
    assert resp.status_code == 422
    err = resp.json()["error"]
    assert err["code"] == "validation_error"
    fields = {d["field"]: d["message"] for d in err["details"]}
    assert "unknown level 'LOUD'" in fields["body.entries.0.level"]
    assert "body.entries.0.response_time_ms" in fields
    # Nothing was stored: structured entries are all-or-nothing.
    assert client.get("/api/v1/logs").json()["total"] == 0


def test_ingest_rejects_empty_body(client):
    resp = client.post("/api/v1/logs/ingest", json={})
    assert resp.status_code == 422
    assert "at least one item" in resp.json()["error"]["details"][0]["message"]


def test_ingest_rejects_only_bad_lines(client):
    resp = client.post("/api/v1/logs/ingest", json={"lines": ["nope", "also nope"]})
    assert resp.status_code == 422
    err = resp.json()["error"]
    assert err["code"] == "no_valid_lines"
    assert len(err["details"]) == 2


def test_ingest_enforces_batch_limit(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "max_batch_size", 2)
    resp = client.post("/api/v1/logs/ingest", json={"entries": [ENTRY] * 3})
    assert resp.status_code == 422
    assert "batch too large" in resp.json()["error"]["details"][0]["message"]


def test_ingest_rejects_malformed_json(client):
    resp = client.post("/api/v1/logs/ingest", content=b"{oops", headers={"content-type": "application/json"})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "validation_error"


def test_query_filters(client):
    client.post(
        "/api/v1/logs/ingest",
        json={
            "entries": [
                {**ENTRY, "service": "auth", "level": "INFO", "message": "login ok"},
                {**ENTRY, "service": "auth", "level": "ERROR", "message": "login failed"},
                {**ENTRY, "timestamp": "2026-12-13T21:00:00Z"},
            ]
        },
    )
    assert client.get("/api/v1/logs", params={"level": "error"}).json()["total"] == 2
    assert client.get("/api/v1/logs", params={"q": "failed"}).json()["total"] == 1
    assert client.get("/api/v1/logs", params={"since": "2026-12-13T20:00:00Z"}).json()["total"] == 1
    page = client.get("/api/v1/logs", params={"limit": 1}).json()
    assert page["total"] == 3 and len(page["items"]) == 1
    assert client.get("/api/v1/logs", params={"level": "LOUD"}).json()["error"]["code"] == "invalid_level"


def test_signatures_group_similar_errors(client):
    msgs = ["Timeout after 30ms", "Timeout after 4000ms", "Timeout after 7ms", "DB pool exhausted"]
    client.post("/api/v1/logs/ingest", json={"entries": [{**ENTRY, "message": m} for m in msgs]})
    sigs = client.get("/api/v1/logs/signatures").json()
    assert sigs[0]["template"] == "Timeout after <NUM>ms"
    assert sigs[0]["count"] == 3
    assert sigs[1]["count"] == 1


def test_unknown_route_uses_error_envelope(client):
    resp = client.get("/api/v1/nope")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "not_found"
