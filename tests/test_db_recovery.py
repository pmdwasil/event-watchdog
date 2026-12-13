"""The server recovers when its database loses its tables while running
(for example, the SQLite file is deleted under a live server)."""

from sqlalchemy import inspect

from app.database import Base, engine
from app.main import app
from fastapi.testclient import TestClient


def _drop_all_tables():
    Base.metadata.drop_all(bind=engine)
    assert not inspect(engine).has_table("log_entries")


def test_missing_tables_give_clear_503_then_recover(client):
    _drop_all_tables()
    resp = client.get("/api/v1/logs")
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "database_reset"
    assert "retry" in resp.json()["error"]["message"]
    assert inspect(engine).has_table("log_entries")

    # The retry works, including the upload that failed for the user.
    files = {"file": ("app.log", b"2026-12-13T10:00:00Z ERROR [orders] boom\n", "text/plain")}
    up = client.post("/api/v1/logs/upload", files=files)
    assert up.status_code == 200 and up.json()["stored"] == 1


def test_health_repairs_missing_tables(client):
    _drop_all_tables()
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert body["database"].startswith("repaired")
    assert client.get("/health").json()["database"] == "ok"


def test_unexpected_errors_use_the_json_envelope(monkeypatch):
    import app.api.health as health_api

    def boom(*_a, **_k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(health_api, "compute_summary", boom)
    with TestClient(app, raise_server_exceptions=False) as c:
        resp = c.get("/api/v1/health/summary")
    assert resp.status_code == 500
    assert resp.json()["error"]["code"] == "internal_error"
    assert "kaboom" not in resp.text  # internals stay in the server log
