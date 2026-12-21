"""Szablony wiadomości formularza we wspólnym edytorze: lista, akcje, podgląd, import, wysyłka testowa.

Izolowana baza SQLite z fixture ``admin_app``; SMTP zastąpiony atrapą, bez rzeczywistej poczty.
"""
from __future__ import annotations

import io
import json

import pytest
from lxml import html as lxml_html

from database import create_session_factory
from models import FormSubmission, MailTemplate, SystemMailSettings
from services import form_mail_catalog
from tests.test_admin_panel import admin_app, admin_client, admin_csrf, create_form, create_user, login  # noqa: F401


def session(app):
    return create_session_factory(app.config["DATABASE_URL"])()


def add_template(app, form_id, **values):
    data = {"name": "Potwierdzenie", "subject": "Dziękujemy {{ imie }}", "html_body": "<p>Treść</p>",
            "content_html": "<p>Treść</p>", "text_body": "Treść", "content_text": "Treść", "is_active": True}
    data.update(values)
    with session(app) as db:
        template = MailTemplate(form_id=form_id, **data)
        db.add(template)
        db.commit()
        return template.id


@pytest.fixture()
def owner(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    form_id = create_form(admin_app, slug="form_mail", name="Rekrutacja")
    login(admin_client)
    return form_id


def test_list_describes_templates_filters_and_hides_technical_ids(admin_app, admin_client, owner):  # noqa: F811
    add_template(admin_app, owner, name="Włączony")
    add_template(admin_app, owner, name="Wyłączony", is_active=False)
    add_template(admin_app, owner, name="Bez tematu", subject="", is_active=True, is_default_for_status=True,
                 trigger_event="workflow_stage", trigger_status="nieistniejacy")
    page = admin_client.get(f"/admin/forms/{owner}/mail-templates").get_data(as_text=True)
    assert "3 szablony" in page and "Wymaga konfiguracji" in page
    assert "Uczestnik (adres ze zgłoszenia)" in page
    only_off = admin_client.get(f"/admin/forms/{owner}/mail-templates?state=inactive").get_data(as_text=True)
    assert "Wyłączony" in only_off and ">Włączony<" not in only_off
    found = admin_client.get(f"/admin/forms/{owner}/mail-templates?q=tematu").get_data(as_text=True)
    assert "Bez tematu" in found and "Wyłączony" not in found
    items = [{"name": "b", "state": "active", "sending": "manual", "search": "b"},
             {"name": "a", "state": "inactive", "sending": "manual", "search": "a"}]
    shown, applied = form_mail_catalog.filter_items(items, {"sort": "name", "state": "", "q": ""})
    assert [item["name"] for item in shown] == ["a", "b"] and applied["sort"] == "name"


def test_duplicate_toggle_and_export(admin_app, admin_client, owner):  # noqa: F811
    template_id = add_template(admin_app, owner, is_default_for_status=True, trigger_event="workflow_stage",
                               trigger_status="submission")
    token = admin_csrf(admin_client)
    base = f"/admin/forms/{owner}/mail-templates/{template_id}"
    copy = admin_client.post(f"{base}/duplicate", data={"csrf_token": token})
    assert copy.status_code == 302
    with session(admin_app) as db:
        duplicate = db.query(MailTemplate).filter(MailTemplate.id != template_id).one()
        # Kopia nie jest wysyłana: wyłączona i bez automatycznego wyzwalacza.
        assert duplicate.name == "Potwierdzenie (kopia)" and duplicate.is_active is False
        assert not duplicate.is_default_for_status and not duplicate.trigger_status
        assert duplicate.subject == "Dziękujemy {{ imie }}"
    off = admin_client.post(f"{base}/toggle", data={"csrf_token": token, "enable": "0",
                                                       "next": f"/admin/forms/{owner}/mail-templates?state=active"})
    assert off.headers["Location"].endswith(f"/admin/forms/{owner}/mail-templates?state=active")
    with session(admin_app) as db:
        assert db.get(MailTemplate, template_id).is_active is False
    # Powrót tylko na listę tego formularza, nie na dowolny adres.
    evil = admin_client.post(f"{base}/toggle", data={"csrf_token": token, "enable": "1", "next": "https://evil.example/"})
    assert evil.headers["Location"].endswith(f"/admin/forms/{owner}/mail-templates")
    exported = admin_client.get(f"{base}/export?format=json")
    document = json.loads(exported.data)
    assert document["format"] == "form-mail-template" and document["version"] == 1
    assert document["subject"] == "Dziękujemy {{ imie }}"
    assert exported.headers["X-Content-Type-Options"] == "nosniff"
    assert "smtp" not in exported.get_data(as_text=True).lower()


def test_actions_need_csrf_ownership_and_manage_permission(admin_app, admin_client, owner):  # noqa: F811
    template_id = add_template(admin_app, owner)
    other_form = create_form(admin_app, slug="other_form", name="Inny")
    base = f"/admin/forms/{other_form}/mail-templates/{template_id}"
    token = admin_csrf(admin_client)
    assert admin_client.post(f"{base}/duplicate", data={"csrf_token": token}).status_code == 404
    assert admin_client.post(f"{base}/toggle", data={"csrf_token": token, "enable": "0"}).status_code == 404
    assert admin_client.get(f"{base}/export?format=json").status_code == 404
    own = f"/admin/forms/{owner}/mail-templates/{template_id}"
    assert admin_client.post(f"{own}/duplicate", data={}).status_code in {400, 403}
    manager = create_user(admin_app, email="viewer-form@example.com", role="form_manager")
    readonly_form = create_form(admin_app, slug="ro_form", name="Tylko podgląd", user_id=manager)
    readonly_template = add_template(admin_app, readonly_form)
    client = admin_app.test_client()
    login(client, email="viewer-form@example.com")
    token = admin_csrf(client)
    for path in ("duplicate", "toggle"):
        response = client.post(f"/admin/forms/{readonly_form}/mail-templates/{readonly_template}/{path}",
                                     data={"csrf_token": token, "enable": "0"})
        assert response.status_code == 403
    with session(admin_app) as db:
        assert db.query(MailTemplate).filter_by(form_id=readonly_form).count() == 1


def test_editor_opens_without_writing_and_keeps_the_save_contract(admin_app, admin_client, owner):  # noqa: F811
    template_id = add_template(admin_app, owner, content_title="Nagłówek", footer_note="Uwaga")
    with session(admin_app) as db:
        before = [(item.id, item.subject, item.content_html) for item in db.query(MailTemplate)]
    page = admin_client.get(f"/admin/forms/{owner}/mail-templates/{template_id}/edit")
    assert page.status_code == 200
    with session(admin_app) as db:
        assert [(item.id, item.subject, item.content_html) for item in db.query(MailTemplate)] == before
    document = lxml_html.fromstring(page.get_data(as_text=True))
    for name in ("name", "subject", "body_html", "body_text", "content_title", "footer_note", "template_type",
                 "is_active", "automatic", "trigger_stage", "include_submission_details", "show_process_status"):
        assert document.xpath('//form[@id="mte-form"]//*[@name=$name]', name=name), name
    state = json.loads(document.xpath('//script[@id="mail-template-state"]')[0].text)
    assert state["kind"] == "form" and set(state["urls"]) >= {"preview", "import", "test_send"}
    assert "draft" not in state["urls"] and "activate" not in state["urls"]
    names = {item["name"] for item in state["variables"]}
    assert {"submission_id", "email"} <= names
    assert all(set(item) >= {"name", "label", "kind", "category"} for item in state["variables"])


def test_preview_uses_layout_is_isolated_and_reports_problems(admin_app, admin_client, owner):  # noqa: F811
    token = admin_csrf(admin_client)
    url = f"/admin/forms/{owner}/mail-templates/editor-preview"
    payload = admin_client.post(url, data={
        "csrf_token": token, "name": "Powitanie", "subject": "Witaj {{ imie }}",
        "body_html": "<p>Dzień dobry {{ imie }}</p><script>x()</script><img src=\"https://tracker.example/p.gif\">",
        "body_text": "", "content_title": "Zgłoszenie", "include_submission_details": "on",
    }).get_json()
    assert payload["ok"] is True
    assert "Content-Security-Policy" in payload["html"] and "<script" not in payload["html"]
    assert "tracker.example" not in payload["html"]
    assert "platform-mail" in payload["source_html"]
    assert payload["text"].strip() and payload["subject"].startswith("Witaj")
    # Obraz spoza biblioteki logo (np. piksel śledzący) jest błędem, a skrypt — ostrzeżeniem o usunięciu.
    assert {(issue["code"], issue["level"]) for issue in payload["validation"]["issues"]} == {
        ("image_source", "error"), ("unsafe_html", "warning")}
    broken = admin_client.post(url, data={"csrf_token": token, "subject": "{{ imie", "html_body": "<p>{% if %}</p>"})
    assert broken.status_code == 422
    assert {issue["code"] for issue in broken.get_json()["validation"]["issues"]} & {"syntax"}
    unknown = admin_client.post(url, data={"csrf_token": token, "subject": "Temat", "html_body": "<p>{{ nieznana_zmienna }}</p>"}).get_json()
    assert any("nieznana_zmienna" in issue["message"] for issue in unknown["validation"]["issues"])
    newline = admin_client.post(url, data={"csrf_token": token, "subject": "A\r\nBcc: x@example.com", "html_body": "<p>x</p>"}).get_json()
    assert any(issue["code"] == "newline" for issue in newline["validation"]["issues"])
    # Brak tematu blokuje tylko szablon, który byłby wysyłany automatycznie.
    empty = admin_client.post(url, data={"csrf_token": token, "subject": "", "html_body": "<p>x</p>"}).get_json()
    assert empty["validation"]["ok"] is True
    sending = admin_client.post(url, data={"csrf_token": token, "subject": "", "html_body": "<p>x</p>",
                                           "is_active": "on", "automatic": "on"}).get_json()
    assert sending["validation"]["ok"] is False
    with session(admin_app) as db:
        assert db.query(MailTemplate).count() == 0


def test_preview_with_real_submission_only_from_this_form(admin_app, admin_client, owner):  # noqa: F811
    other = create_form(admin_app, slug="cudzy", name="Cudzy")
    with session(admin_app) as db:
        foreign = FormSubmission(form_slug="cudzy", submission_id="X-1", email="ktos@example.com", data_json={})
        db.add(foreign)
        db.commit()
        foreign_id = foreign.id
    assert other
    response = admin_client.post(f"/admin/forms/{owner}/mail-templates/editor-preview", data={
        "csrf_token": admin_csrf(admin_client), "subject": "T", "html_body": "<p>x</p>", "scenario": f"submission:{foreign_id}"})
    assert response.status_code == 404


def test_import_analyses_without_saving(admin_app, admin_client, owner):  # noqa: F811
    token = admin_csrf(admin_client)
    url = f"/admin/forms/{owner}/mail-templates/editor-import"
    html_file = (io.BytesIO('<html><body><p>Cześć {{ imie }}</p><script>x()</script></body></html>'.encode()), "mail.html")
    payload = admin_client.post(url, data={"csrf_token": token, "file": html_file}, content_type="multipart/form-data").get_json()
    assert payload["ok"] is True and "Cześć {{ imie }}" in payload["content"]["html_body"]
    assert "<script" not in payload["content"]["html_body"]
    assert any("skrypty" in warning for warning in payload["warnings"])
    exported = json.dumps({"format": "form-mail-template", "version": 1, "name": "X", "subject": "Temat",
                           "html_body": "<p>A</p>", "text_body": "A"}).encode()
    from_json = admin_client.post(url, data={"csrf_token": token, "file": (io.BytesIO(exported), "x.json")},
                                  content_type="multipart/form-data").get_json()
    assert from_json["content"]["subject"] == "Temat"
    wrong = admin_client.post(url, data={"csrf_token": token, "file": (io.BytesIO(b"x"), "x.exe")}, content_type="multipart/form-data")
    assert wrong.status_code == 422 and wrong.get_json()["error"]
    missing = admin_client.post(url, data={"csrf_token": token})
    assert missing.status_code == 422 and missing.get_json()["error"] == "Wybierz plik."
    with session(admin_app) as db:
        assert db.query(MailTemplate).count() == 0


def test_test_send_uses_synthetic_data_panel_accounts_and_limits(admin_app, admin_client, owner):  # noqa: F811
    sent = []
    admin_app.extensions["services"].mail_dispatch_service.smtp_sender = lambda **kwargs: sent.append(kwargs)
    with session(admin_app) as db:
        db.add(SystemMailSettings(smtp_config={"host": "smtp.example.test", "mail_from": "a@example.test"}, layout_config={}))
        db.add(FormSubmission(form_slug="form_mail", submission_id="REAL-1", email="uczestnik@example.com",
                              data_json={"imie": "Prawdziwe"}))
        db.commit()
    token = admin_csrf(admin_client)
    url = f"/admin/forms/{owner}/mail-templates/editor-test-send"
    data = {"csrf_token": token, "subject": "Witaj {{ imie }}", "body_html": "<p>Hej {{ imie }}</p>", "body_text": ""}
    refused = admin_client.post(url, data={**data, "recipient": "uczestnik@example.com"})
    assert refused.status_code == 422 and not sent
    ok = admin_client.post(url, data={**data, "recipient": "admin@example.com", "scenario": "submission:1"})
    assert ok.status_code == 200, ok.get_json()
    assert sent[0]["to_emails"] == ["admin@example.com"] and sent[0]["subject"].startswith("[TEST]")
    assert "Prawdziwe" not in sent[0]["html_body"] and "uczestnik@example.com" not in sent[0]["html_body"]
    statuses = [admin_client.post(url, data={**data, "recipient": "admin@example.com"}).status_code for _ in range(4)]
    assert 429 in statuses
    with session(admin_app) as db:
        assert db.query(MailTemplate).count() == 0


def test_smtp_page_keeps_template_when_its_fields_are_absent(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    login(admin_client)
    with session(admin_app) as db:
        from models import PlatformMailTemplate
        db.add(PlatformMailTemplate(template_type="submission_received", name="Potwierdzenie", subject="Własny temat",
                                    html_body="<p>Własna treść</p>", text_body="Własna", is_active=True))
        db.commit()
    page = admin_client.get("/admin/mail-settings").get_data(as_text=True)
    assert "Zapisz ustawienia wysyłki" in page and 'name="template_html_body"' not in page
    response = admin_client.post("/admin/mail-settings", data={
        "csrf_token": admin_csrf(admin_client), "system_smtp_host": "smtp.example.test", "system_smtp_port": "587",
        "system_mail_from": "a@example.test"})
    assert response.status_code in {302, 303}
    with session(admin_app) as db:
        from models import PlatformMailTemplate
        row = db.query(PlatformMailTemplate).filter_by(template_type="submission_received").one()
        assert row.subject == "Własny temat" and row.html_body == "<p>Własna treść</p>"
    assert admin_client.get("/admin/mail-settings/mails").status_code == 301


def test_mail_navigation_shows_sections_by_permission(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    login(admin_client)
    page = admin_client.get("/admin/mail-templates").get_data(as_text=True)
    nav = lxml_html.fromstring(page).xpath('//nav[@aria-label="Wiadomości e-mail"]')[0]
    labels = [link.text_content().strip() for link in nav.xpath(".//a")]
    assert labels == ["Wiadomości systemowe", "Szablony formularzy", "Wygląd wiadomości", "Wysyłka (SMTP)"]
    manager = create_user(admin_app, email="nav-manager@example.com", role="form_manager")
    create_form(admin_app, slug="nav_form", name="Nawigacja", user_id=manager)
    client = admin_app.test_client()
    login(client, email="nav-manager@example.com")
    page = client.get("/admin/mail-templates").get_data(as_text=True)
    nav = lxml_html.fromstring(page).xpath('//nav[@aria-label="Wiadomości e-mail"]')[0]
    assert [link.text_content().strip() for link in nav.xpath(".//a")] == ["Szablony formularzy"]


def test_imports_create_disabled_templates_and_keep_other_triggers(admin_app, admin_client, owner):  # noqa: F811
    live = add_template(admin_app, owner, name="Aktywny", is_default_for_status=True, trigger_status="submission",
                        trigger_event="workflow_stage")
    url = f"/admin/forms/{owner}/mail-templates/import-html"
    page = admin_client.get(url).get_data(as_text=True)
    assert "powstaje jako <strong>wyłączony</strong>" in page
    token = admin_csrf(admin_client)
    empty = admin_client.post(url, data={"csrf_token": token})
    assert empty.status_code == 400 and "Wgraj plik HTML albo wklej HTML." in empty.get_data(as_text=True)
    response = admin_client.post(url, data={
        "csrf_token": token, "name": "Z importu", "subject": "Temat", "body_html": "<p>Treść</p>",
        "trigger_status": "submission", "trigger_event": "workflow_stage", "is_default_for_status": "on"})
    assert response.status_code == 302 and "/edit" in response.headers["Location"]
    with session(admin_app) as db:
        imported = db.query(MailTemplate).filter_by(name="Z importu").one()
        assert imported.is_active is False
        assert db.get(MailTemplate, live).is_default_for_status is True and db.get(MailTemplate, live).is_active is True


def test_smtp_page_actions_report_their_result(admin_app, admin_client):  # noqa: F811
    """Each SMTP-page button leads back with a visible message (audit: POST → redirect without a message would be a dummy)."""
    create_user(admin_app)
    login(admin_client)
    sent = []
    admin_app.extensions["services"].mail_dispatch_service.smtp_sender = lambda **kwargs: sent.append(kwargs)
    token = admin_csrf(admin_client)
    saved = admin_client.post("/admin/mail-settings", data={
        "csrf_token": token, "system_smtp_host": "smtp.example.invalid", "system_smtp_port": "587",
        "system_mail_from": "a@example.test"}, follow_redirects=True).get_data(as_text=True)
    assert "Ustawienia wysyłki zostały zapisane." in saved
    for path in ("/admin/mail-settings/test", "/admin/mail-settings/test-email"):
        page = admin_client.post(path, data={"csrf_token": token}, follow_redirects=True).get_data(as_text=True)
        messages = lxml_html.fromstring(page).xpath('//*[contains(@class, "flash") or contains(@class, "admin-alert")]')
        assert any(node.text_content().strip() for node in messages), path


def test_sanitizer_keeps_spacing_markup_and_drops_unsafe_variants():
    """Odstępy z edytora przechodzą przez sanitizer; inne atrybuty tabel i niebezpieczne wartości nie."""
    from services.mail_template_service import sanitize_content_html

    spacer = ('<table role="presentation" width="100%" style="width:100%;border-collapse:collapse;"><tbody><tr>'
              '<td style="height:24px;line-height:24px;font-size:0px;">&nbsp;</td></tr></tbody></table>')
    clean = sanitize_content_html(spacer + '<p style="text-indent:16px;margin:24px 0 8px;line-height:1.8">a</p>')
    assert 'role="presentation"' in clean and 'width="100%"' in clean
    assert "height:24px" in clean and "text-indent:16px" in clean and "line-height:1.8" in clean
    hostile = sanitize_content_html('<table role="button" width="100px;x" onclick="x()" data-mte-spacer contenteditable="false">'
                                    '<tr><td style="text-indent:expression(alert(1))">b</td></tr></table>')
    assert "role=" not in hostile and "width=" not in hostile and "onclick" not in hostile
    assert "data-mte" not in hostile and "contenteditable" not in hostile and "expression" not in hostile
