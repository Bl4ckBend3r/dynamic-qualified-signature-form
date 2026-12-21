"""Backend edytora pól: zapis JSON (autozapis), konflikty, tryb tylko do odczytu, walidacja i podgląd."""
from __future__ import annotations

import json
from copy import deepcopy
from urllib.parse import unquote

import pytest

from database import create_session_factory
from form_loader import additional_fields_for_acceptance, form_definition_for_stage
from models import Form, FormSubmission, FormVersion
from services.form_builder_service import builder_revision, field_references_for_messages
from services.form_version_service import FORM_VERSION_DRAFT, FORM_VERSION_PUBLISHED, FormVersionService
from tests.test_admin_panel import admin_app, admin_client, create_user, login  # noqa: F401 - fixtures

JSON_HEADERS = {"X-Form-Builder": "1", "Accept": "application/json"}

AVAILABILITY = [{"step": "submission", "visible": True, "editable": True, "required": True}]
DEFINITION = {
    "title": "Rekrutacja",
    "workflow": {"initial_step": "submission", "steps": [{"id": "submission"}]},
    "fields": [
        {"name": "imie", "label": "Imię", "type": "text", "required": True, "custom_setting": "zachowaj",
         "availability": AVAILABILITY},
        {"name": "zgoda", "label": "Zgoda", "type": "checkbox", "consent": True,
         "options": [{"value": "tak", "label": "Wyrażam zgodę"}], "availability": AVAILABILITY},
    ],
}


def csrf_token(client) -> str:
    with client.session_transaction() as session:
        return session["admin_csrf_token"]


def seed_versioned_form(app, *, with_draft: bool = True) -> tuple[int, int | None, int]:
    factory = create_session_factory(app.config["DATABASE_URL"])
    service = FormVersionService()
    with factory() as db:
        form = Form(slug="builder_api", name="Builder API", title="Rekrutacja",
                    definition_json=deepcopy(DEFINITION), is_active=True, is_public=True)
        db.add(form)
        db.flush()
        service.apply_to_legacy_editor(db, form, deepcopy(DEFINITION))
        published = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        draft = service.clone_to_draft(db, form, published, actor_id=None, bump="minor") if with_draft else None
        db.commit()
        return form.id, (draft.id if draft else None), published.id


def editor_page(client, form_id: int, draft_id: int | None) -> tuple[str, dict, str]:
    query = f"?form_version_id={draft_id}" if draft_id else ""
    html = client.get(f"/admin/forms/{form_id}/fields{query}").get_data(as_text=True)
    token = html.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]
    editor = json.loads(html.split("data-builder-editor>", 1)[1].split("</script>", 1)[0])
    return token, editor, html


def builder_state(html: str) -> list[dict]:
    return json.loads(html.split("data-builder-initial-state>", 1)[1].split("</script>", 1)[0])


def post_state(client, form_id, token, state, *, revision="", draft_id=None, url=None, json_request=True):
    data = {"csrf_token": token, "action": "builder_save", "builder_state": json.dumps(state), "base_revision": revision}
    if draft_id:
        data["form_version_id"] = str(draft_id)
    return client.post(url or f"/admin/forms/{form_id}/fields", data=data, headers=JSON_HEADERS if json_request else {})


def versions(app, form_id):
    factory = create_session_factory(app.config["DATABASE_URL"])
    with factory() as db:
        return {
            version.id: (version.status, deepcopy(version.definition_json))
            for version in db.query(FormVersion).filter_by(form_id=form_id).all()
        }


@pytest.fixture()
def editor(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    form_id, draft_id, published_id = seed_versioned_form(admin_app)
    login(admin_client)
    token, config, html = editor_page(admin_client, form_id, draft_id)
    return {"form_id": form_id, "draft_id": draft_id, "published_id": published_id,
            "token": token, "config": config, "html": html}


def test_editor_page_exposes_new_layout_hooks_and_editor_config(admin_app, editor):  # noqa: F811
    html, config = editor["html"], editor["config"]
    for hook in ("data-builder-save-state", "data-undo", "data-redo", 'data-device="phone"', "data-validate",
                 "data-structure-tree", "data-palette-search", 'data-resizer="left"', "data-preview-frame",
                 "data-validation-panel", "data-longtext-dialog", "data-builder-announcer", "data-publish"):
        assert hook in html, hook
    assert 'sandbox="allow-scripts"' in html and "allow-same-origin" not in html
    assert config["autosave"] is True and config["versioned"] is True
    assert config["version_id"] == editor["draft_id"]
    assert config["revision"] == builder_revision(versions(admin_app, editor["form_id"])[editor["draft_id"]][1])
    assert config["save_url"].startswith(f"/admin/forms/{editor['form_id']}/fields")
    # Panel boczny nie jest już pozycjonowany względem zaznaczenia (usunięty moduł panel-positioning).
    assert "panel-positioning" not in html


def test_json_save_updates_draft_only_and_never_publishes(admin_app, admin_client, editor):  # noqa: F811
    form_id, draft_id = editor["form_id"], editor["draft_id"]
    before = versions(admin_app, form_id)
    state = builder_state(editor["html"])
    state[0]["label"] = "Imię kandydata"
    state[0]["help_text"] = "<strong>Jak w dowodzie</strong>"
    state.append({"id": None, "name": "email", "label": "E-mail", "type": "email", "required": False,
                  "width": "half", "width_span": 6, "placeholder": "", "section": "Kontakt", "options": [],
                  "availability": [{"step": "submission", "visible": True, "editable": True, "required": False}]})
    response = post_state(admin_client, form_id, editor["token"], state,
                          revision=editor["config"]["revision"], draft_id=draft_id)
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["status"] == "saved"
    assert payload["revision"] != editor["config"]["revision"]
    assert {field["name"] for field in payload["fields"]} == {"imie", "zgoda", "email"}
    assert all(field["id"] for field in payload["fields"])

    after = versions(admin_app, form_id)
    assert after[editor["published_id"]] == before[editor["published_id"]]
    assert after[draft_id][0] == FORM_VERSION_DRAFT
    fields = {field["name"]: field for field in after[draft_id][1]["fields"] if field.get("name")}
    assert fields["imie"]["label"] == "Imię kandydata"
    assert fields["imie"]["help_text"] == "<strong>Jak w dowodzie</strong>"
    assert fields["imie"]["custom_setting"] == "zachowaj"
    assert fields["email"]["width"] == "half"
    assert payload["revision"] == builder_revision(after[draft_id][1])


def test_json_save_with_stale_revision_returns_conflict_and_changes_nothing(admin_app, admin_client, editor):  # noqa: F811
    form_id, draft_id = editor["form_id"], editor["draft_id"]
    state = builder_state(editor["html"])
    state[0]["label"] = "Pierwsza karta"
    first = post_state(admin_client, form_id, editor["token"], state,
                       revision=editor["config"]["revision"], draft_id=draft_id)
    assert first.status_code == 200
    saved = versions(admin_app, form_id)

    state[0]["label"] = "Druga karta (nieaktualna)"
    conflict = post_state(admin_client, form_id, editor["token"], state,
                          revision=editor["config"]["revision"], draft_id=draft_id)
    assert conflict.status_code == 409
    body = conflict.get_json()
    assert body["status"] == "conflict"
    assert body["revision"] == first.get_json()["revision"]
    assert versions(admin_app, form_id) == saved


def test_classic_form_post_also_rejects_stale_revision(admin_app, admin_client, editor):  # noqa: F811
    form_id, draft_id = editor["form_id"], editor["draft_id"]
    state = builder_state(editor["html"])
    before = versions(admin_app, form_id)
    response = post_state(admin_client, form_id, editor["token"], state, revision="0" * 32,
                          draft_id=draft_id, json_request=False)
    assert response.status_code == 302
    assert versions(admin_app, form_id) == before


def test_json_save_rejects_invalid_state_with_422(admin_app, admin_client, editor):  # noqa: F811
    form_id, draft_id = editor["form_id"], editor["draft_id"]
    before = versions(admin_app, form_id)
    state = builder_state(editor["html"])
    state[0]["name"] = "zła nazwa!"
    response = post_state(admin_client, form_id, editor["token"], state, draft_id=draft_id)
    assert response.status_code == 422
    assert response.get_json()["status"] == "invalid"
    assert response.get_json()["errors"]
    oversized = builder_state(editor["html"])
    oversized[0]["help_text"] = "x" * 20001
    assert post_state(admin_client, form_id, editor["token"], oversized, draft_id=draft_id).status_code == 422
    assert versions(admin_app, form_id) == before


def test_json_save_on_published_only_form_is_readonly(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    form_id, _draft, published_id = seed_versioned_form(admin_app, with_draft=False)
    login(admin_client)
    admin_client.get("/admin/")
    token = csrf_token(admin_client)

    before = versions(admin_app, form_id)
    response = post_state(admin_client, form_id, token, [{"id": None, "name": "x", "label": "X", "type": "text"}])
    assert response.status_code == 409
    assert response.get_json()["status"] == "readonly"
    assert versions(admin_app, form_id) == before
    assert before[published_id][0] == FORM_VERSION_PUBLISHED


def test_validate_endpoint_uses_publish_validator_and_never_writes(admin_app, admin_client, editor):  # noqa: F811
    form_id, draft_id = editor["form_id"], editor["draft_id"]
    before = versions(admin_app, form_id)
    state = builder_state(editor["html"])
    state[0]["visible_if"] = {"field": "nie_istnieje", "operator": "equals", "value": "x"}
    url = f"/admin/forms/{form_id}/fields/validate"
    response = post_state(admin_client, form_id, editor["token"], state, draft_id=draft_id, url=url)
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["status"] == "ok"
    assert payload["save_errors"] == []
    assert {"field": "imie", "message": "fields.imie.visible_if.field references an unknown root field"} in payload["publish_errors"]

    broken = builder_state(editor["html"])
    broken[1]["name"] = broken[0]["name"]
    payload = post_state(admin_client, form_id, editor["token"], broken, draft_id=draft_id, url=url).get_json()
    assert payload["save_errors"]

    empty = post_state(admin_client, form_id, editor["token"], [], draft_id=draft_id, url=url).get_json()
    assert any("nie zawiera pól" in item["message"] for item in empty["publish_errors"])
    assert versions(admin_app, form_id) == before


def test_preview_renders_public_template_without_side_effects(admin_app, admin_client, editor):  # noqa: F811
    form_id, draft_id = editor["form_id"], editor["draft_id"]
    before = versions(admin_app, form_id)
    state = builder_state(editor["html"])
    state[0]["label"] = "Etykieta tylko w podglądzie"
    response = post_state(admin_client, form_id, editor["token"], state, draft_id=draft_id,
                          url=f"/admin/forms/{form_id}/fields/preview")
    assert response.status_code == 200
    assert "no-store" in response.headers["Cache-Control"]
    html = response.get_data(as_text=True)
    assert "Etykieta tylko w podglądzie" in html
    assert "data-builder-preview-notice" in html
    assert 'action="about:blank"' in html
    assert "data-review-url=" not in html
    assert versions(admin_app, form_id) == before
    factory = create_session_factory(admin_app.config["DATABASE_URL"])
    with factory() as db:
        assert db.query(FormSubmission).count() == 0


def test_builder_endpoints_require_form_management_permission(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    form_id, draft_id, _ = seed_versioned_form(admin_app)
    create_user(admin_app, email="manager@example.com", role="form_manager")
    login(admin_client, email="manager@example.com")
    admin_client.get("/admin/")
    token = csrf_token(admin_client)

    before = versions(admin_app, form_id)
    for suffix in ("", "/validate", "/preview"):
        response = post_state(admin_client, form_id, token, [], draft_id=draft_id,
                              url=f"/admin/forms/{form_id}/fields{suffix}")
        assert response.status_code in {403, 404}, suffix
    assert versions(admin_app, form_id) == before


def test_builder_revision_ignores_non_field_keys_and_detects_field_changes():
    base = {"title": "A", "fields": [{"name": "a", "type": "text"}]}
    assert builder_revision(base) == builder_revision({**base, "title": "B"})
    assert builder_revision(base) != builder_revision({"fields": [{"name": "a", "type": "email"}]})
    assert len(builder_revision(base)) == 32


def test_field_references_map_messages_to_fields_by_name_or_quoted_label():
    fields = [{"name": "imie", "label": "Imię"}, {"name": "imie_2", "label": "Drugie imię"}]
    refs = field_references_for_messages(
        ["fields.imie_2.visible_if references x", "Pole „Imię” wymaga opcji", "Ogólny problem"], fields
    )
    assert [ref["field"] for ref in refs] == ["imie_2", "imie", None]


def test_legacy_form_without_workflow_saves_its_own_state_and_previews_it(admin_app, admin_client):  # noqa: F811
    """Pola bez jawnej dostępności mają historyczny etap "initial_submission". Edytor odsyła go w stanie pól,
    a zapis przyjmuje go i zachowuje zamiast odrzucać (wcześniej 422)."""
    create_user(admin_app)
    legacy = {"title": "Legacy", "fields": [{"name": "imie", "label": "Imię", "type": "text", "required": True}]}
    factory = create_session_factory(admin_app.config["DATABASE_URL"])
    service = FormVersionService()
    with factory() as db:
        form = Form(slug="legacy_builder", name="Legacy", title="Legacy", definition_json=deepcopy(legacy),
                    is_active=True, is_public=True)
        db.add(form)
        db.flush()
        service.apply_to_legacy_editor(db, form, deepcopy(legacy))
        published = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        draft = service.clone_to_draft(db, form, published, actor_id=None, bump="minor")
        db.commit()
        form_id, draft_id, published_id = form.id, draft.id, published.id
    login(admin_client)
    token, config, html = editor_page(admin_client, form_id, draft_id)
    state = builder_state(html)
    assert state[0]["availability"][0]["step"] == "initial_submission"
    state[0]["label"] = "Imię (zmienione)"
    before = versions(admin_app, form_id)

    preview = post_state(admin_client, form_id, token, state, draft_id=draft_id,
                         url=f"/admin/forms/{form_id}/fields/preview")
    assert preview.status_code == 200
    assert "X-Builder-Preview-Fallback" not in preview.headers
    body = preview.get_data(as_text=True)
    assert 'name="imie"' in body and "Imię (zmienione)" in body
    assert versions(admin_app, form_id) == before

    saved = post_state(admin_client, form_id, token, state, revision=config["revision"], draft_id=draft_id)
    assert saved.status_code == 200, saved.get_data(as_text=True)
    after = versions(admin_app, form_id)
    assert after[published_id] == before[published_id]
    assert after[draft_id][0] == FORM_VERSION_DRAFT
    field = next(item for item in after[draft_id][1]["fields"] if item.get("name") == "imie")
    assert field["label"] == "Imię (zmienione)"
    assert field["required"] is True
    # Formularz publiczny bez workflow czyta etap "initial_submission", więc zapis go zachowuje.
    assert field["availability"] == [{"step": "initial_submission", "visible": True, "editable": True, "required": True}]

    reopened_token, reopened_config, reopened_html = editor_page(admin_client, form_id, draft_id)
    steps = json.loads(reopened_html.split("data-builder-workflow-steps>", 1)[1].split("</script>", 1)[0])
    assert [step["id"] for step in steps] == ["initial_submission", "after_officer_acceptance"]
    moved = builder_state(reopened_html)
    moved[0]["required"] = False
    moved[0]["availability"] = [
        {"step": "initial_submission", "visible": False, "editable": False, "required": False},
        {"step": "after_officer_acceptance", "visible": True, "editable": True, "required": False},
    ]
    resaved = post_state(admin_client, form_id, reopened_token, moved,
                         revision=reopened_config["revision"], draft_id=draft_id)
    assert resaved.status_code == 200, resaved.get_data(as_text=True)
    definition = versions(admin_app, form_id)[draft_id][1]
    assert [item["name"] for item in additional_fields_for_acceptance(definition)] == ["imie"]
    assert form_definition_for_stage(definition, "initial_submission")["fields"] == []
