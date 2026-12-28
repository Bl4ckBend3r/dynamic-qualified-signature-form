"""Ending one panel session and all sessions of an account (SEC-042)."""
from __future__ import annotations

import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from database import create_session_factory
from models import AccessRole, Base, Permission, RevokedAdminSession, User
from test_admin_panel import admin_app, admin_client, admin_csrf, create_form, create_user, login  # noqa: F401

DASHBOARD = "/admin/dashboard"


def alive(client) -> bool:
    return client.get(DASHBOARD).status_code == 200


def copy_of(app, client):
    copied = app.test_client()
    copied.set_cookie("session", client.get_cookie("session").value)
    return copied


def session(app):
    return create_session_factory(app.config["DATABASE_URL"])()


@pytest.fixture
def officer(admin_app, admin_client):  # noqa: F811
    """Super administrator in ``admin_client`` and another signed-in account."""
    create_user(admin_app)
    user_id = create_user(admin_app, email="u@example.com", role="form_manager")
    login(admin_client)
    client = admin_app.test_client()
    login(client, "u@example.com")
    assert alive(client)
    return user_id, client


def post(client, path, **data):
    return client.post(path, data={"csrf_token": admin_csrf(client), **data})


def test_logout_ends_only_this_session_and_its_copies(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    login(admin_client)
    other = admin_app.test_client()
    login(other)
    copied = copy_of(admin_app, admin_client)
    assert alive(copied)
    post(admin_client, "/admin/logout")
    assert not alive(copied) and not alive(admin_client)
    assert alive(other)
    login(admin_client)
    assert alive(admin_client)
    with session(admin_app) as db:
        assert len(db.query(RevokedAdminSession).one().session_hash) == 64


def test_session_without_identifier_ends_all_sessions_on_logout(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    other = admin_app.test_client()
    for client in (admin_client, other):
        login(client)
    with admin_client.session_transaction() as data:
        data.pop("admin_session_id")
    copied = copy_of(admin_app, admin_client)
    assert alive(copied)
    post(admin_client, "/admin/logout")
    assert not alive(copied) and not alive(other)


def test_expired_entries_are_removed_on_the_next_logout(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    with session(admin_app) as db:
        db.add(RevokedAdminSession(session_hash="old", expires_at=datetime.now(timezone.utc) - timedelta(days=1)))
        db.commit()
    login(admin_client)
    post(admin_client, "/admin/logout")
    with session(admin_app) as db:
        assert db.get(RevokedAdminSession, "old") is None and db.query(RevokedAdminSession).count() == 1


def test_blocking_ends_sessions_for_good(admin_app, admin_client, officer):  # noqa: F811
    user_id, client = officer
    for _ in range(2):  # block, unblock
        assert post(admin_client, f"/admin/users/{user_id}/toggle-block").status_code == 302
        assert not alive(client)


def test_administrator_can_end_all_sessions(admin_app, admin_client, officer):  # noqa: F811
    user_id, client = officer
    assert "Wyloguj wszędzie" in admin_client.get("/admin/users").get_data(as_text=True)
    assert post(client, f"/admin/users/{user_id}/revoke-sessions").status_code == 403
    assert admin_client.post(f"/admin/users/{user_id}/revoke-sessions").status_code == 400
    assert alive(client)
    assert post(admin_client, f"/admin/users/{user_id}/revoke-sessions").status_code == 302
    assert not alive(client) and alive(admin_client)
    login(client, "u@example.com")
    assert alive(client)


def save_user(client, user_id, **data):
    return post(client, f"/admin/users/{user_id}/edit", email="u@example.com",
                **{"role": "form_manager", "is_active": "on", **data})


def test_role_changes_end_sessions_and_other_edits_do_not(admin_app, admin_client, officer):  # noqa: F811
    user_id, client = officer
    form_id = create_form(admin_app)
    with session(admin_app) as db:
        form_role = AccessRole(key="t_form", name="F", scope="form")
        global_role = AccessRole(key="t_global", name="G", scope="global")
        permission = Permission(key="t_permission", name="P", category="t", scope="global")
        db.add_all([form_role, global_role, permission])
        db.commit()
        form_role_id, global_role_id = form_role.id, global_role.id
        permission_id = permission.id
    roles = {f"form_role_ids_{form_id}": str(form_role_id)}
    save_user(admin_client, user_id)
    save_user(admin_client, user_id, **roles)  # granting a form role does not interrupt work
    assert alive(client)
    steps = [
        lambda: save_user(admin_client, user_id),  # form role taken away
        lambda: save_user(admin_client, user_id, global_role_ids=str(global_role_id)),
        lambda: post(admin_client, f"/admin/roles/{global_role_id}/edit", scope="global", key="t_global",
                     name="G", is_active="on", permission_ids=str(permission_id)),
        lambda: save_user(admin_client, user_id, role="super_admin"),
    ]
    for number, step in enumerate(steps):
        assert step().status_code == 302, number
        assert not alive(client), number
        assert alive(admin_client), number
        login(client, "u@example.com")
        assert alive(client), number


def test_migration_is_repeatable_and_downgrade_does_not_revive_sessions(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "revoked_sessions", Path("migrations/versions/20261224_0059_revoked_admin_sessions.py"))
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(User.__table__.insert().values(email="a@example.com", password_hash="x"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.downgrade()
            assert "revoked_admin_sessions" not in sa.inspect(connection).get_table_names()
            assert connection.scalar(sa.text("SELECT session_version FROM users")) == 1
            migration.upgrade()
            migration.upgrade()
        columns = {column["name"] for column in sa.inspect(connection).get_columns("revoked_admin_sessions")}
    assert columns == {"session_hash", "expires_at"}
    engine.dispose()


def test_user_form_rejects_a_taken_or_empty_address(admin_app, admin_client, officer):  # noqa: F811
    user_id, _client = officer
    for path in (f"/admin/users/{user_id}/edit", "/admin/users/new"):
        for email, message in (("ADMIN@example.com ", "już istnieje"), ("", "Podaj poprawny adres")):
            response = post(admin_client, path, email=email, role="form_manager", password="Poprawne-Haslo-2026!x")
            assert response.status_code == 400 and message in response.get_data(as_text=True)
    with session(admin_app) as db:
        assert db.get(User, user_id).email == "u@example.com"
        assert db.query(User).count() == 2
