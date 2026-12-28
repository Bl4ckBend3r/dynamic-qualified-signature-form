"""Migracja 20261222_0056: skróty tokenów uczestników (SEC-021).

Jak w test_user_session_version_migration.py: sama migracja na schemacie z modeli
(SQLite), bez pełnego łańcucha.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.orm import Session

from models import Base, FormSubmission

MIGRATION = Path("migrations/versions/20261222_0056_participant_access_tokens.py")


def _run(connection, function_name: str) -> None:
    namespace: dict = {}
    exec(compile(MIGRATION.read_text(encoding="utf-8"), str(MIGRATION), "exec"), namespace)
    namespace["op"] = Operations(MigrationContext.configure(connection))
    namespace[function_name]()


def test_migration_backfills_digests_keeps_plaintext_and_is_reversible(tmp_path, monkeypatch):
    monkeypatch.setenv("PARTICIPANT_TOKEN_TTL_DAYS", "90")
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'tokens.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([FormSubmission(submission_id=public_id, form_slug="f", access_token=token)
                    for public_id, token in (("s-1", "legacy-token-1"), ("s-2", ""), ("s-3", "legacy-token-3"))])
        db.commit()
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE participant_access_tokens")

    with engine.begin() as connection:
        _run(connection, "upgrade")
    with engine.connect() as connection:
        rows = connection.execute(sa.text(
            "SELECT s.submission_id, t.token_hash, t.purpose, t.expires_at FROM participant_access_tokens t "
            "JOIN form_submissions s ON s.id = t.submission_id ORDER BY s.submission_id")).all()
        plaintext = connection.execute(sa.text(
            "SELECT access_token FROM form_submissions ORDER BY submission_id")).scalars().all()
    assert [(row[0], row[1], row[2]) for row in rows] == [
        ("s-1", hashlib.sha256(b"legacy-token-1").hexdigest(), "legacy"),
        ("s-3", hashlib.sha256(b"legacy-token-3").hexdigest(), "legacy"),
    ]
    assert all(row[3] is not None for row in rows)
    assert plaintext == ["legacy-token-1", "", "legacy-token-3"]  # cleared only by a later revision

    with engine.begin() as connection:
        _run(connection, "downgrade")
    assert "participant_access_tokens" not in sa.inspect(engine).get_table_names()
    engine.dispose()


def test_migration_follows_the_previous_head():
    source = MIGRATION.read_text(encoding="utf-8")
    assert 'down_revision = "20261222_0055"' in source and 'revision = "20261222_0056"' in source
