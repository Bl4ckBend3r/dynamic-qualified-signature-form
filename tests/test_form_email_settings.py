"""Zakładka „E-mail” ustawień formularza: zapis, zależności, uprawnienia i diagnostyka (bez prawdziwego SMTP)."""
from __future__ import annotations

import re
import smtplib
import ssl

import pytest
from werkzeug.datastructures import MultiDict

from database import create_session_factory
from models import EmailLog, Form, FormVersion, MailTemplate
from services.admin_form_service import build_form_definition_from_admin_form, validate_admin_form_config
from services.mail_settings_service import MailSettingsService, diagnose_smtp_error, smtp_security, validate_custom_smtp
from tests.test_admin_panel import (  # noqa: F401 - fixtures used by name
    admin_app,
    admin_client,
    create_form,
    create_user,
    grant_rbac,
    login,
)

WORKFLOW = {"initial_step": "submission", "steps": [
    {"id": "submission", "type": "form_submit", "next": "declaration", "admin_label": "Złożenie wniosku"},
    {"id": "declaration", "type": "officer_review", "next": "completed", "admin_label": "Deklaracja uczestnika"},
    {"id": "completed", "type": "end", "admin_label": "Zakończenie"},
]}
SMTP = {"host": "smtp.example.test", "port": 2525, "user": "konto", "mail_from": "biuro@example.test",
        "sender_name": "Biuro", "use_tls": True, "use_ssl": False, "timeout": 15, "reply_to": "", "x_custom": "keep"}


@pytest.fixture()
def env(admin_app, admin_client, monkeypatch):  # noqa: F811
    create_user(admin_app)
    form_id = create_form(admin_app, slug="mail-tab", name="Poczta", definition_json={
        "title": "Poczta", "fields": [], "workflow": WORKFLOW, "custom_key": {"keep": True}})
    factory = create_session_factory(admin_app.config["DATABASE_URL"])
    service = admin_app.extensions["services"].mail_settings_service
    with factory() as db:
        form = db.get(Form, form_id)
        form.mail_mode, form.smtp_config = "custom", dict(SMTP)
        form.smtp_password_encrypted = service.encrypt_password("stare-haslo")
        admin_app.extensions["services"].form_version_service.create_initial_version(db, form, actor_id=None, status="draft")
        db.commit()
    login(admin_client)

    class Env:
        pass

    env = Env()
    env.app, env.client, env.form_id, env.factory, env.service = admin_app, admin_client, form_id, factory, service
    env.url = f"/admin/forms/{form_id}/edit"

    def page(client=admin_client, tab="emails"):
        response = client.get(f"{env.url}?tab={tab}")
        assert response.status_code == 200
        return response.get_data(as_text=True)

    def token(client=admin_client, tab="emails"):
        return page(client, tab).split('name="csrf_token" value="', 1)[1].split('"', 1)[0]

    def payload(**changes):
        data = {"csrf_token": token(), "active_tab": "emails", "name": "Poczta", "slug": "mail-tab", "title": "Poczta",
                "mail_mode": "custom", "form_smtp_security": "starttls", "form_smtp_host": SMTP["host"],
                "form_smtp_port": "2525", "form_smtp_user": "konto", "form_smtp_mail_from": SMTP["mail_from"],
                "form_smtp_sender_name": "Biuro", "form_smtp_timeout": "15", "form_smtp_reply_to": "",
                "new_submission_notification_present": "1", "system_mail_enabled_present": "1",
                "system_mail_enabled": "on"}
        data.update(changes)
        return {key: value for key, value in data.items() if value is not None}

    def save(**changes):
        return admin_client.post(env.url, data=payload(**changes))

    def state():
        with factory() as db:
            form = db.get(Form, form_id)
            return form.mail_mode, dict(form.smtp_config or {}), service.decrypt_password(form.smtp_password_encrypted), dict(form.definition_json)

    env.page, env.token, env.payload, env.save, env.state = page, token, payload, save, state
    return env


# Zapis ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("mode", ["system", "disabled"])
def test_switching_mode_keeps_saved_smtp_account_and_password(env, mode):
    response = env.save(mail_mode=mode, form_smtp_host=None, form_smtp_port=None, form_smtp_user=None, form_smtp_mail_from=None,
                        form_smtp_security=None, form_smtp_clear_password="on", form_smtp_password="podrzucone")
    assert response.status_code == 302
    assert env.state()[:3] == (mode, SMTP, "stare-haslo")
    assert env.save().status_code == 302
    assert env.state()[:3] == ("custom", SMTP, "stare-haslo")


def test_password_is_kept_replaced_or_deliberately_removed(env):
    assert env.save(form_smtp_password="").status_code == 302
    assert env.state()[2] == "stare-haslo"
    assert env.save(form_smtp_password="nowe-haslo").status_code == 302
    assert env.state()[2] == "nowe-haslo"
    rejected = env.save(form_smtp_clear_password="on")
    assert rejected.status_code == 400 and env.state()[2] == "nowe-haslo"
    assert env.save(form_smtp_clear_password="on", form_smtp_user="").status_code == 302
    assert env.state()[2] == ""
    assert "Brak zapisanego hasła" in env.page()


@pytest.mark.parametrize(("choice", "tls", "ssl_flag"), [("starttls", True, False), ("ssl", False, True), ("none", False, False)])
def test_security_choice_maps_to_one_unambiguous_variant(env, choice, tls, ssl_flag):
    # Podrzucone sprzeczne flagi nie mogą wygrać z jednym wyborem.
    assert env.save(form_smtp_security=choice, form_smtp_use_tls="on", form_smtp_use_ssl="on").status_code == 302
    config = env.state()[1]
    assert (config["use_tls"], config["use_ssl"]) == (tls, ssl_flag)
    assert config["x_custom"] == "keep"
    assert f'<option value="{choice}" selected>' in env.page()


def test_contradictory_legacy_flags_show_the_variant_really_used_by_the_sender():
    assert smtp_security({"use_tls": True, "use_ssl": True}) == "ssl"
    assert smtp_security(None) == "none"


def test_system_mail_switch_is_inverted_both_ways_and_after_reload(env):
    assert 'name="system_mail_enabled" checked' in env.page()
    assert env.save(system_mail_enabled=None).status_code == 302
    assert env.state()[3]["system_mail_disabled"] is True
    assert 'name="system_mail_enabled" checked' not in env.page()
    assert env.save().status_code == 302
    assert env.state()[3]["system_mail_disabled"] is False
    assert 'name="system_mail_enabled" checked' in env.page()


def test_older_negative_field_keeps_its_meaning():
    definition = {"title": "T", "fields": [], "workflow": WORKFLOW}
    off = build_form_definition_from_admin_form(definition, {"new_submission_notification_present": "1", "system_mail_disabled": "on"})
    on = build_form_definition_from_admin_form(definition, {"new_submission_notification_present": "1"})
    assert (off["system_mail_disabled"], on["system_mail_disabled"]) == (True, False)


def test_turning_notifications_off_keeps_recipient_and_stages(env):
    chosen = {"new_submission_notification_email": "urzad@example.test", "document_notification_steps": ["declaration"]}
    assert env.save(**chosen, new_submission_notification_enabled="on", document_notifications_enabled="on").status_code == 302
    assert env.save(**chosen).status_code == 302
    assert env.state()[3]["new_submission_notification"] == {
        "enabled": False, "recipient_email": "urzad@example.test",
        "document_notifications_enabled": False, "document_notification_steps": ["declaration"]}


def test_save_keeps_other_tabs_and_does_not_publish(env):
    before = env.state()[3]
    assert env.save(new_submission_notification_enabled="on", new_submission_notification_email="urzad@example.test").status_code == 302
    after = env.state()[3]
    assert after["custom_key"] == {"keep": True}
    assert [step["id"] for step in after["workflow"]["steps"]] == [step["id"] for step in before["workflow"]["steps"]]
    with env.factory() as db:
        versions = db.query(FormVersion).filter_by(form_id=env.form_id).all()
        assert [version.status for version in versions] == ["draft"]
    html = env.page()
    assert 'data-save-state="saved"' in html
    assert 'data-save-state="clean"' in env.page()


# Walidacja zależności ------------------------------------------------------------------------------------
@pytest.mark.parametrize("mode", ["system", "custom", "disabled"])
@pytest.mark.parametrize("system_on", [True, False])
@pytest.mark.parametrize("submissions", [True, False])
@pytest.mark.parametrize("documents", [True, False])
def test_recipient_is_required_only_when_something_would_be_sent(mode, system_on, submissions, documents):
    definition = build_form_definition_from_admin_form(
        {"title": "T", "fields": [], "workflow": WORKFLOW}, MultiDict([
            ("new_submission_notification_present", "1"), ("system_mail_enabled_present", "1"),
            ("system_mail_enabled", "on" if system_on else ""),
            ("new_submission_notification_enabled", "on" if submissions else ""),
            ("document_notifications_enabled", "on" if documents else ""),
            ("document_notification_steps", "declaration"),
        ]))
    errors = validate_admin_form_config(definition, validate_visual_workflow=False, mail_sending_enabled=mode != "disabled")
    needed = mode != "disabled" and system_on and (submissions or documents)
    assert any("wymagają adresu e-mail" in error for error in errors) is needed


def test_missing_and_invalid_recipient_show_error_next_to_the_field(env):
    for value, message in (("", "Podaj adres e-mail odbiorcy"), ("zly-adres", "Adres e-mail odbiorcy jest nieprawidłowy")):
        response = env.save(new_submission_notification_enabled="on", new_submission_notification_email=value)
        html = response.get_data(as_text=True)
        assert response.status_code == 400
        error = re.search(r'id="es-new_submission_notification_email-error"[^>]*>([^<]*)<', html)
        assert message in error.group(1)
        assert 'data-save-state="error"' in html and 'name="active_tab" value="emails"' in html
    assert env.save(new_submission_notification_enabled="on", mail_mode="disabled").status_code == 302


def test_rejected_save_keeps_typed_values_but_never_the_password(env):
    response = env.save(form_smtp_host="nowy.example.test", form_smtp_port="99999", form_smtp_password="tajne-nowe",
                        new_submission_notification_email="urzad@example.test", system_mail_enabled=None)
    html = response.get_data(as_text=True)
    assert response.status_code == 400
    assert 'name="form_smtp_host" value="nowy.example.test"' in html
    assert 'name="form_smtp_port" value="99999"' in html
    assert 'value="urzad@example.test"' in html
    assert 'name="system_mail_enabled" checked' not in html
    assert "tajne-nowe" not in html and "stare-haslo" not in html
    assert env.state()[:3] == ("custom", SMTP, "stare-haslo")


def test_unknown_stage_is_rejected_on_the_email_tab_and_missing_one_is_reported(env):
    response = env.save(document_notifications_enabled="on", new_submission_notification_email="urzad@example.test",
                        document_notification_steps=["usuniety"])
    html = response.get_data(as_text=True)
    assert response.status_code == 400 and "którego nie ma już w workflow" in html
    assert 'name="active_tab" value="emails"' in html
    with env.factory() as db:
        for row in (db.get(Form, env.form_id), db.query(FormVersion).filter_by(form_id=env.form_id).one()):
            row.definition_json = {**row.definition_json, "new_submission_notification": {
                "enabled": False, "recipient_email": "", "document_notifications_enabled": True,
                "document_notification_steps": ["usuniety"]}}
        db.commit()
    html = env.page()
    assert "nie istnieją już w workflow: usuniety" in html
    assert 'value="usuniety"' not in html
    assert "Wymaga uzupełnienia" in html


def test_empty_stage_selection_stays_allowed_and_is_explained(env):
    assert env.save(document_notifications_enabled="on", new_submission_notification_email="urzad@example.test").status_code == 302
    html = env.page()
    warning = re.search(r"<p[^>]*data-steps-empty-warning[^>]*>", html).group(0)
    assert "hidden" not in warning and "Wymaga uzupełnienia" in html


def test_incomplete_saved_smtp_does_not_block_other_tabs(env):
    with env.factory() as db:
        db.get(Form, env.form_id).smtp_config = {**SMTP, "host": ""}
        db.commit()
    assert env.save(form_smtp_host="", active_tab="basic", name="Nowa nazwa").status_code == 302
    assert env.save(form_smtp_host="", active_tab="emails").status_code == 400
    assert env.save(form_smtp_host="", active_tab="basic", form_smtp_port="1").status_code == 400


def test_shared_smtp_validation():
    good = {"form_smtp_host": "smtp.example.test", "form_smtp_port": "587", "form_smtp_mail_from": "a@example.test"}
    assert validate_custom_smtp(good) == []
    assert validate_custom_smtp({**good, "form_smtp_user": "u"})[0][0] == "form_smtp_password"
    assert validate_custom_smtp({**good, "form_smtp_user": "u"}, password_saved=True) == []
    assert validate_custom_smtp({**good, "form_smtp_sender_name": "A\r\nBcc: x@example.test"})[0][0] == "form_smtp_sender_name"
    assert validate_custom_smtp({**good, "form_smtp_host": "http://x/"})[0][0] == "form_smtp_host"


def test_invalid_mode_is_rejected_instead_of_falling_back(env):
    assert env.save(mail_mode="cokolwiek").status_code == 400
    assert env.state()[0] == "custom"


# Uprawnienia ---------------------------------------------------------------------------------------------
def test_workflow_editor_cannot_change_mail_delivery_but_can_save_workflow(env):
    user_id = create_user(env.app, email="workflow@example.test", role="form_manager")
    grant_rbac(env.app, user_id, ["can_edit_workflow"], form_id=env.form_id)
    limited = env.app.test_client()
    login(limited, email="workflow@example.test")
    csrf = env.token(limited, "workflow")
    base = {"csrf_token": csrf, "active_tab": "workflow", "system_mail_enabled": "on"}
    for change in ({"mail_mode": "disabled"}, {"form_smtp_host": "obcy.example.test"}, {"form_smtp_password": "x"}, {"form_smtp_clear_password": "on"}):
        assert limited.post(env.url, data=env.payload(**{**base, **change})).status_code == 403, change
    assert env.state()[:3] == ("custom", SMTP, "stare-haslo")
    assert limited.post(env.url, data=env.payload(**base)).status_code == 302
    for endpoint in ("test", "test-email"):
        response = limited.post(f"/admin/forms/{env.form_id}/mail-settings/{endpoint}",
                                data={"csrf_token": csrf, "test_recipient": "a@example.test"})
        assert response.status_code == 403


def test_central_smtp_details_are_shown_only_to_site_administrators(env):
    env.app.config.update(SMTP_HOST="centrala.example.test", MAIL_FROM="centrala@example.test", SMTP_PASSWORD="haslo-centrali")
    html = env.page()
    assert "centrala.example.test" in html and "haslo-centrali" not in html
    user_id = create_user(env.app, email="kierownik@example.test", role="form_manager")
    grant_rbac(env.app, user_id, ["can_edit_form"], form_id=env.form_id)
    manager = env.app.test_client()
    login(manager, email="kierownik@example.test")
    html = env.page(manager)
    assert "Poczta systemowa jest skonfigurowana" in html
    assert "centrala" not in html.replace("centralnej", "")


# Diagnostyka ---------------------------------------------------------------------------------------------
def run_test(env, endpoint="test", *, csrf=True, accept="application/json", **data):
    if csrf:
        data["csrf_token"] = env.token()
    return env.client.post(f"/admin/forms/{env.form_id}/mail-settings/{endpoint}", data=data, headers={"Accept": accept})


def test_connection_test_uses_saved_config_and_changes_no_settings(env, monkeypatch):
    seen = []
    monkeypatch.setattr(env.service, "test_connection", lambda config: seen.append(dict(config)))
    before = env.state()
    response = run_test(env, form_smtp_host="obcy.example.test", mail_mode="disabled")
    assert response.status_code == 200 and response.get_json()["ok"] is True
    assert response.headers["Cache-Control"] == "no-store"
    assert seen[0]["smtp_host"] == SMTP["host"] and seen[0]["smtp_password"] == "stare-haslo"
    assert env.state() == before
    assert "Połączenie zweryfikowane" in env.page()
    # Wynik przestaje obowiązywać po zmianie konfiguracji, także samego hasła.
    assert env.save(form_smtp_password="inne").status_code == 302
    html = env.page()
    assert 'data-saved-status="configured"' in html and "Konfiguracja zmieniła się od ostatniego testu" in html


@pytest.mark.parametrize(("error", "category"), [
    (smtplib.SMTPAuthenticationError(535, b"stare-haslo odrzucone"), "authentication"),
    (ssl.SSLCertVerificationError("certificate verify failed"), "encryption"),
    (smtplib.SMTPNotSupportedError("STARTTLS extension not supported by server."), "encryption"),
    (ConnectionRefusedError(), "connection"),
    (RuntimeError("wewnetrzny szczegol stare-haslo"), "connection"),
])
def test_failed_test_reports_category_without_leaking_details(env, monkeypatch, caplog, error, category):
    def fail(config):
        raise error
    monkeypatch.setattr(env.service, "test_connection", fail)
    response = run_test(env)
    body = response.get_data(as_text=True)
    assert response.get_json()["ok"] is False and response.get_json()["category"] == category
    assert diagnose_smtp_error(error).category == category
    assert "stare-haslo" not in body and "stare-haslo" not in caplog.text and "szczegol" not in body
    assert "Błąd ostatniego testu" in env.page()


def test_test_is_not_attempted_without_usable_configuration(env, monkeypatch):
    monkeypatch.setattr(env.service, "test_connection", lambda config: pytest.fail("nie wolno łączyć"))
    assert env.save(mail_mode="disabled").status_code == 302
    for endpoint in ("test", "test-email"):
        payload = run_test(env, endpoint, test_recipient="a@example.test").get_json()
        assert payload["category"] == "configuration" and "wyłączona" in payload["message"]


def test_plain_form_post_still_redirects_to_the_tab(env, monkeypatch):
    monkeypatch.setattr(env.service, "test_connection", lambda config: None)
    response = run_test(env, accept="text/html,*/*;q=0.8")
    assert response.status_code == 302 and "tab=emails" in response.location


def test_test_message_is_marked_goes_to_one_explicit_address_and_is_limited(env):
    sent = []
    env.app.extensions["services"].mail_dispatch_service.smtp_sender = lambda **kwargs: sent.append(kwargs)
    assert run_test(env, "test-email", csrf=False, test_recipient="a@example.test").status_code == 400
    for bad in ("", "zly", "a@example.test\r\nBcc: b@example.test", "a@example.test,b@example.test"):
        assert run_test(env, "test-email", test_recipient=bad).status_code == 422
    assert sent == []
    assert run_test(env, "test-email", test_recipient="admin.test@example.test").get_json()["ok"] is True
    assert len(sent) == 1
    assert sent[0]["to_emails"] == ["admin.test@example.test"] and sent[0]["subject"].startswith("[TEST]")
    assert "Poczta" not in sent[0]["html_body"] and sent[0]["attachments"] == []
    with env.factory() as db:
        log = db.query(EmailLog).filter_by(event_type="smtp_test").one()
        assert log.submission_id is None and log.to_email == "admin.test@example.test" and log.form_id == env.form_id
    statuses = [run_test(env, "test-email", test_recipient="a@example.test").status_code for _ in range(3)]
    assert statuses == [200, 200, 429] and len(sent) == 3


def test_saving_settings_never_sends_or_connects(env, monkeypatch):
    monkeypatch.setattr(env.service, "test_connection", lambda config: pytest.fail("zapis nie może testować"))
    env.app.extensions["services"].mail_dispatch_service.smtp_sender = lambda **kwargs: pytest.fail("zapis nie może wysyłać")
    assert env.save(form_smtp_host="inny.example.test").status_code == 302


def test_fingerprint_depends_on_secret_key_and_hides_input(env):
    with env.factory() as db:
        form = db.get(Form, env.form_id)
        first = env.service.config_fingerprint(db, form, env.app.config)
        other = MailSettingsService("inny-klucz").config_fingerprint(db, form, env.app.config)
    assert re.fullmatch(r"[0-9a-f]{32}", first) and first != other


# Workflow ------------------------------------------------------------------------------------------------
def test_workflow_section_counts_bound_templates_and_links_to_existing_editors(env):
    with env.factory() as db:
        for name, stage in (("Wejście", "completed"), ("Zerwany", "nie_ma")):
            db.add(MailTemplate(form_id=env.form_id, name=name, template_type="custom", subject="S", html_body="<p>x</p>",
                                trigger_event="workflow_stage", trigger_status=stage, is_default_for_status=True, is_active=True))
        db.commit()
    html = env.page()
    assert "Etapy z aktywną wiadomością: <strong>1</strong>" in html
    assert "ponownego przypisania do etapu: <strong>1</strong>" in html
    assert f'href="/admin/forms/{env.form_id}/mail-templates"' in html
    assert html.count('name="notification_id" value="application_accepted"') == 1
