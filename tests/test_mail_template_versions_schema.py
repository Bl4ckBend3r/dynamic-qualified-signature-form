"""Schemat historii wiadomości systemowych: migracja 20261221_0054, kontrola schematu, nieaktualna baza.

Testy na prawdziwych silnikach wymagają P0_MARIADB_ADMIN_DATABASE_URL / P0_POSTGRES_ADMIN_DATABASE_URL
(tworzą i usuwają tymczasową bazę ``p0_test_*``). Bez nich są pomijane.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError

from database import create_session_factory
from models import Base, PlatformMailTemplate
from services.database_schema_service import REQUIRED_SCHEMA_COLUMNS, check_database_schema, missing_table_from_error
from tests.test_admin_panel import admin_app, admin_client, create_user, login  # noqa: F401
from tests.test_p0_database_integration import _config, _create_database, _database_url, _drop_database

VERSIONS = "platform_mail_template_versions"


class _Driver(Exception):
    def __init__(self, *args, pgcode=None):
        super().__init__(*args)
        self.pgcode = pgcode


@pytest.mark.parametrize(("error", "table"), [
    (ProgrammingError("SELECT", {}, _Driver(1146, "Table 'formularz_db_maria.platform_mail_template_versions' doesn't exist")), VERSIONS),
    (ProgrammingError("SELECT", {}, _Driver('relation "platform_mail_template_versions" does not exist', pgcode="42P01")), VERSIONS),
    (OperationalError("SELECT", {}, _Driver("no such table: platform_mail_template_versions")), VERSIONS),
    (ProgrammingError("SELECT", {}, _Driver(1064, "You have an error in your SQL syntax")), None),
    (OperationalError("SELECT", {}, _Driver(2003, "Can't connect to MySQL server")), None),
    (ValueError("Table 'x' doesn't exist"), None),
])
def test_missing_table_is_recognised_for_every_supported_engine(error, table):
    assert missing_table_from_error(error) == table


def test_startup_schema_check_reports_missing_versions_table(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'schema.db'}")
    Base.metadata.create_all(engine)
    assert VERSIONS not in check_database_schema(engine=engine)
    assert REQUIRED_SCHEMA_COLUMNS[VERSIONS] == {column.name for column in Base.metadata.tables[VERSIONS].columns} - {"id"}
    with engine.begin() as connection:
        connection.exec_driver_sql(f"DROP TABLE {VERSIONS}")
    assert check_database_schema(engine=engine)[VERSIONS] == sorted(REQUIRED_SCHEMA_COLUMNS[VERSIONS])


def test_outdated_schema_shows_admin_message_and_logs_traceback_once(admin_app, admin_client, caplog):  # noqa: F811
    create_user(admin_app)
    login(admin_client)
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        db.add(PlatformMailTemplate(template_type="stage_rollback", name="Cofnięcie", subject="Zapisany", html_body="<p>Zapisany</p>",
                                    text_body="Zapisany", is_active=True))
        db.commit()
        db.execute(sa.text(f"DROP TABLE {VERSIONS}"))
        db.commit()
    caplog.set_level(logging.ERROR)
    first = admin_client.get("/admin/mail-settings/system-templates")
    page = first.get_data(as_text=True)
    assert first.status_code == 503
    assert "Moduł chwilowo niedostępny" in page and "python -m alembic upgrade head" in page and VERSIONS in page
    assert "Traceback" not in page and "sqlite" not in page.lower()
    second = admin_client.get("/admin/mail-settings/system-templates/stage_rollback")
    assert second.status_code == 503
    records = [record for record in caplog.records if getattr(record, "event", "") == "schema_mismatch"]
    assert len(records) == 2 and [record.exc_info is not None for record in records] == [True, False]
    assert all(record.table == VERSIONS for record in records)
    # Inne widoki panelu działają; zapisana treść nie zginęła.
    assert admin_client.get("/admin/mail-settings").status_code == 200
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        assert db.query(PlatformMailTemplate).one().subject == "Zapisany"


def test_outdated_schema_is_not_explained_to_public_visitors(admin_app):  # noqa: F811
    @admin_app.get("/__schema_probe")
    def schema_probe():
        raise ProgrammingError("SELECT", {}, _Driver(1146, "Table 'db.platform_mail_template_versions' doesn't exist"))

    admin_app.config["PROPAGATE_EXCEPTIONS"] = False
    response = admin_app.test_client().get("/__schema_probe")
    body = response.get_data(as_text=True)
    assert response.status_code == 503 and "Serwis chwilowo niedostępny" in body
    assert VERSIONS not in body and "alembic" not in body


def _module_diffs(connection) -> list:
    """ORM vs physical schema, limited to the tables of the mail module."""
    tables = {VERSIONS, "platform_mail_templates", "mail_templates", "mail_footers", "system_mail_settings"}
    context = MigrationContext.configure(connection, opts={
        "compare_type": True,
        "include_object": lambda obj, name, kind, reflected, compare_to: (
            name in tables if kind == "table" else getattr(getattr(obj, "table", None), "name", None) in tables),
    })
    return compare_metadata(context, Base.metadata)


@pytest.mark.parametrize("environment_name", ["P0_MARIADB_ADMIN_DATABASE_URL", "P0_POSTGRES_ADMIN_DATABASE_URL"])
def test_versions_migration_on_real_database(environment_name):
    admin_url = os.getenv(environment_name, "").strip()
    if not admin_url:
        pytest.skip(f"Set {environment_name} to run this database integration test.")
    database = f"p0_test_{uuid4().hex[:12]}"
    _create_database(admin_url, database)
    url = _database_url(admin_url, database)
    engine = sa.create_engine(url)
    try:
        config = _config(url)
        command.upgrade(config, "20261210_0053")
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with engine.begin() as connection:
            connection.execute(sa.text(
                "INSERT INTO users (email, password_hash, role, is_active, created_at) VALUES ('a@example.test', 'x', 'super_admin', :t, :n)"),
                {"t": True, "n": now})
            user_id = connection.execute(sa.text("SELECT id FROM users")).scalar_one()
            connection.execute(sa.text(
                "INSERT INTO platform_mail_templates (template_type, name, subject, html_body, text_body, is_active, created_at, updated_at) "
                "VALUES ('stage_rollback', 'Cofnięcie', 'Zapisany temat', '<p>Zapisana treść</p>', 'Zapisana treść', :t, :n, :n)"),
                {"t": True, "n": now})
        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert _module_diffs(connection) == []
            assert connection.execute(sa.text("SELECT subject FROM platform_mail_templates WHERE template_type = 'stage_rollback'")).scalar_one() == "Zapisany temat"
        with engine.begin() as connection:
            connection.execute(sa.text(
                f"INSERT INTO {VERSIONS} (template_type, number, html_body, text_body, created_by_user_id) "
                "VALUES ('stage_rollback', 1, '<p>x</p>', 'x', :u)"), {"u": user_id})
            row = connection.execute(sa.text(f"SELECT status, subject, source, revision, created_at FROM {VERSIONS}")).one()
            assert (row.status, row.subject, row.source, row.revision) == ("draft", "", "editor", 1) and row.created_at is not None
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(sa.text(
                f"INSERT INTO {VERSIONS} (template_type, number, html_body, text_body) VALUES ('stage_rollback', 1, 'y', 'y')"))
        with engine.begin() as connection:
            connection.execute(sa.text("DELETE FROM users"))
            assert connection.execute(sa.text(f"SELECT created_by_user_id FROM {VERSIONS}")).scalar_one() is None
        assert check_database_schema(engine=engine) == {}
        command.downgrade(config, "20261210_0053")
        with engine.connect() as connection:
            assert VERSIONS not in sa.inspect(connection).get_table_names()
            assert connection.execute(sa.text("SELECT subject FROM platform_mail_templates WHERE template_type = 'stage_rollback'")).scalar_one() == "Zapisany temat"
        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert _module_diffs(connection) == []
    finally:
        engine.dispose()
        _drop_database(admin_url, database)
