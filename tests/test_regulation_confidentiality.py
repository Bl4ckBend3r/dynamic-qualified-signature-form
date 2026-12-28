"""SEC-015: a confidential regulation is available only to people who may see it."""
import html
import importlib.util
import re
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from database import create_session_factory
from models import Form, FormField, FormRegulation, FormSubmission
from services.form_access_service import generate_share_token
from test_admin_panel import admin_app, admin_client, admin_csrf, create_form, create_user, login  # noqa: F401

URL = "/form/regulated/regulamin"


@pytest.fixture()
def regulated(admin_app, tmp_path):  # noqa: F811
    field = {"type": "checkbox", "name": "accept_regulamin", "label": "Regulamin", "required": True,
             "options": [{"value": "Tak", "label": "Akceptuję"}]}
    form_id = create_form(admin_app, slug="regulated", definition_json={"title": "R", "fields": [field]})
    path = tmp_path / "regulamin.pdf"
    path.write_bytes(b"%PDF-1.4 regulamin")
    sessions = create_session_factory(admin_app.config["DATABASE_URL"])
    with sessions() as db:
        db.add(FormField(form_id=form_id, name="accept_regulamin", label="Regulamin", type="checkbox",
                         required=True, options=field["options"], active=True))
        db.add(FormRegulation(form_id=form_id, original_filename="regulamin.pdf", storage_path=str(path),
                              mime_type="application/pdf"))
        db.commit()

    def change(**values):
        with sessions() as db:
            form = db.get(Form, form_id)
            for name, value in values.items():
                setattr(form, name, value)
            db.commit()

    admin_app.extensions["test_change_form"] = change
    return admin_app, form_id, change, sessions


def _link(client, address="/form/regulated"):
    page = client.get(address).get_data(as_text=True)
    return html.unescape(re.search(r'href="(/form/regulated/regulamin[^"]*)"', page).group(1))


def test_unlisted_is_not_confidential_by_itself(regulated):
    app, _, change, _ = regulated
    change(is_listed=False, share_token_hash=generate_share_token()[1])
    assert app.test_client().get(URL).status_code == 200


def test_confidential_file_opens_only_from_the_form_page(regulated):
    app, _, change, _ = regulated
    token, digest = generate_share_token()
    change(regulation_is_confidential=True, is_listed=False, share_token_hash=digest)
    client = app.test_client()
    assert client.get(URL).status_code == 404
    assert client.get(f"{URL}?key=forged").status_code == 404
    link = _link(client, f"/form/regulated?access={token}")
    assert token not in link
    response = client.get(link)
    assert response.status_code == 200 and response.data.startswith(b"%PDF")
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    # The signed address belongs to this file and to the current share link.
    assert client.get(link.replace("/regulamin?", "/regulamin/version/1?")).status_code == 404
    change(share_token_hash=generate_share_token()[1])
    assert client.get(link).status_code == 404


def test_signed_address_expires_and_disabled_form_is_closed(regulated):
    app, _, change, _ = regulated
    change(regulation_is_confidential=True)
    client = app.test_client()
    link = _link(client)
    assert client.get(link).status_code == 200
    app.config["FORM_VERSION_TOKEN_MAX_AGE"] = -1
    assert client.get(link).status_code == 404
    app.config["FORM_VERSION_TOKEN_MAX_AGE"] = 86400
    change(is_public=False)
    assert client.get(link).status_code == 404


def test_participant_of_this_form_keeps_access(regulated):
    app, _, change, sessions = regulated
    change(regulation_is_confidential=True)
    create_form(app, slug="other")
    tokens = app.extensions["services"].access_token_service
    links = {}
    for slug in ("regulated", "other"):
        with sessions() as db:
            row = FormSubmission(submission_id=f"{slug}-1", form_slug=slug, access_token="")
            db.add(row)
            db.commit()
        issued = tokens.issue({"submission_id": f"{slug}-1", "form_slug": slug})
        links[slug] = f"{URL}?submission_id={slug}-1&token={issued}"
    client = app.test_client()
    assert client.get(links["regulated"]).status_code == 200
    assert client.get(links["other"]).status_code == 404
    assert client.get(f"{URL}?submission_id=regulated-1&token=wrong").status_code == 404
    tokens.revoke({"submission_id": "regulated-1"})
    assert client.get(links["regulated"]).status_code == 404


def test_administrator_switch_and_download(regulated, admin_client):  # noqa: F811
    app, form_id, change, sessions = regulated
    create_user(app)
    create_user(app, email="viewer@example.com", role="viewer")
    address = f"/admin/forms/{form_id}/regulation/download"
    assert app.test_client().get(address).status_code == 302
    login(admin_client)
    assert "Regulamin poufny" in admin_client.get(f"/admin/forms/{form_id}/edit").text

    def save(**extra):
        response = admin_client.post(f"/admin/forms/{form_id}/edit", data={
            "csrf_token": admin_csrf(admin_client), "name": "R", "slug": "regulated", "title": "R",
            "sort_order": "0", "workflow_json": "{}", **extra})
        assert response.status_code == 302
        with sessions() as db:
            return db.get(Form, form_id).regulation_is_confidential

    assert save(regulation_confidential_present="1", regulation_is_confidential="on") is True
    assert save() is True, "a request without the switch must not open the file"
    change(is_active=False, is_public=False)
    assert admin_client.get(address).data.startswith(b"%PDF")
    viewer = app.test_client()
    login(viewer, email="viewer@example.com")
    assert viewer.get(address).status_code == 403
    assert save(regulation_confidential_present="1") is False


def test_migration_is_additive_and_repeatable():
    source = Path("migrations/versions/20261223_0057_confidential_form_regulations.py")
    spec = importlib.util.spec_from_file_location("m0057", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.down_revision == "20261222_0056"
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE forms (id INTEGER PRIMARY KEY, slug VARCHAR(50))"))
        connection.execute(sa.text("INSERT INTO forms VALUES (1, 'a')"))
        with Operations.context(MigrationContext.configure(connection)):
            module.upgrade()
            module.upgrade()
            assert connection.execute(sa.text("SELECT slug, regulation_is_confidential FROM forms")).one() == ("a", 0)
            module.downgrade()
            module.downgrade()
            assert connection.execute(sa.text("SELECT * FROM forms")).one() == (1, "a")
