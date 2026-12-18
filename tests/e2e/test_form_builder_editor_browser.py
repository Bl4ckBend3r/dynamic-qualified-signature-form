"""Testy przeglądarkowe wizualnego edytora pól (Playwright, Chromium headless, izolowana baza SQLite).

Dane wyłącznie syntetyczne; aplikacja działa na `admin_app` (InMemoryStorage, bez SMTP i Nextcloud).
"""
from __future__ import annotations

import time
from copy import deepcopy
from threading import Thread

import pytest
from werkzeug.serving import make_server

from database import create_session_factory
from models import Form, FormVersion
from services.form_version_service import FORM_VERSION_DRAFT, FORM_VERSION_PUBLISHED, FormVersionService
from tests.test_admin_panel import admin_app, create_user  # noqa: F401 - fixture used by name

SECTIONS = ["Dane uczestnika", "Kontakt", "Oświadczenia"]
TYPES = ["text", "email", "tel", "date", "select", "radio", "textarea", "number"]
LONG_LABEL = (
    "Oświadczam, że zapoznałem/zapoznałam się z regulaminem rekrutacji i uczestnictwa w projekcie oraz "
    "akceptuję jego postanowienia, a podane przeze mnie dane są zgodne z prawdą"
)


def build_definition(count: int) -> dict:
    fields = []
    for index in range(count):
        field_type = TYPES[index % len(TYPES)]
        field = {
            "name": f"pole_{index + 1}",
            "label": LONG_LABEL if index == 2 else f"Pole {index + 1}",
            "type": field_type,
            "section": SECTIONS[min(len(SECTIONS) - 1, index * len(SECTIONS) // max(count, 1))],
            "required": index % 3 == 0,
            "width": ["full", "half", "half"][index % 3],
            "availability": [{"step": "submission", "visible": True, "editable": True, "required": index % 3 == 0}],
        }
        if field_type in {"select", "radio"}:
            field["options"] = ["Tak", "Nie"]
        fields.append(field)
    if count > 5:
        fields[5]["visible_if"] = {"field": "pole_5", "operator": "equals", "value": "Tak"}
    # Sekcje w definicji zapisuje się znacznikami {"type": "section"} (format odczytywany przez sync_form_fields).
    with_sections, current = [], None
    for field in fields:
        section = field.pop("section")
        if section != current:
            with_sections.append({"type": "section", "label": section})
            current = section
        with_sections.append(field)
    return {"title": "Formularz testowy edytora", "workflow": {"initial_step": "submission", "steps": [{"id": "submission"}]},
            "fields": with_sections}


def seed(app, count: int) -> tuple[int, int, int]:
    definition = build_definition(count)
    factory = create_session_factory(app.config["DATABASE_URL"])
    service = FormVersionService()
    with factory() as db:
        form = Form(slug=f"editor_{count}", name=f"Edytor {count}", title=definition["title"],
                    definition_json=deepcopy(definition), is_active=True, is_public=True)
        db.add(form)
        db.flush()
        service.apply_to_legacy_editor(db, form, deepcopy(definition))
        published = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        draft = service.clone_to_draft(db, form, published, actor_id=None, bump="minor")
        db.commit()
        return form.id, draft.id, published.id


def version_state(app, form_id) -> dict:
    factory = create_session_factory(app.config["DATABASE_URL"])
    with factory() as db:
        return {
            version.id: (version.status, deepcopy(version.definition_json))
            for version in db.query(FormVersion).filter_by(form_id=form_id).all()
        }


def field_names(definition: dict) -> list[str]:
    return [field["name"] for field in definition.get("fields", []) if field.get("name")]


@pytest.fixture()
def server(admin_app):  # noqa: F811
    assert admin_app.config["DATABASE_URL"].startswith("sqlite:///")
    create_user(admin_app)
    instance = make_server("127.0.0.1", 0, admin_app, threaded=True)
    thread = Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{instance.server_port}"
    finally:
        instance.shutdown()
        thread.join(timeout=5)
        instance.server_close()


def open_editor(page, base, form_id, draft_id, *, theme="light"):
    page.add_init_script(f"try {{ window.localStorage.setItem('ui-theme', '{theme}'); }} catch (error) {{}}")
    page.goto(f"{base}/admin/")
    page.locator('[name="email"]').fill("admin@example.com")
    page.locator('[name="password"]').fill("secret")
    page.locator('button[type="submit"]').click()
    page.wait_for_load_state()
    assert page.goto(f"{base}/admin/forms/{form_id}/fields?form_version_id={draft_id}").status == 200
    page.wait_for_selector("[data-form-builder].is-ready")


def no_horizontal_scroll(page) -> bool:
    return page.evaluate("() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")


def rect(page, selector):
    return page.evaluate(
        "(s) => { const r = document.querySelector(s).getBoundingClientRect(); return {top: r.top, bottom: r.bottom, left: r.left, right: r.right, width: r.width, height: r.height}; }",
        selector,
    )


def test_layout_panels_start_under_toolbar_and_do_not_follow_selection(admin_app, server, participant_page):  # noqa: F811
    page = participant_page
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": 1440, "height": 900})
    form_id, draft_id, _ = seed(admin_app, 24)
    open_editor(page, server, form_id, draft_id)

    toolbar, workspace = rect(page, ".fb-toolbar"), rect(page, ".fb-workspace")
    palette, properties = rect(page, "#fb-left-panel"), rect(page, "#fb-properties-panel")
    # Brak pustego pasa nad panelem komponentów: panele zaczynają się bezpośrednio pod paskiem narzędzi.
    assert abs(workspace["top"] - toolbar["bottom"]) <= 2
    assert abs(palette["top"] - workspace["top"]) <= 1 and abs(properties["top"] - workspace["top"]) <= 1
    assert no_horizontal_scroll(page)

    # Niezależne przewijanie: obszar roboczy i panele mają własne kontenery przewijania.
    for selector in ("[data-canvas-scroll]", "#fb-library", "[data-properties-body]"):
        assert page.locator(selector).evaluate("el => getComputedStyle(el).overflowY") == "auto", selector

    cards = page.locator(".fb-field[data-field-key]")
    assert cards.count() == 24
    cards.nth(20).click(position={"x": 30, "y": 12})
    assert rect(page, "#fb-left-panel")["top"] == palette["top"]
    assert rect(page, "#fb-properties-panel")["top"] == properties["top"]
    assert page.locator(".fb-field.is-selected").count() == 1
    assert page.locator(".fb-field__toolbar").count() == 1
    assert page.locator(".fb-field.is-selected .fb-field__toolbar").count() == 1

    groups = page.locator("[data-properties-body] details[data-property-group]")
    assert groups.count() >= 4
    assert groups.first.evaluate("el => el.open")
    assert groups.first.locator("summary").inner_text().strip().startswith("Ogólne")
    assert [groups.nth(i).evaluate("el => el.open") for i in range(1, groups.count())] == [False] * (groups.count() - 1)

    # Długa etykieta: wieloliniowe pole edycji, karta bez przepełnienia w poziomie.
    cards.nth(2).click(position={"x": 30, "y": 12})
    label_input = page.locator("[data-properties-body]").get_by_label("Etykieta", exact=True)
    assert label_input.evaluate("el => el.tagName") == "TEXTAREA"
    assert label_input.input_value() == LONG_LABEL
    assert cards.nth(2).evaluate("el => el.scrollWidth <= el.clientWidth + 1")

    # Zakładka Struktura: sekcje i pola, wybór z drzewa synchronizuje zaznaczenie.
    page.get_by_role("tab", name="Struktura").click()
    tree_items = page.locator("[data-structure-tree] .fb-tree__item")
    assert tree_items.count() == 24
    assert page.locator("[data-structure-tree]").inner_text().count("Oświadczenia") >= 1
    tree_items.nth(7).click()
    assert page.locator(".fb-field.is-selected").get_attribute("data-field-key") == tree_items.nth(7).get_attribute("data-tree-key")
    assert not errors


def test_add_edit_width_reorder_undo_redo_and_autosave_to_draft_only(admin_app, server, participant_page):  # noqa: F811
    page = participant_page
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": 1440, "height": 900})
    form_id, draft_id, published_id = seed(admin_app, 6)
    before = version_state(admin_app, form_id)
    open_editor(page, server, form_id, draft_id)
    save_state = page.locator("[data-builder-save-state]")
    assert save_state.get_attribute("data-state") == "saved"

    # Wyszukiwarka komponentów i dodanie kliknięciem.
    page.locator("[data-palette-search]").fill("mail")
    visible = page.locator("[data-field-palette-list] [data-add-field]:visible")
    assert visible.count() == 1
    visible.first.click()
    cards = page.locator(".fb-field[data-field-key]")
    assert cards.count() == 7
    assert save_state.get_attribute("data-state") == "dirty"

    label = page.locator("[data-properties-body]").get_by_label("Etykieta", exact=True)
    label.fill("Adres e-mail kontaktowy")
    selected = page.locator(".fb-field.is-selected")
    assert "Adres e-mail kontaktowy" in selected.inner_text()
    page.locator('[data-property-group="layout"] > summary').click()
    page.locator("[data-properties-body] .fb-width", has_text="50%").click()
    assert selected.get_attribute("data-span") == "6"

    # Ctrl+Z w polu tekstowym nie jest przechwytywane przez edytor (natywne cofanie przeglądarki).
    sizes_before = page.evaluate("() => window.formBuilder.store.historySizes()")
    label.focus()
    page.keyboard.press("Control+z")
    assert page.evaluate("() => window.formBuilder.store.historySizes()")["redo"] == sizes_before["redo"] == 0
    label.fill("Adres e-mail kontaktowy")
    assert "Adres e-mail kontaktowy" in selected.inner_text()

    # Zmiana kolejności klawiaturą na karcie pola.
    key = selected.get_attribute("data-field-key")
    index_before = int(selected.get_attribute("data-field-index"))
    selected.focus()
    page.keyboard.press("Alt+ArrowUp")
    moved = page.locator(f'.fb-field[data-field-key="{key}"]')
    assert int(moved.get_attribute("data-field-index")) == index_before - 1

    # Cofnij / ponów poza polem tekstowym.
    page.locator(".fb-stage__title").click()
    page.keyboard.press("Control+z")
    assert int(page.locator(f'.fb-field[data-field-key="{key}"]').get_attribute("data-field-index")) == index_before
    page.keyboard.press("Control+Shift+z")
    assert int(page.locator(f'.fb-field[data-field-key="{key}"]').get_attribute("data-field-index")) == index_before - 1
    page.locator("[data-undo]").click()
    page.locator("[data-redo]").click()

    # Duplikowanie z paska kontekstowego tworzy unikalną nazwę techniczną.
    page.locator(f'.fb-field[data-field-key="{key}"]').click(position={"x": 30, "y": 12})
    page.locator(".fb-field.is-selected .fb-field__toolbar").get_by_role("button", name="Duplikuj pole").click()
    assert cards.count() == 8
    names = page.evaluate("() => window.formBuilder.store.fields.map((f) => f.name)")
    assert len(names) == len(set(names))
    page.locator(".fb-field.is-selected .fb-field__toolbar").get_by_role("button", name="Usuń pole").click()
    assert cards.count() == 7

    # Autozapis (debounce) zapisuje wyłącznie wersję roboczą.
    page.wait_for_selector('[data-builder-save-state][data-state="saved"]', timeout=15000)
    after = version_state(admin_app, form_id)
    assert after[published_id] == before[published_id]
    assert after[draft_id][0] == FORM_VERSION_DRAFT
    draft_fields = [field for field in after[draft_id][1]["fields"] if field.get("name")]
    added = [field for field in draft_fields if field["label"] == "Adres e-mail kontaktowy"]
    assert len(added) == 1 and added[0]["type"] == "email" and added[0]["width"] == "half"
    assert len(draft_fields) == 7
    assert not errors


def test_save_error_retry_and_version_conflict_states(admin_app, server, participant_page):  # noqa: F811
    page = participant_page
    page.set_viewport_size({"width": 1280, "height": 860})
    form_id, draft_id, _ = seed(admin_app, 4)
    open_editor(page, server, form_id, draft_id)
    save_state = page.locator("[data-builder-save-state]")

    failing = {"on": True}

    def maybe_fail(route):
        if failing["on"] and route.request.method == "POST":
            route.fulfill(status=503, body="Service Unavailable")
        else:
            route.continue_()

    page.route(f"**/admin/forms/{form_id}/fields?*", maybe_fail)
    page.route(f"**/admin/forms/{form_id}/fields", maybe_fail)
    page.locator(".fb-field[data-field-key]").first.click(position={"x": 30, "y": 12})
    page.locator("[data-properties-body]").get_by_label("Etykieta", exact=True).fill("Zmieniona etykieta")
    page.locator("[data-builder-save]").click()
    page.wait_for_selector('[data-builder-save-state][data-state="error"]')
    assert page.locator("[data-save-retry]").is_visible()
    # Ochrona przed utratą niezapisanych zmian.
    assert page.evaluate("() => { const e = new Event('beforeunload', {cancelable: true}); window.dispatchEvent(e); return e.defaultPrevented; }")

    failing["on"] = False
    page.locator("[data-save-retry]").click()
    page.wait_for_selector('[data-builder-save-state][data-state="saved"]')
    assert not page.locator("[data-save-retry]").is_visible()

    # Zmiana w innej karcie -> konflikt wersji, bez nadpisania.
    other = page.context.new_page()
    other.goto(f"{server}/admin/forms/{form_id}/fields?form_version_id={draft_id}")
    other.wait_for_selector("[data-form-builder].is-ready")
    other.locator(".fb-field[data-field-key]").nth(1).click(position={"x": 30, "y": 12})
    other.locator("[data-properties-body]").get_by_label("Etykieta", exact=True).fill("Zmiana z drugiej karty")
    other.locator("[data-builder-save]").click()
    other.wait_for_selector('[data-builder-save-state][data-state="saved"]')
    other.close()

    page.locator("[data-properties-body]").get_by_label("Etykieta", exact=True).fill("Zmiana z pierwszej karty")
    page.locator("[data-builder-save]").click()
    page.wait_for_selector('[data-builder-save-state][data-state="conflict"]')
    assert page.locator("[data-conflict-actions]").is_visible()
    labels = [field.get("label") for field in version_state(admin_app, form_id)[draft_id][1]["fields"] if field.get("name")]
    assert "Zmiana z drugiej karty" in labels and "Zmiana z pierwszej karty" not in labels
    assert save_state.get_attribute("data-state") == "conflict"


def test_device_preview_uses_public_renderer_and_validation_panel_navigates(admin_app, server, participant_page):  # noqa: F811
    page = participant_page
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": 1440, "height": 900})
    form_id, draft_id, _ = seed(admin_app, 8)
    before = version_state(admin_app, form_id)
    open_editor(page, server, form_id, draft_id)

    page.locator(".fb-field[data-field-key]").first.click(position={"x": 30, "y": 12})
    page.locator("[data-properties-body]").get_by_label("Etykieta", exact=True).fill("Etykieta w podglądzie")
    page.locator('[data-builder-mode="preview"]').click()
    frame = page.frame_locator("[data-preview-frame]")
    frame.locator("[data-builder-preview-notice]").wait_for()
    assert "Etykieta w podglądzie" in frame.locator("body").inner_text()
    assert page.locator("[data-preview-frame]").get_attribute("sandbox") == "allow-scripts"
    frame.locator("#public-submission-form [type=submit]").first.click()
    assert frame.locator("[data-builder-preview-result]").inner_text().strip()
    page.locator('[data-device="phone"]').click()
    assert abs(rect(page, "[data-preview-frame]")["width"] - 390) <= 2
    page.locator('[data-builder-mode="edit"]').click()
    assert page.locator("[data-canvas-scroll]").is_visible()

    # Walidacja: błąd lokalny (pusta etykieta opcji) i przejście do pola po kliknięciu komunikatu.
    select_card = page.locator('.fb-field[data-field-type="select"]').first
    select_key = select_card.get_attribute("data-field-key")
    page.evaluate(
        """(key) => {
          const {store} = window.formBuilder;
          store.commit(store.fields.map((f) => f._key === key ? {...f, options: []} : f), {label: 'test'});
        }""",
        select_key,
    )
    page.locator("[data-validate]").click()
    panel = page.locator("[data-validation-panel]")
    panel.wait_for(state="visible")
    issue = panel.locator("button.fb-issue").first
    issue.wait_for()
    issue.click()
    assert page.locator(".fb-field.is-selected").get_attribute("data-field-key") is not None
    assert version_state(admin_app, form_id) == before
    assert not errors


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_mobile_drawers_and_no_horizontal_overflow(admin_app, server, participant_page, theme):  # noqa: F811
    page = participant_page
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": 390, "height": 844})
    form_id, draft_id, _ = seed(admin_app, 10)
    open_editor(page, server, form_id, draft_id, theme=theme)
    assert page.evaluate("() => document.documentElement.dataset.theme") == theme
    assert no_horizontal_scroll(page)
    builder = page.locator("[data-form-builder]")
    assert not page.locator("#fb-properties-panel").is_visible()

    # Na telefonie pola zajmują całą szerokość obszaru roboczego.
    widths = page.evaluate(
        "() => Array.from(document.querySelectorAll('.fb-section__grid > .fb-field')).map((el) => Math.round(el.getBoundingClientRect().width / el.parentElement.getBoundingClientRect().width * 100))"
    )
    assert widths and min(widths) >= 98

    page.locator(".fb-field[data-field-key]").nth(1).locator(".fb-field__label").dblclick()
    assert "is-properties-open" in builder.get_attribute("class")
    page.locator("#fb-properties-panel").wait_for(state="visible")
    assert page.locator("#fb-properties-panel").bounding_box()["x"] >= 0
    page.keyboard.press("Escape")
    page.wait_for_function("() => !document.querySelector('[data-form-builder]').classList.contains('is-properties-open')")
    page.locator('[data-toggle-panel="left"]').click()
    assert "is-library-open" in builder.get_attribute("class")
    page.locator('[data-close-drawer="left"]').click()
    assert "is-library-open" not in builder.get_attribute("class")
    assert no_horizontal_scroll(page)
    assert not errors


def test_toolbar_controls_have_accessible_names_and_keyboard_focus(admin_app, server, participant_page):  # noqa: F811
    page = participant_page
    page.set_viewport_size({"width": 1366, "height": 768})
    form_id, draft_id, _ = seed(admin_app, 5)
    open_editor(page, server, form_id, draft_id)
    unnamed = page.evaluate(
        """() => Array.from(document.querySelectorAll('[data-form-builder] button, [data-form-builder] a, [data-form-builder] input:not([type=hidden]), [data-form-builder] select, [data-form-builder] textarea'))
          .filter((el) => el.offsetParent !== null && !el.closest('[aria-hidden="true"]'))
          .filter((el) => !(el.getAttribute('aria-label') || el.getAttribute('aria-labelledby') || (el.labels && el.labels.length) || el.textContent.trim() || el.title))
          .map((el) => el.outerHTML.slice(0, 120))"""
    )
    assert unnamed == []
    page.locator("[data-builder-save]").focus()
    outline = page.locator("[data-builder-save]").evaluate("el => getComputedStyle(el).outlineStyle")
    page.keyboard.press("Shift+Tab")
    page.keyboard.press("Tab")
    assert page.evaluate("() => document.activeElement.matches('[data-builder-save]')")
    assert outline in {"solid", "auto"}
    separators = page.locator('[role="separator"][data-resizer]')
    assert separators.count() == 2
    left = page.locator('[data-resizer="left"]')
    width_before = rect(page, "#fb-left-panel")["width"]
    left.focus()
    page.keyboard.press("ArrowRight")
    assert rect(page, "#fb-left-panel")["width"] > width_before


@pytest.mark.parametrize("count", [10, 50, 100, 200])
def test_editor_performance_with_many_fields(admin_app, server, participant_page, count):  # noqa: F811
    page = participant_page
    page.set_viewport_size({"width": 1440, "height": 900})
    form_id, draft_id, _ = seed(admin_app, count)
    started = time.perf_counter()
    open_editor(page, server, form_id, draft_id)
    load_seconds = time.perf_counter() - started
    assert page.locator(".fb-field[data-field-key]").count() == count
    timing = page.evaluate(
        """async () => {
          const card = document.querySelectorAll('.fb-field[data-field-key]')[Math.floor(document.querySelectorAll('.fb-field[data-field-key]').length / 2)];
          let t = performance.now();
          card.click();
          await new Promise(requestAnimationFrame);
          const select = performance.now() - t;
          const input = document.querySelector('[data-properties-body] textarea, [data-properties-body] input');
          t = performance.now();
          for (let i = 0; i < 20; i += 1) {
            input.value = 'Etykieta ' + i;
            input.dispatchEvent(new Event('input', {bubbles: true}));
          }
          await new Promise(requestAnimationFrame);
          const typing = (performance.now() - t) / 20;
          return {select, typing};
        }"""
    )
    print(f"PERF fields={count} load={load_seconds:.2f}s select={timing['select']:.1f}ms typing={timing['typing']:.1f}ms/keystroke")
    # Progi celowo z zapasem (różne maszyny CI); wartości zmierzone są drukowane powyżej.
    assert load_seconds < 15
    assert timing["select"] < 1000
    assert timing["typing"] < 150


CONTRAST_JS = """
(selectors) => {
  const parse = (value) => (value.match(/[\\d.]+/g) || []).slice(0, 4).map(Number);
  const lum = ([r, g, b]) => {
    const c = [r, g, b].map((v) => v / 255).map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
  };
  const background = (element) => {
    for (let node = element; node; node = node.parentElement) {
      const rgba = parse(getComputedStyle(node).backgroundColor);
      if (rgba.length === 3 || (rgba.length === 4 && rgba[3] > 0.95)) return rgba.slice(0, 3);
    }
    return [255, 255, 255];
  };
  return selectors.map((selector) => {
    const element = document.querySelector(selector);
    if (!element) return [selector, null];
    const [a, b] = [lum(parse(getComputedStyle(element).color)), lum(background(element))].sort((x, y) => y - x);
    return [selector, Math.round(((a + 0.05) / (b + 0.05)) * 100) / 100];
  });
}
"""


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_secondary_text_meets_wcag_aa_contrast(admin_app, server, participant_page, theme):  # noqa: F811
    """Kontrola automatyczna kontrastu wybranych tekstów pomocniczych (nie zastępuje audytu WCAG)."""
    page = participant_page
    page.set_viewport_size({"width": 1440, "height": 900})
    form_id, draft_id, _ = seed(admin_app, 8)
    open_editor(page, server, form_id, draft_id, theme=theme)
    page.locator(".fb-field[data-field-key]").first.click(position={"x": 30, "y": 12})
    selectors = [
        "[data-save-label]", ".fb-palette__description", ".fb-panel__hint", ".fb-field__type",
        ".fb-section__count", ".fb-prop__hint", ".fb-prop__label", ".fb-tabs [role=tab][aria-selected=false]",
        ".fb-palette__group-title", ".fb-stage__count",
    ]
    ratios = dict(page.evaluate(CONTRAST_JS, selectors))
    missing = [selector for selector, ratio in ratios.items() if ratio is None]
    assert missing == []
    assert {selector: ratio for selector, ratio in ratios.items() if ratio < 4.5} == {}
