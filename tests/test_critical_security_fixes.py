"""Regression tests: public asset scope, document template sandbox, super_admin takeover."""
import json

import pytest
from flask import Flask
from jinja2 import UndefinedError
from jinja2.sandbox import SecurityError
from werkzeug.security import check_password_hash

from database import create_session_factory
from models import User
from pdf_generator import render_document_html
from tests.test_admin_panel import (  # noqa: F401 - fixtures used by name
    admin_app,
    admin_client,
    create_form,
    create_user,
    grant_rbac,
    login,
)

PASSWORD = "correct horse battery staple"


class RecordingStorage:
    def __init__(self):
        self.paths = []

    def read_bytes(self, path):
        self.paths.append(path)
        return b"content"


@pytest.fixture()
def asset_storage(app):
    storage = RecordingStorage()
    app.extensions["services"].storage = storage
    return storage


@pytest.mark.parametrize("path", [
    "output/demo/audit/log.json",
    "output/demo/pdf/umowa.pdf",
    "output/Logo/skan.png",
    "Formularze/demo.json",
    "Formularze/skan.png",
    "Logo/dane.csv",
    "Logo/../skan.png",
    "Formularze/Logo/../../output/demo/skan.png",
    "%2e%2e/inny/Logo/plik.png",
    "Logo/%2e%2e/%2e%2e/output/skan.png",
    "Logo%5c..%5cskan.png",
    "Logo//skan.png",
])
def test_private_storage_paths_are_not_public(client, asset_storage, path):
    assert client.get(f"/nextcloud-assets/{path}").status_code == 404
    assert asset_storage.paths == []


@pytest.mark.parametrize("path", ["Logo/znak.png", "Formularze/Logo/znak.png"])
def test_logo_images_stay_public(client, asset_storage, path):
    response = client.get(f"/nextcloud-assets/{path}")
    assert response.status_code == 200
    assert response.mimetype == "image/png"
    assert asset_storage.paths == ["Formularze/Logo/znak.png"]


def test_svg_logo_is_served_without_script_execution(client, asset_storage):
    response = client.get("/nextcloud-assets/Logo/znak.svg")
    assert response.status_code == 200
    assert response.headers["Content-Security-Policy"].startswith("sandbox;")


@pytest.mark.parametrize("template", [
    "{{ cycler.__init__.__globals__.os.getpid() }}",
    "{{ url_for.__func__.__globals__ }}",
    "{{ ''|attr('__class__')|attr('__mro__') }}",
    "{{ config.SECRET_KEY }}",
    "{{ request.environ }}",
    "{{ session.admin_user_id }}",
    "{{ g.admin_user }}",
])
def test_document_templates_cannot_reach_application_internals(app, template):
    with app.test_request_context():
        try:
            html = render_document_html(app, f"<i>[{template}]</i>", {})
        except (SecurityError, UndefinedError):
            return
    # A blocked value that does not raise must render as empty text.
    assert "<i>[]</i>" in html


def test_document_template_keeps_filters_autoescape_and_app_values(app):
    with app.test_request_context():
        html = render_document_html(
            app,
            "<p>{{ name }}|{{ app_name }}|{{ day|business_datetime('%Y') if day }}|{% for i in range(2) %}{{ i }}{% endfor %}</p>",
            {"name": "<b>Jan</b>", "day": None},
        )
    assert f"&lt;b&gt;Jan&lt;/b&gt;|{app.config['APP_NAME']}||01" in html


def test_document_rendering_works_with_plain_flask_app():
    assert "wartość" in render_document_html(Flask(__name__), "{{ value }}", {"value": "wartość"})


@pytest.mark.parametrize("kind", ["agreement", "declaration", "document"])
def test_form_editor_cannot_execute_code_in_preview(admin_app, admin_client, kind):  # noqa: F811
    from services.documents.document_builder_service import default_document_builder_document

    owner_id = create_user(admin_app)
    editor_id = create_user(admin_app, email="editor@example.com", role="form_manager")
    definition = {"title": "Test", "fields": [], "documents": [{"id": "custom", "label": "Custom", "template_source": "builder"}]}
    form_id = create_form(admin_app, slug="ssti", user_id=owner_id, definition_json=definition)
    grant_rbac(admin_app, editor_id, ["can_edit_form", "can_view_submissions"], form_id=form_id)
    login(admin_client, email="editor@example.com")
    with admin_client.session_transaction() as session:
        token = next(value for key, value in session.items() if "csrf" in key)

    builder = default_document_builder_document(kind)
    builder["blocks"] = [{
        "id": "p1", "type": "paragraph",
        "runs": [{"text": "PID={{ cycler.__init__.__globals__.os.getpid() }}"}],
    }]
    document_id = "custom" if kind == "document" else kind
    response = admin_client.post(
        f"/admin/forms/{form_id}/documents/{document_id}/preview",
        data={"csrf_token": token, "builder_json": json.dumps(builder)},
    )
    assert response.status_code == 422, response.get_data(as_text=True)
    assert "niedozwolonej operacji" in json.dumps(response.get_json(), ensure_ascii=False)


@pytest.fixture()
def accounts(admin_app, admin_client):  # noqa: F811
    """A delegated user manager logged in next to a super administrator."""
    super_id = create_user(admin_app, email="root@example.com")
    manager_id = create_user(admin_app, email="manager@example.com", role="admin")
    other_id = create_user(admin_app, email="other@example.com", role="form_manager")
    grant_rbac(admin_app, manager_id, ["can_manage_users", "can_manage_roles"], global_scope=True)
    login(admin_client, email="manager@example.com")
    with admin_client.session_transaction() as session:
        token = next(value for key, value in session.items() if "csrf" in key)
    return {"super": super_id, "manager": manager_id, "other": other_id, "token": token}


def load_user(app, user_id):
    with create_session_factory(app.config["DATABASE_URL"])() as db:
        return db.get(User, user_id)


@pytest.mark.parametrize("action,data", [
    ("password", {"password": PASSWORD, "password_confirm": PASSWORD}),
    ("toggle-block", {}),
    ("delete", {}),
    ("edit", {"email": "taken@example.com", "role": "form_manager", "password": PASSWORD}),
])
def test_user_manager_cannot_change_super_admin(admin_app, admin_client, accounts, action, data):  # noqa: F811
    response = admin_client.post(
        f"/admin/users/{accounts['super']}/{action}", data={"csrf_token": accounts["token"], **data})
    assert response.status_code == 403
    user = load_user(admin_app, accounts["super"])
    assert (user.email, user.role, user.is_blocked) == ("root@example.com", "super_admin", False)
    assert check_password_hash(user.password_hash, "secret")


@pytest.mark.parametrize("target", ["manager", "other"])
def test_user_manager_cannot_grant_super_admin(admin_app, admin_client, accounts, target):  # noqa: F811
    before = load_user(admin_app, accounts[target]).role
    response = admin_client.post(f"/admin/users/{accounts[target]}/edit", data={
        "csrf_token": accounts["token"], "email": "x@example.com", "role": "super_admin", "is_active": "on"})
    assert response.status_code == 403
    assert load_user(admin_app, accounts[target]).role == before


def test_user_manager_cannot_create_super_admin(admin_client, accounts):  # noqa: F811
    response = admin_client.post("/admin/users/new", data={
        "csrf_token": accounts["token"], "email": "new@example.com", "role": "super_admin",
        "password": PASSWORD, "is_active": "on"})
    assert response.status_code == 403
    assert 'value="super_admin"' not in admin_client.get("/admin/users/new").get_data(as_text=True)


def test_user_manager_still_manages_regular_accounts(admin_app, admin_client, accounts):  # noqa: F811
    listing = admin_client.get("/admin/users").get_data(as_text=True)
    assert f"/admin/users/{accounts['other']}/password" in listing
    assert f"/admin/users/{accounts['super']}/password" not in listing
    response = admin_client.post(f"/admin/users/{accounts['other']}/password", data={
        "csrf_token": accounts["token"], "password": PASSWORD, "password_confirm": PASSWORD})
    assert response.status_code == 302
    assert check_password_hash(load_user(admin_app, accounts["other"]).password_hash, PASSWORD)


def test_super_admin_can_still_manage_super_admins(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    target_id = create_user(admin_app, email="second@example.com")
    login(admin_client)
    with admin_client.session_transaction() as session:
        token = next(value for key, value in session.items() if "csrf" in key)
    response = admin_client.post(f"/admin/users/{target_id}/password", data={
        "csrf_token": token, "password": PASSWORD, "password_confirm": PASSWORD})
    assert response.status_code == 302
    assert 'value="super_admin"' in admin_client.get("/admin/users/new").get_data(as_text=True)
