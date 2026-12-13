from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app


def test_health_ok():
    with TestClient(app) as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["database"] == "ok"


def test_default_thresholds_loaded():
    t = get_settings().thresholds
    assert t.z_threshold == 4.0
    assert t.min_errors == 5
    assert t.error_rate_threshold == 0.25
    assert t.cooldown_minutes == 5
