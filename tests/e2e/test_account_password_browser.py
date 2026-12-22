"""Zakładka „Zmień hasło” w przeglądarce: rzeczywiste logowanie, wpisywanie, klawiatura, sesje, motywy (Playwright)."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from tests.e2e.test_form_builder_editor_browser import CONTRAST_JS, no_horizontal_scroll, server  # noqa: F401
from tests.test_admin_panel import admin_app, create_user  # noqa: F401 - fixture used by name

OLD = "stare-haslo-123"
NEW = "nowe-bezpieczne-haslo-2026"
EMAIL = "redaktor@example.com"


def sign_in(page, base, email=EMAIL, password=OLD, *, theme="light"):
    page.add_init_script(f"try {{ window.localStorage.setItem('ui-theme', '{theme}'); }} catch (error) {{}}")
    page.goto(f"{base}/admin/")
    page.locator('[name="email"]').fill(email)
    page.locator('[name="password"]').fill(password)
    page.locator('button[type="submit"]').click()
    page.wait_for_load_state()


FIELDS = {"Aktualne hasło": "current_password", "Nowe hasło": "new_password", "Powtórz nowe hasło": "new_password_confirm"}


def field_of(page, name):
    return page.locator(f"#account-{name}")


def open_tab(page):
    page.get_by_role("navigation", name="Menu administracyjne").get_by_role("link", name="Zmień hasło").click()
    expect(page.get_by_role("heading", name="Zmień hasło", level=1)).to_be_visible()


@pytest.fixture()
def editor_user(admin_app):  # noqa: F811
    create_user(admin_app, email=EMAIL, password=OLD, role="form_manager")


def test_full_change_signs_out_other_sessions_and_swaps_passwords(server, editor_user, participant_page, chromium_browser):  # noqa: F811
    page = participant_page
    other_context = chromium_browser.new_context()
    other = other_context.new_page()
    try:
        sign_in(other, server)
        assert other.goto(f"{server}/admin/dashboard").status == 200

        sign_in(page, server)
        open_tab(page)
        expect(page.get_by_role("link", name="Zmień hasło")).to_have_attribute("aria-current", "page")
        field_of(page, "current_password").fill(OLD)
        field_of(page, "new_password").fill(NEW)
        field_of(page, "new_password_confirm").fill(NEW)
        for requirement in ("length", "different", "match"):
            expect(page.locator(f'[data-requirement="{requirement}"]')).to_have_attribute("data-state", "met")
        page.get_by_role("button", name="Zmień hasło").click()
        expect(page.get_by_text("Hasło zostało pomyślnie zmienione.")).to_be_visible()
        assert page.goto(f"{server}/admin/dashboard").status == 200  # bieżąca sesja trwa

        other.goto(f"{server}/admin/dashboard")
        expect(other.locator('[name="email"]')).to_be_visible()  # druga sesja została wylogowana

        page.get_by_role("button", name="Wyloguj").click()
        sign_in(page, server, password=OLD)
        expect(page.get_by_text("Nieprawidlowy login lub haslo.")).to_be_visible()
        sign_in(page, server, password=NEW)
        expect(page.get_by_role("link", name="Zmień hasło")).to_be_visible()
    finally:
        other_context.close()


def test_show_hide_toggles_work_with_mouse_and_keyboard(server, editor_user, participant_page):  # noqa: F811
    page = participant_page
    sign_in(page, server)
    open_tab(page)
    for label in ("Aktualne hasło", "Nowe hasło", "Powtórz nowe hasło"):
        field = page.locator(f"#account-{FIELDS[label]}")
        expect(field).to_have_accessible_name(label)
        toggle = page.get_by_role("button", name=f"Pokaż hasło: {label}")
        field.fill("tajne-haslo-1234")
        expect(field).to_have_attribute("type", "password")
        toggle.click()
        expect(field).to_have_attribute("type", "text")
        hide = page.get_by_role("button", name=f"Ukryj hasło: {label}")
        expect(hide).to_have_attribute("aria-pressed", "true")
        hide.click()
        expect(field).to_have_attribute("type", "password")

    # Klawiatura: Tab z pola przechodzi do przełącznika, Spacja i Enter go przełączają.
    field_of(page, "current_password").focus()
    page.keyboard.press("Tab")
    expect(page.get_by_role("button", name="Pokaż hasło: Aktualne hasło")).to_be_focused()
    page.keyboard.press("Space")
    expect(field_of(page, "current_password")).to_have_attribute("type", "text")
    page.keyboard.press("Enter")
    expect(field_of(page, "current_password")).to_have_attribute("type", "password")
    page.keyboard.press("Tab")
    expect(field_of(page, "new_password")).to_be_focused()


def test_validation_messages_appear_next_to_fields(server, editor_user, participant_page):  # noqa: F811
    page = participant_page
    sign_in(page, server)
    open_tab(page)
    # Podpowiedź w przeglądarce: niezgodne hasła, bez wysyłania formularza.
    field_of(page, "current_password").fill(OLD)
    field_of(page, "new_password").fill(NEW)
    field_of(page, "new_password_confirm").fill(NEW + "x")
    expect(page.locator('[data-requirement="match"]')).to_have_attribute("data-state", "unmet")
    page.get_by_role("button", name="Zmień hasło").click()
    confirm = field_of(page, "new_password_confirm")
    expect(page.locator("#account-new_password_confirm-error")).to_have_text("Podane hasła nie są identyczne.")
    expect(confirm).to_have_attribute("aria-invalid", "true")
    expect(confirm).to_be_focused()
    assert page.url.endswith("/admin/account/password")

    # Odpowiedź serwera: błędne aktualne hasło, komunikat przy polu i fokus na nim.
    confirm.fill(NEW)
    field_of(page, "current_password").fill("zupelnie-zle-haslo")
    page.get_by_role("button", name="Zmień hasło").click()
    expect(page.locator("#account-current_password-error")).to_have_text("Aktualne hasło jest nieprawidłowe.")
    expect(field_of(page, "current_password")).to_be_focused()
    expect(field_of(page, "current_password")).to_have_value("")  # hasła nie są odsyłane w odpowiedzi

    # Za krótkie hasło: wskaźnik i komunikat.
    field_of(page, "current_password").fill(OLD)
    field_of(page, "new_password").fill("krotkie")
    expect(page.locator('[data-requirement="length"]')).to_have_attribute("data-state", "unmet")
    field_of(page, "new_password_confirm").fill("krotkie")
    page.get_by_role("button", name="Zmień hasło").click()
    expect(page.locator("#account-new_password-error")).to_contain_text("Nowe hasło nie spełnia wymagań bezpieczeństwa.")


def test_submit_is_blocked_while_the_request_is_running(server, editor_user, participant_page):  # noqa: F811
    page = participant_page
    sign_in(page, server)
    open_tab(page)
    field_of(page, "current_password").fill(OLD)
    field_of(page, "new_password").fill(NEW)
    field_of(page, "new_password_confirm").fill(NEW)
    # Nasłuch na dokumencie działa po obsłudze formularza: zapisuje, czy strona zablokowała wysłanie,
    # i zatrzymuje nawigację, żeby stan „w trakcie” dało się sprawdzić.
    page.evaluate("""() => {
        window.__submits = [];
        document.addEventListener('submit', (event) => { window.__submits.push(event.defaultPrevented); event.preventDefault(); });
    }""")
    button = page.locator("[data-account-submit]")
    button.click()
    expect(button).to_be_disabled()
    expect(button).to_have_text("Zmienianie hasła…")
    expect(button).to_have_attribute("aria-busy", "true")
    page.evaluate("() => document.querySelector('[data-account-password]').requestSubmit()")
    assert page.evaluate("() => window.__submits") == [False, True]


def test_cancel_returns_to_dashboard_without_changes(server, editor_user, participant_page):  # noqa: F811
    page = participant_page
    sign_in(page, server)
    open_tab(page)
    field_of(page, "current_password").fill(OLD)
    page.get_by_role("link", name="Anuluj").click()
    page.wait_for_load_state()
    assert page.url.endswith("/admin/dashboard")


def test_super_admin_has_no_duplicate_tab(server, participant_page):  # noqa: F811
    page = participant_page
    sign_in(page, server, email="admin@example.com", password="secret")
    nav = page.get_by_role("navigation", name="Menu administracyjne")
    expect(nav.get_by_role("link", name="Zmień hasło")).to_have_count(0)
    page.goto(f"{server}/admin/users")
    expect(page.get_by_role("link", name="Zmien haslo").first).to_be_visible()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [375, 768, 1024, 1440, 1920])
def test_layout_is_responsive_readable_and_accessible(server, editor_user, participant_page, theme, width):  # noqa: F811
    page = participant_page
    page.set_viewport_size({"width": width, "height": 900})
    sign_in(page, server, theme=theme)
    page.goto(f"{server}/admin/account/password")
    page.get_by_role("button", name="Zmień hasło").click()  # puste pola: komunikaty widoczne w obu motywach
    expect(page.locator("#account-current_password-error")).to_be_visible()
    assert page.evaluate("() => document.documentElement.dataset.theme || ''") in {theme, ""}
    assert no_horizontal_scroll(page)

    field = field_of(page, "new_password").bounding_box()
    toggle = page.get_by_role("button", name="Pokaż hasło: Nowe hasło").bounding_box()
    assert field["width"] <= 448, field  # pola nie rozciągają się na całą szerokość ekranu
    assert toggle["height"] >= 24 and toggle["width"] >= 24  # WCAG 2.2: 2.5.8 rozmiar celu
    assert toggle["x"] + toggle["width"] <= width

    selectors = [
        ".account-field > label",
        ".account-password__intro",
        ".account-requirements__title",
        ".account-requirements__note",
        '[data-requirement="length"]',
        "#account-current_password-error",
        ".account-field__toggle",
    ]
    for selector, ratio in page.evaluate(CONTRAST_JS, selectors):
        assert ratio is not None and ratio >= 4.5, (selector, ratio, theme, width)

    # Gwiazdka pola wymaganego (wspólny skrypt panelu) jest w wierszu etykiety, nie pod nią.
    marker = page.locator('label[for="account-new_password"] .required-marker')
    expect(marker).to_have_count(1)
    assert marker.evaluate("el => getComputedStyle(el).display") == "inline"

    ids = page.evaluate("() => [...document.querySelectorAll('[id]')].map((el) => el.id)")
    assert len(ids) == len(set(ids))
    for name in ("current_password", "new_password", "new_password_confirm"):
        described = page.locator(f"#account-{name}").get_attribute("aria-describedby")
        assert f"account-{name}-error" in described
