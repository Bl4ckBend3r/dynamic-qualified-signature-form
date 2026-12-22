"""Samodzielna zmiana hasła: dostęp dla wszystkich ról, walidacja, sesje, limiter, audyt."""
from __future__ import annotations

import json

import pytest
from werkzeug.security import check_password_hash

from database import create_session_factory
from models import User
from services.account_password_service import (
    MESSAGE_MISMATCH,
    MESSAGE_SAME_AS_CURRENT,
    MESSAGE_SUCCESS,
    MESSAGE_WRONG_CURRENT,
)
from tests.test_admin_panel import admin_app, admin_client, create_user, grant_rbac, login  # noqa: F401 - fixtures

OLD = "stare-haslo-123"
NEW = "nowe-bezpieczne-haslo-2026"
URL = "/admin/account/password"


def token_of(client, url=URL) -> str:
    html = client.get(url).get_data(as_text=True)
    return html.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]


def change(client, *, current=OLD, new=NEW, confirm=None, token=None, extra=None):
    data = {
        "csrf_token": token if token is not None else token_of(client),
        "current_password": current,
        "new_password": new,
        "new_password_confirm": new if confirm is None else confirm,
    }
    data.update(extra or {})
    return client.post(URL, data=data)


def user_row(app, user_id) -> User:
    with create_session_factory(app.config["DATABASE_URL"])() as db:
        user = db.get(User, user_id)
        db.expunge(user)
        return user


@pytest.fixture()
def audit_entries(admin_app):  # noqa: F811
    entries: list[dict] = []
    service = admin_app.extensions["services"].audit_log_service
    original = service.repository.append
    service.repository.append = entries.append
    yield entries
    service.repository.append = original


# "przyszla_rola" udaje rolę dodaną w przyszłości: dostęp nie zależy od listy nazw ról.
@pytest.mark.parametrize("role", ["form_manager", "admin", "przyszla_rola"])
def test_every_local_role_sees_the_tab_and_changes_own_password(admin_app, admin_client, role, audit_entries):  # noqa: F811
    user_id = create_user(admin_app, email="osoba@example.com", password=OLD, role=role)
    assert login(admin_client, "osoba@example.com", OLD).status_code == 302
    dashboard = admin_client.get("/admin/dashboard").get_data(as_text=True)
    assert 'href="/admin/account/password"' in dashboard and "Zmień hasło" in dashboard

    page = admin_client.get(URL).get_data(as_text=True)
    assert 'autocomplete="current-password"' in page and page.count('autocomplete="new-password"') == 2
    assert page.count("data-password-toggle") == 3 and "osoba@example.com" in page

    response = change(admin_client)
    assert response.status_code == 302 and response.headers["Location"].endswith(URL)
    assert MESSAGE_SUCCESS in admin_client.get(URL).get_data(as_text=True)
    stored = user_row(admin_app, user_id)
    assert check_password_hash(stored.password_hash, NEW) and stored.session_version == 1
    assert [entry["event_type"] for entry in audit_entries] == ["ACCOUNT_PASSWORD_CHANGED"]
    serialized = json.dumps(audit_entries)
    assert OLD not in serialized and NEW not in serialized and stored.password_hash not in serialized
    assert audit_entries[0]["metadata"] == {"user_id": user_id, "outcome": "success", "method": "self_service"}


def test_new_password_works_and_old_password_no_longer_logs_in(admin_app, admin_client):  # noqa: F811
    create_user(admin_app, email="u@example.com", password=OLD, role="form_manager")
    login(admin_client, "u@example.com", OLD)
    assert change(admin_client).status_code == 302
    admin_client.post("/admin/logout", data={"csrf_token": token_of(admin_client)})
    assert login(admin_client, "u@example.com", OLD).status_code == 401
    assert login(admin_client, "u@example.com", NEW).status_code == 302


def test_other_sessions_are_signed_out_and_current_one_is_renewed(admin_app, admin_client):  # noqa: F811
    create_user(admin_app, email="u@example.com", password=OLD, role="form_manager")
    other = admin_app.test_client()
    login(other, "u@example.com", OLD)
    assert other.get("/admin/dashboard").status_code == 200
    login(admin_client, "u@example.com", OLD)
    old_token = token_of(admin_client)

    assert change(admin_client, token=old_token).status_code == 302
    assert admin_client.get("/admin/dashboard").status_code == 200
    assert token_of(admin_client) != old_token
    signed_out = other.get("/admin/dashboard")
    assert signed_out.status_code == 302 and "/admin/" in signed_out.headers["Location"]


@pytest.mark.parametrize(
    ("kwargs", "field", "message"),
    [
        ({"current": "zle-haslo-123456"}, "current_password", MESSAGE_WRONG_CURRENT),
        ({"confirm": "inne-haslo-2026-xyz"}, "new_password_confirm", MESSAGE_MISMATCH),
        ({"new": "krotkie"}, "new_password", "Nowe hasło nie spełnia wymagań bezpieczeństwa."),
        ({"new": "password1234"}, "new_password", "Hasło jest zbyt popularne."),
        ({"new": "x" * 4097}, "new_password", "Hasło jest zbyt długie."),
        ({"new": OLD}, "new_password", MESSAGE_SAME_AS_CURRENT),
        ({"current": ""}, "current_password", "Podaj aktualne hasło."),
        ({"new": "", "confirm": ""}, "new_password", "Podaj nowe hasło."),
    ],
)
def test_invalid_requests_are_rejected_next_to_the_field(admin_app, admin_client, kwargs, field, message):  # noqa: F811
    user_id = create_user(admin_app, email="u@example.com", password=OLD, role="form_manager")
    login(admin_client, "u@example.com", OLD)
    response = change(admin_client, **kwargs)
    html = response.get_data(as_text=True)
    assert response.status_code == 400
    error = html.split(f'id="account-{field}-error"', 1)[1].split("</p>", 1)[0]
    assert message in error and "hidden" not in error.split(">", 1)[0]
    assert f'id="account-{field}"' in html and 'aria-invalid="true"' in html
    # Formularz nigdy nie odsyła wpisanych haseł.
    for value in (OLD, NEW, kwargs.get("new"), kwargs.get("current"), kwargs.get("confirm")):
        if value and len(value) > 6:
            assert f'value="{value}"' not in html
    stored = user_row(admin_app, user_id)
    assert check_password_hash(stored.password_hash, OLD) and stored.session_version == 0


def test_user_id_comes_from_session_not_from_form(admin_app, admin_client):  # noqa: F811
    victim_id = create_user(admin_app, email="ofiara@example.com", password=OLD, role="form_manager")
    create_user(admin_app, email="u@example.com", password=OLD, role="form_manager")
    login(admin_client, "u@example.com", OLD)
    response = change(admin_client, extra={"user_id": str(victim_id), "email": "ofiara@example.com"})
    assert response.status_code == 302
    assert check_password_hash(user_row(admin_app, victim_id).password_hash, OLD)
    assert admin_client.post(f"/admin/users/{victim_id}/password", data={
        "csrf_token": token_of(admin_client), "password": NEW, "password_confirm": NEW,
    }).status_code == 403
    assert check_password_hash(user_row(admin_app, victim_id).password_hash, OLD)


def test_anonymous_access_and_missing_csrf_are_refused(admin_app, admin_client):  # noqa: F811
    response = admin_client.get(URL)
    assert response.status_code == 302 and "next=/admin/account/password" in response.headers["Location"]
    assert admin_client.post(URL, data={"current_password": OLD}).status_code in {302, 400}
    user_id = create_user(admin_app, email="u@example.com", password=OLD, role="form_manager")
    login(admin_client, "u@example.com", OLD)
    assert change(admin_client, token="").status_code == 400
    assert change(admin_client, token="falszywy-token").status_code == 400
    assert check_password_hash(user_row(admin_app, user_id).password_hash, OLD)


def test_failed_attempts_are_rate_limited_per_account(admin_app, admin_client, audit_entries):  # noqa: F811
    user_id = create_user(admin_app, email="u@example.com", password=OLD, role="form_manager")
    login(admin_client, "u@example.com", OLD)
    limit = admin_app.extensions["services"].admin_login_rate_limit_service.policy.short_attempts
    statuses = [change(admin_client, current=f"zle-haslo-{index:06d}").status_code for index in range(limit)]
    assert statuses[:-1] == [400] * (limit - 1) and statuses[-1] == 429
    blocked = change(admin_client)
    assert blocked.status_code == 429 and "Retry-After" in blocked.headers
    assert "Zbyt wiele nieudanych prób" in blocked.get_data(as_text=True)
    assert check_password_hash(user_row(admin_app, user_id).password_hash, OLD)
    assert {entry["metadata"]["outcome"] for entry in audit_entries} == {"wrong_current_password", "rate_limited"}
    # Limit dotyczy zmiany hasła, nie logowania.
    assert admin_client.get("/admin/dashboard").status_code == 200


def test_concurrent_change_with_stale_version_changes_nothing(admin_app):  # noqa: F811
    user_id = create_user(admin_app, email="u@example.com", password=OLD, role="form_manager")
    service = admin_app.extensions["services"].account_password_service
    factory = create_session_factory(admin_app.config["DATABASE_URL"])
    with factory() as first, factory() as second:
        user_a, user_b = first.get(User, user_id), second.get(User, user_id)
        assert service.change_own_password(first, user_a, current_password=OLD, new_password=NEW,
                                           new_password_confirm=NEW).ok
        late = service.change_own_password(second, user_b, current_password=OLD, new_password="inne-haslo-2026-abc",
                                           new_password_confirm="inne-haslo-2026-abc")
    assert late.ok is False and late.status == 409
    stored = user_row(admin_app, user_id)
    assert check_password_hash(stored.password_hash, NEW) and stored.session_version == 1


def test_super_admin_keeps_existing_flow_without_a_duplicate_tab(admin_app, admin_client):  # noqa: F811
    admin_id = create_user(admin_app, password=OLD)
    other_id = create_user(admin_app, email="inny@example.com", password=OLD, role="form_manager")
    other = admin_app.test_client()
    login(other, "inny@example.com", OLD)
    login(admin_client, password=OLD)
    dashboard = admin_client.get("/admin/dashboard").get_data(as_text=True)
    assert 'href="/admin/account/password"' not in dashboard
    assert f'/admin/users/{admin_id}/password' in admin_client.get("/admin/users").get_data(as_text=True)

    token = token_of(admin_client, f"/admin/users/{other_id}/password")
    response = admin_client.post(f"/admin/users/{other_id}/password",
                                 data={"csrf_token": token, "password": NEW, "password_confirm": NEW})
    assert response.status_code == 302
    assert check_password_hash(user_row(admin_app, other_id).password_hash, NEW)
    assert other.get("/admin/dashboard").status_code == 302  # hasło ustawione przez administratora wylogowuje

    token = token_of(admin_client, f"/admin/users/{admin_id}/password")
    response = admin_client.post(f"/admin/users/{admin_id}/password",
                                 data={"csrf_token": token, "password": NEW, "password_confirm": NEW})
    assert response.status_code == 302
    assert admin_client.get("/admin/users").status_code == 200  # własna sesja odnowiona
    assert admin_client.get(URL).status_code == 200  # strona samodzielnej zmiany jest dostępna z adresu


def test_global_user_managers_use_the_users_list_instead_of_the_tab(admin_app, admin_client):  # noqa: F811
    user_id = create_user(admin_app, email="kadry@example.com", password=OLD, role="form_manager")
    grant_rbac(admin_app, user_id, ["can_manage_users"], global_scope=True)
    login(admin_client, "kadry@example.com", OLD)
    assert 'href="/admin/account/password"' not in admin_client.get("/admin/dashboard").get_data(as_text=True)
    assert f'/admin/users/{user_id}/password' in admin_client.get("/admin/users").get_data(as_text=True)


def test_sessions_issued_before_versioning_stay_valid_until_a_change(admin_app, admin_client):  # noqa: F811
    create_user(admin_app, email="u@example.com", password=OLD, role="form_manager")
    login(admin_client, "u@example.com", OLD)
    with admin_client.session_transaction() as session:
        session.pop("admin_session_version")
    assert admin_client.get("/admin/dashboard").status_code == 200


def test_blocked_user_cannot_use_the_form(admin_app, admin_client):  # noqa: F811
    user_id = create_user(admin_app, email="u@example.com", password=OLD, role="form_manager")
    login(admin_client, "u@example.com", OLD)
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        db.get(User, user_id).is_blocked = True
        db.commit()
    assert admin_client.get(URL).status_code == 302

