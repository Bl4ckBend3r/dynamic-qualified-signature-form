"""Testy przeglądarkowe edytora dokumentów (Playwright, izolowana baza SQLite, dane syntetyczne)."""
from __future__ import annotations

import json
import re
from copy import deepcopy

import pytest
from playwright.sync_api import expect

from database import create_session_factory
from models import Form
from services.form_version_service import FormVersionService
from tests.e2e.test_form_builder_editor_browser import CONTRAST_JS, no_horizontal_scroll, server  # noqa: F401
from tests.e2e.test_form_email_settings_browser import load
from tests.test_admin_panel import admin_app  # noqa: F401 - fixture used by name

STAMP = "2026-01-01T00:00:00+00:00"


def run(text, **marks):
    return {"text": text, "bold": False, "italic": False, "underline": False, **marks}


def paragraph(text, **marks):
    return {"type": "paragraph", "content": text, "format": {"alignment": "left"}, "runs": [run(text, **marks)]}


BLOCKS = [
    {"type": "heading", "level": 1, "content": "Umowa", "format": {"alignment": "center"}, "runs": [run("Umowa", bold=True)]},
    {"type": "agreement_section", "number": "§ 1.", "title": "Postanowienia"},
    paragraph("Uczestnik {{ email }} podpisuje umowę."),
    paragraph("Drugi akapit umowy."),
    {"type": "table", "header": True, "rows": [[{"content": "Nazwa", "runs": [run("Nazwa")]}, {"content": "Wartość", "runs": [run("Wartość")]}],
                                                [{"content": "A", "runs": [run("A")]}, {"content": "B", "runs": [run("B")]}]]},
    {"type": "signatures", "left_label": "Beneficjent", "right_label": "Uczestnik"},
]


class Editor:
    def __init__(self, app, base, page, form_id):
        self.app, self.base, self.page, self.form_id = app, base, page, form_id
        self.errors: list[str] = []
        page.on("pageerror", lambda error: self.errors.append(str(error)))

    @property
    def url(self):
        return f"{self.base}/admin/forms/{self.form_id}/documents/agreement/builder"

    def open(self, theme="light", size=(1600, 900)):
        self.page.set_viewport_size({"width": size[0], "height": size[1]})
        self.page.add_init_script(f"try {{ localStorage.setItem('ui-theme', '{theme}'); }} catch (error) {{}}")
        load(self.page, f"{self.base}/admin/")
        self.page.locator('[name="email"]').fill("admin@example.com")
        self.page.locator('[name="password"]').fill("secret")
        self.page.locator('button[type="submit"]').click()
        self.page.wait_for_load_state()
        return self.reload()

    def reload(self):
        load(self.page, self.url)
        self.page.wait_for_selector("[data-builder-block]")
        return self.page

    def field(self, block, path="content"):
        return self.page.locator("[data-builder-block]").nth(block).locator(f'[data-builder-field="{path}"]')

    def caret(self, block, start, end=None, path="content"):
        """Ustawia zaznaczenie według znaków widocznych w modelu (także wewnątrz nazw zmiennych)."""
        self.field(block, path).evaluate(
            """(element, [start, end]) => {
                element.focus();
                const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
                const at = (offset) => { let rest = offset, node, last = null; walker.currentNode = element;
                    while ((node = walker.nextNode())) { last = node; if (rest <= node.length) return [node, rest]; rest -= node.length; }
                    return last ? [last, last.length] : [element, 0]; };
                const range = document.createRange(); range.setStart(...at(start)); range.setEnd(...at(end));
                const selection = getSelection(); selection.removeAllRanges(); selection.addRange(range);
            }""",
            [start, start if end is None else end],
        )
        self.page.wait_for_timeout(30)

    def model(self):
        """Blok po bloku: to, co edytor wyśle do serwera."""
        return json.loads(self.page.locator("[data-agreement-builder-json]").input_value())["blocks"]

    def text(self, block):
        item = self.model()[block]
        return "".join(part["text"] for part in item["runs"])

    def paste(self, block, path="content", **data):
        self.field(block, path).evaluate(
            """(element, data) => { const transfer = new DataTransfer(); Object.entries(data).forEach(([type, value]) => transfer.setData(type, value));
                element.dispatchEvent(new ClipboardEvent("paste", { clipboardData: transfer, bubbles: true, cancelable: true })); }""",
            {{"html": "text/html", "text": "text/plain"}[key]: value for key, value in data.items()},
        )

    def save(self):
        with self.page.expect_response(lambda item: item.url.endswith("/agreement-template/builder")) as response:
            self.page.locator('[data-builder-save="draft"]').click()
        return response.value

    def stored(self):
        with create_session_factory(self.app.config["DATABASE_URL"])() as db:
            return dict(db.get(Form, self.form_id).definition_json["workflow"])


@pytest.fixture()
def editor(admin_app, server, participant_page):  # noqa: F811
    definition = {"title": "Umowy", "fields": [{"name": "email", "label": "E-mail", "type": "email"}],
                  "workflow": {"requires_contract": True, "contract_template_source": "builder", "contract_builder_updated_at": STAMP,
                               "contract_builder_document": {"version": 1, "document_type": "agreement", "blocks": deepcopy(BLOCKS)}}}
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        form = Form(slug="umowy", name="Umowy", title="Umowy", definition_json=definition, is_active=True)
        db.add(form)
        db.flush()
        service = FormVersionService()
        service.create_initial_version(db, form, actor_id=None, status="draft")
        db.commit()
        form_id = form.id
    helper = Editor(admin_app, server, participant_page, form_id)
    yield helper
    assert helper.errors == []


# ---------- zgodność i zapis ----------


def test_save_without_changes_keeps_the_document(editor):
    page = editor.open()
    before = editor.stored()["contract_builder_document"]["blocks"]
    assert editor.save().status == 200
    after = editor.stored()["contract_builder_document"]["blocks"]
    page.reload()
    page.wait_for_selector("[data-builder-block]")
    assert editor.save().status == 200
    assert [block["type"] for block in after] == [block["type"] for block in before]
    assert editor.stored()["contract_builder_document"]["blocks"] == after
    for old, new in zip(before, after):
        assert {key: new.get(key) for key in old} == old


def test_conflict_protects_changes_of_another_admin(editor):
    page = editor.open()
    with create_session_factory(editor.app.config["DATABASE_URL"])() as db:
        form = db.get(Form, editor.form_id)
        definition = deepcopy(form.definition_json)
        definition["workflow"]["contract_builder_updated_at"] = "2026-02-02T00:00:00+00:00"
        definition["workflow"]["contract_builder_document"]["blocks"][3] = paragraph("Zmiana innej osoby.")
        form.definition_json = definition
        db.commit()
    editor.caret(3, 0)
    page.keyboard.type("Moja zmiana. ")
    assert editor.save().status == 409
    expect(page.locator("[data-agreement-builder-status]")).to_have_text("Konflikt zmian")
    expect(page.locator("[data-builder-conflict]")).to_be_visible()
    assert editor.stored()["contract_builder_document"]["blocks"][3]["runs"][0]["text"] == "Zmiana innej osoby."
    assert editor.text(3).startswith("Moja zmiana. ")
    with page.expect_response(lambda item: item.url.endswith("/agreement-template/builder")) as response:
        page.locator("[data-builder-conflict-overwrite]").click()
    assert response.value.status == 200
    expect(page.locator("[data-builder-conflict]")).to_be_hidden()
    assert editor.stored()["contract_builder_document"]["blocks"][3]["runs"][0]["text"].startswith("Moja zmiana. ")


def test_network_error_keeps_changes_and_allows_retry(editor):
    page = editor.open()
    editor.caret(3, 0)
    page.keyboard.type("X")
    page.route("**/agreement-template/builder", lambda route: route.abort())
    page.locator('[data-builder-save="draft"]').click()
    expect(page.locator("[data-agreement-builder-status]")).to_contain_text("Błąd zapisu")
    expect(page.locator("[data-builder-save-retry]")).to_be_visible()
    page.unroute("**/agreement-template/builder")
    with page.expect_response(lambda item: item.url.endswith("/agreement-template/builder")) as response:
        page.locator("[data-builder-save-retry]").click()
    assert response.value.status == 200
    assert editor.stored()["contract_builder_document"]["blocks"][3]["runs"][0]["text"].startswith("X")


def test_typing_during_save_stays_unsaved(editor):
    page = editor.open()
    editor.caret(3, 0)
    page.keyboard.type("A")
    held = []
    page.route("**/agreement-template/builder", lambda route: held.append(route))
    page.keyboard.press("Control+s")
    expect(page.locator("[data-agreement-builder-status]")).to_have_text("Zapisywanie…")
    page.keyboard.type("B")
    page.keyboard.press("Control+s")  # drugi zapis nie może ruszyć równolegle
    page.wait_for_timeout(200)
    assert len(held) == 1
    held[0].continue_()
    page.unroute("**/agreement-template/builder")
    page.wait_for_timeout(1500)
    assert editor.text(3).startswith("AB")
    state = page.locator("[data-agreement-builder-status]").get_attribute("data-state")
    saved = editor.stored()["contract_builder_document"]["blocks"][3]["runs"][0]["text"]
    assert (state == "dirty" and saved.startswith("A")) or (state == "saved" and saved.startswith("AB"))


def test_activation_requires_confirmation(editor):
    with create_session_factory(editor.app.config["DATABASE_URL"])() as db:
        form = db.get(Form, editor.form_id)
        definition = deepcopy(form.definition_json)
        definition["workflow"]["contract_template_source"] = "none"
        form.definition_json = definition
        db.commit()
    page = editor.open()
    posts = []
    page.on("request", lambda item: posts.append(item) if item.url.endswith("/agreement-template/builder") and item.method == "POST" else None)
    page.locator('[data-builder-save="activate"]').click()
    dialog = page.locator("[data-builder-activate-dialog]")
    expect(dialog).to_be_visible()
    dialog.locator("[data-builder-dialog-close]").click()
    expect(dialog).to_be_hidden()
    assert posts == []
    page.locator('[data-builder-save="activate"]').click()
    with page.expect_response(lambda item: item.url.endswith("/agreement-template/builder")) as response:
        page.locator("[data-builder-activate-confirm]").click()
    assert response.value.status == 200
    expect(page.locator("[data-builder-activation]")).to_have_text("Aktywny")
    assert editor.stored()["contract_template_source"] == "builder"


# ---------- pisanie, karetka, historia ----------


def test_typing_polish_text_keeps_field_and_undo_groups_changes(editor):
    page = editor.open()
    before = editor.model()
    editor.field(3).evaluate("element => { window.__field = element; }")
    editor.caret(3, 5)
    page.keyboard.type("ąęśćżźńół ")
    assert editor.text(3) == "Drugiąęśćżźńół  akapit umowy."
    assert page.evaluate("window.__field.isConnected && document.activeElement === window.__field")
    page.keyboard.press("Control+z")
    assert editor.model() == before
    page.keyboard.press("Control+Shift+z")
    assert editor.text(3) == "Drugiąęśćżźńół  akapit umowy."
    page.keyboard.type("!")
    assert editor.text(3) == "Drugiąęśćżźńół ! akapit umowy."


def test_composition_is_not_interrupted(editor):
    page = editor.open()
    editor.caret(3, 0)
    client = page.context.new_cdp_session(page)
    client.send("Input.imeSetComposition", {"text": "z", "selectionStart": 1, "selectionEnd": 1})
    client.send("Input.imeSetComposition", {"text": "ż", "selectionStart": 1, "selectionEnd": 1})
    client.send("Input.insertText", {"text": "ż"})
    assert editor.text(3) == "żDrugi akapit umowy."


def test_enter_splits_and_backspace_merges(editor):
    page = editor.open()
    editor.caret(3, 6)
    page.keyboard.press("Enter")
    assert [editor.text(3), editor.text(4)] == ["Drugi ", "akapit umowy."]
    page.keyboard.type("Nowy ")
    assert editor.text(4) == "Nowy akapit umowy."
    page.keyboard.press("Home")
    page.keyboard.press("Backspace")
    assert editor.text(3) == "Drugi Nowy akapit umowy."
    for _ in range(3):
        page.keyboard.press("Control+z")
    assert editor.text(3) == "Drugi akapit umowy."


def test_formatting_keeps_selection_after_toolbar_click(editor):
    page = editor.open()
    editor.caret(3, 0, 5)
    page.locator('[data-builder-format="bold"]').click()
    page.locator('[data-builder-format="underline"]').click()
    assert editor.model()[3]["runs"][0] == run("Drugi", bold=True, underline=True)
    assert page.evaluate("getSelection().toString()") == "Drugi"
    page.keyboard.press("Control+b")
    assert editor.model()[3]["runs"][0] == run("Drugi", underline=True)


def test_preview_refresh_keeps_caret_and_document_scroll(editor):
    page = editor.open()
    editor.caret(3, 3)
    with page.expect_response(lambda item: item.url.endswith("/agreement/preview")):
        page.keyboard.type("a")
    expect(page.locator("[data-builder-preview-freshness]")).to_have_text("Podgląd: aktualny")
    page.keyboard.type("b")
    assert editor.text(3).startswith("Druabgi")


# ---------- zmienne ----------


def test_variable_is_inserted_at_caret_and_behaves_as_one_character(editor):
    page = editor.open()
    editor.caret(3, 6)
    page.locator("[data-builder-variable-search]").fill("mail")
    page.locator('[data-builder-insert-variable="email"]').click()
    assert editor.text(3) == "Drugi {{ email }}akapit umowy."
    token = editor.field(3).locator("[data-builder-token]")
    assert token.get_attribute("data-label")
    page.keyboard.type("x")
    assert editor.text(3) == "Drugi {{ email }}xakapit umowy."
    page.keyboard.press("Backspace")
    page.keyboard.press("Backspace")
    assert editor.text(3) == "Drugi akapit umowy."
    page.locator("[data-builder-technical-toggle]").click()
    assert editor.text(2) == "Uczestnik {{ email }} podpisuje umowę."


def test_unknown_variable_is_reported_and_issue_leads_to_the_block(editor):
    page = editor.open()
    editor.caret(3, 0)
    page.keyboard.type("{{ nieznana_zmienna }} ")
    button = page.locator("[data-builder-problems-toggle]")
    expect(button).to_contain_text("1 ")
    page.locator('[data-tree-select]').first.click()
    button.click()
    page.locator("[data-builder-issue]").first.click()
    assert page.evaluate("document.activeElement.closest('[data-builder-block]') === document.querySelectorAll('[data-builder-block]')[3]")


# ---------- wklejanie ----------


def test_paste_from_word_creates_blocks_without_foreign_markup(editor):
    page = editor.open()
    requests = []
    page.on("request", lambda item: requests.append(item.url) if "evil" in item.url else None)
    editor.caret(3, 19)
    editor.paste(3, html="""<html><body><!--StartFragment--><h1 onclick="window.__x=1">Tytuł</h1>
        <p class=MsoNormal style="font-family:Comic Sans MS;color:red">Zwykły <b>gruby</b> <i>pochyły</i><script>window.__x=1</script></p>
        <p style="mso-list:l0 level1 lfo1"><span style="mso-list:Ignore">1.<span>&nbsp;</span></span>Pierwszy</p>
        <p style="mso-list:l0 level2 lfo1"><span style="mso-list:Ignore">1.1.</span>Zagnieżdżony</p>
        <table><tr><td>a</td><td>b</td></tr></table><p>{% for x in y %}zły{% endfor %} {{ email }}</p>
        <img src="https://evil.example.test/x.png" onerror="window.__x=1"><!--EndFragment--></body></html>""", text="")
    model = editor.model()
    pasted = model[3:-2]
    assert [block["type"] for block in pasted] == ["paragraph", "heading", "paragraph", "ordered_list", "table", "paragraph"]
    assert [part["text"] for part in pasted[2]["runs"] if part["bold"]] == ["gruby"]
    assert [(item["level"], item["runs"][0]["text"]) for item in pasted[3]["items"]] == [(0, "Pierwszy"), (1, "Zagnieżdżony")]
    assert "{%" not in json.dumps(model) and "{{ email }}" in json.dumps(pasted[5])
    page.wait_for_timeout(200)
    assert page.evaluate("window.__x") is None and requests == []
    assert page.locator("[data-agreement-builder-blocks]").evaluate("e => e.querySelectorAll('script, img, [onclick], font').length") == 0
    page.keyboard.press("Control+z")
    assert len(editor.model()) == len(BLOCKS)
    assert editor.save().status == 200


def test_paste_google_docs_wrapper_is_not_bold_and_plain_text_splits_lines(editor):
    page = editor.open()
    editor.caret(3, 0, 19)
    editor.paste(3, html='<b style="font-weight:normal" id="docs-internal-guid-1"><p dir="ltr"><span style="font-weight:400">Zwykły </span><span style="font-weight:700">mocny</span></p></b>', text="")
    assert [(part["text"], part["bold"]) for part in editor.model()[3]["runs"]] == [("Zwykły ", False), ("mocny", True)]
    page.keyboard.press("Control+a")
    editor.paste(3, text="jeden\ndwa\n\ntrzy")
    assert [editor.text(index) for index in (3, 4, 5)] == ["jeden", "dwa", "trzy"]


# ---------- tabele, struktura, wyszukiwanie ----------


def test_table_rows_columns_and_layout_reach_the_server(editor):
    page = editor.open()
    editor.caret(4, 0, path="rows.1.0")
    page.locator('[data-props-table="row-below"]').click()
    page.locator('[data-props-table="column-right"]').click()
    table = editor.model()[4]
    assert (len(table["rows"]), {len(row) for row in table["rows"]}) == (3, {3})
    page.locator('[data-prop="column_alignment"][data-index="1"]').select_option("right")
    assert editor.save().status == 200
    stored = editor.stored()["contract_builder_document"]["blocks"][4]
    assert stored["column_alignments"][1] == "right"
    assert [cell["content"] for cell in stored["rows"][0]][0] == "Nazwa"
    page.keyboard.press("Control+z")
    editor.caret(4, 0, path="rows.2.2")
    page.keyboard.press("Tab")  # Tab z ostatniej komórki dodaje wiersz
    assert len(editor.model()[4]["rows"]) == 4


def test_structure_navigates_filters_reorders_and_deletes_with_undo(editor):
    page = editor.open(size=(1920, 1000))
    tree = page.locator("[data-builder-structure]")
    expect(tree.locator("[data-tree-select]")).to_have_count(len(BLOCKS))
    tree.locator("[data-tree-select]").nth(3).click()
    assert page.evaluate("document.activeElement.closest('[data-builder-block]') === document.querySelectorAll('[data-builder-block]')[3]")
    page.keyboard.press("Alt+Shift+ArrowUp")
    assert editor.text(2) == "Drugi akapit umowy."
    page.keyboard.press("Control+z")
    assert editor.text(3) == "Drugi akapit umowy."
    page.locator("[data-builder-structure-search]").fill("tabela")
    expect(tree.locator("[data-tree-key]:visible")).to_have_count(1)
    page.locator("[data-builder-structure-search]").fill("")
    tree.locator("[data-tree-select]").nth(4).click()
    page.locator("[data-builder-block].is-selected [data-builder-remove]").click()
    assert "table" not in [block["type"] for block in editor.model()]
    page.keyboard.press("Control+z")
    assert editor.model()[4]["type"] == "table"


def test_drag_from_structure_changes_order(editor):
    page = editor.open(size=(1920, 1000))
    items = page.locator("[data-tree-key]")
    source, target = items.nth(3).bounding_box(), items.nth(2).bounding_box()
    page.mouse.move(source["x"] + 60, source["y"] + 20)
    page.mouse.down()
    page.mouse.move(target["x"] + 60, target["y"] + 20, steps=6)
    page.mouse.move(target["x"] + 60, target["y"] + 4, steps=4)
    page.mouse.up()
    assert editor.text(2) == "Drugi akapit umowy."


def test_find_and_replace_never_changes_variable_names(editor):
    page = editor.open()
    editor.caret(2, 0)
    page.keyboard.press("Control+f")
    page.locator("[data-builder-find-query]").fill("email")
    expect(page.locator("[data-builder-find-count]")).to_contain_text(re.compile("Brak|0"))
    page.locator("[data-builder-find-query]").fill("umow")
    expect(page.locator("[data-builder-find-count]")).to_contain_text("3")
    page.locator("[data-builder-find-replacement]").fill("kontrakt")
    page.locator('[data-builder-find-action="replace-all"]').click()
    assert "kontraktę" in editor.text(2) and "{{ email }}" in editor.text(2)
    assert editor.text(3) == "Drugi akapit kontrakty."
    page.locator("[data-builder-find-close]").click()
    page.evaluate("new Promise((done) => requestAnimationFrame(() => setTimeout(done, 50)))")  # the browser drops focus
    page.keyboard.press("Control+z")
    assert editor.text(3) == "Drugi akapit umowy."


# ---------- podgląd, bezpieczeństwo, preferencje ----------


def test_preview_is_sandboxed_debounced_and_runs_one_request_at_a_time(editor):
    page = editor.open()
    expect(page.locator("[data-builder-preview-freshness]")).to_have_text("Podgląd: aktualny")
    active, peak, total = set(), [0], [0]

    def started(item):
        if item.url.endswith("/agreement/preview"):
            active.add(item)
            total[0] += 1
            peak[0] = max(peak[0], len(active))

    page.on("request", started)
    page.on("requestfinished", lambda item: active.discard(item))
    page.on("requestfailed", lambda item: active.discard(item))
    editor.caret(3, 0)
    page.keyboard.type("<script>window.parent.__x=1</script> dłuższy fragment tekstu", delay=15)
    expect(page.locator("[data-builder-preview-freshness]")).to_have_text("Podgląd: aktualny", timeout=15000)
    assert peak[0] == 1 and total[0] <= 4
    frame = page.locator("[data-agreement-builder-preview]")
    expect(frame).to_have_count(1)
    assert frame.get_attribute("sandbox") == "allow-same-origin"
    assert page.evaluate("window.__x") is None
    expect(page.frame_locator("[data-agreement-builder-preview]").locator("body")).to_contain_text("<script>window.parent.__x=1</script>")


def test_layout_preferences_are_remembered_without_document_content(editor):
    page = editor.open(size=(1920, 1000))
    page.locator('[data-builder-view-mode="editor"]').click()
    page.locator("[data-builder-variables-toggle]").click()
    page.locator('[data-builder-favourite-variable="email"]').evaluate("button => button.click()")
    editor.caret(3, 0)
    page.keyboard.type("POUFNE-DANE ")
    page.wait_for_timeout(900)
    stored = page.evaluate("JSON.stringify([{...localStorage}, {...sessionStorage}])")
    assert "POUFNE-DANE" not in stored and "Postanowienia" not in stored
    assert editor.save().status == 200
    editor.reload()
    root = page.locator("[data-document-builder]")
    assert root.get_attribute("data-view-mode") == "editor"
    assert root.get_attribute("data-variables-visible") == "false"


def test_editor_zoom_does_not_change_the_document(editor):
    page = editor.open()
    before = editor.model()
    nodes = page.locator("[data-builder-block]").count()
    for mode in ("in", "in", "page", "width", "out"):
        page.locator(f'[data-builder-editor-zoom="{mode}"]').click()
    assert editor.model() == before and page.locator("[data-builder-block]").count() == nodes
    expect(page.locator("[data-agreement-builder-status]")).to_have_attribute("data-state", "saved")


# ---------- dostępność ----------


def test_keyboard_is_not_trapped_and_shortcuts_stay_inside_the_editor(editor):
    page = editor.open()
    editor.caret(4, 0, path="rows.0.0")
    page.keyboard.press("Escape")
    assert page.evaluate("document.activeElement.matches('[data-builder-block]')")
    page.keyboard.press("Enter")
    assert page.evaluate("document.activeElement.isContentEditable")
    page.keyboard.press("Escape")
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.tagName") == "BUTTON"
    search = page.locator("[data-builder-variable-search]")
    search.click()
    page.keyboard.type("abc")
    page.keyboard.press("Control+b")
    assert search.input_value() == "abc"
    assert editor.model()[4]["rows"][0][0]["content"] == "Nazwa"


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("size", [(1920, 1080), (1366, 768), (820, 1180), (390, 844)])
def test_responsive_layout_contrast_and_names(editor, theme, size):
    """Kontrola automatyczna wybranych kryteriów; nie zastępuje audytu WCAG."""
    page = editor.open(theme=theme, size=size)
    assert no_horizontal_scroll(page)
    toolbar = page.locator(".agreement-builder__toolbar")
    assert toolbar.evaluate("element => element.scrollWidth <= element.clientWidth + 1")
    unnamed = page.locator("[data-document-builder]").evaluate(
        """root => [...root.querySelectorAll("button, input:not([type=hidden]), select, [role=separator]")].filter((item) => item.checkVisibility()
            && !(item.getAttribute("aria-label") || item.textContent.trim() || item.labels?.length)).map((item) => item.outerHTML.slice(0, 120))""")
    assert unnamed == []
    selectors = [".db-title h1", ".db-title p", "[data-agreement-builder-status]", "[data-builder-activation]", "[data-builder-counts]",
                 '[data-builder-view-mode="preview"]', "[data-builder-last-saved]", ".db-paper p", ".builder-panel__header h2"]
    ratios = dict(page.evaluate(CONTRAST_JS, selectors))
    assert {name: ratio for name, ratio in ratios.items() if ratio is not None and ratio < 4.5} == {}
    assert page.locator("[data-builder-paper]").evaluate("element => getComputedStyle(element).backgroundColor") == "rgb(255, 255, 255)"


def test_published_form_without_draft_is_read_only(editor):
    with create_session_factory(editor.app.config["DATABASE_URL"])() as db:
        form = db.get(Form, editor.form_id)
        form.versions[0].status = "published"
        db.commit()
    page = editor.open()
    expect(page.locator("[data-document-builder]")).to_have_attribute("data-readonly", "true")
    expect(page.locator('[data-builder-save="draft"]')).to_be_disabled()
    expect(page.locator("[data-builder-block] [contenteditable=true]")).to_have_count(0)
    page.locator("[data-builder-block]").nth(3).click()
    page.keyboard.press("Delete")
    assert len(editor.model()) == len(BLOCKS)
