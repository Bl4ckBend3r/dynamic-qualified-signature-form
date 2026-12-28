"""Testy przeglądarkowe formatowania, scalania komórek i pracy na wielu blokach w edytorze dokumentów."""
from __future__ import annotations

from playwright.sync_api import expect

from tests.e2e.test_document_builder_browser import CONTRAST_JS, admin_app, editor, no_horizontal_scroll, paragraph, server  # noqa: F401
from tests.e2e.late_events import late_selectionchange

RANGE = ".agreement-builder-block.is-in-range"


def types(editor):  # noqa: F811
    return [block["type"] for block in editor.model()]


def focus_block(editor, index):  # noqa: F811
    path = {0: "content", 1: "title", 4: "rows.0.0", 5: "left_label"}.get(index, "content")
    editor.caret(index, 0, path=path)
    editor.page.keyboard.press("Escape")


def test_size_color_and_strike_survive_save_and_typing(editor):  # noqa: F811
    page = editor.open()
    editor.caret(3, 0, 5)
    page.locator("[data-builder-size]").select_option("14")
    page.locator("[data-builder-color]").select_option("red")
    page.get_by_role("button", name="Więcej formatowania").click()
    page.get_by_role("button", name="Przekreślenie").click()
    first = editor.model()[3]["runs"][0]
    assert first == {"text": "Drugi", "bold": False, "italic": False, "underline": False, "strike": True, "size": 14, "color": "red"}
    assert page.locator("[data-builder-size]").input_value() == "14"
    # Dalsze pisanie nie gubi formatowania odczytywanego z DOM.
    editor.caret(3, 5)
    page.keyboard.type("!")
    assert editor.model()[3]["runs"][0] == {**first, "text": "Drugi!"}
    editor.caret(3, 0, 10)
    assert page.locator("[data-builder-size]").input_value() == "mixed"
    assert editor.save().status == 200
    expect(page.frame_locator("[data-agreement-builder-preview]").locator(".document-text-size-14.document-text-color-red")).to_have_text("Drugi!")
    editor.reload()
    assert editor.model()[3]["runs"][0] == {**first, "text": "Drugi!"}
    styles = editor.field(3).locator("span").first.evaluate("node => { const s = getComputedStyle(node); return [s.fontSize, s.color, s.textDecorationLine]; }")
    assert styles == ["18.6667px", "rgb(185, 28, 28)", "line-through"]


def test_superscript_toggles_and_applies_to_next_characters(editor):  # noqa: F811
    page = editor.open()
    editor.caret(3, 19)
    for _index, text in enumerate(["m", "2", "."]):
        if text != "m":
            page.get_by_role("button", name="Więcej formatowania").click()
            page.get_by_role("button", name="Indeks górny").click()
        page.keyboard.type(text)
    runs = editor.model()[3]["runs"]
    assert [(item["text"], item.get("script")) for item in runs] == [("Drugi akapit umowy.m", None), ("2", "super"), (".", None)]


def test_paragraph_spacing_is_shown_saved_and_can_be_reset(editor):  # noqa: F811
    page = editor.open()
    editor.caret(3, 0)
    page.locator('[data-prop="line_spacing"]').select_option("1.5")
    page.locator('[data-prop="indent_mm"]').fill("500")
    page.locator('[data-prop="indent_mm"]').press("Tab")
    assert editor.model()[3]["format"] == {"alignment": "left", "line_spacing": 1.5, "indent_mm": 80}
    assert editor.field(3).evaluate("node => node.style.marginLeft") == "80mm"
    page.locator('[data-prop="indent_mm"]').fill("")
    page.locator('[data-prop="indent_mm"]').press("Tab")
    assert editor.model()[3]["format"] == {"alignment": "left", "line_spacing": 1.5}
    # Nowy akapit po Enter zachowuje odstępy poprzedniego.
    editor.caret(3, 19)
    page.keyboard.press("Enter")
    page.keyboard.type("Trzeci")
    assert editor.model()[4]["format"] == {"alignment": "left", "line_spacing": 1.5}
    assert editor.save().status == 200


def test_merging_cells_keeps_text_and_survives_row_and_column_changes(editor):  # noqa: F811
    page = editor.open()
    action = lambda name: page.locator(f'[data-props-table="{name}"]').click()  # noqa: E731
    editor.caret(4, 0, path="rows.0.0")
    action("merge-down")
    expect(page.locator("[data-builder-toast]")).to_contain_text("nagłówka")
    editor.caret(4, 0, path="rows.1.0")
    action("merge-right")
    table = editor.model()[4]
    assert table["rows"][1][0]["content"] == "A\nB" and table["rows"][1][0]["colspan"] == 2
    assert table["rows"][1][1]["content"] == ""
    expect(page.locator('.db-table [data-builder-field="rows.1.1"]')).to_have_count(0)
    # Kolumna wstawiona w środek scalenia je poszerza, a usunięta zwęża.
    editor.caret(4, 0, path="rows.0.0")
    action("column-right")
    assert editor.model()[4]["rows"][1][0]["colspan"] == 3
    action("column-remove")
    assert editor.model()[4]["rows"][1][0]["colspan"] == 2
    editor.caret(4, 0, path="rows.1.0")
    action("row-below")
    editor.caret(4, 0, path="rows.1.0")
    action("merge-down")
    assert editor.model()[4]["rows"][1][0] | {"runs": None} == {"content": "A\nB", "runs": None, "rowspan": 2, "colspan": 2}
    response = editor.save()
    assert response.status == 200, response.text()
    expect(page.frame_locator("[data-agreement-builder-preview]").locator('td[rowspan="2"][colspan="2"]')).to_have_count(1)
    # Usunięcie wiersza, w którym zaczyna się scalenie, nie usuwa drugiej części z układu.
    action("row-remove")
    assert editor.model()[4]["rows"][1][0]["content"] == "A\nB" and "rowspan" not in editor.model()[4]["rows"][1][0]
    action("split")
    assert "colspan" not in editor.model()[4]["rows"][1][0]
    expect(page.locator('.db-table [data-builder-field="rows.1.1"]')).to_have_count(1)
    assert editor.save().status == 200


def test_mouse_selects_blocks_and_formatting_is_one_undo_step(editor):  # noqa: F811
    page = editor.open()
    before = editor.model()
    start, end = editor.field(2).bounding_box(), editor.field(3).bounding_box()
    page.mouse.move(start["x"] + 20, start["y"] + 8)
    page.mouse.down()
    page.mouse.move(start["x"] + 60, start["y"] + 10, steps=3)
    page.mouse.move(end["x"] + 60, end["y"] + 8, steps=5)
    page.mouse.up()
    expect(page.locator(RANGE)).to_have_count(2)
    expect(page.locator("[data-builder-counts]")).to_contain_text("Zaznaczono 2 z 6")
    page.locator('[data-builder-format="bold"]').click()
    page.locator('[data-builder-align="center"]').click()
    page.locator("[data-builder-size]").select_option("12")
    model = editor.model()
    for index in (2, 3):
        assert all(item["bold"] and item["size"] == 12 for item in model[index]["runs"])
        assert model[index]["format"]["alignment"] == "center"
    assert model[0] == before[0]
    expect(page.locator(RANGE)).to_have_count(2)
    for _step in range(3):
        page.keyboard.press("Control+z")
    assert editor.model() == before
    # Kliknięcie w tekst kończy zaznaczenie wielu bloków i przywraca zwykłe pisanie.
    editor.field(3).click()
    expect(page.locator(RANGE)).to_have_count(0)
    page.keyboard.press("End")
    page.keyboard.type("X")
    assert editor.text(3).endswith("X")


def test_keyboard_range_moves_converts_and_deletes(editor):  # noqa: F811
    page = editor.open()
    focus_block(editor, 2)
    page.keyboard.press("Shift+ArrowDown")
    expect(page.locator(RANGE)).to_have_count(2)
    page.keyboard.press("Alt+Shift+ArrowUp")
    assert types(editor) == ["heading", "paragraph", "paragraph", "agreement_section", "table", "signatures"]
    expect(page.locator(RANGE)).to_have_count(2)
    page.locator("[data-builder-style]").select_option("ordered_list")
    assert types(editor) == ["heading", "ordered_list", "agreement_section", "table", "signatures"]
    assert len(editor.model()[1]["items"]) == 2
    page.keyboard.press("Control+z")
    page.keyboard.press("Delete")
    assert types(editor) == ["heading", "agreement_section", "table", "signatures"]
    page.keyboard.press("Control+z")
    assert len(editor.model()) == 6
    editor.caret(1, 0)
    page.keyboard.press("Control+a")
    expect(page.locator(RANGE)).to_have_count(0)
    page.keyboard.press("Control+a")
    expect(page.locator(RANGE)).to_have_count(6)
    page.keyboard.press("Escape")
    expect(page.locator(RANGE)).to_have_count(0)


def test_condition_can_be_set_for_many_blocks_from_the_structure(editor):  # noqa: F811
    page = editor.open()
    if page.locator("[data-builder-structure-pane]").is_hidden():
        page.locator('[data-builder-panel-toggle="structure"]').click()
    items = page.locator("[data-tree-select]")
    items.nth(1).click()
    items.nth(3).click(modifiers=["Shift"])
    expect(page.locator(RANGE)).to_have_count(3)
    page.locator('[data-section="Warunek wyświetlania"] summary').click()
    page.locator('[data-prop="condition_variable"]').select_option("email")
    assert [bool(block.get("condition")) for block in editor.model()] == [False, True, True, True, False, False]
    assert editor.save().status == 200


def test_blocks_are_copied_cut_and_pasted_with_structure(editor):  # noqa: F811
    page = editor.open()
    focus_block(editor, 3)
    page.keyboard.press("Shift+ArrowDown")
    page.keyboard.press("Control+c")
    expect(page.locator("[data-builder-toast]")).to_contain_text("Skopiowano bloki: 2")
    source = editor.model()
    focus_block(editor, 5)
    page.keyboard.press("Control+v")
    assert editor.model() == [*source, *source[3:5]]
    page.keyboard.press("Control+x")
    assert editor.model() == source
    assert editor.save().status == 200


def test_late_selection_event_does_not_drop_the_pasted_blocks(editor):  # noqa: F811
    """After Escape the caret stays in the old field; its late event must not select that block again."""
    page = editor.open()
    source = editor.model()
    focus_block(editor, 3)
    page.keyboard.press("Shift+ArrowDown")
    page.keyboard.press("Control+c")
    with late_selectionchange(page):
        focus_block(editor, 5)
        page.keyboard.press("Control+v")
        assert len(editor.model()) == 8
    expect(page.locator(RANGE)).to_have_count(2)
    page.keyboard.press("Control+x")
    assert editor.model() == source
    page.keyboard.press("Control+z")
    assert editor.model() == [*source, *source[3:5]]
    page.keyboard.press("Control+z")
    assert editor.model() == source


def test_pasted_block_data_is_untrusted(editor):  # noqa: F811
    page = editor.open()
    before = editor.model()
    paste = """(element, value) => { const transfer = new DataTransfer(); transfer.setData("application/x-document-builder-blocks+json", value);
        element.dispatchEvent(new ClipboardEvent("paste", { clipboardData: transfer, bubbles: true, cancelable: true })); }"""
    editor.caret(3, 0)
    for value in ("{", "[]", '{"blocks": 5}', '{"blocks": [{"type": "script"}, null, {"type": "table", "rows": [1]}]}'):
        editor.field(3).evaluate(paste, value)
    assert editor.model() == before
    editor.field(3).evaluate(paste, '{"blocks": [{"type": "paragraph", "content": "<img src=x onerror=\\"window.hacked=1\\">Tekst"}]}')
    page.wait_for_timeout(200)
    assert page.evaluate("window.hacked") is None
    assert page.locator("[data-agreement-builder-blocks] img").count() == 0


def test_toolbar_with_new_controls_fits_every_size(editor):  # noqa: F811
    page = editor.open("dark", (390, 844))
    for width, height in ((390, 844), (820, 1180), (1366, 768)):
        page.set_viewport_size({"width": width, "height": height})
        page.wait_for_timeout(100)
        assert no_horizontal_scroll(page)
        assert page.locator(".agreement-builder__toolbar").evaluate("element => element.scrollWidth <= element.clientWidth + 1")
    for selector in ("[data-builder-size]", "[data-builder-color]"):
        assert page.locator(selector).get_attribute("aria-label")
    editor.caret(3, 0, 3)
    ratios = dict(page.evaluate(CONTRAST_JS, ["[data-builder-size]", "[data-builder-color]"]))
    assert len(ratios) == 2 and all(ratio >= 4.5 for ratio in ratios.values())
