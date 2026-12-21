"""Testy przeglądarkowe szablonów formularza we wspólnym edytorze (Playwright, izolowana baza SQLite, SMTP jako atrapa)."""
from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from models import Form, MailTemplate
from tests.e2e.test_form_builder_editor_browser import CONTRAST_JS, no_horizontal_scroll, server  # noqa: F401
from tests.e2e.test_form_email_settings_browser import load
from tests.e2e.test_mail_template_editor_browser import mte  # noqa: F401 - fixture used by name
from tests.test_admin_panel import admin_app  # noqa: F401 - fixture used by name


@pytest.fixture()
def fte(mte):  # noqa: F811
    with mte.db() as db:
        form = db.query(Form).filter_by(slug="wniosek").one()
        form_id = form.id
        db.add(MailTemplate(form_id=form_id, name="Potwierdzenie przyjęcia", subject="Przyjęliśmy zgłoszenie",
                            html_body="<p>Dziękujemy.</p>", content_html="<p>Dziękujemy.</p>", text_body="Dziękujemy.",
                            content_text="Dziękujemy.", is_active=True))
        db.add(MailTemplate(form_id=form_id, name="Przypomnienie", subject="Pamiętaj", html_body="<p>x</p>",
                            content_html="<p>x</p>", is_active=False))
        db.commit()
    mte.form_id = form_id
    mte.list_url = f"{mte.server}/admin/forms/{form_id}/mail-templates"

    def open_editor(path="new", theme="light"):
        mte.login(theme)
        load(mte.page, f"{mte.list_url}/{path}" if path == "new" else f"{mte.list_url}/{path}/edit")
        mte.page.wait_for_selector(".mte.is-ready")
        return mte.page

    mte.open_editor = open_editor
    return mte


def template_id(fte, name):
    with fte.db() as db:
        return db.query(MailTemplate).filter_by(name=name).one().id


def test_new_template_visual_editing_variables_preview_and_save(fte):
    page = fte.open_editor()
    expect(page.get_by_role("tab", name="Edytor wizualny")).to_have_attribute("aria-selected", "true")
    page.get_by_label("Nazwa szablonu").fill("Powitanie uczestnika")
    page.get_by_label("Temat wiadomości").fill("Witamy w projekcie")
    page.locator("[data-visual]").click()
    page.keyboard.type("Dzień dobry, ")
    page.get_by_label("Szukaj zmiennej").first.fill("numer zgłoszenia")
    page.locator("[data-variable-row]:visible [data-insert-variable]").first.click()
    expect(page.locator("[data-visual] .mte-token")).to_have_count(1)
    fte.current()
    expect(page.locator("[data-subject]")).to_have_text("Witamy w projekcie")
    expect(fte.frame().get_by_text("Dzień dobry,")).to_be_visible()
    # Ustawienia wyglądu zmieniają podgląd, zanim cokolwiek zostanie zapisane.
    page.get_by_role("tab", name="Ustawienia").click()
    page.get_by_label("Nagłówek w wiadomości").fill("Nagłówek testowy")
    expect(fte.frame().get_by_text("Nagłówek testowy")).to_be_visible()
    expect(page.locator("[data-status]")).to_have_text("Niezapisane zmiany")
    with fte.db() as db:
        assert db.query(MailTemplate).filter_by(name="Powitanie uczestnika").count() == 0
    page.get_by_role("button", name="Zapisz szablon").click()
    page.wait_for_url(re.compile(r"/mail-templates$"))
    expect(page.get_by_text("Zapisano szablon „Powitanie uczestnika”.")).to_be_visible()
    with fte.db() as db:
        saved = db.query(MailTemplate).filter_by(name="Powitanie uczestnika").one()
        assert saved.subject == "Witamy w projekcie" and saved.content_title == "Nagłówek testowy"
        assert "{{" in saved.content_html and "Dzień dobry" in saved.content_text


def test_enabled_template_with_errors_is_not_saved_and_work_is_kept(fte):
    page = fte.open_editor(template_id(fte, "Potwierdzenie przyjęcia"))
    page.get_by_role("tab", name="Kod HTML").click()
    page.locator('[name="body_html"]').fill("<p>{% if %}</p>")
    expect(page.locator("[data-validation-count]")).to_contain_text("błąd")
    page.keyboard.press("Control+s")
    expect(page.locator("[data-message]")).to_contain_text("Szablon jest włączony, a zawiera błędy")
    expect(page.get_by_role("tab", name=re.compile("^Sprawdzenie"))).to_have_attribute("aria-selected", "true")
    expect(page.locator('[name="body_html"]')).to_have_value("<p>{% if %}</p>")
    with fte.db() as db:
        assert db.query(MailTemplate).filter_by(name="Potwierdzenie przyjęcia").one().content_html == "<p>Dziękujemy.</p>"
    page.locator('[name="body_html"]').fill("<p>Poprawione</p>")
    expect(page.locator("[data-validation-count]")).to_contain_text("bez błędów")
    page.keyboard.press("Control+s")
    page.wait_for_url(re.compile(r"/mail-templates$"))
    with fte.db() as db:
        assert db.query(MailTemplate).filter_by(name="Potwierdzenie przyjęcia").one().content_html == "<p>Poprawione</p>"


def test_test_send_dialog_import_and_trigger_settings(fte, tmp_path):
    sent = []
    fte.app.extensions["services"].mail_dispatch_service.smtp_sender = lambda **kwargs: sent.append(kwargs)
    page = fte.open_editor(template_id(fte, "Przypomnienie"))
    page.get_by_role("button", name="Wyślij testowo").click()
    dialog = page.locator("[data-test-dialog]")
    expect(dialog.locator("[data-test-subject]")).to_have_text("[TEST] Pamiętaj")
    expect(dialog.get_by_label("Scenariusz wiadomości testowej").locator("option")).to_have_count(1)
    expect(dialog.locator(".mte-test-config")).to_contain_text("smtp.example.test")
    dialog.get_by_role("button", name="Wyślij").click()
    expect(dialog.locator("[data-test-result]")).to_contain_text("Wysłano wiadomość testową")
    assert sent and sent[0]["subject"] == "[TEST] Pamiętaj"
    dialog.get_by_role("button", name="Zamknij").click()

    file = tmp_path / "mail.html"
    file.write_text("<html><body><p>Z pliku</p><script>x()</script></body></html>", encoding="utf-8")
    page.locator("[data-more-actions] > summary").click()
    expect(page.get_by_role("button", name="Importuj z pliku…")).to_be_visible()
    page.locator("[data-import-file]").set_input_files(file)
    result = page.locator("[data-import-result]")
    expect(result).to_contain_text("Usunięto skrypty")
    result.get_by_role("button", name="Wczytaj do edytora").click()
    expect(fte.frame().get_by_text("Z pliku")).to_be_visible()
    with fte.db() as db:
        assert db.query(MailTemplate).filter_by(name="Przypomnienie").one().content_html == "<p>x</p>"

    page.get_by_role("tab", name="Ustawienia").click()
    stage = page.get_by_label("Gdy zgłoszenie wejdzie na etap")
    expect(stage).to_be_hidden()
    page.get_by_label("Wysyłaj automatycznie").check()
    expect(stage).to_be_visible()


def test_form_list_search_menu_actions(fte):
    page = fte.login()
    load(page, fte.list_url)
    expect(page.locator("[data-mtm-row]")).to_have_count(2)
    page.get_by_label("Szukaj").fill("przypom")
    expect(page.locator("[data-mtm-row]:visible")).to_have_count(1)
    page.get_by_label("Szukaj").fill("")
    row = page.locator("[data-mtm-row]", has_text="Przypomnienie")
    row.locator("summary").click()
    row.get_by_role("button", name="Włącz").click()
    expect(page.get_by_text("Szablon „Przypomnienie” jest teraz włączony.")).to_be_visible()
    row = page.locator("[data-mtm-row]", has_text="Przypomnienie")
    row.locator("summary").click()
    row.get_by_role("button", name="Duplikuj").click()
    page.wait_for_selector(".mte.is-ready")
    expect(page.locator("h1")).to_have_text("Przypomnienie (kopia)")
    load(page, fte.list_url)
    row = page.locator("[data-mtm-row]", has_text="Przypomnienie (kopia)")
    row.locator("summary").click()
    row.get_by_role("button", name="Usuń").click()
    confirm = page.get_by_role("dialog")
    expect(confirm).to_be_visible()
    confirm.get_by_role("button", name=re.compile("Usuń|Potwierdź")).click()
    expect(page.get_by_text("Usunięto szablon „Przypomnienie (kopia)”.")).to_be_visible()
    with fte.db() as db:
        assert db.query(MailTemplate).count() == 2


@pytest.mark.parametrize("size", [(375, 812), (768, 1024), (1024, 768), (1440, 900), (1920, 1080)])
def test_form_editor_layout_without_overflow(fte, size):
    page = fte.page
    page.set_viewport_size({"width": size[0], "height": size[1]})
    fte.open_editor(template_id(fte, "Potwierdzenie przyjęcia"))
    no_horizontal_scroll(page)
    if size[0] <= 1100:
        page.get_by_role("button", name="Podgląd", exact=True).click()
        expect(page.locator("[data-preview-pane]")).to_be_visible()
        expect(page.locator("[data-edit-pane]")).to_be_hidden()
    else:
        expect(page.locator("[data-preview-pane]")).to_be_visible()
        expect(page.locator("[data-edit-pane]")).to_be_visible()
    no_horizontal_scroll(page)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_form_editor_names_contrast_and_keyboard(fte, theme):
    page = fte.open_editor(template_id(fte, "Potwierdzenie przyjęcia"), theme=theme)
    page.get_by_role("tab", name="Ustawienia").click()
    selectors = [".mte-version", ".mle-status", ".mle-pill", "[data-save-form]", ".mte-modes [aria-selected=true]",
                 ".mte-toolbar button", ".mte-settings h3", ".mle-help", ".mte-back", ".mle-preview__state",
                 ".mte-side__tabs [aria-selected=true]", ".mte-side__tabs [aria-selected=false]"]
    ratios = dict(page.evaluate(CONTRAST_JS, selectors))
    assert None not in ratios.values(), ratios
    assert {selector: ratio for selector, ratio in ratios.items() if ratio < 4.5} == {}
    unnamed = page.evaluate("""() => [...document.querySelectorAll('.mte button, .mte input:not([type=hidden]):not([hidden]), .mte select, .mte textarea, .mte iframe, .mte [role=separator]')]
        .filter((node) => node.offsetParent !== null || node.matches('iframe'))
        .filter((node) => !(node.getAttribute('aria-label') || node.title || node.labels?.[0]?.textContent.trim() || node.textContent.trim()))
        .map((node) => node.outerHTML.slice(0, 120))""")
    assert unnamed == []
    assert page.evaluate("() => { const ids = [...document.querySelectorAll('[id]')].map((node) => node.id); return ids.filter((id, i) => ids.indexOf(id) !== i); }") == []
    # Karty panelu bocznego i uchwyt szerokości działają z klawiatury.
    page.get_by_role("tab", name="Ustawienia").focus()
    page.keyboard.press("ArrowLeft")
    expect(page.get_by_role("tab", name="Element")).to_be_focused()
    page.keyboard.press("ArrowLeft")
    expect(page.get_by_role("tab", name=re.compile("^Sprawdzenie"))).to_be_focused()
    splitter = page.get_by_role("separator", name="Szerokość podglądu")
    if splitter.is_visible():
        before = int(splitter.get_attribute("aria-valuenow"))
        splitter.focus()
        page.keyboard.press("ArrowLeft")
        expect(splitter).to_have_attribute("aria-valuenow", str(min(65, before + 5)))
    page.get_by_role("button", name="Tryb pełnoekranowy").click()
    expect(page.locator(".mte")).to_have_attribute("data-focus", "true")
    page.keyboard.press("Escape")
    expect(page.locator(".mte")).to_have_attribute("data-focus", "false")
    # Menu „Więcej” zamyka Esc (fokus wraca na przycisk) i kliknięcie obok.
    menu = page.locator("[data-more-actions]")
    menu.locator("summary").click()
    expect(page.get_by_role("button", name="Importuj z pliku…")).to_be_visible()
    page.keyboard.press("Escape")
    expect(menu).not_to_have_attribute("open", "")
    expect(menu.locator("summary")).to_be_focused()
    menu.locator("summary").click()
    page.locator("[data-edit-pane]").click(position={"x": 5, "y": 5})
    expect(menu).not_to_have_attribute("open", "")
