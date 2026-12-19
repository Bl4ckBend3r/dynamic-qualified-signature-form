/* Czyste operacje na blokach. Zwracają nową tablicę i zachowują referencje niezmienionych bloków. */
import { cellSpan, coveredCells, createEntry, readRuns, readText, runsText, TEXT_TYPES, LIST_TYPES, normalizeRuns, writeRuns, blockIsLossy, LIST_SPACING, MAX_LIST_LEVEL, textPaths } from "./model.js";
import { defaultListStyles, itemLevel, listItem } from "./catalog.js";

export const indexOfKey = (entries, key) => entries.findIndex((entry) => entry._key === key);
export const entryOf = (entries, key) => entries.find((entry) => entry._key === key) || null;

export function updateBlock(entries, key, updater) {
  const index = indexOfKey(entries, key);
  if (index < 0) return entries;
  const data = updater(entries[index].data);
  if (!data || data === entries[index].data) return entries;
  const next = entries.slice();
  next[index] = { _key: key, data };
  return next;
}

/* Bez wskazanego bloku nowe bloki trafiają na koniec dokumentu. */
export function insertBlocks(entries, afterKey, blocks) {
  const created = blocks.map(createEntry);
  const index = indexOfKey(entries, afterKey);
  const position = index < 0 ? entries.length : index + 1;
  return { entries: [...entries.slice(0, position), ...created, ...entries.slice(position)], created };
}

export const removeBlock = (entries, key) => entries.filter((entry) => entry._key !== key);

export function moveBlock(entries, key, targetIndex) {
  const from = indexOfKey(entries, key);
  const to = Math.max(0, Math.min(targetIndex, entries.length - 1));
  if (from < 0 || from === to) return entries;
  const next = entries.slice();
  const [moved] = next.splice(from, 1);
  next.splice(to, 0, moved);
  return next;
}

export function updateBlocks(entries, keys, updater) {
  const chosen = new Set(keys);
  let changed = false;
  const next = entries.map((entry) => {
    if (!chosen.has(entry._key)) return entry;
    const data = updater(entry.data);
    if (!data || data === entry.data) return entry;
    changed = true;
    return { _key: entry._key, data };
  });
  return changed ? next : entries;
}

/* gap: miejsce przed blokiem o tym numerze (liczba bloków oznacza koniec dokumentu). */
export function moveBlocks(entries, keys, gap) {
  const chosen = new Set(keys);
  const moved = entries.filter((entry) => chosen.has(entry._key));
  const rest = entries.filter((entry) => !chosen.has(entry._key));
  const position = entries.slice(0, Math.max(0, gap)).filter((entry) => !chosen.has(entry._key)).length;
  const next = [...rest.slice(0, position), ...moved, ...rest.slice(position)];
  return next.every((entry, index) => entry === entries[index]) ? entries : next;
}

/* Pierwszy blok zachowuje klucz źródłowego, więc widok nie przebudowuje reszty dokumentu. */
export function replaceBlock(entries, key, blocks) {
  const index = indexOfKey(entries, key);
  if (index < 0) return entries;
  const [first, ...rest] = blocks;
  return [...entries.slice(0, index), ...(first ? [{ _key: key, data: first }] : []), ...rest.map(createEntry), ...entries.slice(index + 1)];
}

/* ---------- Zamiana rodzaju bloku ---------- */

export const canConvert = (block) => TEXT_TYPES.includes(block.type) || LIST_TYPES.includes(block.type);

export function splitLines(runs) {
  const lines = [[]];
  runs.forEach((run) =>
    run.text.split("\n").forEach((part, index) => {
      if (index) lines.push([]);
      if (part) lines.at(-1).push({ ...run, text: part });
    }),
  );
  return lines;
}

/* Zwraca bloki zastępujące źródłowy. Warunek wyświetlania pozostaje na każdym z nich. */
export function convertBlock(block, type, level) {
  const condition = block.condition ? { condition: block.condition } : {};
  const spacing = Object.fromEntries(LIST_SPACING.filter((name) => block.format?.[name] !== undefined).map((name) => [name, block.format[name]]));
  const shared = { ...condition, ...(Object.keys(spacing).length ? { format: spacing } : {}) };
  if (TEXT_TYPES.includes(block.type) && TEXT_TYPES.includes(type)) {
    let runs = readRuns(block, "content");
    if ((type === "heading") !== (block.type === "heading")) runs = runs.map((run) => ({ ...run, bold: type === "heading" }));
    const { level: _level, ...rest } = writeRuns(block, "content", runs);
    return [{ ...rest, type, ...(type === "heading" ? { level } : {}) }];
  }
  if (TEXT_TYPES.includes(block.type) && LIST_TYPES.includes(type)) {
    const items = splitLines(readRuns(block, "content")).filter((line) => runsText(line).trim()).map((line) => listItem(normalizeRuns(line)));
    return [{ type, ...shared, items: items.length ? items : [listItem()], ...(type === "ordered_list" ? { list_styles: defaultListStyles() } : {}) }];
  }
  if (LIST_TYPES.includes(block.type) && LIST_TYPES.includes(type)) {
    const { list_styles: styles, ...rest } = block;
    return [{ ...rest, type, ...(type === "ordered_list" ? { list_styles: styles || defaultListStyles() } : {}) }];
  }
  return (block.items || []).map((_item, index) => {
    const runs = readRuns(block, `items.${index}`).map((run) => (type === "heading" ? { ...run, bold: true } : run));
    return { type, ...condition, ...(type === "heading" ? { level } : {}), format: { alignment: block.format?.alignment || "left", ...spacing }, content: runsText(runs), runs };
  });
}

/* Zamienia kilka bloków. Sąsiednie akapity stają się jedną listą, o ile mają ten sam warunek i układ. */
export function convertBlocks(entries, keys, type, level) {
  const chosen = new Set(keys);
  const result = [];
  let openList = null;
  const isText = (entry) => TEXT_TYPES.includes(entry.data.type);
  entries.forEach((entry) => {
    if (!chosen.has(entry._key) || !canConvert(entry.data) || blockIsLossy(entry.data)) {
      openList = null;
      result.push(entry);
      return;
    }
    const [first, ...rest] = convertBlock(entry.data, type, level);
    const signature = JSON.stringify([first?.condition, first?.format]);
    if (openList?.signature === signature && isText(entry)) {
      const previous = result[result.length - 1];
      result[result.length - 1] = { _key: previous._key, data: { ...previous.data, items: repairLevels([...previous.data.items, ...first.items]) } };
      return;
    }
    openList = LIST_TYPES.includes(type) && isText(entry) ? { signature } : null;
    if (first) result.push({ _key: entry._key, data: first }, ...rest.map(createEntry));
  });
  return result;
}

/* ---------- Listy ---------- */

/* Reguła serwera: pierwszy punkt na poziomie 1 i brak przeskoków o więcej niż jeden poziom. */
export function repairLevels(items) {
  let previous = -1;
  return items.map((item) => {
    const level = Math.min(itemLevel(item), previous + 1);
    previous = level;
    if (item && typeof item === "object" && item.level === level) return item;
    return { ...(item && typeof item === "object" ? item : { content: String(item ?? "") }), level };
  });
}

export function levelLimits(block, index) {
  if (!LIST_TYPES.includes(block?.type) || !block.items?.[index]) return null;
  return {
    level: itemLevel(block.items[index]),
    maximum: index === 0 ? 0 : Math.min(MAX_LIST_LEVEL, itemLevel(block.items[index - 1]) + 1),
  };
}

export function changeItemLevel(block, index, delta) {
  const limits = levelLimits(block, index);
  if (!limits) return block;
  const level = Math.max(0, Math.min(limits.level + delta, limits.maximum));
  if (level === limits.level) return block;
  return { ...block, items: repairLevels(block.items.map((item, position) => (position === index ? { ...(typeof item === "object" ? item : { content: item }), level } : item))) };
}

export function spliceItems(block, index, remove, ...added) {
  const items = block.items.slice();
  items.splice(index, remove, ...added);
  return { ...block, items: repairLevels(items) };
}

/* ---------- Tabele ---------- */

export const columnCount = (block) => Math.max(0, ...(block.rows || []).map((row) => (Array.isArray(row) ? row.length : 0)));
const emptyCell = () => ({ content: "", runs: [] });

const withSpan = (cell, rowspan, colspan) => {
  const { rowspan: _rows, colspan: _columns, ...rest } = cell && typeof cell === "object" ? cell : { content: String(cell ?? "") };
  return { ...rest, ...(rowspan > 1 ? { rowspan } : {}), ...(colspan > 1 ? { colspan } : {}) };
};
const hasSpans = (block) => coveredCells(block).size > 0;

/* Przykryte komórki nie mogą przechowywać niewidocznego tekstu. */
function clearCovered(block) {
  const covered = coveredCells(block);
  if (!covered.size) return block;
  return { ...block, rows: block.rows.map((row, r) => row.map((cell, c) => (covered.has(`rows.${r}.${c}`) ? emptyCell() : cell))) };
}

const mapSpans = (block, change) => ({
  ...block,
  rows: block.rows.map((row, r) =>
    row.map((cell, c) => {
      const span = cellSpan(cell);
      if (span.rowspan === 1 && span.colspan === 1) return cell;
      const next = change(span, r, c);
      return withSpan(cell, next.rowspan, next.colspan);
    }),
  ),
});

/* Komórka widoczna w danym miejscu siatki: ona sama albo ta, która ją przykrywa. */
export function anchorCell(block, row, column) {
  for (let r = row; r >= 0; r -= 1)
    for (let c = Math.min(column, block.rows[r].length - 1); c >= 0; c -= 1) {
      const { rowspan, colspan } = cellSpan(block.rows[r][c]);
      if (r + rowspan > row && c + colspan > column && !coveredCells(block).has(`rows.${r}.${c}`)) return [r, c];
    }
  return [row, column];
}

/* Scala komórkę z sąsiednią. Zwraca null, gdy po tej stronie nie ma komórki albo scalenie objęłoby nagłówek i treść. */
export function mergeCell(source, row, column, direction) {
  const block = { ...source, rows: evenRows(source) };
  const span = cellSpan(block.rows[row][column]);
  const area = { top: row, left: column, bottom: row + span.rowspan + (direction === "down" ? 1 : 0), right: column + span.colspan + (direction === "right" ? 1 : 0) };
  if (area.bottom > block.rows.length || area.right > block.rows[0].length) return null;
  // Obszar rośnie, dopóki przecina inne scalone komórki.
  for (let stable = false; !stable; ) {
    stable = true;
    block.rows.forEach((cells, r) =>
      cells.forEach((cell, c) => {
        const { rowspan, colspan } = cellSpan(cell);
        if (r >= area.bottom || r + rowspan <= area.top || c >= area.right || c + colspan <= area.left) return;
        const grown = { top: Math.min(area.top, r), left: Math.min(area.left, c), bottom: Math.max(area.bottom, r + rowspan), right: Math.max(area.right, c + colspan) };
        if (Object.keys(grown).every((side) => grown[side] === area[side])) return;
        Object.assign(area, grown);
        stable = false;
      }),
    );
  }
  if (block.header !== false && area.top === 0 && area.bottom > 1) return null;
  const runs = [];
  for (let r = area.top; r < area.bottom; r += 1)
    for (let c = area.left; c < area.right; c += 1) {
      const part = readRuns(block, `rows.${r}.${c}`);
      if (runsText(part).trim()) runs.push(...(runs.length ? [{ ...part[0], text: "\n" }] : []), ...part);
    }
  const path = `rows.${area.top}.${area.left}`;
  const joined = writeRuns(block, path, runs);
  const rows = joined.rows.map((cells, r) =>
    cells.map((cell, c) => {
      if (r === area.top && c === area.left) return withSpan(cell, area.bottom - area.top, area.right - area.left);
      return r >= area.top && r < area.bottom && c >= area.left && c < area.right ? emptyCell() : cell;
    }),
  );
  return { block: { ...joined, rows }, row: area.top, column: area.left };
}

export const splitCell = (block, row, column) => ({
  ...block,
  rows: block.rows.map((cells, r) => (r === row ? cells.map((cell, c) => (c === column ? withSpan(cell, 1, 1) : cell)) : cells)),
});

/* Wiersz nagłówka jest osobną częścią tabeli w PDF, więc nie może być scalony z treścią. */
export const setTableHeader = (block, header) => ({ ...(header ? mapSpans(block, (span, r) => (r === 0 ? { ...span, rowspan: 1 } : span)) : block), header });

/* Wiersze różnej długości ze starszych dokumentów są wyrównywane dopiero przy zmianie kolumn. */
const evenRows = (block) => {
  const columns = columnCount(block);
  return block.rows.map((row) => [...row, ...Array.from({ length: columns - row.length }, emptyCell)]);
};

export function insertRow(block, index, source = null) {
  const next = hasSpans(block) ? mapSpans(block, (span, r) => (r < index && index < r + span.rowspan ? { ...span, rowspan: span.rowspan + 1 } : span)) : { ...block };
  const added = source ? structuredClone(source).map((cell) => (cellSpan(cell).rowspan > 1 ? withSpan(cell, 1, cellSpan(cell).colspan) : cell)) : Array.from({ length: columnCount(block) || 1 }, emptyCell);
  next.rows = [...next.rows.slice(0, index), added, ...next.rows.slice(index)];
  return clearCovered(next);
}

export function removeRow(block, index) {
  if (block.rows.length < 2) return block;
  if (!hasSpans(block)) return { ...block, rows: block.rows.filter((_row, position) => position !== index) };
  // Scalona komórka zaczynająca się w usuwanym wierszu przechodzi do następnego.
  const rows = block.rows.map((row) => row.slice());
  rows[index].forEach((cell, column) => {
    const span = cellSpan(cell);
    if (span.rowspan > 1) rows[index + 1][column] = withSpan(cell, span.rowspan - 1, span.colspan);
  });
  const shrunk = mapSpans({ ...block, rows }, (span, r) => (r < index && index < r + span.rowspan ? { ...span, rowspan: span.rowspan - 1 } : span));
  const next = { ...shrunk, rows: shrunk.rows.filter((_row, position) => position !== index) };
  return clearCovered(next.header !== false ? setTableHeader(next, next.header ?? true) : next);
}

const rowIsJoined = (block, index) =>
  block.rows.some((row, r) => row.some((cell) => cellSpan(cell).rowspan > 1 && r <= index && index < r + cellSpan(cell).rowspan));

export function moveRow(block, index, delta) {
  const target = index + delta;
  if (target < 0 || target >= block.rows.length || rowIsJoined(block, index) || rowIsJoined(block, target)) return block;
  const rows = block.rows.slice();
  [rows[index], rows[target]] = [rows[target], rows[index]];
  return { ...block, rows };
}

/* Szerokości w procentach o sumie 100, co najmniej 5% na kolumnę. */
export function roundWidths(widths) {
  const safe = widths.map((width) => Math.max(5, Number(width) || 0));
  const total = safe.reduce((sum, width) => sum + width, 0);
  return safe.map((width) => Math.round((width * 1000) / total) / 10);
}

export function insertColumn(block, index) {
  const columns = columnCount(block);
  const even = { ...block, rows: evenRows(block) };
  const source = hasSpans(block) ? mapSpans(even, (span, _r, c) => (c < index && index < c + span.colspan ? { ...span, colspan: span.colspan + 1 } : span)) : even;
  const next = { ...block, rows: source.rows.map((row) => [...row.slice(0, index), emptyCell(), ...row.slice(index)]) };
  if (block.column_widths) {
    const widths = block.column_widths.map((width) => (width * columns) / (columns + 1));
    widths.splice(index, 0, 100 / (columns + 1));
    next.column_widths = roundWidths(widths);
  }
  if (block.column_alignments) next.column_alignments = [...block.column_alignments.slice(0, index), "left", ...block.column_alignments.slice(index)];
  return next;
}

export function removeColumn(block, index) {
  if (columnCount(block) < 2) return block;
  const without = (list) => list.filter((_item, position) => position !== index);
  let source = { ...block, rows: evenRows(block).map((row) => row.slice()) };
  if (hasSpans(block)) {
    source.rows.forEach((row) => {
      const span = cellSpan(row[index]);
      if (span.colspan > 1) row[index + 1] = withSpan(row[index], span.rowspan, span.colspan - 1);
    });
    source = mapSpans(source, (span, _r, c) => (c < index && index < c + span.colspan ? { ...span, colspan: span.colspan - 1 } : span));
  }
  const next = { ...block, rows: source.rows.map(without) };
  if (block.column_widths) next.column_widths = roundWidths(without(block.column_widths));
  if (block.column_alignments) next.column_alignments = without(block.column_alignments);
  return next;
}

export function setColumnWidth(block, index, value) {
  const columns = columnCount(block);
  const widths = block.column_widths || Array(columns).fill(100 / columns);
  const width = Math.max(5, Math.min(Number(value) || 0, 100 - 5 * (columns - 1)));
  const others = widths.reduce((sum, item, position) => (position === index ? sum : sum + item), 0) || 1;
  return { ...block, column_widths: roundWidths(widths.map((item, position) => (position === index ? width : (item * (100 - width)) / others))) };
}

export function setColumnAlignment(block, index, alignment) {
  const alignments = (block.column_alignments || Array(columnCount(block)).fill("left")).slice();
  alignments[index] = alignment;
  return { ...block, column_alignments: alignments };
}

/* ---------- Paragrafy ---------- */

const SECTION_NUMBER_RE = /§\s*(\d+)/;

export const sectionNumbers = (entries) =>
  entries.filter((entry) => entry.data.type === "agreement_section").map((entry) => Number(SECTION_NUMBER_RE.exec(readText(entry.data, "number"))?.[1]) || 0);

export const nextSectionNumber = (entries) => Math.max(0, ...sectionNumbers(entries)) + 1;

/* Odwołania typu „§ 3” w treści. Numeracja ich nie zmienia, więc użytkownik musi o nich wiedzieć. */
export const sectionReferences = (entries) =>
  entries
    .filter((entry) => entry.data.type !== "agreement_section")
    .reduce((count, entry) => count + textPaths(entry.data).reduce((sum, path) => sum + (readText(entry.data, path).match(/§\s*\d+/g)?.length || 0), 0), 0);

export function renumberSections(entries) {
  let number = 0;
  return entries.map((entry) => {
    if (entry.data.type !== "agreement_section") return entry;
    number += 1;
    const current = readText(entry.data, "number");
    const next = SECTION_NUMBER_RE.test(current) ? current.replace(SECTION_NUMBER_RE, `§ ${number}`) : `§ ${number}.`;
    return next === current ? entry : { _key: entry._key, data: writeRuns(entry.data, "number", [{ text: next }]) };
  });
}

/* ---------- Pozostałe ---------- */

/* Puste akapity i punkty powstają przy pisaniu (Enter) i nie mają treści, a serwer ich nie przyjmuje. */
export function dropEmptyText(entries) {
  let removed = 0;
  const isEmpty = (block, path) => !readText(block, path).trim();
  const result = entries.flatMap((entry) => {
    const block = entry.data;
    if (block.type === "paragraph" && isEmpty(block, "content")) {
      removed += 1;
      return [];
    }
    if (!LIST_TYPES.includes(block.type) || !Array.isArray(block.items)) return [entry];
    const items = block.items.filter((_item, index) => !isEmpty(block, `items.${index}`));
    if (items.length === block.items.length) return [entry];
    removed += block.items.length - items.length;
    return items.length ? [{ _key: entry._key, data: { ...block, items: repairLevels(items) } }] : [];
  });
  return { entries: removed ? result : entries, removed };
}

/* Wartość null usuwa ustawienie, czyli przywraca odstęp domyślny. */
export function setSpacing(block, name, value) {
  const { [name]: _previous, ...format } = block.format || {};
  if (LIST_TYPES.includes(block.type) && !LIST_SPACING.includes(name)) return block;
  const next = value === null ? format : { ...format, [name]: value };
  if (Object.keys(next).length) return { ...block, format: next };
  const { format: _format, ...rest } = block;
  return rest;
}

export const alignBlock = (block, alignment) => {
  const { alignment: _legacy, ...rest } = block;
  return { ...rest, format: { ...(block.format || {}), alignment } };
};
