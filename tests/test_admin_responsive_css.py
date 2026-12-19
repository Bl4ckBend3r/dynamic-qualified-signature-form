from pathlib import Path
import re

from tests.document_builder_assets import document_builder_scripts
import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
ADMIN_CSS = PROJECT_ROOT / "static" / "css" / "admin.css"
STYLE_CSS = PROJECT_ROOT / "static" / "css" / "style.css"
FORM_BUILDER_CSS = PROJECT_ROOT / "static" / "css" / "form_builder.css"
FORM_BUILDER_PROPERTIES_JS = PROJECT_ROOT / "static" / "js" / "form_builder" / "properties-panel.js"
AGREEMENT_BUILDER_JS = PROJECT_ROOT / "static" / "js" / "agreement_builder.js"
AGREEMENT_BUILDER_CSS = PROJECT_ROOT / "static" / "css" / "admin" / "10-agreement-builder.css"
AGREEMENT_BUILDER_TEMPLATE = PROJECT_ROOT / "templates" / "admin" / "forms" / "_agreement_builder.html"
ADMIN_TEMPLATES = PROJECT_ROOT / "templates" / "admin"


def test_admin_css_defines_shared_spacing_scale_and_required_breakpoints():
    css = ADMIN_CSS.read_text(encoding="utf-8")

    for index, value in enumerate((4, 8, 12, 16, 24, 32), start=1):
        assert f"--admin-space-{index}: {value}px;" in css
    for breakpoint in (1024, 768, 480, 360):
        assert f"@media (max-width: {breakpoint}px)" in css


def test_primary_admin_button_uses_the_darker_shared_gold_token():
    css = ADMIN_CSS.read_text(encoding="utf-8")
    primary_rule = css.split(".admin-button {", 1)[1].split("}", 1)[0]

    assert "background: var(--gold-dark);" in primary_rule
    assert "border: 1px solid var(--gold-dark);" in primary_rule
    assert '.admin-button:hover:not(:disabled):not([aria-disabled="true"])' in css
    assert ".admin-button:focus-visible" in css
    assert ".admin-button:disabled" in css


def test_admin_tables_typography_focus_and_tabs_have_accessible_css_contracts():
    css = ADMIN_CSS.read_text(encoding="utf-8")

    assert css.count("letter-spacing: 0.05em;") >= 3
    assert ".admin-table tbody tr:nth-child(even) td" in css
    sticky_header = css.split(".admin-table thead th {", 1)[1].split("}", 1)[0]
    assert "position: sticky;" in sticky_header
    assert "top: 0;" in sticky_header
    assert "z-index: 2;" in sticky_header
    assert "background-color: var(--surface-alt);" in sticky_header
    assert ".admin-form input:focus-visible" in css
    assert "box-shadow: 0 0 0 4px color-mix(in srgb, var(--color-focus) 22%, transparent);" in css
    assert '.admin-form input[aria-invalid="true"]:focus-visible' in css
    tabs = css.split(".admin-form-tabs {", 1)[1].split("}", 1)[0]
    assert "padding-bottom: calc(var(--admin-space-2) + 6px);" in tabs
    assert "scrollbar-color: var(--muted) transparent;" in tabs
    assert ".admin-form-tabs::-webkit-scrollbar" in css
    assert "height: 6px;" in css.split(".admin-form-tabs::-webkit-scrollbar {", 1)[1].split("}", 1)[0]


def test_form_builder_properties_options_and_tools_use_shared_spacing_and_color_tokens():
    css = FORM_BUILDER_CSS.read_text(encoding="utf-8")

    properties = css.split(".form-builder__properties label {", 1)[1].split("}", 1)[0]
    widths = css.split(".form-builder__widths > div {", 1)[1].split("}", 1)[0]
    options = css.split(".form-builder__option-preview {", 1)[1].split("}", 1)[0]
    tools = css.split(".form-builder__field-tools button {", 1)[1].split("}", 1)[0]
    assert "gap: var(--admin-space-2);" in properties
    assert "margin-top: var(--admin-space-4);" in properties
    assert "gap: var(--admin-space-2);" in widths
    assert "align-items: flex-start;" in options
    assert "color: var(--navy);" in tools
    assert ".form-builder__field-tools button:focus-visible" in css
    assert ".form-builder__field-tools button:disabled" in css


def test_form_builder_availability_uses_stage_blocks_with_clickable_checkbox_labels():
    css = FORM_BUILDER_CSS.read_text(encoding="utf-8")
    script = FORM_BUILDER_PROPERTIES_JS.read_text(encoding="utf-8")

    workspace = css.split(".form-builder__workspace {", 1)[1].split("}", 1)[0]
    controls = css.split(".form-builder__availability-controls {", 1)[1].split("}", 1)[0]
    assert "grid-template-columns: 200px minmax(0, 1fr) minmax(340px, 380px);" in workspace
    assert "grid-template-columns: repeat(3, minmax(0, 1fr));" in controls
    assert "form-builder__availability-stage" in script
    assert "form-builder__availability-controls" in script
    assert "form-builder__availability-option" in script
    assert "wrapper.append(checkbox, document.createTextNode(permissionLabel));" in script
    assert 'permissions = [' in script
    for permission, label in (
        ("visible", "Widoczne"),
        ("editable", "Edytowalne"),
        ("required", "Wymagane"),
    ):
        assert f'["{permission}", "{label}"]' in script


def test_form_builder_properties_panel_fits_required_viewports():
    """Nowy układ edytora: pasek narzędzi + [komponenty | obszar roboczy | właściwości] z regulowanymi panelami.
    Powyżej 1100 px panele są kolumnami siatki (z separatorami zmiany szerokości), poniżej – szufladami."""
    playwright_api = pytest.importorskip("playwright.sync_api")
    css = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (STYLE_CSS, ADMIN_CSS, FORM_BUILDER_CSS)
    )
    stage_names = (
        "Wniosek złożony",
        "Oczekuje na decyzję urzędnika",
        "Deklaracja gotowa",
        "Deklaracja oczekuje na podpis",
        "Umowa gotowa do podpisu",
        "Umowa oczekuje na podpis",
        "Zakończone",
        "Archiwizacja dokumentacji sprawy",
    )
    stages = "".join(
        f'<tr><th scope="row">{name}</th>'
        + "".join(f'<td><input type="checkbox" aria-label="{label} – {name}"></td>' for label in ("Widoczne", "Edytowalne", "Wymagane"))
        + "</tr>"
        for name in stage_names
    )
    widths = "".join(
        f'<label class="fb-width"><input type="radio" name="w"><span class="fb-width__bar"><span class="fb-width__fill" style="--fb-width-span:{span}"></span></span><span class="fb-width__text">{label}</span></label>'
        for label, span in (("25%", 3), ("33%", 4), ("50%", 6), ("66%", 8), ("75%", 9), ("100%", 12))
    )
    html = f"""<!doctype html><html><head><style>{css}</style></head><body>
      <main class="admin-main"><div class="admin-container">
        <form class="form-builder fb"><header class="fb-toolbar"><div class="fb-toolbar__group">Pasek</div></header>
        <div class="fb-workspace form-builder__workspace">
          <aside class="fb-panel fb-panel--left form-builder__palette" id="fb-left-panel"><div class="fb-panel__body"><h3>Pola</h3></div></aside>
          <div class="fb-resizer" data-resizer="left" role="separator"></div>
          <main class="fb-stage"><div class="fb-stage__scroll"><div class="fb-stage__frame"><div class="fb-canvas form-builder__canvas">
            <section class="fb-section"><div class="fb-section__grid">
              <div class="fb-field form-builder__field" id="field-full" data-span="12" style="--field-span:12">100%</div>
              <div class="fb-field form-builder__field" id="field-half" data-span="6" style="--field-span:6">50%</div>
              <div class="fb-field form-builder__field" id="field-quarter" data-span="3" style="--field-span:3">25%</div>
            </div></section>
          </div></div></div></main>
          <div class="fb-resizer" data-resizer="right" role="separator"></div>
          <aside class="fb-panel fb-panel--right form-builder__properties" id="fb-properties-panel"><div class="fb-panel__body fb-properties" data-properties-body>
            <details class="fb-group-panel" open><summary class="fb-group-panel__summary">Ogólne</summary><div class="fb-group-panel__body">
              <label class="fb-prop"><span class="fb-prop__label">Etykieta</span><textarea class="fb-input">Długa etykieta pola formularza</textarea></label>
              <label class="fb-prop"><span class="fb-prop__label">Typ</span><select class="fb-input"><option>Tekst</option></select></label>
            </div></details>
            <details class="fb-group-panel" open><summary class="fb-group-panel__summary">Wygląd i układ</summary><div class="fb-group-panel__body">
              <fieldset class="fb-widths"><legend>Szerokość</legend><div class="fb-widths__options">{widths}</div></fieldset>
            </div></details>
            <details class="fb-group-panel" open><summary class="fb-group-panel__summary">Dostępność w etapach</summary><div class="fb-group-panel__body">
              <table class="fb-availability"><thead><tr><th scope="col">Etap</th><th scope="col">Widoczne</th><th scope="col">Edytowalne</th><th scope="col">Wymagane</th></tr></thead>
              <tbody>{stages}</tbody></table>
            </div></details>
          </div></aside>
        </div></form>
      </div></main></body></html>"""

    with playwright_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except playwright_api.Error as exception:
            pytest.skip(f"Brak przeglądarki Playwright: {exception}")
        page = browser.new_page(viewport={"width": 1920, "height": 900})
        page.set_content(html)
        for width in (1920, 1600, 1366, 1280, 1024, 768):
            page.set_viewport_size({"width": width, "height": 900})
            if width <= 1100:
                page.evaluate("document.querySelector('.fb').classList.add('is-properties-open')")
                page.wait_for_timeout(300)
            metrics = page.evaluate("""() => {
              const workspace = document.querySelector('.form-builder__workspace');
              const properties = document.querySelector('.form-builder__properties');
              const availability = document.querySelector('.fb-availability');
              const propertyBounds = properties.getBoundingClientRect();
              const rows = [...availability.querySelectorAll('tbody tr')];
              const overflowedDescendants = [...properties.querySelectorAll('input, select, textarea, button, label, th, td, fieldset, table, div')].filter((element) => {
                const bounds = element.getBoundingClientRect();
                return bounds.right > propertyBounds.right + 1 || bounds.left < propertyBounds.left - 1;
              }).map((element) => `${element.tagName}.${element.className}`);
              return {
                documentFits: document.documentElement.scrollWidth <= window.innerWidth,
                workspaceFits: workspace.scrollWidth <= workspace.clientWidth,
                propertiesWidth: propertyBounds.width,
                propertiesInViewport: propertyBounds.left >= -1 && propertyBounds.right <= window.innerWidth + 1,
                fieldWidths: ['#field-full', '#field-half', '#field-quarter'].map(
                  (selector) => document.querySelector(selector).getBoundingClientRect().width
                ),
                propertiesFit: properties.scrollWidth <= properties.clientWidth,
                availabilityFit: availability.getBoundingClientRect().width <= properties.clientWidth + 1,
                overflowedDescendants,
                rowCount: rows.length,
                everyRowHasThreeCheckboxes: rows.every((row) => row.querySelectorAll('input[type=checkbox]').length === 3),
                workspaceColumns: getComputedStyle(workspace).gridTemplateColumns.split(' ').length,
                propertiesPosition: getComputedStyle(properties).position,
              };
            }""")
            assert metrics["documentFits"] is True, width
            assert metrics["workspaceFits"] is True, width
            assert metrics["propertiesFit"] is True, width
            assert metrics["availabilityFit"] is True, width
            assert metrics["overflowedDescendants"] == [], (width, metrics["overflowedDescendants"])
            assert metrics["rowCount"] == 8
            assert metrics["everyRowHasThreeCheckboxes"] is True
            assert metrics["propertiesInViewport"] is True, width
            assert metrics["fieldWidths"][0] > metrics["fieldWidths"][1] > metrics["fieldWidths"][2], (width, metrics["fieldWidths"])
            if width > 1100:
                # komponenty | separator | obszar roboczy | separator | właściwości
                assert metrics["workspaceColumns"] == 5
                assert 320 <= metrics["propertiesWidth"] <= 640
                assert metrics["propertiesPosition"] != "fixed"
            else:
                assert metrics["workspaceColumns"] == 1
                assert metrics["propertiesPosition"] == "fixed"
                assert 320 <= metrics["propertiesWidth"] <= min(width, 460)
        browser.close()


def test_admin_css_computed_layout_at_required_viewports():
    playwright_api = pytest.importorskip("playwright.sync_api")
    css = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (STYLE_CSS, ADMIN_CSS, FORM_BUILDER_CSS)
    )
    tabs = "".join(f'<button class="admin-form-tab">Zakładka {index}</button>' for index in range(16))
    rows = "".join(
        f"<tr><td>Wiersz {index}</td><td>Długa zawartość tabeli {index}</td></tr>"
        for index in range(1, 21)
    )
    html = f"""<!doctype html><html><head><style>{css}</style></head>
    <body class="admin-body"><main class="admin-container">
      <button class="admin-button" id="primary">Zapisz</button>
      <nav class="admin-form-tabs" id="tabs">{tabs}</nav>
      <form class="admin-form"><input id="regular"><label class="has-error"><input id="invalid" aria-invalid="true"></label></form>
      <div class="admin-table-wrap" id="table-wrap" style="max-height:160px;overflow:auto">
        <table class="admin-table"><thead><tr><th>Nagłówek</th><th>Dane</th></tr></thead><tbody>{rows}</tbody></table>
      </div>
      <div class="form-builder"><div class="form-builder__field is-selected"><div class="form-builder__field-tools"><button id="tool">⋮</button></div>
        <div class="form-builder__option-preview"><span>Bardzo długa wielowierszowa etykieta opcji formularza</span></div></div>
        <label class="form-builder__checkbox" id="builder-check"><input type="checkbox"><span>Długa etykieta checkboxa zawijana do wielu wierszy</span></label>
      </div>
    </main></body></html>"""

    with playwright_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except playwright_api.Error as exception:
            pytest.skip(f"Brak przeglądarki Playwright: {exception}")
        page = browser.new_page(viewport={"width": 1920, "height": 900})
        page.set_content(html)
        for width in (1920, 1366, 1024, 768):
            page.set_viewport_size({"width": width, "height": 900})
            metrics = page.evaluate("""() => {
              const style = (selector) => getComputedStyle(document.querySelector(selector));
              const tabs = document.querySelector('#tabs');
              return {
                bodyFits: document.documentElement.scrollWidth <= window.innerWidth,
                buttonBackground: style('#primary').backgroundColor,
                buttonBorder: style('#primary').borderColor,
                buttonColor: style('#primary').color,
                evenRow: style('.admin-table tbody tr:nth-child(even) td').backgroundColor,
                headerPosition: style('.admin-table thead th').position,
                headerZ: style('.admin-table thead th').zIndex,
                tabsOverflow: tabs.scrollWidth > tabs.clientWidth,
                tabsPaddingBottom: style('#tabs').paddingBottom,
                optionAlignment: style('.form-builder__option-preview').alignItems,
                checkboxAlignment: style('#builder-check').alignItems,
                toolColor: style('#tool').color,
              };
            }""")
            assert metrics["bodyFits"] is True
            assert metrics["buttonBackground"] == "rgb(45, 99, 153)"
            assert metrics["buttonBorder"] == "rgb(45, 99, 153)"
            assert metrics["buttonColor"] == "rgb(255, 255, 255)"
            assert metrics["evenRow"] == "rgb(237, 250, 253)"
            assert metrics["headerPosition"] == "sticky"
            assert metrics["headerZ"] == "2"
            assert metrics["tabsPaddingBottom"] == "14px"
            assert metrics["optionAlignment"] == "flex-start"
            assert metrics["checkboxAlignment"] == "flex-start"
            assert metrics["toolColor"] == "rgb(31, 79, 127)"
            if width == 768:
                assert metrics["tabsOverflow"] is True

        primary = page.locator("#primary")
        page.evaluate("document.activeElement.blur()")
        page.keyboard.press("Tab")
        assert page.evaluate("document.activeElement.id") == "primary"
        focus_style = page.evaluate("""() => {
          const style = getComputedStyle(document.querySelector('#primary'));
          return [style.outlineColor, style.outlineStyle, style.outlineWidth];
        }""")
        assert focus_style == ["rgb(35, 79, 125)", "solid", "3px"]

        for _ in range(20):
            if page.evaluate("document.activeElement.id") == "regular":
                break
            page.keyboard.press("Tab")
        assert page.evaluate("document.activeElement.id") == "regular"
        page.wait_for_timeout(250)
        assert page.evaluate("getComputedStyle(document.querySelector('#regular')).borderColor") == "rgb(54, 116, 181)"
        assert page.evaluate("getComputedStyle(document.querySelector('#regular')).boxShadow") != "none"
        page.keyboard.press("Tab")
        assert page.evaluate("document.activeElement.id") == "invalid"
        page.wait_for_timeout(250)
        assert page.evaluate("getComputedStyle(document.querySelector('#invalid')).borderColor") == "rgb(155, 44, 32)"

        primary.hover()
        assert page.evaluate("getComputedStyle(document.querySelector('#primary')).backgroundColor") == "rgb(36, 81, 127)"
        primary.evaluate("element => { element.disabled = true; }")
        disabled_style = page.evaluate("""() => {
          const style = getComputedStyle(document.querySelector('#primary'));
          return [style.backgroundColor, style.color, style.cursor];
        }""")
        assert disabled_style == ["rgb(237, 250, 253)", "rgb(64, 89, 107)", "not-allowed"]

        table_wrap = page.locator("#table-wrap")
        header = page.locator(".admin-table thead th").first
        header_top = header.bounding_box()["y"]
        table_wrap.evaluate("element => { element.scrollTop = 120; }")
        assert abs(header.bounding_box()["y"] - header_top) <= 1
        browser.close()


def test_admin_forms_actions_tables_and_modals_use_responsive_shared_rules():
    css = ADMIN_CSS.read_text(encoding="utf-8")

    assert ".admin-form label:not(.admin-check)" in css
    assert ".admin-form-actions {" in css
    assert "flex-wrap: wrap;" in css
    assert ".admin-table-wrap {" in css
    assert "overflow-x: auto;" in css
    assert "overscroll-behavior-x: contain;" in css
    assert "max-height: calc(100dvh -" in css
    assert ".admin-modal__body {" in css
    assert "overflow-y: auto;" in css


def test_dashboard_filters_and_submission_details_define_required_responsive_contracts():
    css = ADMIN_CSS.read_text(encoding="utf-8")

    assert "width: min(1520px, calc(100% - 64px));" in css
    assert ".admin-stats-grid--general" in css
    assert ".admin-stats-grid--queues" in css
    assert ".admin-filter-grid--primary" in css
    assert ".admin-data-row" in css
    assert "grid-template-columns: minmax(180px, 34%) minmax(0, 1fr);" in css
    assert "@media (max-width: 620px)" in css
    assert ".admin-consents-card .admin-table--responsive" in css


def test_dashboard_submission_filters_table_and_detail_fit_1366_and_390():
    playwright_api = pytest.importorskip("playwright.sync_api")
    css = "\n".join(path.read_text(encoding="utf-8") for path in (STYLE_CSS, ADMIN_CSS))
    metrics = "".join(
        '<article class="admin-card admin-stat"><span>Metryka</span><strong>128</strong></article>'
        for _ in range(4)
    )
    filters = "".join(
        f'<label><span>{label}</span><input></label>'
        for label in ("Szukaj", "Status", "Stan workflow", "Stan checklisty", "Data od", "Data do")
    )
    html = f"""<!doctype html><html><head><style>{css}</style></head><body class="admin-body">
      <main class="admin-main"><div class="admin-container">
        <div class="admin-stats-grid admin-stats-grid--general">{metrics}</div>
        <form class="admin-card admin-filters admin-submission-filters">
          <div class="admin-filter-grid admin-filter-grid--primary">{filters}</div>
          <div class="admin-filter-actions"><button class="admin-button">Filtruj</button><a class="admin-button-secondary">Wyczyść filtry</a></div>
        </form>
        <div class="admin-card admin-table-wrap" id="submission-table-wrap">
          <table class="admin-table admin-table--submissions admin-table--responsive"><thead><tr>
            <th>ID</th><th>Imię i nazwisko</th><th>Data</th><th>Formularz</th><th>Prowadzący</th><th>Priorytet</th><th>Status</th><th class="actions-column">Akcje</th>
          </tr></thead><tbody><tr><td>a738ab5f…</td><td>Anna Kowalska</td><td>31.08.2026, 13:09</td><td>Wiedza kluczem do sukcesu</td><td>urzad@example.org</td><td>Normalny</td><td><span class="admin-badge">Wniosek zaakceptowany</span></td><td class="actions-column">Akcje</td></tr></tbody></table>
        </div>
        <section class="admin-card admin-detail-card"><h3 class="admin-detail-card__title">Dane kontaktowe</h3><dl class="admin-data-list"><div class="admin-data-row"><dt>Adres e-mail</dt><dd>anna@example.org</dd></div></dl></section>
      </div></main></body></html>"""

    with playwright_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except playwright_api.Error as exception:
            pytest.skip(f"Brak przeglądarki Playwright: {exception}")
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        page.set_content(html)
        desktop = page.evaluate("""() => ({
          bodyFits: document.documentElement.scrollWidth <= innerWidth,
          kpiColumns: getComputedStyle(document.querySelector('.admin-stats-grid')).gridTemplateColumns.split(' ').length,
          filterColumns: getComputedStyle(document.querySelector('.admin-filter-grid')).gridTemplateColumns.split(' ').length,
          tableFits: document.querySelector('#submission-table-wrap').scrollWidth <= document.querySelector('#submission-table-wrap').clientWidth,
          detailColumns: getComputedStyle(document.querySelector('.admin-data-row')).gridTemplateColumns.split(' ').length,
        })""")
        assert desktop == {"bodyFits": True, "kpiColumns": 4, "filterColumns": 6, "tableFits": True, "detailColumns": 2}

        page.set_viewport_size({"width": 390, "height": 844})
        mobile = page.evaluate("""() => ({
          bodyFits: document.documentElement.scrollWidth <= innerWidth,
          kpiColumns: getComputedStyle(document.querySelector('.admin-stats-grid')).gridTemplateColumns.split(' ').length,
          filterColumns: getComputedStyle(document.querySelector('.admin-filter-grid')).gridTemplateColumns.split(' ').length,
          tableScrollsInsideWrapper: document.querySelector('#submission-table-wrap').scrollWidth > document.querySelector('#submission-table-wrap').clientWidth,
          detailColumns: getComputedStyle(document.querySelector('.admin-data-row')).gridTemplateColumns.split(' ').length,
          actionsStacked: getComputedStyle(document.querySelector('.admin-filter-actions')).flexDirection,
        })""")
        assert mobile == {"bodyFits": True, "kpiColumns": 1, "filterColumns": 1, "tableScrollsInsideWrapper": True, "detailColumns": 1, "actionsStacked": "column"}
        browser.close()


def test_mobile_modal_buttons_do_not_inherit_a_tall_flex_basis():
    css = ADMIN_CSS.read_text(encoding="utf-8")
    mobile_rules = css.split("@media (max-width: 480px)", 1)[1]

    assert ".admin-modal__footer > button {" in mobile_rules
    modal_button_rule = mobile_rules.split(
        ".admin-modal__footer > button {", 1
    )[1].split("}", 1)[0]
    assert "flex: 0 0 auto;" in modal_button_rule
    assert "min-height: 44px;" in modal_button_rule


def test_every_admin_table_uses_admin_table_and_scroll_wrapper():
    table_count = 0
    for template_path in ADMIN_TEMPLATES.rglob("*.html"):
        source = template_path.read_text(encoding="utf-8")
        assert '<table class="data-table"' not in source, template_path
        for match in re.finditer(r'<table class="admin-table"', source):
            table_count += 1
            nearby_prefix = source[max(0, match.start() - 240):match.start()]
            assert "admin-table-wrap" in nearby_prefix, template_path

    assert table_count >= 15


def test_static_admin_preview_layout_is_class_based():
    form_edit = (ADMIN_TEMPLATES / "forms" / "edit.html").read_text(encoding="utf-8")
    footer_edit = (ADMIN_TEMPLATES / "mail_footers" / "edit.html").read_text(encoding="utf-8")

    assert 'class="admin-form-header-logo admin-align-' in form_edit
    assert 'class="admin-form-header-logo__image"' in form_edit
    assert "max-width: 180px" not in form_edit
    assert 'class="admin-preview-logo admin-align-' in footer_edit
    assert "style=\"text-align:" not in footer_edit


def test_standalone_agreement_builder_has_bounded_panels_and_a4_viewport():
    css = AGREEMENT_BUILDER_CSS.read_text(encoding="utf-8")
    template = AGREEMENT_BUILDER_TEMPLATE.read_text(encoding="utf-8")

    assert "grid-template-rows: auto auto auto minmax(0, 1fr);" in css
    assert ".agreement-builder--standalone .agreement-builder__workspace" in css
    assert "overflow: hidden;" in css
    assert "scrollbar-gutter: stable;" in css
    assert ".agreement-preview-viewport" in css
    assert "width: max-content;" in css
    assert ".agreement-preview-page" in css
    assert "width: 210mm;" in css
    assert "min-height: 297mm;" in css
    assert 'data-builder-preview-viewport' in template
    assert 'data-builder-preview-canvas' in template
    assert 'data-agreement-builder-preview-page' in template


def test_agreement_builder_uses_one_ui_state_for_modes_panels_and_zoom():
    script = document_builder_scripts()
    template = AGREEMENT_BUILDER_TEMPLATE.read_text(encoding="utf-8")

    assert 'viewMode: "split"' in script
    assert "variablesVisible: true" in script
    assert 'workspaceSizeMode: "balanced"' in script
    assert "previewZoom: 0.8" in script
    assert "fitWidth: false" in script
    assert "function applyBuilderLayout" in script
    assert 'data-builder-view-mode="split"' in template
    assert 'data-builder-view-mode="editor"' in template
    assert 'data-builder-view-mode="preview"' in template
    assert 'data-builder-variables-toggle' in template
    assert 'data-builder-size-mode="editor-wide"' in template
    assert 'data-builder-size-mode="preview-wide"' in template
    assert 'data-builder-view="variables"' not in template
    assert 'data-builder-toggle-variables' not in template


def test_agreement_builder_buttons_use_shared_classes_and_toolbar_groups():
    css = AGREEMENT_BUILDER_CSS.read_text(encoding="utf-8")
    script = document_builder_scripts()
    template = AGREEMENT_BUILDER_TEMPLATE.read_text(encoding="utf-8")

    assert ".builder-button {" in css
    assert ".builder-button--primary" in css
    assert ".builder-button--success" in css
    assert ".builder-button--danger" in css
    assert ".builder-button--icon" in css
    assert '.builder-button[aria-pressed="true"]' in css
    assert "agreement-builder__toolset" in template
    assert not re.search(r"<button\b(?![^>]*\bclass=)[^>]*>", template)
    assert not re.search(r"<button\b(?![^>]*\bclass=)[^>]*>", script)
