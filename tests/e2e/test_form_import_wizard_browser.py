"""Test przeglądarkowy kreatora importu formularza (Playwright, Chromium headless)."""
from __future__ import annotations

from threading import Thread

import pytest
from werkzeug.serving import make_server

from database import create_session_factory
from models import Form, FormVersion
from services.form_import_samples import SAMPLES
from tests.test_admin_panel import admin_app, create_user  # noqa: F401 - fixture used by name

CONTRAST_JS = """
([foreground, background]) => {
  const parse = (value) => value.match(/\\d+(\\.\\d+)?/g).slice(0, 3).map(Number);
  const lum = (rgb) => {
    const c = rgb.map((v) => v / 255).map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
  };
  const [a, b] = [lum(parse(foreground)), lum(parse(background))].sort((x, y) => y - x);
  return (a + 0.05) / (b + 0.05);
}
"""

UNLABELLED_CONTROLS_JS = """
() => Array.from(document.querySelectorAll('[data-import-wizard] input, [data-import-wizard] select, [data-import-wizard] textarea'))
  .filter((el) => el.type !== 'hidden' && el.offsetParent !== null)
  .filter((el) => !(el.labels && el.labels.length) && !el.getAttribute('aria-label') && !el.getAttribute('aria-labelledby'))
  .map((el) => el.name || el.className)
"""


@pytest.fixture()
def wizard_server(admin_app):  # noqa: F811
    create_user(admin_app)
    server = make_server("127.0.0.1", 0, admin_app, threaded=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def login(page, base):
    page.goto(f"{base}/admin/")
    page.locator('[name="email"]').fill("admin@example.com")
    page.locator('[name="password"]').fill("secret")
    page.locator('button[type="submit"]').click()
    page.wait_for_load_state()


def no_horizontal_scroll(page) -> bool:
    return page.evaluate("() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")


def test_import_wizard_full_flow_keyboard_responsive_and_themes(admin_app, wizard_server, participant_page):  # noqa: F811
    page = participant_page
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": 1280, "height": 900})
    login(page, wizard_server)
    assert page.goto(f"{wizard_server}/admin/forms/upload").status == 200
    wizard = page.locator("[data-import-wizard]")
    assert "fiw--enhanced" in wizard.get_attribute("class")
    assert page.evaluate(UNLABELLED_CONTROLS_JS) == []

    # Etap 1: brak pliku -> komunikat powiązany z kontrolką.
    page.get_by_role("button", name="Dalej").click()
    file_error = page.locator("#fiw-form_file-error")
    assert file_error.is_visible() and "Wybierz plik" in file_error.inner_text()

    # Nieobsługiwany format jest odrzucany przed wysłaniem.
    page.set_input_files("[data-file-input]", files=[{"name": "dane.csv", "mimeType": "text/csv", "buffer": b"a,b"}])
    assert "Nieobsługiwany format" in file_error.inner_text()

    filename, mimetype, builder = SAMPLES["html"]
    page.set_input_files("[data-file-input]", files=[{"name": filename, "mimeType": mimetype, "buffer": builder()}])
    assert page.locator("[data-file-name]").inner_text() == filename
    assert page.locator("[data-file-ext]").inner_text() == "HTML"
    page.get_by_role("button", name="Dalej").click()

    # Etap 2: weryfikacja pól, fokus na nagłówku etapu.
    heading = page.locator("#fiw-title-fields")
    heading.wait_for(state="visible")
    assert page.evaluate("() => document.activeElement.id") == "fiw-title-fields"
    assert page.locator('[data-step-button="fields"]').get_attribute("aria-current") == "step"
    rows = page.locator("[data-fields-body] tr[data-row]")
    assert rows.count() >= 8
    assert int(page.locator('[data-stat="fields"]').inner_text()) >= 7
    first_field = page.locator("[data-fields-body] tr[data-row]:not(.is-section)").first
    first_field.locator("[data-row-label]").fill("Imię uczestnika")

    # Dalej bez potwierdzenia weryfikacji jest blokowane.
    page.get_by_role("button", name="Dalej").click()
    assert page.locator("#fiw-fields_verified-error").is_visible()
    page.locator("#fiw-fields_verified").focus()
    page.keyboard.press("Space")
    assert page.locator("#fiw-fields_verified").is_checked()

    # Dodanie i przesunięcie pola.
    page.get_by_role("button", name="Dodaj pole").click()
    added = rows.last
    added.locator("[data-row-label]").fill("Numer legitymacji")
    assert added.locator("[data-row-name]").input_value() == "numer_legitymacji"
    added.get_by_role("button", name="Przesuń wyżej: Numer legitymacji").click()
    assert rows.nth(rows.count() - 2).locator("[data-row-label]").input_value() == "Numer legitymacji"

    page.set_viewport_size({"width": 375, "height": 800})
    assert no_horizontal_scroll(page)
    page.set_viewport_size({"width": 1280, "height": 900})
    page.get_by_role("button", name="Dalej").click()

    # Etap 3: dane podstawowe wypełnione z pliku, slug sprawdzony na serwerze.
    page.locator("#fiw-title-basic").wait_for(state="visible")
    assert page.locator("#fiw-title").input_value() == "Formularz zgłoszeniowy"
    assert page.locator("#fiw-slug").input_value() == "formularz_zgloszeniowy"
    page.locator("[data-slug-status]").filter(has_text="dostępny").wait_for()
    page.locator("#fiw-title").fill("Rekrutacja Łódź 2027")
    assert page.locator("#fiw-slug").input_value() == "rekrutacja_lodz_2027"
    assert page.locator("[data-public-url-preview]").inner_text().endswith("/rekrutacja_lodz_2027")
    page.locator("#fiw-name").fill("Rekrutacja – panel")

    # Powrót zachowuje zmiany w tabeli.
    page.get_by_role("button", name="Wstecz").click()
    assert first_field.locator("[data-row-label]").input_value() == "Imię uczestnika"
    page.get_by_role("button", name="Dalej").click()
    page.get_by_role("button", name="Dalej").click()

    # Etap 4: poczta – ustawienia SMTP tylko w trybie indywidualnym.
    page.locator("#fiw-title-mail").wait_for(state="visible")
    custom = page.locator("[data-mail-custom]")
    assert not custom.is_visible()
    page.get_by_label("Indywidualny serwer SMTP").check()
    assert custom.is_visible()
    page.get_by_role("button", name="Dalej").click()
    assert page.locator("#fiw-form_smtp_host-error").is_visible()
    page.get_by_label("Bez wysyłki").check()
    assert not custom.is_visible()
    page.get_by_role("button", name="Dalej").click()

    # Etap 5: podgląd nagłówka z prawdziwym tytułem i kontrast w obu motywach.
    page.locator("#fiw-title-appearance").wait_for(state="visible")
    previews = page.locator("[data-preview-title]")
    assert previews.first.inner_text() == "Rekrutacja Łódź 2027"
    assert "WCAG AA" in page.locator("[data-contrast]").inner_text()
    for theme in ("light", "dark"):
        label = page.locator(f".fiw-preview--{theme} [data-preview-label]")
        colors = label.evaluate("(el) => [getComputedStyle(el).color, getComputedStyle(el).backgroundColor]")
        assert page.evaluate(CONTRAST_JS, colors) >= 4.5
    page.get_by_role("button", name="Dalej").click()

    # Etap 6: podsumowanie i powrót do dowolnego etapu.
    summary = page.locator("[data-summary]")
    summary.wait_for(state="visible")
    assert "rekrutacja_lodz_2027" in summary.inner_text()
    assert "Wersja robocza" in summary.inner_text()
    page.get_by_role("button", name="Zmień: Tytuł publiczny").click()
    page.locator("#fiw-title-basic").wait_for(state="visible")
    page.locator('[data-step-button="summary"]').click()

    # Motyw ciemny: tekst panelu jest czytelny, brak poziomego przewijania na telefonie.
    page.evaluate("() => document.documentElement.setAttribute('data-theme', 'dark')")
    text_colors = page.locator("#fiw-title-summary").evaluate(
        "(el) => [getComputedStyle(el).color, getComputedStyle(el.closest('.fiw-form')).backgroundColor]"
    )
    assert page.evaluate(CONTRAST_JS, text_colors) >= 4.5
    page.set_viewport_size({"width": 375, "height": 800})
    assert no_horizontal_scroll(page)
    page.evaluate("() => document.documentElement.removeAttribute('data-theme')")
    page.set_viewport_size({"width": 1280, "height": 900})

    # Zapis: podwójne kliknięcie tworzy jeden formularz i przekierowuje do edytora pól.
    submit = page.get_by_role("button", name="Utwórz wersję roboczą")
    submit.dblclick()
    page.wait_for_url("**/fields**")
    assert errors == []

    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        forms = db.query(Form).filter_by(slug="rekrutacja_lodz_2027").all()
        assert len(forms) == 1
        assert forms[0].title == "Rekrutacja Łódź 2027"
        statuses = [version.status for version in db.query(FormVersion).filter_by(form_id=forms[0].id)]
        assert statuses == ["draft"]
        labels = [field.get("label") for field in forms[0].definition_json["fields"]]
        assert "Imię uczestnika" in labels and "Numer legitymacji" in labels
