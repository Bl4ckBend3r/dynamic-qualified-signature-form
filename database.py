from __future__ import annotations

import os
from functools import lru_cache

try:
    from dotenv import load_dotenv
except ModuleNotFoundError:
    load_dotenv = None

if load_dotenv:
    load_dotenv()


def get_database_url() -> str:
    return os.getenv("DATABASE_URL", "").strip()


def normalize_database_url(database_url: str) -> str:
    url = str(database_url or "").strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def require_sqlalchemy():
    try:
        import sqlalchemy
        from sqlalchemy.orm import sessionmaker
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "DATABASE_URL is configured, but SQLAlchemy is not installed. "
            "Install project requirements before enabling PostgreSQL."
        ) from exc
    return sqlalchemy, sessionmaker


@lru_cache(maxsize=4)
def create_engine(database_url: str):
    sqlalchemy, _ = require_sqlalchemy()
    url = sqlalchemy.make_url(normalize_database_url(database_url))
    options = {}
    if url.get_backend_name() in {"mysql", "mariadb"}:
        # Same as PostgreSQL's default. Under REPEATABLE READ a transaction that read anything
        # before SELECT ... FOR UPDATE keeps its old snapshot, so checks made after waiting for
        # the lock (free training seats) miss what the previous holder committed (SEC-045).
        options["isolation_level"] = "READ COMMITTED"
    return sqlalchemy.create_engine(url, future=True, pool_pre_ping=True, **options)


@lru_cache(maxsize=4)
def create_session_factory(database_url: str):
    _, sessionmaker = require_sqlalchemy()
    from sqlalchemy import event
    from sqlalchemy.orm import Session, with_loader_criteria

    from models import FormSubmission

    class ApplicationSession(Session):
        pass

    @event.listens_for(ApplicationSession, "do_orm_execute")
    def hide_archived_submissions(execute_state):
        if execute_state.is_select and not execute_state.execution_options.get("include_deleted_submissions"):
            execute_state.statement = execute_state.statement.options(
                with_loader_criteria(
                    FormSubmission,
                    lambda row: row.deleted_at.is_(None),
                    include_aliases=True,
                )
            )

    return sessionmaker(bind=create_engine(database_url), class_=ApplicationSession,
                        expire_on_commit=False, future=True)
