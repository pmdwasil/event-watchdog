import os

# Tests use a throwaway database so they never touch data/watchdog.db.
# This must run before any app module is imported (the engine is created at import time).
os.environ.setdefault("WATCHDOG_DATABASE_URL", "sqlite:///./data/test_watchdog.db")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.database import Base, engine, init_db  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_db():
    """Every test starts with empty tables."""
    init_db()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    from app.services import ml_detector

    ml_detector.reset_models()
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def webhooks_into_app(monkeypatch):
    """Send webhooks into this app (its mock receiver) instead of the network, with no retry waits.

    TestClient is an httpx.Client, so the notifier uses it unchanged; the default target is
    http://testserver/api/v1/webhooks/mock-receiver."""
    from app.config import get_settings
    from app.services import notifier

    monkeypatch.setattr(notifier, "http_client", lambda: TestClient(app))
    monkeypatch.setattr(get_settings(), "webhook_backoff_seconds", 0)
    yield
