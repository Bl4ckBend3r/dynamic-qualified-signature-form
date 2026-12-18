import json
from pathlib import Path

import pytest

playwright_api = pytest.importorskip("playwright.sync_api")

from tests.test_admin_panel import admin_app  # noqa: E402,F401 - fixture used by name


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _serve_project_page(page, html):
    def serve(route):
        path = route.request.url.split("builder.test", 1)[-1].split("?", 1)[0]
        if path == "/":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)
            return
        asset = PROJECT_ROOT / path.lstrip("/")
        if asset.is_file() and asset.suffix in {".js", ".css"}:
            content_type = "text/javascript" if asset.suffix == ".js" else "text/css"
            route.fulfill(
                status=200,
                content_type=f"{content_type}; charset=utf-8",
                body=asset.read_text(encoding="utf-8"),
            )
            return
        route.fulfill(status=404, body="not found")

    page.route("**/*", serve)
    page.goto("http://builder.test/")


def test_static_text_builder_preview_keeps_formatting_and_removes_unsafe_html():
    with playwright_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except playwright_api.Error as exception:
            pytest.skip(f"Brak przeglądarki Playwright: {exception}")
        page = browser.new_page()
        _serve_project_page(page, "<!doctype html><html><body></body></html>")
        page.evaluate("""async () => {
          const {createFieldItem} = await import('/static/js/form_builder/field-item.js');
          document.body.append(createFieldItem({
            _key: 'info', name: 'info', type: 'static_text', label: 'Tekst informacyjny',
            content_html: '<h2>Ważne</h2><p><strong>Opis</strong></p><ul><li>Punkt</li></ul>' +
              '<a href="https://example.org">Link</a><a href="javascript:alert(1)">Zły link</a>' +
              '<div><img src=x onerror="window.__xss=1"></div><svg onload="window.__xss=2"></svg>'
          }, 0, false, {}));
        }""")
        preview = page.locator(".form-builder__static-text-preview")
        assert preview.locator("h2").inner_text() == "Ważne"
        assert preview.locator("strong").inner_text() == "Opis"
        assert preview.locator("li").inner_text() == "Punkt"
        assert preview.locator("a").first.get_attribute("href") == "https://example.org"
        assert preview.locator("a").nth(1).get_attribute("href") is None
        assert preview.locator("img, svg").count() == 0
        assert page.evaluate("window.__xss") is None
        browser.close()


def _live_editor(admin_app, definition):
    """Uruchamia izolowaną aplikację (SQLite z admin_app) z wersją roboczą formularza; zwraca (url, form_id, draft_id)."""
    from copy import deepcopy
    from threading import Thread

    from werkzeug.serving import make_server

    from database import create_session_factory
    from models import Form
    from services.form_version_service import FORM_VERSION_PUBLISHED, FormVersionService
    from tests.test_admin_panel import create_user

    assert admin_app.config["DATABASE_URL"].startswith("sqlite:///")
    create_user(admin_app)
    service = FormVersionService()
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        form = Form(slug="browser_builder", name="Browser Builder", title=definition["title"],
                    definition_json=deepcopy(definition), is_active=True, is_public=True)
        db.add(form)
        db.flush()
        service.apply_to_legacy_editor(db, form, deepcopy(definition))
        published = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        draft = service.clone_to_draft(db, form, published, actor_id=None, bump="minor")
        db.commit()
        ids = (form.id, draft.id)
    server = make_server("127.0.0.1", 0, admin_app, threaded=True)
    Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}", ids


def _open_live_editor(page, base, form_id, draft_id):
    page.goto(f"{base}/admin/")
    page.locator('[name="email"]').fill("admin@example.com")
    page.locator('[name="password"]').fill("secret")
    page.locator('button[type="submit"]').click()
    page.wait_for_load_state()
    page.goto(f"{base}/admin/forms/{form_id}/fields?form_version_id={draft_id}")
    page.wait_for_selector("[data-form-builder].is-ready")


_AVAILABLE = [{"step": "submission", "visible": True, "editable": True, "required": False}]
_WORKFLOW = {"initial_step": "submission", "steps": [{"id": "submission"}]}


def test_form_builder_add_edit_resize_drag_preview_delete_and_serialize(admin_app):
    """Ten sam scenariusz co wcześniej, wykonywany na prawdziwej stronie edytora (nowa architektura)."""
    definition = {"title": "Builder", "workflow": _WORKFLOW, "fields": [
        {"name": "imie", "label": "Imię", "type": "text", "required": True, "availability": _AVAILABLE},
    ]}
    server, base, (form_id, draft_id) = _live_editor(admin_app, definition)
    try:
        with playwright_api.sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch(headless=True)
            except playwright_api.Error as exception:
                pytest.skip(f"Brak przeglądarki Playwright: {exception}")
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            errors = []
            page.on("pageerror", lambda exception: errors.append(str(exception)))
            _open_live_editor(page, base, form_id, draft_id)
            assert page.locator("[data-field-key]").count() == 1

            page.locator("[data-add-field=email]").click()
            assert page.locator(".fb-field[data-field-key]").count() == 2
            page.locator("[data-properties-body] [data-property=label]").fill("Adres e-mail")
            page.locator('[data-property-group="layout"] > summary').click()
            page.locator("[data-properties-body] .fb-width", has_text="50%").click()
            selected = page.locator(".fb-field[data-field-key].is-selected")
            assert selected.evaluate("element => element.style.getPropertyValue('--field-span')") == "6"

            first = page.locator(".fb-field[data-field-key]").nth(0)
            second = page.locator(".fb-field[data-field-key]").nth(1)
            first_key = first.get_attribute("data-field-key")
            box = second.bounding_box()
            first.locator(".fb-field__grip").hover()
            page.mouse.down()
            page.mouse.move(box["x"] + box["width"] - 10, box["y"] + box["height"] / 2, steps=8)
            page.mouse.up()
            assert page.locator(".fb-field[data-field-key]").nth(0).get_attribute("data-field-key") != first_key

            page.locator("[data-builder-mode=preview]").click()
            assert page.locator("[data-form-builder]").evaluate("element => element.classList.contains('is-preview')")
            frame = page.frame_locator("[data-preview-frame]")
            frame.locator("[data-builder-preview-notice]").wait_for()
            assert frame.locator("#public-submission-form input[name=email]").is_enabled()
            page.locator("[data-builder-mode=edit]").click()

            page.locator(f'.fb-field[data-field-key="{first_key}"]').click(position={"x": 30, "y": 12})
            page.locator("[data-properties-delete]").click()
            page.locator("[data-admin-confirm-accept]").click()
            assert page.locator(".fb-field[data-field-key]").count() == 1

            state = json.loads(page.locator("[data-builder-state]").input_value())
            assert len(state) == 1
            assert state[0]["name"] == "email"
            assert state[0]["label"] == "Adres e-mail"
            assert state[0]["width"] == "half"
            assert not errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()


def test_form_builder_panels_stay_docked_under_toolbar_and_become_drawers_on_mobile(admin_app):
    """Zastępuje test „panele podążają za zaznaczeniem”: to zachowanie powodowało pusty pas nad paletą
    (zgłoszona wada). Panele są teraz zadokowane pod paskiem narzędzi, a na wąskich ekranach są szufladami."""
    definition = {"title": "Builder", "workflow": _WORKFLOW, "fields": [
        {"name": f"field_{index}", "label": f"Pole {index}", "type": "text", "availability": _AVAILABLE}
        for index in range(1, 9)
    ]}
    server, base, (form_id, draft_id) = _live_editor(admin_app, definition)
    try:
        with playwright_api.sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch(headless=True)
            except playwright_api.Error as exception:
                pytest.skip(f"Brak przeglądarki Playwright: {exception}")
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            errors = []
            page.on("pageerror", lambda exception: errors.append(str(exception)))
            _open_live_editor(page, base, form_id, draft_id)
            assert page.locator("[data-field-key]").count() == 8
            geometry = """() => {
              const r = (s) => document.querySelector(s).getBoundingClientRect();
              return {toolbar: r('.fb-toolbar'), workspace: r('.form-builder__workspace'), palette: r('[data-field-palette]'),
                      left: r('#fb-left-panel'), properties: r('[data-properties-panel]'), scrollY: window.scrollY};
            }"""
            before = page.evaluate(geometry)
            page.locator(".fb-field[data-field-key]").last.evaluate("element => element.click()")
            page.wait_for_timeout(50)
            desktop = page.evaluate(geometry)
            assert abs(desktop["workspace"]["top"] - desktop["toolbar"]["bottom"]) <= 2
            for panel_name in ("left", "properties"):
                panel = desktop[panel_name]
                assert panel["top"] >= desktop["workspace"]["top"] - 1
                assert panel["bottom"] <= desktop["workspace"]["bottom"] + 1
                assert panel["top"] == before[panel_name]["top"]
            # Paleta zaczyna się tuż pod nagłówkiem panelu – bez pustej przestrzeni nad listą.
            assert desktop["palette"]["top"] - desktop["left"]["top"] <= 60
            assert desktop["scrollY"] == before["scrollY"]

            page.set_viewport_size({"width": 700, "height": 900})
            page.wait_for_timeout(300)
            mobile = page.evaluate("""() => ({
              left: getComputedStyle(document.querySelector('#fb-left-panel')).visibility,
              properties: getComputedStyle(document.querySelector('[data-properties-panel]')).visibility,
              overflow: document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1,
            })""")
            assert mobile == {"left": "hidden", "properties": "visible" if "is-properties-open" in page.locator("[data-form-builder]").get_attribute("class") else "hidden", "overflow": True}
            page.locator('[data-toggle-panel="left"]').click()
            page.locator("#fb-left-panel").wait_for(state="visible")
            page.keyboard.press("Escape")
            page.wait_for_function("() => !document.querySelector('[data-form-builder]').classList.contains('is-library-open')")
            assert page.evaluate("() => document.activeElement.matches('[data-toggle-panel=left]')")
            assert not errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()



def test_public_conditional_fields_match_backend_and_toggle_required(app, client):
    from form_loader import normalize_form_definition, validate_submission

    fields = [
        {"type": "radio", "name": "answer", "label": "Odpowiedź", "required": True,
         "options": [{"value": "Tak", "label": "Tak"}, {"value": "Nie", "label": "Nie"}]},
        {"type": "checkbox", "name": "choices", "label": "Kompetencje", "required": False,
         "multiple": True, "options": [{"value": "inne", "label": "Inne"}]},
        {"type": "text", "name": "other_detail", "label": "Szczegóły", "required": False,
         "visible_if": {"field": "choices", "operator": "contains", "value": "inne"},
         "required_if": {"field": "choices", "operator": "contains", "value": "inne"}},
    ]
    conditions = {
        "equals": "Tak", "not_equals": "Tak", "in": ["Tak"],
        "not_in": ["Nie"], "is_empty": None, "is_not_empty": None,
    }
    for operator, value in conditions.items():
        fields.append({"type": "text", "name": operator, "label": operator, "required": True,
                       "visible_if": {"field": "answer", "operator": operator, "value": value}})
    fields.append({"type": "text", "name": "conditional_required", "label": "Warunkowo wymagane",
                   "required": False,
                   "required_if": {"field": "answer", "operator": "equals", "value": "Tak"}})
    definition = normalize_form_definition({"title": "Warunki", "fields": fields})
    app.testing_storage.form_definition = definition
    html = client.get("/form/formularz_zgloszeniowy").get_data(as_text=True)

    with playwright_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except playwright_api.Error as exception:
            pytest.skip(f"Brak przeglądarki Playwright: {exception}")
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda exception: errors.append(str(exception)))
        _serve_project_page(page, html)
        detail = page.locator('input[name="other_detail"]')
        assert not detail.is_visible()
        page.locator('input[name="choices"][value="inne"]').check()
        assert detail.is_visible() and detail.evaluate("element => element.required")
        assert "other_detail" in validate_submission(definition, {"answer": "Tak", "choices": ["inne"]})
        page.locator('input[name="choices"][value="inne"]').uncheck()
        assert not detail.is_visible()
        initial_errors = validate_submission(definition, {"answer": ""})
        for operator in conditions:
            row = page.locator(f'.form-row[data-field-name="{operator}"]')
            visible = row.evaluate("element => getComputedStyle(element).display !== 'none'")
            assert visible is (operator in initial_errors)
            assert row.locator("input").first.evaluate("element => element.required") is visible
            assert (row.locator("input").first.get_attribute("aria-required") == "true") is visible
        for answer in ("Tak", "Nie"):
            page.locator(f'input[name="answer"][value="{answer}"]').check()
            backend_errors = validate_submission(definition, {"answer": answer})
            for operator in conditions:
                row = page.locator(f'.form-row[data-field-name="{operator}"]')
                visible = row.evaluate("element => getComputedStyle(element).display !== 'none'")
                assert visible is (operator in backend_errors)
                assert row.locator("input").first.evaluate("element => element.required") is visible
                assert (row.locator("input").first.get_attribute("aria-required") == "true") is visible
            conditional = page.locator('input[name="conditional_required"]')
            assert conditional.is_visible()
            assert conditional.evaluate("element => element.required") is (answer == "Tak")
            assert (conditional.get_attribute("aria-required") == "true") is (answer == "Tak")
            assert ("conditional_required" in backend_errors) is (answer == "Tak")
        page.locator('input[name="answer"][value="Tak"]').check()
        page.locator('input[name="equals"]').fill("Wartość publiczna")
        page.locator('input[name="answer"][value="Nie"]').check()
        assert page.locator('input[name="equals"]').input_value() == ""
        assert not errors

        admin_html = html.replace("const preserveConditionalValues = false;", "const preserveConditionalValues = true;")
        assert admin_html != html
        admin_page = browser.new_page()
        _serve_project_page(admin_page, admin_html)
        admin_page.locator('input[name="answer"][value="Tak"]').check()
        admin_page.locator('input[name="equals"]').fill("Zachowaj w edycji")
        admin_page.locator('input[name="answer"][value="Nie"]').check()
        assert admin_page.locator('input[name="equals"]').input_value() == "Zachowaj w edycji"
        browser.close()


def test_builder_condition_picker_uses_option_values():
    html = """<!doctype html><html><body><aside data-properties-panel>
      <h2 data-properties-title></h2><div data-properties-empty></div><div data-properties-body hidden></div>
      </aside>
      <script type=module>
        import {initializePropertiesPanel} from '/static/js/form_builder/properties-panel.js';
        const fields = [{_key:'k1',name:'choice',label:'Wybór',type:'checkbox',multiple:true,options:[{value:'ai',label:'AI'},{value:'inne',label:'Inne szkolenie'}]},
                        {_key:'k2',name:'detail',label:'Szczegóły',type:'text',options:[]}];
        window.saved = null;
        const render = initializePropertiesPanel(document.querySelector('[data-properties-panel]'),
          {fields,types:['text','checkbox'],widths:{full:12},workflowSteps:[]},
          {getFields:()=>fields,update:(change)=>{window.saved=change;Object.assign(fields[1],change);},
           sectionNames:()=>[],dependents:()=>[],optionUsage:()=>[],savedOptionValues:()=>[],announce:()=>{}});
        render(fields[1]);
        document.querySelector('[data-property-group=logic]').open = true;
      </script></body></html>"""
    with playwright_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except playwright_api.Error as exception:
            pytest.skip(f"Brak przeglądarki Playwright: {exception}")
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda exception: errors.append(str(exception)))
        _serve_project_page(page, html)
        page.wait_for_function("document.querySelector('[data-condition=visible_if] [data-condition-part=field] option[value=choice]')")
        condition = page.locator("[data-condition=visible_if]")
        condition.locator("[data-condition-part=field]").select_option("choice")
        condition.locator("[data-condition-part=operator]").select_option("contains_any")
        picker = condition.locator("[data-condition-option-value]")
        assert picker.evaluate("element => element.multiple")
        assert picker.locator("option").all_text_contents() == ["AI", "Inne szkolenie"]
        picker.select_option(["inne", "ai"])
        assert page.evaluate("window.saved.visible_if") == {"field": "choice", "operator": "contains_any", "value": ["ai", "inne"]}
        assert not errors
        browser.close()
