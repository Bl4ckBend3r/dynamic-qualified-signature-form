"""Zapis dokumentów z edytora: ochrona cudzych zmian, uprawnienia i rozdzielenie zapisu od aktywacji."""
import json
import re

import pytest

from database import create_session_factory
from models import Form
from services.form_version_service import FormVersionService
from tests.document_builder_assets import MODULES
from tests.test_admin_panel import admin_app, admin_client, admin_csrf, create_form, create_user, login  # noqa: F401

STAMP = "2026-01-01T00:00:00+00:00"
URLS = {
    "agreement": "/admin/forms/{}/agreement-template/builder",
    "declaration": "/admin/forms/{}/declaration-template/builder",
    "regulamin": "/admin/forms/{}/documents/regulamin/builder",
}


def document(kind, text="Treść zapisana"):
    return {"version": 1, "document_type": kind if kind in {"agreement", "declaration"} else "document",
            "blocks": [{"type": "paragraph", "content": text, "format": {"alignment": "left"}, "runs": [{"text": text, "bold": False, "italic": False, "underline": False}]}]}


def seed(app, user_id):
    definition = {
        "title": "Umowy", "fields": [{"name": "imie", "label": "Imię", "type": "text"}],
        "workflow": {"requires_contract": True, "contract_builder_document": document("agreement"), "contract_builder_updated_at": STAMP,
                     "declaration_builder_document": document("declaration"), "declaration_builder_updated_at": STAMP},
        "documents": [{"id": "regulamin", "label": "Regulamin", "builder_document": document("regulamin"), "builder_updated_at": STAMP}],
    }
    form_id = create_form(app, slug="umowy", name="Umowy", user_id=user_id, definition_json=definition)
    with create_session_factory(app.config["DATABASE_URL"])() as db:
        FormVersionService().create_initial_version(db, db.get(Form, form_id), actor_id=None, status="draft")
        db.commit()
    return form_id


def stored(app, form_id):
    with create_session_factory(app.config["DATABASE_URL"])() as db:
        return json.dumps(db.get(Form, form_id).definition_json, ensure_ascii=False)


@pytest.mark.parametrize("kind", list(URLS))
def test_stale_editor_cannot_overwrite_a_newer_document(admin_app, admin_client, kind):  # noqa: F811
    form_id = seed(admin_app, create_user(admin_app))
    login(admin_client)
    url = URLS[kind].format(form_id)

    def post(text, **extra):
        return admin_client.post(url, data={"builder_json": json.dumps(document(kind, text)), "action": "draft", "csrf_token": admin_csrf(admin_client), **extra}, headers={"Accept": "application/json"})

    first = post("Pierwsza osoba", base_updated_at=STAMP)
    assert first.status_code == 200, first.get_data(as_text=True)[:300]
    stamp = first.get_json()["updated_at"]
    assert stamp != STAMP and "Pierwsza osoba" in stored(admin_app, form_id)

    second = post("Druga osoba", base_updated_at=STAMP)
    payload = second.get_json()
    assert (second.status_code, payload["ok"], payload["conflict"], payload["updated_at"]) == (409, False, True, stamp)
    assert "Pierwsza osoba" in stored(admin_app, form_id) and "Druga osoba" not in stored(admin_app, form_id)

    assert post("Druga osoba", base_updated_at=stamp).status_code == 200  # świadome zastąpienie
    assert post("Bez znacznika").status_code == 200  # klient sprzed zmiany działa jak dotąd
    assert "Bez znacznika" in stored(admin_app, form_id)


def test_draft_save_never_activates_the_document(admin_app, admin_client):  # noqa: F811
    form_id = seed(admin_app, create_user(admin_app))
    login(admin_client)
    response = admin_client.post(URLS["agreement"].format(form_id), data={"builder_json": json.dumps(document("agreement", "Szkic")), "action": "draft", "csrf_token": admin_csrf(admin_client)},
                                 headers={"Accept": "application/json"})
    assert response.get_json()["activation"] == "inactive"
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        assert db.get(Form, form_id).definition_json["workflow"].get("contract_template_source") != "builder"


@pytest.mark.parametrize("kind", list(URLS))
def test_user_without_form_access_cannot_open_or_save(admin_app, admin_client, kind):  # noqa: F811
    form_id = seed(admin_app, create_user(admin_app))
    create_user(admin_app, email="obcy@example.com", role="admin")
    login(admin_client, email="obcy@example.com")
    view = {"agreement": "/admin/forms/{}/documents/agreement/builder", "declaration": "/admin/forms/{}/documents/declaration/builder"}.get(kind, URLS[kind])
    before = stored(admin_app, form_id)
    assert admin_client.get(view.format(form_id)).status_code in {302, 403, 404}
    response = admin_client.post(URLS[kind].format(form_id), data={"builder_json": json.dumps(document(kind, "Obcy")), "action": "activate", "csrf_token": admin_csrf(admin_client), "base_updated_at": STAMP},
                                 headers={"Accept": "application/json"})
    assert response.status_code in {302, 403, 404}
    assert stored(admin_app, form_id) == before


def test_every_editor_module_is_preloaded(admin_app, admin_client):  # noqa: F811
    form_id = seed(admin_app, create_user(admin_app))
    login(admin_client)
    html = admin_client.get(f"/admin/forms/{form_id}/documents/agreement/builder").get_data(as_text=True)
    preloaded = set(re.findall(r'rel="modulepreload" href="[^"]*/document_builder/([\w-]+)\.js', html))
    assert preloaded | {"main"} == {path.stem for path in MODULES.glob("*.js")}
