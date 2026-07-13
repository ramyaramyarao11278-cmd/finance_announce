"""Database engine / session helpers (SQLite first, PostgreSQL-ready)."""

from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from storage.models import Base

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_URL = f"sqlite:///{(ROOT / 'data' / 'db' / 'announce.db').as_posix()}"


def get_database_url() -> str:
    return os.environ.get("DATABASE_URL") or DEFAULT_DB_URL


def create_db_engine(url: str | None = None, echo: bool = False) -> Engine:
    db_url = url or get_database_url()
    connect_args = {}
    if db_url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
        connect_args["timeout"] = 60
        # Ensure parent dir exists for sqlite file
        if ":///" in db_url:
            raw = db_url.split(":///", 1)[1]
            Path(raw).parent.mkdir(parents=True, exist_ok=True)
    return create_engine(db_url, echo=echo, future=True, connect_args=connect_args)


def init_db(engine: Engine | None = None) -> Engine:
    eng = engine or create_db_engine()
    if eng.dialect.name == "sqlite":
        with eng.begin() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            conn.exec_driver_sql("PRAGMA busy_timeout=60000")
    Base.metadata.create_all(eng)
    return eng


def make_session_factory(engine: Engine | None = None) -> sessionmaker[Session]:
    eng = engine or init_db()
    return sessionmaker(bind=eng, autoflush=True, autocommit=False, future=True)
