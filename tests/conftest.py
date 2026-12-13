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
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c
