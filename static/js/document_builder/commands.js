/*
 * Polecenia edycji: łączą operacje na modelu z historią i położeniem karetki.
 * Toolbar, klawiatura, panele i wklejanie korzystają z tych samych poleceń.
 */
import {
  applyMark, ALIGNMENTS, blockIsLossy, commonMarks, holderKind, LIST_TYPES, marksAt, marksInRange, MAX_BLOCKS, normalizeRuns, readRuns, readText, replaceRange,
  runsText, sliceRuns, snapToTokens, spacingOf, TEXT_TYPES, textFormat, textPaths, writeRuns,
} from "./model.js";
import { createBlock, itemLevel, listItem, paragraphOf } from "./catalog.js";
import * as ops from "./operations.js";

export function createCommands({ store, allowedTypes, formFields, readonly, notify, focusSelection, readSelection }) {
  let pendingMarks = null;

  const entry = (key = store.activeKey) => ops.entryOf(store.entries, key);
  const caret = (key, path, start, end = start) => ({ key, path, start, end });

  /* Ostatnie znane zaznaczenie w polu tekstowym, ograniczone do bieżącej długości tekstu. */
  function target() {
    const live = readSelection();
    // Zaznaczenie pozostawione w innym bloku nie może zmienić bloku, który użytkownik właśnie wskazał.
    const selection = live?.key === store.activeKey ? live : store.selection;
    const current = selection && entry(selection.key);
    if (!current || !textPaths(current.data).includes(selection.path) || blockIsLossy(current.data)) return null;
    const length = readText(current.data, selection.path).length;
    return { ...selection, start: Math.min(selection.start, length), end: Math.min(selection.end, length), block: current.data, kind: holderKind(selection.path) };
  }

  function apply(entries, options) {
    if (readonly) return false;
    if (entries.length > MAX_BLOCKS && entries.length > store.entries.length) {
      notify(`Dokument może zawierać maksymalnie ${MAX_BLOCKS} bloków.`, "error");
      return false;
    }
    pendingMarks = null;
    const changed = store.commit(entries, options);
    // Po zmianie karetkę przywraca widok (main.js), zanim odczyta stan paska narzędzi.
    if (!changed && options.selection) focusSelection(options.selection);
    return changed;
  }

  const edit = (key, updater, options) => apply(ops.updateBlock(store.entries, key, updater), { activeKey: key, ...options });

  /* ---------- Zaznaczenie wielu bloków ---------- */

  const isMulti = () => store.selectedKeys.length > 1;
  /* Operacja na bloku spoza zaznaczenia dotyczy tylko jego. */
  const keysFor = (key) => (isMulti() && store.selectedKeys.includes(key) ? store.selectedKeys : [key]);
  const selectedBlocks = () => store.selectedKeys.map((key) => entry(key).data);
  const richPaths = (block) => (blockIsLossy(block) ? [] : textPaths(block).filter((path) => holderKind(path) === "rich"));

  /* Zmienia wszystkie zaznaczone bloki w jednym kroku historii. */
  function editSelected(updater, options) {
    if (!isMulti()) return store.activeKey !== null && edit(store.activeKey, updater, options);
    return apply(ops.updateBlocks(store.entries, store.selectedKeys, updater), { ...options, selection: null, anchorKey: store.anchorKey });
  }
  const updateRuns = (change) => (block) => richPaths(block).reduce((next, path) => writeRuns(next, path, change(readRuns(block, path))), block);
  const selectedMarks = () => commonMarks(selectedBlocks().flatMap((block) => richPaths(block).flatMap((path) => readRuns(block, path))));

  /* ---------- Tekst ---------- */

  function insertRuns(position, inserted, options) {
    const runs = readRuns(position.block, position.path);
    const range = snapToTokens(runsText(runs), position.start, position.end);
    const at = range.start + runsText(inserted).length;
    return edit(position.key, (block) => writeRuns(block, position.path, replaceRange(runs, range.start, range.end, inserted)), {
      selection: caret(position.key, position.path, at),
      ...options,
    });
  }

  function insertText(text, { marks = null, label = "Wpisanie tekstu", group = null } = {}) {
    const position = target();
    if (!position) return false;
    const style = position.kind === "rich" ? marks || pendingMarks || marksAt(readRuns(position.block, position.path), position.start) : {};
    const value = position.kind === "rich" ? text : text.replace(/\s*\n\s*/g, " ");
    return insertRuns(position, [{ ...style, text: value }], { label, group });
  }

  const keepSelection = () => {
    const position = target();
    return position ? caret(position.key, position.path, position.start, position.end) : null;
  };

  /* Bez podanej wartości przełącza formatowanie; undefined w choose() przywraca wygląd domyślny. */
  const toggleMark = (mark) => setMark(mark, (current) => !current);
  const toggleScript = (value) => setMark("script", (current) => (current === value ? undefined : value));

  function setMark(mark, choose) {
    if (isMulti()) {
      const value = choose(selectedMarks()[mark]);
      editSelected(updateRuns((runs) => applyMark(runs, 0, Infinity, mark, value)), { label: "Formatowanie tekstu" });
      return;
    }
    const position = target();
    if (!position || position.kind !== "rich") return;
    const runs = readRuns(position.block, position.path);
    if (position.start === position.end) {
      // Bez zaznaczenia formatowanie dotyczy dopiero następnych wpisanych znaków.
      const current = pendingMarks || marksAt(runs, position.start);
      pendingMarks = { ...current, [mark]: choose(current[mark]) };
      store.select(caret(position.key, position.path, position.start));
      focusSelection(position);
      return;
    }
    const { start, end } = snapToTokens(runsText(runs), position.start, position.end);
    const value = choose(marksInRange(runs, start, end)[mark]);
    edit(position.key, (block) => writeRuns(block, position.path, applyMark(runs, start, end, mark, value)), {
      label: "Formatowanie tekstu",
      selection: caret(position.key, position.path, start, end),
    });
  }

  function clearFormatting() {
    if (isMulti()) {
      editSelected(updateRuns((runs) => normalizeRuns([{ text: runsText(runs) }])), { label: "Usunięcie formatowania" });
      return;
    }
    const position = target();
    if (!position || position.kind !== "rich" || position.start === position.end) return;
    const runs = readRuns(position.block, position.path);
    const { start, end } = snapToTokens(runsText(runs), position.start, position.end);
    const plain = [{ text: runsText(sliceRuns(runs, start, end)) }];
    edit(position.key, (block) => writeRuns(block, position.path, replaceRange(runs, start, end, plain)), {
      label: "Usunięcie formatowania",
      selection: caret(position.key, position.path, start, end),
    });
  }

  const tableColumn = () => {
    const position = target();
    return position?.path.startsWith("rows.") ? Number(position.path.split(".")[2]) : null;
  };

  const hasLayout = (block) => TEXT_TYPES.includes(block.type) || LIST_TYPES.includes(block.type);

  const setSpacing = (name, value) =>
    editSelected((block) => (hasLayout(block) ? ops.setSpacing(block, name, value) : block), { label: "Odstępy", selection: keepSelection() });

  function align(alignment) {
    const current = entry();
    if (!current || !ALIGNMENTS.includes(alignment)) return;
    if (isMulti()) {
      editSelected((block) => (hasLayout(block) ? ops.alignBlock(block, alignment) : block), { label: "Wyrównanie" });
      return;
    }
    const keep = keepSelection();
    if (hasLayout(current.data)) edit(current._key, (block) => ops.alignBlock(block, alignment), { label: "Wyrównanie", selection: keep });
    else if (tableColumn() !== null) edit(current._key, (block) => ops.setColumnAlignment(block, tableColumn(), alignment), { label: "Wyrównanie kolumny", selection: keep });
  }

  function convert(type, level) {
    if (isMulti()) {
      const keys = store.selectedKeys;
      const index = ops.indexOfKey(store.entries, keys[0]);
      const after = store.entries.length - index - keys.length;
      const entries = ops.convertBlocks(store.entries, keys, type, level);
      const last = Math.max(index, entries.length - after - 1);
      apply(entries, { label: "Zmiana rodzaju bloków", activeKey: entries[last]?._key ?? null, anchorKey: entries[index]?._key ?? null });
      return;
    }
    const current = entry();
    if (!current || !ops.canConvert(current.data) || blockIsLossy(current.data)) return;
    const blocks = ops.convertBlock(current.data, type, level);
    if (!blocks.length) return;
    const path = textPaths(blocks[0])[0];
    const start = path === "content" && target() ? Math.min(target().start, readText(blocks[0], path).length) : 0;
    apply(ops.replaceBlock(store.entries, current._key, blocks), { label: "Zmiana rodzaju bloku", activeKey: current._key, selection: path ? caret(current._key, path, start) : null });
  }

  /* ---------- Bloki ---------- */

  const firstCaret = (created, atEnd = true) => {
    const path = textPaths(created.data)[0];
    return path ? caret(created._key, path, atEnd ? readText(created.data, path).length : 0) : null;
  };

  function addBlock(type, { afterKey = store.activeKey } = {}) {
    if (!allowedTypes.has(type)) return;
    const block = createBlock(type, { formFields, nextSection: ops.nextSectionNumber(store.entries) });
    const { entries, created } = ops.insertBlocks(store.entries, afterKey, [block]);
    const path = textPaths(block)[0];
    // Zaznaczony tekst zastępczy znika po rozpoczęciu pisania.
    const selection = path ? caret(created[0]._key, path, 0, readText(block, path).length) : null;
    if (apply(entries, { label: "Wstawienie bloku", activeKey: created[0]._key, selection }) && !selection) notify("", "reveal");
  }

  function addParagraphBelow(key = store.activeKey) {
    const { entries, created } = ops.insertBlocks(store.entries, key, [paragraphOf()]);
    apply(entries, { label: "Wstawienie akapitu", activeKey: created[0]._key, selection: caret(created[0]._key, "content", 0) });
  }

  function duplicate(key = store.activeKey) {
    if (!entry(key)) return;
    const keys = keysFor(key);
    if (keys.length > 1) {
      pasteBlocks(selectedBlocks(), "Powielenie bloków");
      return;
    }
    const { entries, created } = ops.insertBlocks(store.entries, key, [structuredClone(entry(key).data)]);
    apply(entries, { label: "Powielenie bloku", activeKey: created[0]._key, selection: firstCaret(created[0]) });
  }

  /* Wstawia całe bloki pod zaznaczeniem i zaznacza je, żeby można było od razu je przenieść albo usunąć. */
  function pasteBlocks(blocks, label = "Wklejenie bloków") {
    if (!blocks.length) return false;
    const { entries, created } = ops.insertBlocks(store.entries, store.selectedKeys.at(-1) ?? null, structuredClone(blocks));
    return apply(entries, { label, activeKey: created.at(-1)._key, anchorKey: created.length > 1 ? created[0]._key : null });
  }

  function remove(key = store.activeKey) {
    const keys = keysFor(key);
    const index = ops.indexOfKey(store.entries, keys[0]);
    if (index < 0) return;
    const entries = store.entries.filter((item) => !keys.includes(item._key));
    const next = entries[Math.min(index, entries.length - 1)];
    apply(entries, { label: keys.length > 1 ? "Usunięcie bloków" : "Usunięcie bloku", activeKey: next?._key || null });
  }

  /* gap: miejsce przed blokiem o tym numerze. */
  function moveTo(key, gap) {
    const keys = keysFor(key);
    const multi = keys.length > 1;
    apply(ops.moveBlocks(store.entries, keys, gap), {
      label: multi ? "Przeniesienie bloków" : "Przeniesienie bloku",
      activeKey: multi ? store.activeKey : key,
      anchorKey: multi ? store.anchorKey : null,
      selection: store.selection?.key === key ? store.selection : null,
    });
  }

  function moveBy(delta, key = store.activeKey) {
    const keys = keysFor(key);
    const first = ops.indexOfKey(store.entries, keys[0]);
    const gap = delta < 0 ? first - 1 : first + keys.length + 1;
    if (first >= 0 && gap >= 0 && gap <= store.entries.length) moveTo(key, gap);
  }

  function simplify(key = store.activeKey) {
    edit(key, (block) => textPaths(block).reduce((next, path) => writeRuns(next, path, readRuns(block, path)), block), { label: "Uproszczenie formatowania" });
  }

  /* ---------- Enter, Backspace, Delete ---------- */

  function splitBlock() {
    const position = target();
    if (!position) return;
    const { key, path, block } = position;
    const runs = readRuns(block, path);
    const { start, end } = snapToTokens(runsText(runs), position.start, position.end);
    const before = sliceRuns(runs, 0, start);
    const after = sliceRuns(runs, end, Infinity);
    const { entries } = store;
    if (path.startsWith("rows.")) {
      insertText("\n", { label: "Nowy wiersz tekstu" });
      return;
    }
    if (path.startsWith("items.")) {
      const index = Number(path.split(".")[1]);
      if (!runsText(runs).trim()) {
        if (itemLevel(block.items[index]) > 0) changeLevel(-1);
        else leaveList(key, block, index);
        return;
      }
      const item = block.items[index];
      const next = ops.spliceItems(writeRuns(block, path, before), index + 1, 0, listItem(after, itemLevel(item)));
      edit(key, () => next, { label: "Nowy punkt listy", selection: caret(key, `items.${index + 1}`, 0) });
      return;
    }
    if (path !== "content") return;
    const atEnd = !after.length;
    const type = block.type === "heading" && atEnd ? "paragraph" : block.type;
    const second = {
      ...(atEnd ? {} : block),
      type,
      ...(type === "heading" ? { level: block.level } : {}),
      format: block.type === "heading" && atEnd ? { alignment: "left" } : { alignment: textFormat(block).alignment, ...spacingOf(block) },
      content: runsText(after),
      runs: after,
    };
    const first = writeRuns(block, "content", before);
    const { entries: next, created } = ops.insertBlocks(ops.updateBlock(entries, key, () => first), key, [second]);
    apply(next, { label: "Podział akapitu", activeKey: created[0]._key, selection: caret(created[0]._key, "content", 0) });
  }

  /* Enter w pustym punkcie kończy listę; dalsze punkty pozostają listą poniżej nowego akapitu. */
  function leaveList(key, block, index) {
    const shared = block.condition ? { condition: block.condition } : {};
    const before = block.items.slice(0, index);
    const after = ops.repairLevels(block.items.slice(index + 1));
    const middle = { ...paragraphOf(readRuns(block, `items.${index}`)), ...shared };
    const blocks = [...(before.length ? [{ ...block, items: before }] : []), middle, ...(after.length ? [{ ...block, items: after }] : [])];
    const entries = ops.replaceBlock(store.entries, key, blocks);
    const created = entries.find((item) => item.data === middle);
    apply(entries, { label: "Zakończenie listy", activeKey: created._key, selection: caret(created._key, "content", 0) });
  }

  const sameCondition = (a, b) => JSON.stringify(a.condition || null) === JSON.stringify(b.condition || null);
  const isEmptyText = (block) => TEXT_TYPES.includes(block.type) && !readText(block, "content").trim();

  function selectEnd(current) {
    const path = textPaths(current.data).at(-1);
    const selection = path ? caret(current._key, path, readText(current.data, path).length) : null;
    store.select(selection, current._key);
    if (selection) focusSelection(selection);
  }

  /* Backspace na początku pola. Bloków z różnymi warunkami nie łączymy, bo zmieniłoby to widoczność treści. */
  function mergeBackward(position = target()) {
    if (!position || position.start !== 0 || position.end !== 0) return false;
    const { key, path, block } = position;
    const { entries } = store;
    if (path.startsWith("items.")) {
      const index = Number(path.split(".")[1]);
      if (itemLevel(block.items[index]) > 0) changeLevel(-1);
      else if (index === 0) leaveList(key, block, 0);
      else {
        const previousPath = `items.${index - 1}`;
        const previous = readRuns(block, previousPath);
        const joined = writeRuns(block, previousPath, [...previous, ...readRuns(block, path)]);
        edit(key, () => ops.spliceItems(joined, index, 1), { label: "Połączenie punktów", selection: caret(key, previousPath, runsText(previous).length) });
      }
      return true;
    }
    if (path !== "content") return false;
    const previous = entries[ops.indexOfKey(entries, key) - 1];
    if (!previous) return true;
    const previousPath = textPaths(previous.data).at(-1);
    const mergeable = [...TEXT_TYPES, ...LIST_TYPES].includes(previous.data.type) && sameCondition(previous.data, block) && !blockIsLossy(previous.data) && previousPath;
    if (mergeable) {
      const runs = readRuns(previous.data, previousPath);
      const merged = ops.updateBlock(entries, previous._key, (data) => writeRuns(data, previousPath, [...runs, ...readRuns(block, path)]));
      apply(ops.removeBlock(merged, key), { label: "Połączenie akapitów", activeKey: previous._key, selection: caret(previous._key, previousPath, runsText(runs).length) });
    } else if (isEmptyText(block)) {
      apply(ops.removeBlock(entries, key), { label: "Usunięcie pustego akapitu", activeKey: previous._key, selection: firstCaret(previous) });
    } else selectEnd(previous);
    return true;
  }

  function mergeForward() {
    const position = target();
    if (!position || position.start !== position.end || position.start !== readText(position.block, position.path).length) return false;
    if (position.path.startsWith("items.")) {
      const index = Number(position.path.split(".")[1]) + 1;
      if (!position.block.items[index]) return true;
      const runs = readRuns(position.block, position.path);
      const joined = writeRuns(position.block, position.path, [...runs, ...readRuns(position.block, `items.${index}`)]);
      edit(position.key, () => ops.spliceItems(joined, index, 1), { label: "Połączenie punktów", selection: caret(position.key, position.path, runsText(runs).length) });
      return true;
    }
    if (position.path !== "content") return false;
    const next = store.entries[ops.indexOfKey(store.entries, position.key) + 1];
    if (next && TEXT_TYPES.includes(next.data.type) && !blockIsLossy(next.data)) mergeBackward({ ...caret(next._key, "content", 0), block: next.data });
    return true;
  }

  /* ---------- Listy, tabele, zmienne ---------- */

  function changeLevel(delta) {
    const position = target();
    if (!position?.path.startsWith("items.")) return;
    const index = Number(position.path.split(".")[1]);
    edit(position.key, (block) => ops.changeItemLevel(block, index, delta), { label: "Poziom punktu", selection: caret(position.key, position.path, position.start, position.end) });
  }

  function addItem(key = store.activeKey) {
    const block = entry(key)?.data;
    if (!block || !LIST_TYPES.includes(block.type)) return;
    const item = listItem([{ text: "Nowy punkt", bold: false, italic: false, underline: false }], itemLevel(block.items.at(-1)));
    edit(key, (data) => ops.spliceItems(data, data.items.length, 0, item), {
      label: "Dodanie punktu",
      selection: caret(key, `items.${block.items.length}`, 0, "Nowy punkt".length),
    });
  }

  const TABLE_ACTIONS = {
    "row-above": (block, row) => [ops.insertRow(block, row), row, null],
    "row-below": (block, row) => [ops.insertRow(block, row + 1), row + 1, null],
    "row-duplicate": (block, row) => [ops.insertRow(block, row + 1, block.rows[row]), row + 1, null],
    "row-up": (block, row) => [ops.moveRow(block, row, -1), row - 1, null],
    "row-down": (block, row) => [ops.moveRow(block, row, 1), row + 1, null],
    "row-remove": (block, row) => [ops.removeRow(block, row), row, null],
    "column-left": (block, _row, column) => [ops.insertColumn(block, column), null, column],
    "column-right": (block, _row, column) => [ops.insertColumn(block, column + 1), null, column + 1],
    "column-remove": (block, _row, column) => [ops.removeColumn(block, column), null, column],
    "merge-right": (block, row, column) => merge(block, row, column, "right"),
    "merge-down": (block, row, column) => merge(block, row, column, "down"),
    split: (block, row, column) => [ops.splitCell(block, row, column), row, column],
  };
  const merge = (block, row, column, direction) => {
    const result = ops.mergeCell(block, row, column, direction);
    return result ? [result.block, result.row, result.column] : [block, row, column];
  };
  const TABLE_REFUSALS = {
    "merge-right": "Nie ma komórki po prawej stronie, z którą można scalić.",
    "merge-down": "Nie można scalić z komórką poniżej. Wiersza nagłówka nie łączy się z treścią tabeli.",
    "row-up": "Nie można przenieść tego wiersza. Najpierw rozdziel komórki scalone między wierszami.",
    "row-down": "Nie można przenieść tego wiersza. Najpierw rozdziel komórki scalone między wierszami.",
  };

  const tableCell = () => {
    const position = target();
    const current = entry();
    if (current?.data.type !== "table") return null;
    const [, row, column] = position?.key === current._key && position.path.startsWith("rows.") ? position.path.split(".").map(Number) : [0, current.data.rows.length - 1, 0];
    return { key: current._key, block: current.data, row, column };
  };

  function tableAction(name) {
    const cell = tableCell();
    if (!cell || blockIsLossy(cell.block)) return;
    const [next, row, column] = TABLE_ACTIONS[name](cell.block, cell.row, cell.column);
    const r = Math.max(0, Math.min(row ?? cell.row, next.rows.length - 1));
    const c = Math.max(0, Math.min(column ?? cell.column, next.rows[r].length - 1));
    if (next === cell.block) {
      if (TABLE_REFUSALS[name]) notify(TABLE_REFUSALS[name], "error");
      return;
    }
    edit(cell.key, () => next, { label: "Zmiana tabeli", selection: caret(cell.key, `rows.${ops.anchorCell(next, r, c).join(".")}`, 0) });
  }

  function nextCell(delta) {
    const cell = tableCell();
    if (!cell) return;
    const paths = textPaths(cell.block);
    const index = paths.indexOf(`rows.${cell.row}.${cell.column}`) + delta;
    if (index < 0) return;
    if (index >= paths.length) {
      const next = ops.insertRow(cell.block, cell.block.rows.length);
      edit(cell.key, () => next, { label: "Nowy wiersz tabeli", selection: caret(cell.key, `rows.${next.rows.length - 1}.0`, 0) });
      return;
    }
    const selection = caret(cell.key, paths[index], 0, readText(cell.block, paths[index]).length);
    store.select(selection);
    focusSelection(selection);
  }

  function insertVariable(name) {
    const token = `{{ ${name} }}`;
    let position = target();
    if (!position) {
      const current = entry();
      const path = current && !blockIsLossy(current.data) ? textPaths(current.data).filter((item) => holderKind(item) === "rich").at(-1) : null;
      if (path) {
        const end = readText(current.data, path).length;
        position = { ...caret(current._key, path, end), block: current.data, kind: "rich" };
      }
    }
    if (position?.block.type === "dotted_fields") {
      notify("Podpisy linii kropkowanych są zwykłym tekstem i nie obsługują zmiennych.", "error");
      return false;
    }
    if (!position) {
      const block = paragraphOf(normalizeRuns([{ text: token }]));
      const { entries, created } = ops.insertBlocks(store.entries, store.activeKey, [block]);
      return apply(entries, { label: "Wstawienie zmiennej", activeKey: created[0]._key, selection: caret(created[0]._key, "content", token.length) });
    }
    const marks = position.kind === "rich" ? pendingMarks || marksAt(readRuns(position.block, position.path), position.start) : {};
    return insertRuns(position, [{ ...marks, text: token }], { label: "Wstawienie zmiennej" });
  }

  /* ---------- Wklejanie ---------- */

  function insertBlocks(blocks) {
    const position = target();
    if (!position || !blocks.length) return false;
    const { key, path, block } = position;
    const inline = blocks.length === 1 && blocks[0].type === "paragraph";
    const allRuns = () => blocks.flatMap((item, index) => textPaths(item).flatMap((field, at) => [...(index || at ? [{ text: "\n" }] : []), ...readRuns(item, field)]));
    if (position.kind !== "rich") return insertText(runsText(allRuns()).trim(), { label: "Wklejenie" });
    if (inline || path.startsWith("rows.")) return insertRuns(position, allRuns(), { label: "Wklejenie" });
    const runs = readRuns(block, path);
    const range = snapToTokens(runsText(runs), position.start, position.end);
    const before = sliceRuns(runs, 0, range.start);
    const after = sliceRuns(runs, range.end, Infinity);
    if (path.startsWith("items.")) {
      const index = Number(path.split(".")[1]);
      const base = itemLevel(block.items[index]);
      const added = blocks.flatMap((item) => textPaths(item).map((field, at) => listItem(readRuns(item, field).map((run) => ({ ...run })), Math.min(3, base + (LIST_TYPES.includes(item.type) ? itemLevel(item.items[at]) : 0)))));
      const items = [listItem(normalizeRuns([...before, ...added[0].runs]), base), ...added.slice(1)];
      const last = items.at(-1);
      const end = runsText(last.runs).length;
      items[items.length - 1] = listItem(normalizeRuns([...last.runs, ...after]), last.level);
      return edit(key, (data) => ops.spliceItems(data, index, 1, ...items), { label: "Wklejenie", selection: caret(key, `items.${index + items.length - 1}`, end) });
    }
    const pieces = blocks.map((item) => ({ ...(block.condition ? { condition: block.condition } : {}), ...item }));
    const result = [];
    if (pieces[0].type === "paragraph") result.push(writeRuns(block, "content", [...before, ...readRuns(pieces.shift(), "content")]));
    else if (before.length) result.push(writeRuns(block, "content", before));
    result.push(...pieces);
    const last = result.at(-1);
    const lastPath = textPaths(last).at(-1);
    const end = readText(last, lastPath).length;
    if (after.length) {
      if (last.type === "paragraph") result[result.length - 1] = writeRuns(last, "content", [...readRuns(last, "content"), ...after]);
      else result.push({ ...writeRuns(block, "content", after) });
    }
    const index = ops.indexOfKey(store.entries, key);
    const entries = ops.replaceBlock(store.entries, key, result);
    const focus = entries[index + (after.length && last.type !== "paragraph" ? result.length - 2 : result.length - 1)];
    return apply(entries, { label: "Wklejenie", activeKey: focus._key, selection: caret(focus._key, lastPath, end) });
  }

  return {
    get pendingMarks() {
      return pendingMarks;
    },
    clearPendingMarks() {
      pendingMarks = null;
    },
    target, entry, edit, apply, insertText, toggleMark, toggleScript, setMark, clearFormatting, align, setSpacing, editSelected, isMulti, selectedBlocks, selectedMarks, hasLayout, pasteBlocks, convert, addBlock, addParagraphBelow, duplicate, remove, moveTo, moveBy, simplify,
    splitBlock, mergeBackward, mergeForward, changeLevel, addItem, tableAction, tableCell, tableColumn, nextCell, insertVariable, insertBlocks,
    renumber: () => apply(ops.renumberSections(store.entries), { label: "Numeracja paragrafów" }),
  };
}
