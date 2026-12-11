from __future__ import annotations

from sqlalchemy import select
from werkzeug.security import generate_password_hash

from models import Form, FormSubmission, User


def test_submission_csv_menu_keyboard_selection_and_themes(chromium_browser, live_server, e2e_environment):
    with e2e_environment.session_factory() as db:
        form = db.execute(select(Form).where(Form.slug == "participant-e2e")).scalar_one()
        db.add(User(
            email="csv-admin@example.invalid", password_hash=generate_password_hash("csv-secret"),
            role="super_admin", is_active=True, is_blocked=False,
        ))
        db.add_all([
            FormSubmission(submission_id=f"CSV-E2E-{index}", form_slug=form.slug,
                           process_status="FORM_SUBMITTED")
            for index in range(3)
        ])
        db.commit()
        form_id = form.id

    context = chromium_browser.new_context(accept_downloads=True, viewport={"width": 390, "height": 800})
    page = context.new_page()
    try:
        page.goto(f"{live_server}/admin/")
        page.locator('[name="email"]').fill("csv-admin@example.invalid")
        page.locator('[name="password"]').fill("csv-secret")
        page.locator('button[type="submit"]').click()
        page.goto(f"{live_server}/admin/forms/{form_id}/submissions?per_page=1")
        toggle = page.get_by_role("button", name="Eksportuj CSV")
        selected = page.locator("[data-export-selected-button]")
        assert selected.is_disabled()
        toggle.click()
        assert page.get_by_role("menuitem", name="Wszystko").evaluate("element => document.activeElement === element")
        page.keyboard.press("Escape")
        assert toggle.evaluate("element => document.activeElement === element")
        selected_id = page.locator(".submission-check").first.input_value()
        page.locator(".submission-check").first.check()
        toggle.scroll_into_view_if_needed()
        page.wait_for_timeout(150)
        toggle.click()
        assert selected.inner_text() == "Zaznaczone (1)"
        assert selected.is_enabled()
        assert page.locator("#submission-export-menu").is_visible()
        page.keyboard.press("ArrowDown")
        assert selected.evaluate("element => document.activeElement === element"), page.evaluate("({active: document.activeElement?.tagName, hidden: document.querySelector('#submission-export-menu').hidden, expanded: document.querySelector('[aria-controls=submission-export-menu]').getAttribute('aria-expanded')})")
        with page.expect_download() as download_info:
            page.keyboard.press("Enter")
        selected_csv = download_info.value.path().read_bytes().decode("utf-8-sig")
        assert selected_id in selected_csv
        assert sum(f"CSV-E2E-{index}" in selected_csv for index in range(3)) == 1

        for width in (320, 390):
            page.set_viewport_size({"width": width, "height": 800})
            for expected_pressed in ("true", "false"):
                page.locator("[data-theme-toggle]").click()
                assert page.locator("[data-theme-toggle]").get_attribute("aria-pressed") == expected_pressed
                toggle.click()
                menu_box = page.locator("#submission-export-menu").bounding_box()
                assert menu_box is not None
                assert menu_box["x"] >= 0
                assert menu_box["x"] + menu_box["width"] <= width + 1
                page.keyboard.press("Escape")
        toggle.click()
        with page.expect_download() as download_info:
            page.get_by_role("menuitem", name="Wszystko").click()
        all_csv = download_info.value.path().read_bytes().decode("utf-8-sig")
        assert all(f"CSV-E2E-{index}" in all_csv for index in range(3))
    finally:
        context.close()
