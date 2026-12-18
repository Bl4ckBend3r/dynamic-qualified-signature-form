from __future__ import annotations

from copy import deepcopy

from werkzeug.security import generate_password_hash

from models import Form, FormVersion, User
from services.admin_form_service import sync_form_fields


LONG_LABEL = "Długa odpowiedź dotycząca udziału w szkoleniu i dostępności w wybranym terminie " * 2


def _add_layout_fields(environment, *, builder=False, conditions=False):
    with environment.session_factory() as db:
        form = db.query(Form).filter_by(slug="participant-e2e").one()
        published = db.query(FormVersion).filter_by(form_id=form.id, status="published").one()
        definition = deepcopy(published.definition_json)
        definition["fields"].extend([
            {"type": "radio", "name": "termin", "label": "Termin", "width": "half", "required": True,
             "options": [{"value": "a", "label": LONG_LABEL}, {"value": "b", "label": "Druga opcja"},
                         {"value": "c", "label": "Trzecia opcja"}, {"value": "d", "label": "Czwarta opcja"},
                         {"value": "e", "label": "Piąta opcja"}]},
            {"type": "checkbox", "name": "zgody", "label": "Zgody", "width": "full", "multiple": True,
             "options": [{"value": "a", "label": LONG_LABEL}, {"value": "b", "label": "Druga opcja"}]},
            {"type": "text", "name": "uwagi", "label": "Uwagi", "width": "half",
             "visible_if": {"field": "termin", "operator": "equals", "value": "b"}},
        ])
        if conditions:
            definition["fields"].extend([
                {"type": "radio", "name": "powod", "label": "Powód", "width": "half",
                 "options": [{"value": "x", "label": "Powód X"}, {"value": "y", "label": "Powód Y"}],
                 "visible_if": {"field": "termin", "operator": "equals", "value": "a"}},
                {"type": "text", "name": "uwaga_a", "label": "Uwaga A", "width": "half",
                 "visible_if": {"field": "termin", "operator": "equals", "value": "a"}},
                {"type": "text", "name": "uwaga_a_2", "label": "Druga uwaga A", "width": "full",
                 "visible_if": {"field": "termin", "operator": "equals", "value": "a"}},
                {"type": "text", "name": "uwaga_gleboka", "label": "Uwaga głęboka", "width": "half",
                 "visible_if": {"field": "powod", "operator": "equals", "value": "x"}},
                {"type": "text", "name": "zgoda_a", "label": "Zgoda A", "width": "half",
                 "visible_if": {"field": "zgody", "operator": "contains", "value": "a"}},
                {"type": "text", "name": "zgoda_b", "label": "Zgoda B", "width": "full",
                 "visible_if": {"field": "zgody", "operator": "contains", "value": "b"}},
                {"type": "text", "name": "zgoda_dowolna", "label": "Dowolna zgoda", "width": "half", "required": False,
                 "visible_if": {"field": "zgody", "operator": "contains_any", "value": ["a", "b"]}},
                {"type": "text", "name": "zgoda_obie", "label": "Obie zgody", "width": "half", "required": False,
                 "visible_if": {"field": "zgody", "operator": "contains_all", "value": ["a", "b"]}},
            ])
        published.definition_json = definition
        form.definition_json = definition
        sync_form_fields(db, form, definition)
        if builder:
            user = User(email="layout-admin@example.invalid", password_hash=generate_password_hash("layout-secret"),
                        role="super_admin", is_active=True, is_blocked=False)
            db.add(user)
            db.flush()
            environment.app.extensions["services"].form_version_service.clone_to_draft(
                db, form, published, actor_id=user.id
            )
        form_id = form.id
        db.commit()
    return form_id


def _assert_option_layout(page, selector, expected_count=2):
    result = page.locator(selector).evaluate("""list => {
        const labels = [...list.querySelectorAll(':scope > label')];
        return labels.map(label => {
            const input = label.querySelector('input');
            const text = label.querySelector('span');
            const row = label.getBoundingClientRect();
            const control = input.getBoundingClientRect();
            const copy = text.getBoundingClientRect();
            return {rowTop: row.top, rowBottom: row.bottom, controlLeft: control.left,
                    textLeft: copy.left, textTop: copy.top, textHeight: copy.height,
                    lineHeight: parseFloat(getComputedStyle(text).lineHeight),
                    columns: getComputedStyle(label).gridTemplateColumns};
        });
    }""")
    assert len(result) == expected_count
    assert all(current["rowTop"] >= previous["rowBottom"] for previous, current in zip(result, result[1:]))
    assert result[0]["controlLeft"] < result[0]["textLeft"]
    assert result[0]["textHeight"] > result[0]["lineHeight"]
    assert len(result[0]["columns"].split()) == 2


def test_public_form_options_widths_conditions_and_themes(chromium_browser, live_server, e2e_environment):
    _add_layout_fields(e2e_environment)
    context = chromium_browser.new_context()
    page = context.new_page()
    try:
        page.goto(f"{live_server}/form/participant-e2e")
        for theme in ("light", "dark"):
            page.evaluate("theme => document.documentElement.setAttribute('data-theme', theme)", theme)
            for width in (1200, 390):
                page.set_viewport_size({"width": width, "height": 900})
                _assert_option_layout(page, '[data-field-name="termin"] .option-list', 5)
                _assert_option_layout(page, '[data-field-name="zgody"] .option-list')
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                half = page.locator('.form-row[data-field-name="termin"] > .option-list > label').first.bounding_box()["width"]
                full = page.locator('.form-row[data-field-name="zgody"]').bounding_box()["width"]
                assert (half < full) if width == 1200 else abs(half - full) < 2
        conditional = page.locator('.form-row[data-field-name="uwagi"]')
        assert conditional.is_hidden()
        page.locator('input[name="termin"][value="b"]').check()
        assert conditional.is_visible()
    finally:
        context.close()


def test_public_conditional_fields_follow_options_and_clear_hidden_answers(
    chromium_browser, live_server, e2e_environment
):
    _add_layout_fields(e2e_environment, conditions=True)
    context = chromium_browser.new_context()
    page = context.new_page()
    try:
        page.goto(f"{live_server}/form/participant-e2e")
        def parent_option(field_name):
            return page.locator(f'.form-row[data-field-name="{field_name}"]').evaluate(
                "row => { let previous = row.previousElementSibling; "
                "while (previous && !previous.matches('label')) previous = previous.previousElementSibling; "
                "return previous?.querySelector(':scope > input')?.value; }"
            )

        page.locator('input[name="termin"][value="a"]').check()
        assert parent_option("powod") == "a"
        assert parent_option("uwaga_a") == "a"
        assert parent_option("uwaga_a_2") == "a"
        for theme in ("light", "dark"):
            page.evaluate("theme => document.documentElement.setAttribute('data-theme', theme)", theme)
            for width in (1200, 390):
                page.set_viewport_size({"width": width, "height": 900})
                half = page.locator('.form-row[data-field-name="uwaga_a"]').bounding_box()["width"]
                full = page.locator('.form-row[data-field-name="uwaga_a_2"]').bounding_box()["width"]
                assert (half < full) if width == 1200 else abs(half - full) < 2
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.locator('input[name="powod"][value="x"]').check()
        assert parent_option("uwaga_gleboka") == "x"
        page.locator('input[name="uwaga_gleboka"]').fill("Zapis do usunięcia")
        page.locator('input[name="termin"][value="b"]').check()
        assert page.locator('.form-row[data-field-name="powod"]').is_hidden()
        assert page.locator('.form-row[data-field-name="uwaga_gleboka"]').is_hidden()
        assert page.locator('input[name="uwaga_gleboka"]').input_value() == ""
        assert page.locator('.form-row[data-field-name="uwagi"]').is_visible()
        assert parent_option("uwagi") == "b"

        page.locator('input[name="zgody"][value="a"]').check()
        page.locator('input[name="zgody"][value="b"]').check()
        assert parent_option("zgoda_a") == "a"
        assert parent_option("zgoda_b") == "b"
        assert parent_option("zgoda_obie") == "b"
        page.locator('input[name="zgoda_a"]').fill("Do usunięcia")
        page.locator('input[name="zgody"][value="a"]').uncheck()
        assert page.locator('.form-row[data-field-name="zgoda_a"]').is_hidden()
        assert page.locator('input[name="zgoda_a"]').input_value() == ""
        assert page.locator('.form-row[data-field-name="zgoda_b"]').is_visible()
        assert page.locator('.form-row[data-field-name="zgoda_obie"]').is_hidden()
        assert page.locator('.form-row[data-field-name="zgoda_dowolna"]').is_visible()
        assert parent_option("zgoda_dowolna") == "b"
        assert page.locator('input[name="zgody"][value="b"]').is_checked()
    finally:
        context.close()


def test_public_conditional_answers_survive_review_and_submission(
    chromium_browser, live_server, e2e_environment
):
    _add_layout_fields(e2e_environment, conditions=True)
    context = chromium_browser.new_context()
    page = context.new_page()
    try:
        page.goto(f"{live_server}/form/participant-e2e")
        page.locator('[name="imie"]').fill("Jan")
        page.locator('[name="nazwisko"]').fill("Nowak")
        page.locator('[name="email"]').fill("jan@example.invalid")
        page.locator('input[name="termin"][value="a"]').check()
        page.locator('input[name="powod"][value="x"]').check()
        page.locator('input[name="uwaga_a"]').fill("Pierwsza uwaga")
        page.locator('input[name="uwaga_a_2"]').fill("Druga uwaga")
        page.locator('input[name="uwaga_gleboka"]').fill("Drugi poziom")
        page.locator('input[name="zgody"][value="a"]').check()
        page.locator('input[name="zgody"][value="b"]').check()
        page.locator('input[name="zgoda_b"]').fill("Zgoda B aktywna")
        page.locator('input[name="zgoda_a"]').fill("Zgoda A aktywna")
        assert page.evaluate("[...new FormData(document.querySelector('#public-submission-form')).getAll('zgody')]") == ["a", "b"]
        page.get_by_role("button", name="Sprawdź dane przed wysłaniem").click()
        page.locator("[data-form-review]").wait_for(state="visible")
        page.locator("[data-form-review-back]").click()
        assert page.locator('input[name="uwaga_gleboka"]').input_value() == "Drugi poziom"
        assert page.locator('input[name="zgody"][value="a"]').is_checked()
        assert page.locator('input[name="zgody"][value="b"]').is_checked()
        page.get_by_role("button", name="Sprawdź dane przed wysłaniem").click()
        page.locator("[data-review-confirm]").click()
        public_id = page.get_by_test_id("submission-id").inner_text().strip()
        saved = e2e_environment.submission_snapshot(public_id)["data_json"]
        assert saved["termin"] == "a"
        assert saved["powod"] == "x"
        assert saved["uwaga_gleboka"] == "Drugi poziom"
        assert saved["zgody"] == ["a", "b"]
        assert saved["zgoda_b"] == "Zgoda B aktywna"
    finally:
        context.close()


def test_builder_edit_and_preview_show_every_option_on_its_own_row(
    chromium_browser, live_server, e2e_environment
):
    form_id = _add_layout_fields(e2e_environment, builder=True)
    context = chromium_browser.new_context()
    page = context.new_page()
    try:
        page.goto(f"{live_server}/admin/")
        page.locator('[name="email"]').fill("layout-admin@example.invalid")
        page.locator('[name="password"]').fill("layout-secret")
        page.locator('button[type="submit"]').click()
        page.goto(f"{live_server}/admin/forms/{form_id}/fields")
        page.wait_for_selector("[data-form-builder].is-ready")
        for mode in ("edit", "preview"):
            page.locator(f'[data-builder-mode="{mode}"]').click()
            # Podgląd korzysta z publicznego szablonu formularza w odizolowanej ramce (sandbox).
            scope = page
            if mode == "preview":
                page.frame_locator("[data-preview-frame]").locator("[data-builder-preview-notice]").wait_for()
                scope = page.locator("[data-preview-frame]").element_handle().content_frame()
            radio = '.form-builder__field[data-field-type="radio"]' if mode == "edit" else '.form-row[data-field-name="termin"]'
            checkbox = '.form-builder__field[data-field-type="checkbox"]' if mode == "edit" else '.form-row[data-field-name="zgody"]'
            options = ".form-builder__option-preview" if mode == "edit" else ".option-list"
            for theme in ("light", "dark"):
                page.evaluate("theme => document.documentElement.setAttribute('data-theme', theme)", theme)
                if mode == "preview":
                    scope.evaluate("theme => document.documentElement.setAttribute('data-theme', theme)", theme)
                for width in (1200, 390):
                    page.set_viewport_size({"width": width, "height": 900})
                    option_lists = scope.locator(f"{radio} {options}, {checkbox} {options}")
                    assert option_lists.count() == 2
                    _assert_option_layout(scope, f"{radio} {options}", 5)
                    _assert_option_layout(scope, f"{checkbox} {options}")
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    half = scope.locator(f"{radio} > {options} > label").first.bounding_box()["width"]
                    full = scope.locator(checkbox).bounding_box()["width"]
                    if width == 1200 and mode == "preview":
                        assert half < full
                    if width == 390:
                        available = scope.locator(f"{radio} > {options}").bounding_box()["width"]
                        assert abs(half - available) < 2
    finally:
        context.close()


def test_builder_conditional_fields_follow_options_in_edit_and_preview(
    chromium_browser, live_server, e2e_environment
):
    form_id = _add_layout_fields(e2e_environment, builder=True, conditions=True)
    context = chromium_browser.new_context()
    page = context.new_page()
    try:
        page.goto(f"{live_server}/admin/")
        page.locator('[name="email"]').fill("layout-admin@example.invalid")
        page.locator('[name="password"]').fill("layout-secret")
        page.locator('button[type="submit"]').click()
        page.goto(f"{live_server}/admin/forms/{form_id}/fields")
        page.wait_for_selector("[data-form-builder].is-ready")
        scope = {"current": page, "row": '.form-builder__field[data-field-name="{}"]'}

        def row(name):
            return scope["current"].locator(scope["row"].format(name))

        def parent_option(name):
            return row(name).evaluate(
                "item => { let previous = item.previousElementSibling; "
                "while (previous && !previous.matches('label')) previous = previous.previousElementSibling; "
                "return previous?.querySelector(':scope > input')?.value; }"
            )

        assert parent_option("powod") == "a"
        assert parent_option("uwaga_a") == "a"
        assert parent_option("uwaga_a_2") == "a"
        assert parent_option("uwaga_gleboka") == "x"
        assert parent_option("zgoda_a") == "a"
        assert parent_option("zgoda_b") == "b"
        assert parent_option("zgoda_obie") == "b"

        page.locator('[data-builder-mode="preview"]').click()
        # Podgląd = publiczny szablon formularza w odizolowanej ramce; te same asercje na rzeczywistym rendererze.
        page.frame_locator("[data-preview-frame]").locator("[data-builder-preview-notice]").wait_for()
        scope["current"] = page.locator("[data-preview-frame]").element_handle().content_frame()
        scope["row"] = '.form-row[data-field-name="{}"]'
        assert row("powod").is_hidden()
        row("termin").locator('input[value="a"]').check()
        assert row("powod").is_visible()
        row("powod").locator('input[value="x"]').check()
        assert row("uwaga_gleboka").is_visible()
        row("termin").locator('input[value="b"]').check()
        assert row("powod").is_hidden()
        assert row("uwaga_gleboka").is_hidden()
        assert row("uwagi").is_visible()
        row("zgody").locator('input[value="a"]').check()
        row("zgody").locator('input[value="b"]').check()
        assert row("zgoda_a").is_visible() and row("zgoda_b").is_visible()
        assert row("zgoda_obie").is_visible()
        row("zgody").locator('input[value="a"]').uncheck()
        assert row("zgoda_a").is_hidden()
        assert row("zgoda_b").is_visible()
        assert row("zgoda_obie").is_hidden()
        assert parent_option("zgoda_dowolna") == "b"
        page.locator('[data-builder-mode="edit"]').click()
        scope.update(current=page, row='.form-builder__field[data-field-name="{}"]')
        assert parent_option("zgoda_dowolna") in {"a", "b"}
        page.locator('.form-builder button[type="submit"]').click()
        page.wait_for_load_state("networkidle")
        with e2e_environment.session_factory() as db:
            draft = db.query(FormVersion).filter_by(form_id=form_id, status="draft").one()
            saved = {field["name"]: field for field in draft.definition_json["fields"]}
            assert saved["termin"]["width"] == "half"
            assert saved["uwaga_a_2"]["width"] == "full"
            assert saved["uwaga_gleboka"]["visible_if"] == {"field": "powod", "operator": "equals", "value": "x"}
            assert saved["zgoda_b"]["visible_if"] == {"field": "zgody", "operator": "contains", "value": "b"}
    finally:
        context.close()
