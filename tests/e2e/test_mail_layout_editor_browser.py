"""Testy przeglądarkowe edytora układu wiadomości (Playwright, izolowana baza SQLite, bez SMTP)."""
from __future__ import annotations

import json
import re

import pytest
from playwright.sync_api import expect

from database import create_session_factory
from models import Logo, MailFooter, SystemMailSettings
from tests.e2e.test_form_builder_editor_browser import CONTRAST_JS, no_horizontal_scroll, server  # noqa: F401
from tests.e2e.test_form_email_settings_browser import load
from tests.test_admin_panel import admin_app  # noqa: F401 - fixture used by name

SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="{0}" height="100"><rect width="{0}" height="100" fill="#14532d"/></svg>'
SECTIONS = ("identity", "colors", "logo", "typography", "spacing", "elements", "footer", "advanced")


@pytest.fixture()
def editor(admin_app, server, participant_page, tmp_path):  # noqa: F811
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        for index in range(8):
            path = tmp_path / f"logo{index}.svg"
            path.write_text(SVG.format(1200 if index == 0 else 200), encoding="utf-8")
            db.add(Logo(name="Pasek unijny" if index == 0 else f"Znak {index}", filename=path.name, storage_path=str(path), mime_type="image/svg+xml", active=True))
        db.add(MailFooter(form_id=None, name="Ogólna", html_body="<p>Stopka ogólna</p>", is_default=True, is_active=True))
        db.add(SystemMailSettings(smtp_config={"host": "smtp.example.test"}, layout_config={"platform_name": "Platforma", "body_background": "#e8eef5"}))
        db.commit()
    page = participant_page
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    class Editor:
        previews: list[str] = []

        def open(self, theme="light"):
            load(page, f"{server}/admin/")
            page.evaluate("(theme) => localStorage.setItem('ui-theme', theme)", theme)
            page.locator('[name="email"]').fill("admin@example.com")
            page.locator('[name="password"]').fill("secret")
            page.locator('button[type="submit"]').click()
            page.wait_for_load_state()
            self.reload()
            return page

        def reload(self):
            load(page, f"{server}/admin/mail-settings/layout")
            page.wait_for_selector(".mle.is-ready")

        def section(self, name):
            page.locator(f"#mle-{name}").evaluate("(node) => { node.open = true; }")

        def field(self, key):
            return page.locator(f'[name="layout_{key}"]')

        def current(self):
            expect(page.locator("[data-preview-state]")).to_have_text("Podgląd aktualny")

        def frame(self):
            self.current()
            return page.frame_locator("[data-frame]")

        def css(self, selector, name):
            return self.frame().locator(selector).first.evaluate("(node, name) => getComputedStyle(node)[name]", name)

        def stored(self):
            with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
                return dict(db.query(SystemMailSettings).one().layout_config)

        def save(self):
            page.get_by_role("button", name="Zapisz układ").click()
            expect(page.locator("[data-status]")).to_have_text("Zapisano")

    helper = Editor()
    helper.page, helper.app, helper.previews = page, admin_app, []
    page.on("request", lambda request: helper.previews.append(request.url) if request.url.endswith("/layout/preview") else None)
    yield helper
    assert errors == []


def test_live_preview_before_saving_and_explicit_save(editor):
    page = editor.open()
    expect(page.locator("[data-status]")).to_have_text("Wszystkie zmiany zapisane")
    editor.field("platform_name").fill("Nowa nazwa")
    expect(editor.frame().locator(".platform-name")).to_have_text("Nowa nazwa")
    editor.section("colors")
    editor.field("primary_color").fill("#14532D")
    assert editor.css(".platform-title h1", "color") == "rgb(20, 83, 45)"
    expect(page.locator('[data-picker="primary_color"]')).to_have_value("#14532d")
    expect(page.locator("[data-status]")).to_have_text("Niezapisane zmiany")
    assert editor.stored() == {"platform_name": "Platforma", "body_background": "#e8eef5"}
    # Enter w polu nie zapisuje ustawień całej platformy.
    editor.field("platform_name").press("Enter")
    assert "primary_color" not in editor.stored()
    editor.save()
    stored = editor.stored()
    assert (stored["platform_name"], stored["primary_color"], stored["body_background"]) == ("Nowa nazwa", "#14532d", "#e8eef5")
    editor.reload()
    expect(editor.field("primary_color")).to_have_value("#14532d")


def test_color_picker_hex_validation_and_reset(editor):
    page = editor.open()
    editor.section("colors")
    page.locator('[data-picker="accent_color"]').fill("#ff8800")
    expect(editor.field("accent_color")).to_have_value("#ff8800")
    editor.current()
    field = editor.field("accent_color")
    field.fill("#12")
    expect(page.locator("#mle-accent_color-error")).to_contain_text("HEX")
    expect(field).to_have_attribute("aria-invalid", "true")
    expect(page.locator("[data-preview-state]")).to_contain_text("ostatnie poprawne")
    page.get_by_role("button", name="Zapisz układ").click()
    expect(page.locator("[data-status]")).to_contain_text("Błąd zapisu")
    expect(field).to_be_focused()
    assert "accent_color" not in editor.stored()
    field.fill("336699")
    field.blur()
    expect(field).to_have_value("#336699")
    page.get_by_role("button", name="Przywróć domyślny: Kolor akcentu").click()
    expect(field).to_have_value("#c8a35d")


def test_palette_is_one_history_step_and_shortcuts_work(editor):
    page = editor.open()
    editor.section("colors")
    for palette in page.locator("[data-palette]").all():
        palette.click()
        expect(palette).to_have_attribute("aria-pressed", "true")
        expect(page.locator('[data-contrast] li[data-ok="false"]')).to_have_count(0)
    page.locator('[data-palette="navy"]').click()
    expect(editor.field("primary_color")).to_have_value("#12365f")
    page.keyboard.press("Control+z")
    expect(editor.field("primary_color")).to_have_value("#000000")
    page.keyboard.press("Control+Shift+z")
    expect(editor.field("primary_color")).to_have_value("#12365f")
    page.get_by_role("button", name="Cofnij").click()
    page.keyboard.press("Control+y")
    expect(editor.field("link_color")).to_have_value("#0b57a4")
    assert editor.css(".platform-title h1", "color") == "rgb(18, 54, 95)"
    assert editor.stored() == {"platform_name": "Platforma", "body_background": "#e8eef5"}


def test_contrast_warning_offers_a_working_correction(editor):
    page = editor.open()
    editor.section("colors")
    editor.field("primary_color").fill("#ffcc00")
    expect(page.locator("[data-contrast-flag]")).to_contain_text("Kontrast do poprawy")
    row = page.locator('[data-pair="content"]')
    expect(row).to_contain_text("Kontrast niewystarczający")
    row.get_by_role("button").click()
    expect(row).to_contain_text("Kontrast prawidłowy")
    expect(editor.field("primary_color")).to_have_value("#ffcc00")
    expect(editor.field("content_text_color")).not_to_have_value("")
    for _ in range(6):
        buttons = page.locator("[data-contrast] [data-fix]")
        if not buttons.count():
            break
        buttons.first.click()
    expect(page.locator('[data-contrast] li[data-ok="false"]')).to_have_count(0)
    # Wynik liczony z naprawdę wyrenderowanej wiadomości, nie z panelu.
    frame = page.locator("[data-frame]").element_handle()
    editor.current()
    frame = page.locator("[data-frame]").element_handle().content_frame()
    ratios = dict(frame.evaluate(CONTRAST_JS, [".platform-name", ".platform-title h1", ".platform-mail-body p", ".platform-mail-details strong"]))
    assert all(ratio >= 4.5 for ratio in ratios.values()), ratios


def test_logo_gallery_position_and_conditional_settings(editor):
    page = editor.open()
    editor.section("logo")
    position = page.locator('[data-field="logo_position"]')
    expect(position).to_be_hidden()
    page.locator("[data-logo-search]").fill("unij")
    expect(page.locator("[data-logo-name]:visible")).to_have_count(1)
    page.get_by_role("radio", name="Pasek unijny").check()
    # Wybór logo od razu je pokazuje, choć położenie było ustawione na „Bez logo”.
    expect(page.get_by_role("radio", name="W nagłówku")).to_be_checked()
    expect(editor.frame().locator(".platform-logo-header img")).to_have_count(1)
    page.get_by_role("radio", name="Po treści").check()
    expect(editor.frame().locator(".platform-logo-after_content img")).to_have_count(1)
    page.locator('[data-field="logo_alignment"]').get_by_role("radio", name="Do prawej").check()
    editor.field("logo_height_px").fill("100")
    expect(page.locator('[data-range="logo_height_px"]')).to_have_value("100")
    assert editor.css(".platform-logo", "textAlign") == "right"
    editor.field("logo_height_px").fill("999")
    position.get_by_role("radio", name="Bez logo").check()
    expect(page.locator('[data-field="logo_height_px"]')).to_be_hidden()
    expect(editor.frame().locator(".platform-logo")).to_have_count(0)
    editor.save()
    stored = editor.stored()
    assert (stored["logo_position"], stored["logo_alignment"], stored["logo_height_px"]) == ("none", "right", 100) and stored["logo_id"]


def test_wide_logo_is_not_distorted_on_phone(editor):
    page = editor.open()
    editor.section("logo")
    page.get_by_role("radio", name="Pasek unijny").check()
    editor.field("logo_height_px").fill("60")
    editor.current()
    page.get_by_role("button", name="Telefon").click()
    logo = editor.frame().locator(".platform-logo img")
    assert logo.evaluate("(node) => node.naturalWidth") == 1200
    box = logo.bounding_box()
    assert box["width"] <= 375 and abs(box["width"] / box["height"] - 12) < 0.3


def test_slider_groups_history_and_limits_requests(editor):
    page = editor.open()
    editor.section("spacing")
    editor.current()
    editor.previews.clear()
    slider = page.locator('[data-range="block_padding_px"]')
    slider.scroll_into_view_if_needed()
    box = slider.bounding_box()
    page.mouse.move(box["x"] + box["width"] * 0.43, box["y"] + box["height"] / 2)
    page.mouse.down()
    for step in range(30):
        page.mouse.move(box["x"] + box["width"] * (0.43 + step / 60), box["y"] + box["height"] / 2)
    page.mouse.up()
    editor.current()
    value = editor.field("block_padding_px").input_value()
    assert int(value) > 30 and len(editor.previews) <= 3
    assert editor.css(".platform-mail-body table td", "paddingTop") == f"{value}px"
    page.keyboard.press("Control+z")
    expect(editor.field("block_padding_px")).to_have_value("24")
    count = len(editor.previews)
    editor.current()
    assert len(editor.previews) == count, "znany wynik nie wymaga kolejnego żądania"


def test_late_response_never_replaces_a_newer_state(editor):
    page = editor.open()
    editor.section("colors")
    held = []

    def hold(route):
        if "#111111" in (route.request.post_data or "") and not held:
            held.append(route)
        else:
            route.continue_()

    page.route("**/layout/preview", hold)
    editor.field("primary_color").fill("#111111")
    for _ in range(100):
        if held:
            break
        page.wait_for_timeout(20)
    expect(page.locator("[data-preview-state]")).to_have_text("Aktualizowanie podglądu…")
    editor.field("primary_color").fill("#14532d")
    assert editor.css(".platform-title h1", "color") == "rgb(20, 83, 45)"
    try:
        held[0].fulfill(json={"ok": True, "html": "<h1>STARE</h1>", "subject": "STARE"})
    except Exception:  # noqa: BLE001 - przeglądarka przerwała już to żądanie
        pass
    page.wait_for_timeout(200)
    expect(page.locator("[data-subject]")).not_to_have_text("STARE")
    page.unroute("**/layout/preview")


def test_failed_preview_keeps_last_version_and_says_so(editor):
    page = editor.open()
    page.route("**/layout/preview", lambda route: route.abort())
    editor.field("platform_name").fill("Bez sieci")
    state = page.locator("[data-preview-state]")
    expect(state).to_contain_text("Widać poprzednią wersję")
    assert page.frame_locator("[data-frame]").locator(".platform-name").inner_text() == "Platforma"
    page.unroute("**/layout/preview")
    editor.field("platform_name").fill("Z siecią")
    expect(editor.frame().locator(".platform-name")).to_have_text("Z siecią")


def test_message_types_devices_and_inert_links(editor):
    page = editor.open()
    types = page.locator("[data-mail-type] option")
    assert types.count() == 11
    page.locator("[data-mail-type]").select_option("training_survey_invitation")
    expect(page.locator("[data-subject]")).to_have_text("Ankieta po szkoleniu")
    editor.section("elements")
    page.get_by_role("radio", name="Przycisk").check()
    button = editor.frame().locator(".platform-button a")
    expect(button).to_have_text("Wypełnij ankietę")
    urls = []
    page.on("request", lambda request: urls.append(request.url))
    page.context.on("page", lambda popup: urls.append(popup.url))
    button.click()
    page.wait_for_timeout(300)
    assert urls == []
    expect(editor.frame().locator(".platform-button a")).to_have_count(1)
    for name, width in (("Tablet", "768px"), ("Telefon", "375px")):
        page.get_by_role("button", name=name).click()
        expect(page.locator("[data-frame]")).to_have_css("width", width)
        expect(page.locator("[data-size]")).to_contain_text(width.removesuffix("px"))
    page.get_by_role("button", name="Powiększ").click()
    expect(page.locator("[data-settings]")).to_be_hidden()
    page.keyboard.press("Escape")
    expect(page.locator("[data-settings]")).to_be_visible()


def test_scroll_position_survives_an_update(editor):
    page = editor.open()
    page.set_viewport_size({"width": 1280, "height": 560})
    page.get_by_role("button", name="Telefon").click()
    stage = page.locator("[data-stage]")
    stage.evaluate("(node) => { node.scrollTop = 220; }")
    editor.field("platform_name").fill("Przewinięta")
    editor.current()
    assert stage.evaluate("(node) => node.scrollTop") == 220
    assert editor.frame().locator(".platform-layout-footer").count() == 1


def test_preview_frame_stays_fully_sandboxed(editor):
    page = editor.open()
    editor.field("platform_name").fill("<img src=x onerror=alert(1)>")
    editor.current()
    assert page.locator("iframe").evaluate_all("(nodes) => nodes.map((node) => node.getAttribute('sandbox'))") == ["", ""]
    assert page.evaluate("() => document.querySelector('[data-frame]').contentDocument") is None
    expect(editor.frame().locator(".platform-name img")).to_have_count(0)


def test_highlight_and_navigation_to_settings(editor):
    page = editor.open()
    editor.section("colors")
    show = page.get_by_role("button", name="Pokaż w podglądzie: Tło głównej karty")
    show.click()
    expect(show).to_have_attribute("aria-pressed", "true")
    expect(editor.frame().locator(".platform-mail-card")).to_have_css("outline-style", "dashed")
    page.locator("[data-mail-type]").select_option("document_received")
    page.get_by_role("button", name="Pokaż w podglądzie: Kolor główny").click()
    expect(page.locator("[data-message]")).to_contain_text("obrysowuje")
    page.locator('[data-goto="mle-footer"]').click()
    expect(page.locator("#mle-footer > summary")).to_be_focused()
    expect(page.get_by_role("link", name="Edytuj stopkę ogólną")).to_be_visible()


def test_discard_defaults_and_leave_warning(editor):
    page = editor.open()
    editor.field("platform_name").fill("Inna")
    page.locator("[data-restore-menu] summary").click()
    page.get_by_role("button", name="Wczytaj ustawienia domyślne").click()
    expect(editor.field("platform_name")).to_have_value("Platforma formularzy")
    assert editor.stored()["platform_name"] == "Platforma"
    page.keyboard.press("Control+z")
    expect(editor.field("platform_name")).to_have_value("Inna")
    page.locator("[data-restore-menu] summary").click()
    page.get_by_role("button", name="Odrzuć niezapisane zmiany").click()
    expect(editor.field("platform_name")).to_have_value("Platforma")
    expect(page.locator("[data-status]")).to_have_text("Wszystkie zmiany zapisane")
    editor.field("platform_name").fill("Niezapisana")
    dialogs = []
    page.once("dialog", lambda dialog: (dialogs.append(dialog.type), dialog.dismiss()))
    page.get_by_role("link", name="Zgłoszenia", exact=True).click()
    page.wait_for_timeout(200)
    assert dialogs == ["beforeunload"]
    expect(editor.field("platform_name")).to_have_value("Niezapisana")
    page.keyboard.press("Control+z")


def test_export_and_import_are_validated_and_not_saved(editor, tmp_path):
    page = editor.open()
    editor.section("colors")
    page.locator('[data-palette="green"]').click()
    editor.section("advanced")
    with page.expect_download() as download:
        page.get_by_role("button", name="Eksportuj wygląd").click()
    exported = json.loads(download.value.path().read_text(encoding="utf-8"))
    assert (exported["format"], exported["version"], exported["layout"]["primary_color"]) == ("mail-layout", 1, "#14532d")
    assert not {"logo_id", "footer_html", "smtp_config"} & set(exported["layout"]) and "smtp" not in json.dumps(exported)
    page.keyboard.press("Control+z")
    exported["layout"].update(text_size_px=18, title_size_px=900, accent_color="url(x)", logo_id=5, obce="x")
    good, bad = tmp_path / "ok.json", tmp_path / "bad.json"
    good.write_text(json.dumps(exported), encoding="utf-8")
    bad.write_text('{"format": "inny"}', encoding="utf-8")
    picker, note = page.locator("[data-import-file]"), page.locator("[data-message]")
    picker.set_input_files(bad)
    expect(note).to_contain_text("To nie jest plik z wyglądem")
    picker.set_input_files(good)
    expect(note).to_contain_text("Pominięto: accent_color")
    expect(note).to_contain_text("title_size_px")
    expect(editor.field("primary_color")).to_have_value("#14532d")
    expect(editor.field("text_size_px")).to_have_value("18")
    expect(editor.field("title_size_px")).to_have_value("30")
    editor.current()
    assert "primary_color" not in editor.stored()


def test_conflict_with_another_person(editor):
    page = editor.open()
    with create_session_factory(editor.app.config["DATABASE_URL"])() as db:
        db.query(SystemMailSettings).one().layout_config = {"platform_name": "Od innej osoby"}
        db.commit()
    editor.field("platform_name").fill("Moja")
    page.get_by_role("button", name="Zapisz układ").click()
    expect(page.locator("[data-conflict]")).to_be_visible()
    expect(page.locator("[data-status]")).to_have_text("Konflikt zmian")
    assert editor.stored()["platform_name"] == "Od innej osoby"
    page.get_by_role("button", name="Zapisz moją wersję").click()
    expect(page.locator("[data-status]")).to_have_text("Zapisano")
    expect(page.locator("[data-conflict]")).to_be_hidden()
    assert editor.stored()["platform_name"] == "Moja"


def test_keyboard_only_path(editor):
    page = editor.open()
    page.locator("#mle-logo > summary").focus()
    page.keyboard.press("Enter")
    page.keyboard.press("Tab")
    page.keyboard.press("Tab")
    page.keyboard.press("ArrowRight")
    expect(editor.field("logo_id").nth(1)).to_be_checked()
    page.locator('[data-range="logo_height_px"]').focus()
    page.keyboard.press("ArrowRight")
    expect(editor.field("logo_height_px")).to_have_value("65")
    page.locator("#mle-elements > summary").focus()
    page.keyboard.press("Space")
    editor.field("action_style").first.focus()
    page.keyboard.press("ArrowRight")
    expect(page.locator('[data-field="button_background"]')).to_be_visible()
    page.keyboard.press("Control+s")
    expect(page.locator("[data-status]")).to_have_text("Zapisano")
    assert editor.stored()["logo_height_px"] == 65 and editor.stored()["action_style"] == "button"


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_theme_contrast_names_and_message_colors(editor, theme):
    page = editor.open(theme)
    for name in SECTIONS:
        editor.section(name)
    selectors = [".mle-pill", ".mle-status", ".mle-scope", "[data-undo]", "[data-restore-menu] summary", "[data-save]", ".mle-section h2", ".mle-section h3", ".mle-help", ".mle-palette",
                 ".mle-option:has(input:checked)", ".mle-option:not(:has(input:checked))", ".mle-contrast small", "[data-device][aria-pressed=true]", "[data-device][aria-pressed=false]",
                 ".mle-preview__state", ".mle-elements button", ".mle-rules", ".mle-section a", "[data-show-color]", "#mle-primary_color", "#mle-text_size_px", ".mle-size"]
    ratios = dict(page.evaluate(CONTRAST_JS, selectors))
    assert None not in ratios.values()
    assert {selector: ratio for selector, ratio in ratios.items() if ratio < (3 if selector == "[data-undo]" else 4.5)} == {}
    unnamed = page.evaluate("""() => [...document.querySelectorAll('.mle button, .mle input:not([type=hidden]):not([hidden]), .mle select, .mle iframe')]
        .filter((node) => !(node.getAttribute('aria-label') || node.title || node.labels?.[0]?.textContent.trim() || node.textContent.trim())).map((node) => node.outerHTML.slice(0, 120))""")
    assert unnamed == []
    assert page.evaluate("() => { const ids = [...document.querySelectorAll('[id]')].map((node) => node.id); return ids.filter((id, i) => ids.indexOf(id) !== i); }") == []
    # Motyw panelu nie zmienia kolorów wiadomości.
    assert editor.css("body", "backgroundColor") == "rgb(232, 238, 245)"
    assert editor.css(".platform-mail-card", "backgroundColor") == "rgb(255, 255, 255)"


@pytest.mark.parametrize("size", [(320, 640), (390, 844), (768, 1024), (1366, 768), (1920, 1080)])
def test_responsive_layout(editor, size):
    page = editor.page
    page.set_viewport_size({"width": size[0], "height": size[1]})
    editor.open()
    for name in SECTIONS:
        editor.section(name)
    assert no_horizontal_scroll(page)
    preview = page.locator(".mle-preview")
    if size[0] <= 1000:
        expect(preview).to_be_hidden()
        page.get_by_role("button", name="Podgląd", exact=True).click()
        expect(page.locator("[data-settings]")).to_be_hidden()
        assert no_horizontal_scroll(page)
        page.locator('[data-goto="mle-colors"]').click()
        expect(page.locator("#mle-colors > summary")).to_be_focused()
    else:
        page.locator("#mle-advanced").scroll_into_view_if_needed()
        expect(preview).to_be_in_viewport(ratio=0.9)


def test_every_spec_key_has_a_control_and_javascript_is_optional(editor, chromium_browser):
    page = editor.open()
    keys = page.evaluate("() => Object.keys(JSON.parse(document.getElementById('mail-layout-spec').textContent).defaults)")
    assert [key for key in keys if not editor.field(key).count()] == []
    context = chromium_browser.new_context(java_script_enabled=False, storage_state=page.context.storage_state())
    try:
        plain = context.new_page()
        load(plain, page.url)
        plain.locator('[name="layout_platform_name"]').fill("Bez skryptów")
        plain.get_by_role("button", name="Zapisz układ").click()
        expect(plain.get_by_text("Układ wiadomości został zapisany.")).to_be_visible()
    finally:
        context.close()
    assert editor.stored()["platform_name"] == "Bez skryptów"
    assert re.fullmatch(r"#[0-9a-f]{6}", editor.stored()["primary_color"])
