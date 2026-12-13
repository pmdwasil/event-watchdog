"""Optional API key: off unless WATCHDOG_API_KEY is set; then every write endpoint needs X-API-Key."""

import random
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.routing import APIRoute
from pydantic import SecretStr

from app.config import get_settings
from app.main import app
from app.security import require_api_key
from app.services import notifier
from tests.traffic import minute_of_traffic, normal_traffic, post, ts

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import simulate_traffic as sim  # noqa: E402
from tests.test_simulator import FakeClock  # noqa: E402

KEY = "test-key-7f3a"
ENTRY = {"timestamp": ts(0), "service": "auth", "level": "INFO", "message": "GET /me 200", "response_time_ms": 40}

# Every write endpoint, with a request body that is valid when the key is right.
WRITES = [
    ("POST", "/api/v1/logs/ingest", {"json": {"entries": [ENTRY]}}),
    ("POST", "/api/v1/logs/upload", {"files": {"file": ("a.log", b'{"service":"auth","level":"INFO","message":"x"}\n')}}),
    ("PUT", "/api/v1/settings/detection/auth", {"json": {"z_threshold": 4.5}}),
    ("DELETE", "/api/v1/settings/detection/auth", {}),
    ("PATCH", "/api/v1/anomalies/1", {"json": {"status": "acknowledged"}}),
    ("POST", "/api/v1/anomalies/1/summarize", {}),
    ("POST", "/api/v1/anomalies/detect", {"json": {"minutes": 60}}),
    ("POST", "/api/v1/webhooks/test", {"json": {}}),
    ("POST", "/api/v1/webhooks/mock-receiver", {"json": {"event": "x"}}),
    ("DELETE", "/api/v1/webhooks/mock-receiver", {}),
]
READS = [
    "/health", "/", "/static/dashboard.js", "/docs", "/openapi.json",
    "/api/v1/logs", "/api/v1/logs/signatures", "/api/v1/health/summary", "/api/v1/health/trends",
    "/api/v1/anomalies", "/api/v1/settings/detection", "/api/v1/settings/detection/auth",
    "/api/v1/webhooks/deliveries", "/api/v1/webhooks/mock-receiver",
]


@pytest.fixture
def key_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "api_key", SecretStr(KEY))


def call(client, method, path, kwargs, key=None):
    headers = {"X-API-Key": key} if key is not None else {}
    return client.request(method, path, headers=headers, **kwargs)


# ------------------------------------------------------------------ inventory


def api_routes(routes):
    """Every APIRoute, including those inside included routers (newer FastAPI nests them)."""
    for r in routes:
        if isinstance(r, APIRoute):
            yield r
        elif (inner := getattr(r, "original_router", None)) is not None:
            yield from api_routes(inner.routes)


def test_every_write_route_is_protected_and_listed():
    """A new write endpoint can't be added without the key check (or without a test here)."""
    writes = set()
    for r in api_routes(app.routes):
        if r.methods - {"GET", "HEAD"}:
            calls = {d.call for d in r.dependant.dependencies}
            assert require_api_key in calls, f"{r.methods} {r.path} is not protected"
            writes |= {(m, r.path) for m in r.methods}
    listed = {(m, p.replace("/auth", "/{service}").replace("/1", "/{incident_id}")) for m, p, _ in WRITES}
    assert writes == listed


def test_swagger_has_an_authorize_button():
    schemes = app.openapi()["components"]["securitySchemes"]
    assert schemes["APIKeyHeader"] == {"type": "apiKey", "in": "header", "name": "X-API-Key",
                                       "description": "Needed on write endpoints when WATCHDOG_API_KEY is set"}


# ------------------------------------------------------------------ auth off (default)


def test_off_by_default(client):
    assert get_settings().api_key is None
    assert client.get("/health").json()["auth"] == "disabled"
    assert client.post("/api/v1/logs/ingest", json={"entries": [ENTRY]}).status_code == 200


def test_empty_key_means_off(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "api_key", SecretStr("  "))
    assert client.get("/health").json()["auth"] == "disabled"
    assert client.post("/api/v1/logs/ingest", json={"entries": [ENTRY]}).status_code == 200


# ------------------------------------------------------------------ auth on


@pytest.mark.parametrize("method, path, kwargs", WRITES, ids=[f"{m} {p}" for m, p, _ in WRITES])
def test_writes_need_the_key(client, key_on, monkeypatch, method, path, kwargs):
    monkeypatch.setattr(get_settings(), "ai_summary_enabled", False)  # summarize: 409, never a real call
    missing = call(client, method, path, kwargs)
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "missing_api_key"

    wrong = call(client, method, path, kwargs, key="not-the-key")
    assert wrong.status_code == 401
    assert wrong.json()["error"]["code"] == "invalid_api_key"
    assert KEY not in wrong.text  # never echoed

    ok = call(client, method, path, kwargs, key=KEY)
    assert ok.status_code not in (401, 403), ok.text  # 404/409 for a missing incident etc. is fine


@pytest.mark.parametrize("path", READS)
def test_reads_stay_open(client, key_on, path):
    assert client.get(path).status_code == 200


def test_health_reports_auth_and_dashboard_knows(client, key_on):
    assert client.get("/health").json()["auth"] == "api_key"
    assert client.get("/api/v1/health/summary").json()["features"]["write_auth"] is True


def test_rejected_write_changes_nothing(client, key_on):
    assert client.post("/api/v1/logs/ingest", json={"entries": [ENTRY]}).status_code == 401
    assert client.get("/api/v1/logs").json()["total"] == 0


def test_alerts_reach_own_mock_receiver(client, key_on):
    """With auth on, the server's alerts to its own mock receiver carry the key."""
    rng = random.Random(7)
    h = {"X-API-Key": KEY}
    for i in range(0, 60, 20):
        assert client.post("/api/v1/logs/ingest", headers=h,
                           json={"entries": normal_traffic(rng, ["payments"], range(i, i + 20))}).status_code == 200
    r = client.post("/api/v1/logs/ingest", headers=h,
                    json={"entries": minute_of_traffic(rng, "payments", 60, error_multiplier=15)})
    assert r.json()["anomalies"]
    [d] = client.get("/api/v1/webhooks/deliveries").json()["items"]
    assert d["success"], d["error"]
    assert client.get("/api/v1/webhooks/mock-receiver").json()["items"]


def test_key_is_never_sent_to_an_external_webhook(client, key_on, monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.headers))
        return httpx.Response(200)

    monkeypatch.setattr(get_settings(), "webhook_url", "https://hooks.example.test/x")
    monkeypatch.setattr(notifier, "http_client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    resp = client.post("/api/v1/webhooks/test", headers={"X-API-Key": KEY}, json={})
    assert resp.status_code == 200 and resp.json()["success"]
    assert seen and all("x-api-key" not in h for h in seen)


# ------------------------------------------------------------------ simulator


def run_sim(client, *extra):
    clock = FakeClock(datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc))
    return sim.main(["--backfill", "5", "--duration", "0", "--seed", "1", *extra],
                    client=client, clock=clock, sleep=clock.sleep)


def test_simulator_sends_the_key_from_env(client, key_on, monkeypatch):
    monkeypatch.setenv("WATCHDOG_API_KEY", KEY)
    assert run_sim(client) == 0
    assert client.get("/api/v1/logs").json()["total"] > 0


def test_simulator_sends_the_key_from_flag(client, key_on, monkeypatch):
    monkeypatch.delenv("WATCHDOG_API_KEY", raising=False)
    assert run_sim(client, "--api-key", KEY) == 0


def test_simulator_explains_a_missing_key(client, key_on, monkeypatch, capsys):
    monkeypatch.delenv("WATCHDOG_API_KEY", raising=False)
    assert run_sim(client) == 1
    assert "requires an API key" in capsys.readouterr().err


def test_simulator_needs_no_key_when_auth_is_off(client, monkeypatch):
    monkeypatch.delenv("WATCHDOG_API_KEY", raising=False)
    assert run_sim(client) == 0


# ------------------------------------------------------------------ behind a TLS proxy (container)


def test_behind_proxy_alerts_link_publicly_but_deliver_locally(client):
    """--proxy-headers makes request.base_url the public https URL. Alert links use it; the
    built-in mock receiver is still called on the server's own address (no hairpin needed)."""
    from starlette.requests import Request

    from app.services.notifier import local_base_url, resolve_target

    scope = {"type": "http", "scheme": "https", "server": ("0.0.0.0", 8000), "path": "/",
             "headers": [(b"host", b"watchdog.example.com")], "root_path": "", "query_string": b""}
    request = Request(scope)
    assert str(request.base_url) == "https://watchdog.example.com/"
    assert local_base_url(request) == "http://127.0.0.1:8000/"
    assert resolve_target(local_base_url(request)) == "http://127.0.0.1:8000/api/v1/webhooks/mock-receiver"
    request = Request({**scope, "server": ("testserver", 80)})
    assert local_base_url(request) == "http://testserver/"
