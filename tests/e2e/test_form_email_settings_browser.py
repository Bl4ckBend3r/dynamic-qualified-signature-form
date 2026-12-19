"""Testy przeglądarkowe zakładki „E-mail” (Playwright, izolowana baza SQLite, atrapy SMTP)."""
from __future__ import annotations

import re
from copy import deepcopy
from threading import Event

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import expect

from database import create_session_factory
from models import Form, FormVersion
from services.form_version_service import FormVersionService
from tests.e2e.test_form_builder_editor_browser import CONTRAST_JS, no_horizontal_scroll, server  # noqa: F401
from tests.test_admin_panel import admin_app  # noqa: F401 - fixture used by name

STEPS = [("submission", "Złożenie wniosku")] + [(f"review_{n}", f"Weryfikacja {n}") for n in range(1, 10)] + [("completed", "Zakończenie")]


def load(page, url):
    """GET z ponowieniem: serwer testowy na Windows sporadycznie gubi dużą odpowiedź (także bez zmian w tej zakładce)."""
    for attempt in range(4):
        try:
            assert page.goto(url, timeout=10_000).status == 200
            return
        except PlaywrightTimeoutError:
            if attempt == 3:
                raise


@pytest.fixture()
def tab(admin_app, server, participant_page):  # noqa: F811
    workflow = {"initial_step": "submission", "steps": [
        {"id": step, "admin_label": label, "status": "PROCESS_COMPLETED" if step == "completed" else "FORM_SUBMITTED", "type": "form_submit" if step == "submission" else "end" if step == "completed" else "officer_review",
         "next": STEPS[index + 1][0] if index + 1 < len(STEPS) else ""} for index, (step, label) in enumerate(STEPS)]}
    definition = {"title": "Poczta", "workflow": workflow, "fields": [{"name": "imie", "label": "Imię", "type": "text"}],
                  "new_submission_notification": {"enabled": False, "recipient_email": "", "document_notifications_enabled": False,
                                                  "document_notification_steps": ["review_1"]}}
    service = FormVersionService()
    mail = admin_app.extensions["services"].mail_settings_service
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        form = Form(slug="poczta", name="Poczta", title="Poczta", definition_json=deepcopy(definition), is_active=True, is_public=True,
                    mail_mode="custom", smtp_password_encrypted=mail.encrypt_password("sekret-smtp"),
                    smtp_config={"host": "smtp.example.test", "port": 587, "user": "konto", "mail_from": "biuro@example.test",
                                 "sender_name": "Biuro", "use_tls": True, "use_ssl": False, "timeout": 10, "reply_to": ""})
        db.add(form)
        db.flush()
        service.apply_to_legacy_editor(db, form, deepcopy(definition))
        version = service.create_initial_version(db, form, actor_id=None, status="draft")
        db.commit()
        form_id, version_id = form.id, version.id

    page = participant_page
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    class Tab:
        def open(self, theme="light"):
            page.add_init_script(f"try {{ localStorage.setItem('ui-theme', '{theme}'); }} catch (error) {{}}")
            load(page, f"{server}/admin/")
            page.locator('[name="email"]').fill("admin@example.com")
            page.locator('[name="password"]').fill("secret")
            page.locator('button[type="submit"]').click()
            page.wait_for_load_state()
            return self.reload()

        def reload(self):
            load(page, f"{server}/admin/forms/{form_id}/edit?tab=emails&form_version_id={version_id}")
            return page

        def save(self):
            with page.expect_response(lambda item: item.request.method == "POST" and "/edit" in item.url) as response:
                page.get_by_role("button", name="Zapisz zmiany", exact=True).click(no_wait_after=True)
            assert response.value.status == 302, page.locator("[role=alert]").first.inner_text()
            try:
                page.wait_for_url("**/edit?tab=emails**", timeout=10_000)
                page.wait_for_load_state("load", timeout=10_000)
            except PlaywrightTimeoutError:
                self.reload()

        def state(self):
            with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
                form = db.get(Form, form_id)
                versions = db.query(FormVersion).filter_by(form_id=form_id).all()
                return form.mail_mode, dict(form.smtp_config), mail.decrypt_password(form.smtp_password_encrypted), \
                    dict(form.definition_json), [item.status for item in versions]

    helper = Tab()
    helper.page, helper.app, helper.mail = page, admin_app, mail
    yield helper
    assert errors == []


def test_modes_show_only_relevant_settings_and_keep_the_smtp_account(tab):
    page = tab.open()
    host = page.locator('[name="form_smtp_host"]')
    expect(host).to_be_visible()
    expect(page.locator("form > .admin-required-note")).to_be_hidden()
    page.get_by_role("radio", name="Poczta systemowa").check()
    expect(host).to_be_hidden()
    expect(page.locator('[data-mode-panel="system"]')).to_be_visible()
    page.get_by_role("radio", name="Wyłączona wysyłka").check()
    expect(page.locator("[data-recipient]")).to_be_hidden()
    expect(page.locator('[data-mode-panel="disabled"]')).to_be_visible()
    expect(page.locator("[data-email-status]")).to_have_text("Wysyłka wyłączona")
    expect(page.locator("[data-save-state]")).to_have_text("Niezapisane zmiany")
    tab.save()
    expect(page.locator("[data-save-state]")).to_have_text(re.compile("Zapisano|Brak niezapisanych zmian"))
    mode, config, password, _definition, versions = tab.state()
    assert (mode, config["host"], password, versions) == ("disabled", "smtp.example.test", "sekret-smtp", ["draft"])
    page.get_by_role("radio", name="Własna poczta SMTP").check()
    expect(host).to_have_value("smtp.example.test")


def test_keyboard_path_notifications_and_stage_picker(tab):
    page = tab.open()
    # Radio strzałkami, przełącznik spacją.
    page.locator('[name="mail_mode"][value="custom"]').focus()
    page.keyboard.press("ArrowLeft")
    expect(page.locator('[name="mail_mode"][value="system"]')).to_be_checked()
    documents = page.get_by_role("switch", name="Powiadamiaj o wpływie dokumentów")
    expect(page.locator("[data-documents-config]")).to_be_hidden()
    documents.focus()
    page.keyboard.press("Space")
    expect(documents).to_be_checked()
    expect(page.locator("[data-documents-config]")).to_be_visible()
    expect(page.locator("[data-steps-count]")).to_have_text(f"Wybrano 1 z {len(STEPS)}")

    # Brak odbiorcy: zapis zatrzymany, błąd przy polu, fokus nad paskiem zapisu.
    page.get_by_role("button", name="Zapisz zmiany", exact=True).click()
    error = page.locator("#es-new_submission_notification_email-error")
    expect(error).to_contain_text("Podaj adres e-mail odbiorcy")
    recipient = page.locator("[data-recipient]")
    expect(recipient).to_be_focused()
    boxes = page.evaluate("""() => [document.querySelector('[data-recipient]').getBoundingClientRect().bottom,
        document.querySelector('#es-new_submission_notification_email-error').getBoundingClientRect().bottom,
        document.querySelector('.admin-form-tab-save').getBoundingClientRect().top]""")
    assert boxes[0] < boxes[2] and boxes[1] < boxes[2]
    page.locator("[data-issue-target]").first.click()
    expect(recipient).to_be_focused()
    recipient.fill("urzad@example.test")
    expect(error).to_be_hidden()

    search = page.locator("[data-steps-search]")
    search.fill("weryfikacja 3")
    expect(page.locator("[data-step-option]:visible")).to_have_count(1)
    page.get_by_role("button", name="Zaznacz wszystkie").click()
    search.fill("")
    expect(page.locator("[data-steps-count]")).to_have_text(f"Wybrano 2 z {len(STEPS)}")
    page.get_by_role("button", name="Odznacz wszystkie").click()
    expect(page.locator("[data-steps-empty-warning]")).to_be_visible()
    expect(page.locator("[data-email-status]")).to_have_text("Wymaga uzupełnienia")
    page.get_by_role("button", name="Zaznacz wszystkie").click()
    page.get_by_role("switch", name="Wysyłaj wiadomości systemowe").uncheck()
    expect(page.locator("[data-system-off]")).to_be_visible()
    expect(page.locator('[data-toggle-state="documents"]')).to_have_text("Wstrzymane")
    tab.save()
    definition = tab.state()[3]
    assert definition["system_mail_disabled"] is True
    assert definition["new_submission_notification"]["document_notification_steps"] == [step for step, _ in STEPS]
    expect(page.get_by_role("switch", name="Wysyłaj wiadomości systemowe")).not_to_be_checked()


def test_password_states_and_hidden_invalid_smtp_does_not_block_saving(tab):
    page = tab.open()
    assert "sekret-smtp" not in page.content()
    state = page.locator("[data-password-state]")
    expect(state).to_contain_text("Hasło zapisane")
    page.locator("[data-smtp-password]").fill("nowe")
    expect(state).to_have_text("Hasło zostanie zmienione")
    page.locator("[data-smtp-password]").fill("")
    page.locator("[data-custom-smtp] summary").click()
    page.get_by_label("Usuń zapisane hasło").check()
    expect(state).to_have_text("Hasło zostanie usunięte")
    page.get_by_label("Usuń zapisane hasło").uncheck()
    page.locator("[data-smtp-security]").select_option("ssl")
    expect(page.locator("[data-smtp-port]")).to_have_value("465")
    page.locator('[name="form_smtp_mail_from"]').fill("to nie adres")
    page.get_by_role("button", name="Zapisz zmiany", exact=True).click()
    expect(page.locator("#es-form_smtp_mail_from-error")).to_contain_text("nieprawidłowy")
    # Ukryte, niepoprawne pole SMTP nie blokuje zapisu w innym trybie i nie nadpisuje konta.
    page.get_by_role("radio", name="Poczta systemowa").check()
    tab.save()
    assert tab.state()[0:3] == ("system", {**tab.state()[1], "mail_from": "biuro@example.test", "port": 587}, "sekret-smtp")
    page = tab.reload()
    assert page.evaluate("() => JSON.stringify([localStorage, sessionStorage])").find("nowe") == -1


def test_diagnostics_run_once_report_result_and_wait_for_saved_config(tab, monkeypatch):
    calls, release = [], Event()

    def fake(config):
        calls.append(config["smtp_host"])
        release.wait(10)

    monkeypatch.setattr(tab.mail, "test_connection", fake)
    sent = []
    tab.app.extensions["services"].mail_dispatch_service.smtp_sender = lambda **kwargs: sent.append(kwargs)
    page = tab.open()
    button = page.locator('[form="email-connection-test"][data-test-button]')
    button.click()
    expect(button).to_have_text("Testowanie…")
    expect(button).to_have_attribute("aria-busy", "true")
    button.click(force=True)  # aria-disabled: kliknięcie nie może uruchomić drugiego testu
    release.set()
    expect(page.locator("[data-test-result]")).to_contain_text("Test zakończony powodzeniem")
    expect(page.locator("[data-email-status]")).to_have_text("Połączenie zweryfikowane")
    assert calls == ["smtp.example.test"]
    expect(page.locator("[data-save-state]")).to_have_text("Brak niezapisanych zmian")

    recipient = page.locator("[data-test-recipient]")
    recipient.fill("zly")
    recipient.press("Enter")
    expect(page.locator("#es-test_recipient-error")).to_be_visible()
    assert sent == []
    recipient.fill("test@example.test")
    recipient.press("Enter")
    expect(page.locator("[data-test-result]")).to_contain_text("test@example.test")
    assert len(sent) == 1 and sent[0]["to_emails"] == ["test@example.test"]
    expect(page.locator("[data-save-state]")).to_have_text("Brak niezapisanych zmian")

    page.locator('[name="form_smtp_host"]').fill("inny.example.test")
    expect(button).to_be_disabled()
    expect(page.locator("[data-test-blocked]")).to_contain_text("Zapisz zmiany")


def test_removed_workflow_stage_is_flagged_and_not_submitted(tab):
    page = tab.open()
    page.get_by_role("switch", name="Powiadamiaj o wpływie dokumentów").check()
    page.locator("[data-recipient]").fill("urzad@example.test")
    page.evaluate("""() => { const id = [...document.querySelectorAll('[data-workflow-step] [data-step-id]')].find(i => i.value === 'review_1');
        id.closest('[data-workflow-step]').remove(); }""")
    page.locator('[data-form-tab-target="workflow"]').click()
    page.locator('[data-form-tab-target="emails"]').click()
    option = page.locator('[name="document_notification_steps"][value="review_1"]')
    expect(option).to_be_disabled()
    expect(page.locator("[data-step-removed]:visible")).to_have_text("Etap usunięty z workflow")
    expect(page.locator("[data-steps-empty-warning]")).to_be_visible()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("mode", ["system", "custom", "disabled"])
def test_contrast_names_and_reflow(tab, theme, mode):
    page = tab.open(theme)
    page.locator(f'[name="mail_mode"][value="{mode}"]').check()
    page.locator("[data-email-settings] details").evaluate_all("items => items.forEach(item => item.open = true)")
    if mode != "disabled":
        page.get_by_role("switch", name="Powiadamiaj o wpływie dokumentów").check()
    # Wszystkie widoczne elementy z własnym tekstem dostają numer, a potem jest mierzony ich kontrast.
    count = page.evaluate("""() => { let n = 0; document.querySelectorAll('[data-email-settings] *, .admin-save-state *').forEach(el => {
        const own = [...el.childNodes].some(node => node.nodeType === 3 && node.textContent.trim());
        if (own && el.checkVisibility() && el.tagName !== 'OPTION' && !el.disabled && !el.closest('.es-visually-hidden')) el.dataset.contrast = n++; }); return n; }""")
    assert count > 25
    ratios = page.evaluate(CONTRAST_JS, [f'[data-contrast="{index}"]' for index in range(count)])
    low = [(page.locator(selector).inner_text()[:50], ratio) for selector, ratio in ratios if ratio < 4.5]
    assert low == []
    unnamed = page.evaluate("""() => [...document.querySelectorAll('[data-email-settings] :is(input, select, button, a)')]
        .filter(el => el.type !== 'hidden' && el.offsetParent && !(el.labels?.[0]?.textContent || el.textContent || el.getAttribute('aria-label') || '').trim())
        .map(el => el.outerHTML.slice(0, 120))""")
    assert unnamed == []
    for width, height in ((1440, 900), (820, 1180), (390, 844), (320, 640)):  # 320 px = powiększenie 400% przy 1280 px
        page.set_viewport_size({"width": width, "height": height})
        assert no_horizontal_scroll(page), width


def test_save_bar_is_opaque_and_never_hides_the_focused_control(tab):
    page = tab.open()
    page.set_viewport_size({"width": 1366, "height": 768})
    assert page.locator(".admin-form-tab-save").evaluate("el => getComputedStyle(el).backgroundColor") not in ("rgba(0, 0, 0, 0)", "transparent")
    page.get_by_role("switch", name="Powiadamiaj o wpływie dokumentów").check()
    page.locator('[name="mail_mode"][value="custom"]').focus()
    hidden, seen = [], 0
    for _ in range(60):
        page.keyboard.press("Tab")
        page.wait_for_timeout(500)  # przeglądarka przewija do fokusu płynnie
        item = page.evaluate("""() => { const el = document.activeElement;
            if (!el.closest('[data-email-settings]')) return null;
            const r = el.getBoundingClientRect(), bar = document.querySelector('.admin-form-tab-save').getBoundingClientRect(),
                nav = document.querySelector('[data-form-tabs-nav]').getBoundingClientRect();
            return {name: el.name || el.textContent.trim().slice(0, 40), box: [r.top, r.bottom, bar.top, bar.bottom], ok: r.top >= nav.bottom && (r.bottom <= bar.top || r.top >= bar.bottom)}; }""")
        if item is None:
            break
        seen += 1
        if not item["ok"]:
            hidden.append((item["name"], item["box"]))
    assert seen > 15
    assert hidden == []
