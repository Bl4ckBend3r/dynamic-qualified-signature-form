import json
from pathlib import Path

import pytest

playwright_api = pytest.importorskip("playwright.sync_api")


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


def test_form_builder_add_edit_resize_drag_preview_delete_and_serialize():
    html = """<!doctype html><html><head><style>
      [data-form-canvas] {{ display:grid; grid-template-columns:repeat(12, 1fr); width:800px; gap:8px; }}
      .form-builder__field {{ min-height:80px; grid-column:span var(--field-span, 12); }}
    </style></head><body>
      <form data-form-builder>
        <input data-builder-state>
        <button type=button data-builder-mode=edit>Edytor</button>
        <button type=button data-builder-mode=preview>Podgląd</button>
        <div data-field-palette><button type=button draggable=true data-add-field=email>+ E-mail</button></div>
        <span data-field-count></span><div data-form-canvas></div><div data-builder-empty></div>
        <aside data-properties-panel>
          <div data-properties-empty></div><div data-properties-content>
            <div data-label-setting></div><div data-static-text-setting><textarea data-static-text-content></textarea></div>
            <div data-name-setting></div><div data-type-setting></div><div data-width-setting></div>
            <div data-documents-setting></div><div data-file-settings></div>
            <button type=button data-close-properties>×</button>
            <input data-property=label><input data-property=name><small data-name-help></small>
            <select data-property=type></select><div data-width-options></div>
            <label data-placeholder-setting><input data-property=placeholder></label>
            <input type=checkbox data-property=required>
            <label data-options-setting><textarea data-property=options></textarea></label>
            <input data-property=section><input data-property=document_label>
            <div data-availability-settings></div>
            <label><input type=checkbox data-document-usage=declaration></label>
            <div data-repeatable-group-settings></div>
            <button type=button data-duplicate-field>Duplikuj</button><button type=button data-delete-field>Usuń</button>
          </div>
        </aside>
        <p data-builder-status></p>
      </form>
      <script type=application/json data-builder-initial-state>{initial_state}</script>
      <script type=application/json data-builder-widths>{widths}</script>
      <script type=application/json data-builder-types>{types}</script>
      <script type=module src="/static/js/form_builder/form-builder.js"></script>
    </body></html>""".format(
        initial_state=json.dumps([{"id": 1, "name": "imie", "label": "Imię", "type": "text", "required": True, "width": "full", "width_span": 12, "placeholder": "", "section": "", "document_label": "", "options": []}]),
        widths=json.dumps({"quarter": 3, "third": 4, "half": 6, "two-thirds": 8, "three-quarters": 9, "full": 12}),
        types=json.dumps(["text", "textarea", "email", "tel", "number", "date", "select", "radio", "checkbox", "pesel", "file"]),
    )

    with playwright_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except playwright_api.Error as exception:
            pytest.skip(f"Brak przeglądarki Playwright: {exception}")
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda exception: errors.append(str(exception)))

        _serve_project_page(page, html)
        page.wait_for_function("document.querySelectorAll('[data-field-key]').length === 1")

        page.locator("[data-add-field=email]").click()
        assert page.locator("[data-field-key]").count() == 2
        page.locator('[data-property="label"]').fill("Adres e-mail")
        page.get_by_role("button", name="50%").click()
        selected = page.locator("[data-field-key].is-selected")
        assert selected.evaluate("element => element.style.getPropertyValue('--field-span')") == "6"

        first = page.locator("[data-field-key]").nth(0)
        second = page.locator("[data-field-key]").nth(1)
        first_key = first.get_attribute("data-field-key")
        first.drag_to(second, target_position={"x": 20, "y": 75})
        assert page.locator("[data-field-key]").nth(0).get_attribute("data-field-key") != first_key

        page.locator("[data-builder-mode=preview]").click()
        assert page.locator("[data-form-builder]").evaluate("element => element.classList.contains('is-preview')")
        assert page.locator("[data-preview-control]").first.is_enabled()
        page.locator("[data-builder-mode=edit]").click()
        page.locator("[data-delete-field]").click()
        assert page.locator("[data-field-key]").count() == 1

        state = json.loads(page.locator("[data-builder-state]").input_value())
        assert len(state) == 1
        assert state[0]["name"] == "email"
        assert state[0]["label"] == "Adres e-mail"
        assert state[0]["width"] == "half"
        assert not errors
        browser.close()


def test_form_builder_panels_follow_selection_with_clamping_and_mobile_reset():
    fields = [
        {
            "id": index,
            "name": f"field_{index}",
            "label": f"Pole {index}",
            "type": "text",
            "required": False,
            "width": "full",
            "width_span": 12,
            "options": [],
        }
        for index in range(1, 9)
    ]
    html = f"""<!doctype html><html><head>
      <link rel="stylesheet" href="/static/css/form_builder.css">
      <style>
        body {{ margin: 0; }}
        [data-form-builder] {{ width: 1200px; margin: 20px auto; }}
        .form-builder__workspace {{ height: 620px; }}
        .form-builder__canvas {{ gap: 12px; }}
        .form-builder__field {{ min-height: 62px; }}
        [data-properties-content] {{ min-height: 430px; }}
      </style></head><body>
      <form data-form-builder>
        <input data-builder-state>
        <button type=button data-builder-mode=edit>Edytor</button>
        <button type=button data-builder-mode=preview>Podgląd</button>
        <div class="form-builder__workspace">
          <aside class="form-builder__palette" data-field-palette>
            <button type=button data-add-field=email>E-mail</button>
          </aside>
          <main class="form-builder__canvas-panel">
            <span data-field-count></span><div data-form-canvas class="form-builder__canvas"></div>
            <div data-builder-empty></div>
          </main>
          <aside class="form-builder__properties" data-properties-panel>
            <div data-properties-empty></div><div data-properties-content>
              <div data-label-setting></div><div data-static-text-setting><textarea data-static-text-content></textarea></div>
              <div data-name-setting></div><div data-type-setting></div><div data-width-setting></div>
              <div data-documents-setting></div><div data-file-settings></div>
              <button type=button data-close-properties>×</button>
              <input data-property=label><input data-property=name><small data-name-help></small>
              <select data-property=type></select><div data-width-options></div>
              <label data-placeholder-setting><input data-property=placeholder></label>
              <input type=checkbox data-property=required>
              <label data-options-setting><textarea data-property=options></textarea></label>
              <input data-property=section><input data-property=document_label>
              <div data-availability-settings></div>
              <label><input type=checkbox data-document-usage=declaration></label>
              <div data-repeatable-group-settings></div>
              <button type=button data-duplicate-field>Duplikuj</button>
              <button type=button data-delete-field>Usuń</button>
            </div>
          </aside>
        </div>
        <p data-builder-status></p>
      </form>
      <script type=application/json data-builder-initial-state>{json.dumps(fields)}</script>
      <script type=application/json data-builder-widths>{{"full":12}}</script>
      <script type=application/json data-builder-types>["text","email"]</script>
      <script type=module src="/static/js/form_builder/form-builder.js"></script>
    </body></html>"""

    with playwright_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except playwright_api.Error as exception:
            pytest.skip(f"Brak przeglądarki Playwright: {exception}")
        page = browser.new_page(viewport={"width": 1400, "height": 900})
        errors = []
        page.on("pageerror", lambda exception: errors.append(str(exception)))
        _serve_project_page(page, html)
        page.wait_for_function("document.querySelectorAll('[data-field-key]').length === 8")

        offsets = page.evaluate("""async () => {
          const {clampedPanelOffset} = await import('/static/js/form_builder/panel-positioning.js');
          return [
            clampedPanelOffset({targetTop: 300, workspaceTop: 100, workspaceHeight: 600, panelHeight: 200}),
            clampedPanelOffset({targetTop: 900, workspaceTop: 100, workspaceHeight: 600, panelHeight: 200}),
            clampedPanelOffset({targetTop: 300, workspaceTop: 100, workspaceHeight: 600, panelHeight: 700}),
          ];
        }""")
        assert offsets == [184, 400, 0]

        initial_scroll = page.evaluate("window.scrollY")
        page.locator("[data-field-key]").last.evaluate("element => element.click()")
        page.wait_for_timeout(50)
        desktop = page.evaluate("""() => {
          const workspace = document.querySelector('.form-builder__workspace').getBoundingClientRect();
          const field = document.querySelector('.form-builder__field.is-selected').getBoundingClientRect();
          const palette = document.querySelector('[data-field-palette]').getBoundingClientRect();
          const properties = document.querySelector('[data-properties-panel]').getBoundingClientRect();
          return {workspace, field, palette, properties, scrollY: window.scrollY};
        }""")
        for panel_name in ("palette", "properties"):
            panel = desktop[panel_name]
            assert panel["top"] >= desktop["workspace"]["top"] - 1
            assert panel["bottom"] <= desktop["workspace"]["bottom"] + 1
        assert desktop["palette"]["top"] <= desktop["field"]["top"]
        assert desktop["properties"]["top"] <= desktop["field"]["top"]
        assert desktop["scrollY"] == initial_scroll

        page.set_viewport_size({"width": 700, "height": 900})
        page.wait_for_timeout(50)
        mobile = page.evaluate("""() => ({
          paletteTransform: getComputedStyle(document.querySelector('[data-field-palette]')).transform,
          propertiesTransform: getComputedStyle(document.querySelector('[data-properties-panel]')).transform,
          scrollY: window.scrollY,
        })""")
        assert mobile == {
            "paletteTransform": "none",
            "propertiesTransform": "none",
            "scrollY": initial_scroll,
        }
        assert not errors
        browser.close()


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
      <div data-properties-empty></div><div data-properties-content>
        <select data-property=type></select><input data-property=name><div data-width-options></div><div data-availability-settings></div>
        <input data-document-usage=declaration type=checkbox><div data-file-settings></div>
        <textarea data-static-text-content></textarea><div data-label-setting></div><div data-static-text-setting></div>
        <div data-name-setting></div><div data-type-setting></div><div data-width-setting></div><div data-documents-setting></div>
        <div data-conditions-setting><div data-condition=visible_if>
          <select data-condition-part=field><option value=''>Wybierz</option></select>
          <select data-condition-part=operator><option value=equals>equals</option><option value=contains>contains</option><option value=contains_any>contains_any</option></select>
          <label data-condition-value-setting><input data-condition-part=value><select data-condition-option-value hidden></select></label>
        </div></div>
        <div data-consent-setting></div><div data-multiple-setting></div><div data-options-setting></div>
        <div data-placeholder-setting></div><div data-repeatable-group-settings></div><small data-name-help></small>
        <button data-delete-field></button><button data-duplicate-field></button><button data-close-properties></button>
      </div></aside>
      <script type=module>
        import {initializePropertiesPanel} from '/static/js/form_builder/properties-panel.js';
        const fields = [{name:'choice',type:'checkbox',multiple:true,options:[{value:'ai',label:'AI'},{value:'inne',label:'Inne szkolenie'}]},
                        {name:'detail',type:'text',options:[]}];
        window.saved = null;
        const render = initializePropertiesPanel(document.querySelector('[data-properties-panel]'),
          {fields,types:['text','checkbox'],widths:{full:12},workflowSteps:[]},
          {getFields:()=>fields,update:(change)=>{window.saved=change;Object.assign(fields[1],change);render(fields[1]);},remove:()=>{},duplicate:()=>{},close:()=>{}});
        render(fields[1]);
      </script></body></html>"""
    with playwright_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except playwright_api.Error as exception:
            pytest.skip(f"Brak przeglądarki Playwright: {exception}")
        page = browser.new_page()
        _serve_project_page(page, html)
        page.wait_for_function("document.querySelector('[data-condition-part=field] option[value=choice]')")
        page.locator("[data-condition-part=field]").select_option("choice")
        page.locator("[data-condition-part=operator]").select_option("contains_any")
        picker = page.locator("[data-condition-option-value]")
        assert picker.evaluate("element => element.multiple")
        assert picker.locator("option").all_text_contents() == ["AI", "Inne szkolenie"]
        picker.select_option(["inne", "ai"])
        assert page.evaluate("window.saved.visible_if") == {"field": "choice", "operator": "contains_any", "value": ["ai", "inne"]}
        browser.close()
