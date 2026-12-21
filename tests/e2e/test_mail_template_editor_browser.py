"""Testy przeglądarkowe centrum wiadomości systemowych (Playwright, izolowana baza SQLite, SMTP jako atrapa)."""
from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from database import create_session_factory
from models import Form, Logo, MailFooter, PlatformMailTemplate, PlatformMailTemplateVersion, SystemMailSettings
from services.system_mail_registry import load_default_template
from tests.e2e.test_form_builder_editor_browser import CONTRAST_JS, no_horizontal_scroll, server  # noqa: F401
from tests.e2e.test_form_email_settings_browser import load
from tests.test_admin_panel import admin_app  # noqa: F401 - fixture used by name

SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="300" height="100"><rect width="300" height="100" fill="#14532d"/></svg>'


@pytest.fixture()
def mte(admin_app, server, participant_page, tmp_path):  # noqa: F811
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        path = tmp_path / "logo.svg"
        path.write_text(SVG, encoding="utf-8")
        db.add(Logo(name="Logo projektu", filename=path.name, storage_path=str(path), mime_type="image/svg+xml", active=True))
        db.add(MailFooter(form_id=None, name="Ogólna", html_body="<p>Stopka ogólna</p>", is_default=True, is_active=True))
        db.add(SystemMailSettings(smtp_config={"host": "smtp.example.test", "mail_from": "a@example.test"}, layout_config={}))
        db.add(Form(slug="wniosek", name="Wniosek testowy", title="Wniosek", definition_json={"fields": []}))
        db.commit()
    page = participant_page
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    class Helper:
        app = admin_app

        def login(self, theme="light"):
            load(page, f"{server}/admin/")
            page.evaluate("(theme) => localStorage.setItem('ui-theme', theme)", theme)
            page.locator('[name="email"]').fill("admin@example.com")
            page.locator('[name="password"]').fill("secret")
            page.locator('button[type="submit"]').click()
            page.wait_for_load_state()
            return page

        def open(self, mail_type="agreement_signed_by_office", theme="light"):
            self.login(theme)
            self.reload(mail_type)
            return page

        def reload(self, mail_type="agreement_signed_by_office"):
            load(page, f"{server}/admin/mail-settings/system-templates/{mail_type}")
            page.wait_for_selector(".mte.is-ready")

        def current(self):
            expect(page.locator("[data-preview-state]")).to_have_text("Podgląd aktualny")

        def frame(self):
            self.current()
            return page.frame_locator("[data-frame]")

        def db(self):
            return create_session_factory(admin_app.config["DATABASE_URL"])()

    helper = Helper()
    helper.page = page
    helper.server = server
    yield helper
    assert errors == []


def test_list_search_filters_and_return_from_editor(mte):
    page = mte.login()
    load(page, f"{mte.server}/admin/mail-settings/system-templates")
    expect(page.locator("[data-mtm-row]")).to_have_count(11)
    page.get_by_label("Szukaj").fill("umow")
    expect(page.locator("[data-mtm-row]:visible")).to_have_count(2)
    expect(page.locator("[data-mtm-count]")).to_have_text("Wyświetlono 2 z 11 wiadomości.")
    page.get_by_label("Szukaj").fill("")
    page.locator('select[name="category"]').select_option("Szkolenia")
    page.wait_for_url("**category=Szkolenia**")
    expect(page.locator("[data-mtm-row]")).to_have_count(2)
    page.get_by_role("link", name="Edytuj: Potwierdzenie obecności").click()
    page.wait_for_selector(".mte.is-ready")
    page.locator(".mte-back").click()
    page.wait_for_url("**category=Szkolenia**")
    expect(page.locator('select[name="category"]')).to_have_value("Szkolenia")
    row = page.locator("[data-mtm-row]").first
    row.locator("summary").click()
    expect(row.get_by_role("link", name="Historia wersji")).to_be_visible()
    page.keyboard.press("Escape")
    expect(row.get_by_role("link", name="Historia wersji")).to_be_hidden()


def test_editor_loads_effective_content_and_previews_changes_live(mte):
    page = mte.open()
    default = load_default_template("agreement_signed_by_office")
    expect(page.locator('[name="subject"]')).to_have_value(default.subject)
    expect(page.get_by_role("tab", name="Edytor wizualny")).to_have_attribute("aria-selected", "true")
    expect(page.locator("[data-visual] .mte-token").first).to_be_visible()
    page.locator('[name="subject"]').fill("Umowa gotowa — {{ form_title }}")
    expect(page.locator("[data-subject]")).to_have_text("Umowa gotowa — Wniosek o szkolenie")
    expect(page.locator("[data-status]")).to_have_text("Niezapisane zmiany")
    with mte.db() as db:
        assert db.query(PlatformMailTemplate).count() == 0 and db.query(PlatformMailTemplateVersion).count() == 0


def test_formatting_blocks_and_variable_at_cursor(mte):
    page = mte.open()
    visual = page.locator("[data-visual]")
    first = visual.locator("p").first
    first.click()
    page.keyboard.press("End")
    page.keyboard.press("Shift+Home")
    page.get_by_role("button", name="Pogrubienie").click()
    expect(page.get_by_role("button", name="Pogrubienie")).to_have_attribute("aria-pressed", "true")
    first.click()
    page.keyboard.press("End")
    page.get_by_label("Szukaj zmiennej").fill("Imię uczestnika")
    page.get_by_role("button", name="Wstaw: Imię uczestnika, jeśli jest dostępne").click()
    expect(first.locator(".mte-token")).to_have_text("Imię uczestnika, jeśli jest dostępne")
    html = page.locator('[name="html_body"]').input_value()
    assert html.startswith("<p><b>Dzień dobry,</b>{{ imie }}") or html.startswith("<p><b>Dzień dobry,{{ imie }}"), html[:80]
    page.locator("[data-insert-menu] summary").click()
    page.locator('[data-block="info"]').click()
    expect(visual.locator("div", has_text="Ważna informacja dla odbiorcy.")).to_have_count(1)
    expect(mte.frame().get_by_text("Ważna informacja dla odbiorcy.")).to_be_visible()
    page.locator("[data-structure-panel] summary").click()
    items = page.locator("[data-structure] li")
    before = [items.nth(index).locator("span").first.inner_text() for index in range(2)]
    items.nth(1).get_by_role("button", name="W górę").click()
    expect(items.nth(0).locator("span").first).to_have_text(before[1])
    expect(items.nth(1).locator("span").first).to_have_text(before[0])
    page.keyboard.press("Control+z")
    page.keyboard.press("Control+z")
    expect(visual.locator("div", has_text="Ważna informacja dla odbiorcy.")).to_have_count(0)
    page.keyboard.press("Control+Shift+z")
    expect(visual.locator("div", has_text="Ważna informacja dla odbiorcy.")).to_have_count(1)


def test_condition_dialog_and_lossless_mode_switch(mte):
    page = mte.open("training_survey_invitation")
    before = page.locator('[name="html_body"]').input_value()
    page.get_by_role("tab", name="Kod HTML").click()
    page.get_by_role("tab", name="Edytor wizualny").click()
    assert page.locator('[name="html_body"]').input_value() == before
    page.locator("[data-insert-menu] summary").click()
    page.locator('[data-block="condition"]').click()
    dialog = page.locator("[data-condition-dialog]")
    dialog.get_by_label("Gdy").select_option("pdf_filename")
    dialog.get_by_label("Treść sekcji").fill("Dokument jest w załączniku.")
    dialog.get_by_role("button", name="Wstaw").click()
    assert "{% if pdf_filename %}<p>Dokument jest w załączniku.</p>{% endif %}" in page.locator('[name="html_body"]').input_value()
    page.get_by_label("Dane przykładowe").select_option("minimal")
    expect(mte.frame().get_by_text("Dokument jest w załączniku.")).to_have_count(0)
    page.get_by_label("Dane przykładowe").select_option("standard")
    expect(mte.frame().get_by_text("Dokument jest w załączniku.")).to_have_count(1)


def test_lossy_html_stays_in_html_mode(mte):
    with mte.db() as db:
        db.add(PlatformMailTemplate(template_type="stage_rollback", name="Cofnięcie", subject="Cofnięto {{ submission_id }}",
                                    html_body="<table><tr><td>A</td></tr>{% if rollback_reason %}<tr><td>{{ rollback_reason }}</td></tr>{% endif %}</table>",
                                    text_body="Cofnięto", is_active=True))
        db.commit()
    page = mte.open("stage_rollback")
    expect(page.get_by_role("tab", name="Kod HTML")).to_have_attribute("aria-selected", "true")
    expect(page.locator("[data-lossy]")).to_contain_text("nic nie zostało usunięte")
    page.get_by_role("tab", name="Edytor wizualny").click()
    expect(page.get_by_role("tab", name="Kod HTML")).to_have_attribute("aria-selected", "true")


def test_draft_reopen_validation_activation_and_restore(mte):
    page = mte.open("returned_for_correction")
    subject = page.locator('[name="subject"]')
    subject.fill("Popraw zgłoszenie {{ submission_id }}")
    page.get_by_role("button", name="Zapisz wersję roboczą").click()
    expect(page.locator("[data-status]")).to_have_text("Zapisano")
    expect(page.locator("[data-version-label]")).to_have_text("Wersja robocza 1")
    with mte.db() as db:
        assert db.query(PlatformMailTemplate).count() == 0
    mte.reload("returned_for_correction")
    expect(subject).to_have_value("Popraw zgłoszenie {{ submission_id }}")
    # Błąd blokuje aktywację i prowadzi do miejsca poprawy.
    page.get_by_role("tab", name="Kod HTML").click()
    page.locator('[name="html_body"]').fill("<p>Bez linku</p>")
    mte.current()
    expect(page.locator("[data-issues]")).to_contain_text("Brakuje linku")
    page.get_by_role("button", name="Aktywuj").click()
    expect(page.locator("[data-message]")).to_contain_text("blokują aktywację")
    page.keyboard.press("Control+z")
    expect(page.locator('[name="html_body"]')).not_to_have_value("<p>Bez linku</p>")
    page.get_by_role("button", name="Aktywuj").click()
    dialog = page.locator("[data-activate-dialog]")
    expect(dialog).to_be_visible()
    dialog.get_by_label("Opis zmian (opcjonalnie)").fill("Nowy temat")
    dialog.get_by_role("button", name="Aktywuj").click()
    expect(page.locator("[data-status]")).to_have_text("Aktywowano")
    with mte.db() as db:
        assert db.query(PlatformMailTemplate).one().subject == "Popraw zgłoszenie {{ submission_id }}"
    page.get_by_role("tab", name=re.compile("^Historia")).click()
    expect(page.locator("[data-history] li")).to_have_count(1)
    page.get_by_role("button", name="Pokaż wersję 1").click()
    expect(page.locator("[data-compare]")).to_be_visible()
    subject.fill("Zmieniony")
    page.get_by_role("button", name="Przywróć jako wersję roboczą").click()
    expect(subject).to_have_value("Popraw zgłoszenie {{ submission_id }}")
    expect(page.locator("[data-version-label]")).to_have_text("Wersja robocza 2")


def test_conflict_and_save_error_keep_work(mte):
    page = mte.open("stage_rollback")
    page.locator('[name="subject"]').fill("Moja zmiana")
    with mte.db() as db:
        from services.platform_mail_versions import PlatformMailVersionService
        PlatformMailVersionService().save_draft(db, "stage_rollback", subject="Cudza", html_body="<p>x</p>", text_body="x", user_id=None, base_revision=0)
        db.commit()
    page.get_by_role("button", name="Zapisz wersję roboczą").click()
    expect(page.locator("[data-conflict]")).to_be_visible()
    expect(page.locator("[data-status]")).to_have_text("Konflikt wersji")
    page.get_by_role("button", name="Zapisz moją wersję").click()
    expect(page.locator("[data-status]")).to_have_text("Zapisano")
    page.route("**/draft", lambda route: route.fulfill(status=500, body="x"))
    page.locator('[name="subject"]').fill("Bez serwera")
    page.keyboard.press("Control+s")
    expect(page.locator("[data-status]")).to_have_text("Błąd zapisu")
    expect(page.locator('[name="subject"]')).to_have_value("Bez serwera")
    dialogs = []
    page.once("dialog", lambda dialog: (dialogs.append(dialog.type), dialog.dismiss()))
    page.locator(".mte-back").click()
    page.wait_for_timeout(200)
    assert dialogs == ["beforeunload"]


def test_import_preview_mobile_and_test_send(mte, tmp_path):
    sent = []
    mte.app.extensions["services"].mail_dispatch_service.smtp_sender = lambda **kwargs: sent.append(kwargs)
    page = mte.open("form_draft_resume")
    page.locator("[data-more-actions] > summary").click()
    expect(page.get_by_role("button", name="Importuj z pliku…")).to_be_visible()
    file = tmp_path / "mail.html"
    file.write_text('<html><body><p>Wróć do formularza: <a href="{{ draft_resume_url }}">link</a></p><script>x()</script></body></html>', encoding="utf-8")
    page.locator("[data-import-file]").set_input_files(file)
    result = page.locator("[data-import-result]")
    expect(result).to_contain_text("Usunięto skrypty")
    result.get_by_role("button", name="Wczytaj do edytora").click()
    expect(mte.frame().get_by_text("Wróć do formularza:")).to_be_visible()
    page.get_by_role("button", name="Telefon").click()
    expect(page.locator("[data-frame]")).to_have_css("width", "375px")
    page.get_by_role("button", name="Tekst", exact=True).click()
    expect(page.locator("[data-text-out]")).to_contain_text("Wróć do formularza")
    page.get_by_role("button", name="Wyślij testowo").click()
    page.locator("[data-test-dialog]").get_by_role("button", name="Wyślij").click()
    expect(page.locator("[data-test-result]")).to_contain_text("Wysłano wiadomość testową")
    assert sent and sent[0]["subject"].startswith("[TEST]") and "Wróć do formularza" in sent[0]["html_body"]
    with mte.db() as db:
        assert db.query(PlatformMailTemplate).count() == 0


def test_preview_is_isolated_and_links_inert(mte):
    page = mte.open("form_draft_resume")
    assert page.locator("[data-frame]").get_attribute("sandbox") == ""
    assert page.evaluate("() => document.querySelector('[data-frame]').contentDocument") is None
    urls = []
    page.on("request", lambda request: urls.append(request.url) if "example.invalid" in request.url else None)
    mte.frame().get_by_role("link", name="Dokończ formularz").click()
    page.wait_for_timeout(300)
    assert urls == []


def test_keyboard_only_path(mte):
    page = mte.open("stage_rollback")
    page.get_by_role("tab", name="Edytor wizualny").focus()
    page.keyboard.press("ArrowRight")
    expect(page.get_by_role("tab", name="Kod HTML")).to_have_attribute("aria-selected", "true")
    page.keyboard.press("ArrowRight")
    expect(page.get_by_role("tab", name="Wersja tekstowa")).to_have_attribute("aria-selected", "true")
    page.locator('[name="text_body"]').focus()
    page.keyboard.press("End")
    page.keyboard.type(" Dziękujemy.")
    page.keyboard.press("Control+s")
    expect(page.locator("[data-status]")).to_have_text("Zapisano")


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_theme_contrast_and_names(mte, theme):
    page = mte.open(theme=theme)
    page.get_by_role("tab", name="Ustawienia").click()
    page.locator(".mte-diagnostics > summary").click()
    page.locator("[data-more-actions] > summary").click()
    selectors = [".mte-version", ".mle-status", ".mle-pill", "[data-save-draft]", "[data-activate]", ".mte-modes [aria-selected=true]",
                 ".mte-modes [aria-selected=false]", ".mte-toolbar button", ".mte-settings h3", ".mle-help", ".mte-facts dt", ".mte-back",
                 ".mle-preview__state", "[data-view-mode][aria-pressed=true]", ".mte-token", ".mte-side__tabs [aria-selected=false]",
                 "[data-more-actions] li button:not([disabled]):not([hidden])"]
    ratios = dict(page.evaluate(CONTRAST_JS, selectors))
    assert None not in ratios.values(), ratios
    assert {selector: ratio for selector, ratio in ratios.items() if ratio < 4.5} == {}
    unnamed = page.evaluate("""() => [...document.querySelectorAll('.mte button, .mte input:not([type=hidden]):not([hidden]), .mte select, .mte textarea, .mte iframe')]
        .filter((node) => node.offsetParent !== null || node.matches('iframe'))
        .filter((node) => !(node.getAttribute('aria-label') || node.title || node.labels?.[0]?.textContent.trim() || node.textContent.trim()))
        .map((node) => node.outerHTML.slice(0, 120))""")
    assert unnamed == []
    assert page.evaluate("() => { const ids = [...document.querySelectorAll('[id]')].map((node) => node.id); return ids.filter((id, i) => ids.indexOf(id) !== i); }") == []


@pytest.mark.parametrize("size", [(320, 640), (390, 844), (768, 1024), (1366, 768), (1920, 1080)])
def test_responsive_layout(mte, size):
    page = mte.page
    page.set_viewport_size({"width": size[0], "height": size[1]})
    mte.open()
    assert no_horizontal_scroll(page)
    preview = page.locator(".mte-preview")
    if size[0] <= 1100:
        expect(preview).to_be_hidden()
        page.locator(".mle-tabs").get_by_role("button", name="Podgląd").click()
        expect(preview).to_be_visible()
        expect(page.locator("[data-edit-pane]")).to_be_hidden()
        assert no_horizontal_scroll(page)
    else:
        expect(preview).to_be_visible()
        expect(page.locator("[data-visual]")).to_be_visible()
    load(page, f"{mte.server}/admin/mail-settings/system-templates")
    assert no_horizontal_scroll(page)
