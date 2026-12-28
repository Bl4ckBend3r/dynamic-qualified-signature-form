"""Odstępy i układ w edytorze wiadomości: blok odstępu, panel „Element”, Enter/Shift+Enter, gęstość widoku (Playwright)."""
from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from models import MailTemplate
from tests.e2e.late_events import late_selectionchange
from tests.e2e.test_form_builder_editor_browser import CONTRAST_JS, no_horizontal_scroll, server  # noqa: F401
from tests.e2e.test_form_email_settings_browser import load
from tests.e2e.test_form_mail_editor_browser import fte, template_id  # noqa: F401 - fixture used by name
from tests.e2e.test_mail_template_editor_browser import mte  # noqa: F401 - fixture used by name
from tests.test_admin_panel import admin_app  # noqa: F401 - fixture used by name


def html_value(page):
    return page.locator('[data-field="html_body"]').input_value()


def start_text(page, text="Pierwszy akapit."):
    visual = page.locator("[data-visual]")
    visual.click()
    page.keyboard.press("Control+End")
    page.keyboard.type(text)
    return visual


def test_spacer_block_insert_resize_reorder_duplicate_delete_and_preview(fte):
    page = fte.open_editor(template_id(fte, "Potwierdzenie przyjęcia"))
    start_text(page)
    page.locator("[data-spacer-menu] summary").click()
    page.get_by_role("button", name="32 px", exact=True).click()
    spacer = page.locator("[data-visual] [data-mte-spacer]")
    expect(spacer).to_have_count(1)
    expect(spacer).to_have_attribute("data-mte-height", "Odstęp 32 px")
    html = html_value(page)
    assert re.search(r"<td style=\"height: ?32px; ?line-height: ?32px; ?font-size: ?0px;?\">&nbsp;</td>", html), html
    assert "data-mte" not in html and "contenteditable" not in html
    # Podgląd składa serwer tym samym rendererem co wysyłka: odstęp jest pustą komórką bez oznaczeń edytora.
    fte.current()
    cell = fte.frame().locator("td[style*='height:32px']")
    expect(cell).to_have_count(1)
    assert "Odstęp" not in fte.frame().locator("body").inner_text()

    # Zmiana wysokości po wstawieniu w panelu „Element”.
    spacer.click()
    expect(page.get_by_role("tab", name="Element")).to_have_attribute("aria-selected", "false")
    page.get_by_role("button", name="Właściwości").click()
    expect(page.get_by_role("tab", name="Element")).to_have_attribute("aria-selected", "true")
    panel = page.locator("[data-element-panel]")
    expect(panel.get_by_text("Odstęp", exact=True)).to_be_visible()
    expect(panel.get_by_role("group", name="Odstępy zewnętrzne")).to_have_count(0)  # tylko właściwości odstępu
    panel.get_by_label("Wysokość odstępu – gotowe wartości").select_option("48")
    expect(spacer).to_have_attribute("data-mte-height", "Odstęp 48 px")
    panel.get_by_label("Wysokość odstępu w pikselach").fill("40")
    expect(spacer).to_have_attribute("data-mte-height", "Odstęp 40 px")
    assert "height: 40px" in html_value(page) or "height:40px" in html_value(page)

    # Powiel, kolejność, usuń i cofnij.
    panel.get_by_role("button", name="Powiel").click()
    expect(page.locator("[data-visual] [data-mte-spacer]")).to_have_count(2)
    first_tag = page.evaluate("() => document.querySelector('[data-visual]').firstElementChild.tagName")
    page.locator("[data-visual] [data-mte-spacer]").first.click()
    page.locator("[data-element-panel]").get_by_role("button", name="W górę").click()
    assert page.evaluate("() => document.querySelector('[data-visual]').firstElementChild.tagName") == "TABLE" != first_tag
    page.locator("[data-visual] [data-mte-spacer]").first.click()
    page.locator("[data-element-panel]").get_by_role("button", name="Usuń").click()
    expect(page.locator("[data-visual] [data-mte-spacer]")).to_have_count(1)
    page.get_by_role("button", name="Cofnij").click()
    expect(page.locator("[data-visual] [data-mte-spacer]")).to_have_count(2)
    page.get_by_role("button", name="Ponów").click()
    expect(page.locator("[data-visual] [data-mte-spacer]")).to_have_count(1)


def test_paragraph_margins_padding_line_height_indent_reset_and_undo(fte):
    page = fte.open_editor(template_id(fte, "Potwierdzenie przyjęcia"))
    start_text(page, " Drugie zdanie.")
    page.get_by_label("Interlinia akapitu").select_option("1.8")
    assert re.search(r"<p style=\"line-height: ?1\.8;?\">", html_value(page)), html_value(page)
    page.get_by_role("button", name="Właściwości").click()
    panel = page.locator("[data-element-panel]")
    expect(panel.get_by_text("Akapit", exact=True)).to_be_visible()
    # Akapit: bez marginesu wewnętrznego (Outlook go nie respektuje) i bez obramowania.
    expect(panel.get_by_role("group", name="Odstępy wewnętrzne")).to_have_count(0)
    expect(panel.get_by_role("group", name="Obramowanie")).to_have_count(0)
    margin = panel.get_by_role("group", name="Odstępy zewnętrzne")
    margin.get_by_label("Odstępy zewnętrzne: Góra").fill("24")
    for side in ("Prawo", "Dół", "Lewo"):
        expect(margin.get_by_label(f"Odstępy zewnętrzne: {side}")).to_have_value("24")
    assert "margin: 24px" in html_value(page)
    margin.get_by_role("button", name="Połącz wartości").click()
    margin.get_by_label("Odstępy zewnętrzne: Dół").fill("8")
    expect(margin.get_by_label("Odstępy zewnętrzne: Góra")).to_have_value("24")
    assert "margin: 24px 24px 8px" in html_value(page)
    panel.get_by_label("Wcięcie akapitu").fill("16")
    assert "text-indent: 16px" in html_value(page)
    fte.current()
    styled = fte.frame().locator("p[style*='text-indent:16px']")
    expect(styled).to_have_count(1)
    assert "margin:24px 24px 8px" in styled.get_attribute("style")
    page.get_by_role("button", name="Cofnij").click()
    assert "text-indent" not in html_value(page)
    page.get_by_role("button", name="Ponów").click()
    assert "text-indent: 16px" in html_value(page)
    page.locator("[data-visual] p").first.click()
    page.get_by_role("button", name="Właściwości").click()
    page.get_by_role("button", name="Przywróć domyślne").click()
    assert re.search(r"<p>Dziękujemy\. Drugie zdanie\.</p>", html_value(page)), html_value(page)


@pytest.mark.parametrize("focus_moves", [False, True])
def test_line_height_applies_before_the_late_selection_event(fte, focus_moves):
    page = fte.open_editor(template_id(fte, "Potwierdzenie przyjęcia"))
    with late_selectionchange(page):
        start_text(page, " Drugie zdanie.")
        if focus_moves:
            page.get_by_label("Interlinia akapitu").focus()
        page.get_by_label("Interlinia akapitu").select_option("1.8")
        assert re.search(r"<p style=\"line-height: ?1\.8;?\">", html_value(page)), html_value(page)
    expect(page.get_by_label("Interlinia akapitu")).to_have_value("1.8")
    page.get_by_role("button", name="Cofnij").click()
    assert "line-height" not in html_value(page) and "Drugie zdanie." in html_value(page)


def test_enter_creates_paragraph_and_shift_enter_line_break(fte):
    page = fte.open_editor()
    visual = page.locator("[data-visual]")
    visual.click()
    page.keyboard.type("Wiersz A")
    page.keyboard.press("Shift+Enter")
    page.keyboard.type("Wiersz B")
    page.keyboard.press("Enter")
    page.keyboard.type("Akapit C")
    html = html_value(page)
    assert re.search(r"<p>Wiersz A<br>Wiersz B</p>\s*<p>Akapit C</p>", html), html
    # Przycisk paska wstawia podział wiersza w tym samym akapicie.
    page.get_by_role("button", name="Podział wiersza").click()
    page.keyboard.type("D")
    assert re.search(r"<p>Akapit C<br>D</p>", html_value(page)), html_value(page)


def test_section_and_spacing_survive_save_reopen_and_mode_switch(fte):
    page = fte.open_editor()
    page.get_by_label("Nazwa szablonu").fill("Układ z odstępami")
    page.get_by_label("Temat wiadomości").fill("Odstępy")
    start_text(page, "Wstęp.")
    page.get_by_role("button", name="Sekcja treści").click()
    page.locator("[data-visual] td p").first.click()
    page.get_by_role("button", name="Właściwości").click()
    panel = page.locator("[data-element-panel]")
    expect(panel.get_by_text("Akapit", exact=True)).to_be_visible()
    panel.get_by_role("button", name="Zaznacz element nadrzędny: Sekcja treści").click()
    expect(panel.get_by_text("Sekcja treści", exact=True)).to_be_visible()
    panel.get_by_role("group", name="Odstępy wewnętrzne").get_by_label("Odstępy wewnętrzne: Góra").fill("32")
    page.locator("[data-spacer-menu] summary").click()
    page.get_by_role("button", name="16 px", exact=True).click()
    before = html_value(page)
    assert re.search(r"padding: ?32px", before) and re.search(r"height: ?16px", before)
    # Przełączenie HTML → wizualny → HTML nie zmienia treści.
    page.get_by_role("tab", name="Kod HTML").click()
    page.get_by_role("tab", name="Edytor wizualny").click()
    expect(page.locator("[data-visual] [data-mte-spacer]")).to_have_count(1)
    assert html_value(page) == before
    page.get_by_role("button", name="Zapisz szablon").click()
    page.wait_for_load_state("networkidle")
    with fte.db() as db:
        saved = db.query(MailTemplate).filter_by(name="Układ z odstępami").one()
        stored, saved_id = saved.html_body, saved.id
    assert re.search(r"padding: ?32px", stored) and re.search(r"height: ?16px", stored)
    assert 'role="presentation"' in stored and "data-mte" not in stored and "contenteditable" not in stored
    load(page, f"{fte.list_url}/{saved_id}/edit")
    page.wait_for_selector(".mte.is-ready")
    expect(page.locator("[data-visual] [data-mte-spacer]")).to_have_attribute("data-mte-height", "Odstęp 16 px")
    page.locator("[data-visual] td p").first.click()
    page.get_by_role("button", name="Właściwości").click()
    page.get_by_role("button", name="Zaznacz element nadrzędny: Sekcja treści").click()
    expect(page.locator("[data-element-panel]").get_by_label("Odstępy wewnętrzne: Góra")).to_have_value("32")


def test_density_modes_change_spacing_and_persist(fte):
    page = fte.open_editor(template_id(fte, "Potwierdzenie przyjęcia"))
    gap = lambda: page.evaluate("() => getComputedStyle(document.querySelector('[data-workspace]')).columnGap")  # noqa: E731
    standard = gap()
    page.locator("[data-more-actions] summary").click()
    page.get_by_label("Gęstość widoku").select_option("compact")
    expect(page.locator("html")).to_have_attribute("data-density", "compact")
    compact = gap()
    page.get_by_label("Gęstość widoku").select_option("comfortable")
    comfortable = gap()
    assert float(compact[:-2]) < float(standard[:-2]) <= float(comfortable[:-2])
    # Gęstość nie zmienia wiadomości: podgląd zostaje ten sam.
    expect(page.locator("[data-more-actions]")).to_have_attribute("open", "")  # wybór gęstości nie zamyka menu
    load(page, page.url)
    page.wait_for_selector(".mte.is-ready")
    expect(page.locator("html")).to_have_attribute("data-density", "comfortable")
    expect(page.get_by_label("Gęstość widoku")).to_have_value("comfortable")
    load(page, fte.list_url)
    expect(page.get_by_label("Gęstość widoku")).to_have_value("comfortable")
    page.get_by_label("Gęstość widoku").select_option("standard")


@pytest.mark.parametrize("width", [375, 768, 1024, 1440, 1920])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_spacing_layout_responsive_names_and_contrast(fte, width, theme):
    fte.page.set_viewport_size({"width": width, "height": 900})
    page = fte.open_editor(template_id(fte, "Potwierdzenie przyjęcia"), theme=theme)
    assert no_horizontal_scroll(page)
    more = page.locator("[data-toolbar-more]")
    spacing = page.locator("[data-spacing-tools]")
    secondary = page.get_by_role("group", name="Wyrównanie")
    expect(spacing).to_be_visible()  # odstępy są narzędziem podstawowym, zawsze na pasku
    if more.is_visible():
        expect(secondary).to_be_hidden()
        more.click()
        expect(more).to_have_attribute("aria-expanded", "true")
    expect(secondary).to_be_visible()
    assert no_horizontal_scroll(page)
    page.locator("[data-spacer-menu] summary").click()
    page.get_by_role("button", name="24 px", exact=True).click()
    page.locator("[data-visual] [data-mte-spacer]").click()
    page.get_by_role("button", name="Właściwości").click()
    expect(page.locator("[data-element-panel]").get_by_label("Wysokość odstępu w pikselach")).to_have_value("24")
    assert no_horizontal_scroll(page)
    ratios = dict(page.evaluate(CONTRAST_JS, [".mte-tool", ".mte-tool--text", ".mail-density label", ".mte-prop-group legend", ".mte-prop span"]))
    assert {selector: ratio for selector, ratio in ratios.items() if ratio is not None and ratio < 4.5} == {}
    unnamed = page.evaluate("""() => [...document.querySelectorAll('.mte button, .mte input:not([type=hidden]), .mte select, .mte summary')]
        .filter((node) => node.offsetParent !== null)
        .filter((node) => !(node.getAttribute('aria-label') || node.title || node.labels?.[0]?.textContent.trim() || node.textContent.trim()))
        .map((node) => node.outerHTML.slice(0, 120))""")
    assert unnamed == []
    assert page.evaluate("() => { const ids = [...document.querySelectorAll('[id]')].map((node) => node.id); return ids.filter((id, i) => ids.indexOf(id) !== i); }") == []
