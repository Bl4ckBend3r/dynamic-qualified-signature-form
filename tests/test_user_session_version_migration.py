"""Migracja 20261222_0055: users.session_version (unieważnianie sesji po zmianie hasła).

Pełny łańcuch migracji wymaga MariaDB/PostgreSQL; tu, jak w pozostałych testach SQLite, uruchamiana
jest sama migracja na schemacie z modeli bez nowej kolumny.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from models import Base

MIGRATION = Path("migrations/versions/20261222_0055_user_session_version.py")


def _run(connection, function_name: str) -> None:
    namespace: dict = {}
    exec(compile(MIGRATION.read_text(encoding="utf-8"), str(MIGRATION), "exec"), namespace)
    namespace["op"] = Operations(MigrationContext.configure(connection))
    namespace[function_name]()


def _columns(engine) -> set[str]:
    return {column["name"] for column in sa.inspect(engine).get_columns("users")}


def test_session_version_migration_is_additive_and_reversible(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'session_version.db'}")
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql("ALTER TABLE users DROP COLUMN session_version")
        connection.execute(sa.text(
            "INSERT INTO users (email, password_hash, role, is_active, is_blocked, created_at, updated_at) "
            "VALUES ('a@example.test', 'hash-x', 'form_manager', 1, 0, :n, :n)"), {"n": datetime.now(timezone.utc).isoformat(" ")})
    assert "session_version" not in _columns(engine)

    with engine.begin() as connection:
        _run(connection, "upgrade")
    assert "session_version" in _columns(engine)
    with engine.connect() as connection:
        row = connection.execute(sa.text("SELECT email, password_hash, session_version FROM users")).one()
    assert tuple(row) == ("a@example.test", "hash-x", 0)

    with engine.begin() as connection:
        _run(connection, "downgrade")
    assert "session_version" not in _columns(engine)
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT password_hash FROM users")).scalar_one() == "hash-x"
    engine.dispose()


def test_migration_follows_the_previous_head():
    source = MIGRATION.read_text(encoding="utf-8")
    assert 'down_revision = "20261221_0054"' in source and 'revision = "20261222_0055"' in source
