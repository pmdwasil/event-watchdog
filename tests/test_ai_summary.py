"""Optional AI incident summary. A fake client stands in for the Anthropic API: tests never call it."""

import json
import random
from types import SimpleNamespace

import pytest
from sqlalchemy import inspect

from app.config import get_settings
from app.database import engine, init_db
from app.services import ai_summary
from tests.traffic import minute_of_traffic, normal_traffic, post

SERVICES = ["payments", "auth", "search"]
GOOD = {
    "probable_cause": "The bank gateway is timing out, so charges fail.",
    "evidence": ["Timeout template went from 1/min to 14/min at 11:00"],
    "impact": "About half of card payments fail.",
    "next_steps": ["Check the bank gateway status page", "Look at gateway connection pool"],
    "confidence": "medium",
}


class FakeClient:
    """Records each request and answers like messages.create does."""

    def __init__(self, reply=None, error: Exception | None = None, stop_reason="end_turn"):
        self.calls, self.reply, self.error, self.stop_reason = [], reply, error, stop_reason
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        content = [] if self.reply is None else [SimpleNamespace(type="text", text=json.dumps(self.reply))]
        return SimpleNamespace(stop_reason=self.stop_reason, content=content, model=kwargs["model"])


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(get_settings(), "ai_summary_enabled", True)
    fake = FakeClient(GOOD)
    monkeypatch.setattr(ai_summary, "client_factory", lambda timeout: fake)
    return fake


def incidents(client):
    return client.get("/api/v1/anomalies", params={"limit": 500}).json()["items"]


def spike(client):
    """60 normal minutes, then an error spike on payments with a recognisable raw message."""
    rng = random.Random(7)
    post(client, normal_traffic(rng, SERVICES, range(60)))
    post(client, minute_of_traffic(rng, "payments", 60, error_multiplier=15,
                                   extra_errors=["Card 4111222233334444 rejected for user 8812"] * 3))
    [inc] = [i for i in incidents(client) if i["kind"] == "error_rate_spike"]
    return inc


def receipts(client):
    return client.get("/api/v1/webhooks/mock-receiver").json()["items"]


def test_off_by_default(client, monkeypatch):
    monkeypatch.setattr(ai_summary, "client_factory", lambda timeout: pytest.fail("must not call the API"))
    inc = spike(client)
    assert inc["ai_summary"] is None
    assert all(r["payload"]["incident"]["ai_summary"] is None for r in receipts(client))
    resp = client.post(f"/api/v1/anomalies/{inc['id']}/summarize")
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "ai_summary_disabled"


def test_summary_written_before_the_webhook(client, enabled):
    inc = spike(client)
    s = inc["ai_summary"]
    assert s["status"] == "ok" and s["probable_cause"] == GOOD["probable_cause"]
    assert s["confidence"] == "medium" and s["next_steps"] == GOOD["next_steps"]
    assert s["model"] == "claude-opus-5-5" and "generated_at" in s

    [payload] = [r["payload"] for r in receipts(client) if r["payload"]["incident"]["id"] == inc["id"]]
    assert payload["incident"]["ai_summary"]["probable_cause"] == GOOD["probable_cause"]
    assert "Probable cause (medium confidence): The bank gateway" in payload["text"]

    # one call per new incident, with the expected request shape
    call = next(c for c in enabled.calls if f'"id": {inc["id"]}' in c["messages"][0]["content"])
    assert call["model"] == "claude-opus-5-5"
    assert call["fallbacks"] == "default" and call["betas"] == [ai_summary.FALLBACK_BETA]
    assert call["output_config"]["format"]["type"] == "json_schema"
    assert call["output_config"]["effort"] == "low"
    assert "untrusted data" in call["system"]


def test_only_masked_templates_are_sent(client, enabled):
    inc = spike(client)
    call = next(c for c in enabled.calls if f'"id": {inc["id"]}' in c["messages"][0]["content"])
    sent = call["messages"][0]["content"]
    assert "4111222233334444" not in sent and "8812" not in sent  # raw values never leave
    assert "rejected for user" in sent  # ...but the masked template does
    ctx = json.loads(sent.removeprefix("<incident_data>\n").removesuffix("\n</incident_data>"))
    assert ctx["incident"]["service"] == "payments"
    assert ctx["health_per_minute"] and ctx["top_error_templates_during_incident"]


@pytest.mark.parametrize("fake, reason", [
    (FakeClient(error=TimeoutError("timed out")), "TimeoutError"),
    (FakeClient(GOOD, stop_reason="refusal"), "declined"),
    (FakeClient(None), "no text"),
])
def test_failure_still_sends_the_alert(client, monkeypatch, fake, reason):
    monkeypatch.setattr(get_settings(), "ai_summary_enabled", True)
    monkeypatch.setattr(ai_summary, "client_factory", lambda timeout: fake)
    inc = spike(client)
    assert inc["ai_summary"]["status"] == "error" and reason in inc["ai_summary"]["error"]
    [payload] = [r["payload"] for r in receipts(client) if r["payload"]["incident"]["id"] == inc["id"]]
    assert payload["incident"]["ai_summary"] is None and "Probable cause" not in payload["text"]
    assert inc["notified_at"] is not None


def test_missing_package_is_reported(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "ai_summary_enabled", True)

    def no_package(timeout):
        raise ImportError("No module named 'anthropic'")

    monkeypatch.setattr(ai_summary, "client_factory", no_package)
    inc = spike(client)
    assert "pip install anthropic" in inc["ai_summary"]["error"]


def test_summarize_on_demand(client, enabled):
    inc = spike(client)
    enabled.reply = {**GOOD, "probable_cause": "Second opinion.", "confidence": "high"}
    resp = client.post(f"/api/v1/anomalies/{inc['id']}/summarize")
    assert resp.status_code == 200
    assert resp.json()["ai_summary"]["probable_cause"] == "Second opinion."
    assert client.post("/api/v1/anomalies/999/summarize").status_code == 404


def test_old_database_gets_the_new_column():
    with engine.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE incidents DROP COLUMN ai_summary")
    assert "ai_summary" not in {c["name"] for c in inspect(engine).get_columns("incidents")}
    init_db()
    assert "ai_summary" in {c["name"] for c in inspect(engine).get_columns("incidents")}
