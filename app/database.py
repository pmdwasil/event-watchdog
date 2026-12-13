"""SQLAlchemy engine, session factory and declarative base."""

import logging
import threading
from collections.abc import Generator
from pathlib import Path

from sqlalchemy import create_engine, event, inspect
from sqlalchemy.exc import OperationalError
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    pass


def _make_engine(url: str) -> Engine:
    connect_args = {}
    if url.startswith("sqlite"):
        connect_args["check_same_thread"] = False  # FastAPI may use the session across threads
        db_path = url.split("///", 1)[-1]
        if db_path and db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    engine = create_engine(url, connect_args=connect_args)

    if url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _):  # pragma: no cover - trivial
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")  # readers don't block the ingest writer
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    return engine


engine = _make_engine(get_settings().database_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency that yields a session and always closes it."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """Create all tables. Models are imported here so they register on Base."""
    from app import models  # noqa: F401

    Base.metadata.create_all(bind=engine)


log = logging.getLogger("watchdog.database")
_repair_lock = threading.Lock()


def is_missing_schema(exc: BaseException) -> bool:
    """True when SQLite reports a missing table: the database file was deleted or replaced
    while the server was running, and SQLite quietly created an empty file in its place."""
    return isinstance(exc, OperationalError) and "no such table" in str(exc.orig)


def repair_schema() -> None:
    """Drop every pooled connection (some may still point at a deleted file) and create the
    tables again in the database file that exists now. Safe to call more than once."""
    with _repair_lock:
        engine.dispose()
        if inspect(engine).has_table("log_entries"):
            return  # another request already repaired it
        init_db()
    log.warning("Database tables were missing (file deleted or replaced while running); recreated them, empty")
