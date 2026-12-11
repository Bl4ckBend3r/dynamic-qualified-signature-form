from __future__ import annotations

from copy import deepcopy

from werkzeug.security import generate_password_hash

from models import Form, Logo, User
from services.admin_form_service import sync_form_fields
from services.form_version_service import FORM_VERSION_PUBLISHED


def _logo_metrics(page, selector):
    return page.locator(selector).evaluate("""image => ({
        width: image.getBoundingClientRect().width,
        height: image.getBoundingClientRect().height,
        parentWidth: image.parentElement.getBoundingClientRect().width,
        naturalWidth: image.naturalWidth,
        naturalHeight: image.naturalHeight,
        cssHeight: getComputedStyle(image).height,
        cssObjectFit: getComputedStyle(image).objectFit,
    })""")


def _assert_fitted_logo(page, selector, limit):
    metrics = _logo_metrics(page, selector)
    assert (metrics["naturalWidth"], metrics["naturalHeight"]) == (1200, 400)
    assert metrics["width"] <= min(limit, metrics["parentWidth"]) + 1
    assert abs(metrics["width"] / metrics["height"] - 3) < 0.02
    assert metrics["cssObjectFit"] == "contain"
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    return metrics


def test_form_logo_size_is_responsive_and_admin_preview_matches(
    chromium_browser, live_server, e2e_environment, tmp_path,
):
    svg = tmp_path / "wide-logo.svg"
    svg.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="400" viewBox="0 0 1200 400"><rect width="1200" height="400" fill="#3674b5"/></svg>', encoding="utf-8")
    definition = deepcopy(e2e_environment.form_definition)
    definition["logo_width_px"] = 1100
    with e2e_environment.session_factory() as db:
        logo = Logo(name="Wide", filename=svg.name, storage_path=str(svg),
                    mime_type="image/svg+xml", active=True)
        user = User(email="logo-size-admin@example.invalid",
                    password_hash=generate_password_hash("logo-secret"), role="super_admin",
                    is_active=True, is_blocked=False)
        db.add_all([logo, user])
        db.flush()
        form = Form(slug="logo-responsive", name="Logo responsive", title=definition["title"],
                    definition_json=definition, logo_id=logo.id, is_active=True, is_public=True)
        db.add(form)
        db.flush()
        sync_form_fields(db, form, definition)
        service = e2e_environment.app.extensions["services"].form_version_service
        published = service.create_initial_version(db, form, actor_id=user.id,
                                                   status=FORM_VERSION_PUBLISHED)
        service.clone_to_draft(db, form, published, actor_id=user.id)
        db.commit()
        form_id = form.id

    context = chromium_browser.new_context()
    page = context.new_page()
    try:
        page.goto(f"{live_server}/form/logo-responsive")
        page.locator(".form-logo").wait_for()
        page.locator(".form-logo").evaluate("image => image.decode()")
        for width in (320, 390, 768, 1024, 1920):
            page.set_viewport_size({"width": width, "height": 900})
            _assert_fitted_logo(page, ".form-logo", 1100)
        assert _logo_metrics(page, ".form-logo")["width"] > 1000

        page.goto(f"{live_server}/admin/")
        page.locator('[name="email"]').fill("logo-size-admin@example.invalid")
        page.locator('[name="password"]').fill("logo-secret")
        page.locator('button[type="submit"]').click()
        response = page.goto(f"{live_server}/admin/forms/{form_id}/edit?tab=appearance")
        assert response.status == 200
        preview = "[data-form-header-preview] .form-logo"
        assert page.locator('[name="logo_width_px"]').input_value() == "1100"
        page.locator(preview).evaluate("image => image.decode()")
        for width in (320, 390, 768, 1024, 1920):
            page.set_viewport_size({"width": width, "height": 900})
            _assert_fitted_logo(page, preview, 1100)
        page.locator('[name="logo_width_px"]').fill("600")
        assert _assert_fitted_logo(page, preview, 600)["width"] > 500
        page.locator("[data-logo-width-range]").evaluate(
            "input => { input.value = '900'; input.dispatchEvent(new Event('input', {bubbles: true})); }")
        assert page.locator('[name="logo_width_px"]').input_value() == "900"
        assert _assert_fitted_logo(page, preview, 900)["width"] > 800
        page.locator("[data-logo-width-reset]").click()
        assert page.locator('[name="logo_width_px"]').input_value() == ""
        assert not page.locator(preview).evaluate(
            "image => image.classList.contains('form-logo--custom')")
        assert _assert_fitted_logo(page, preview, 1200)["height"] <= 84.5
    finally:
        context.close()
