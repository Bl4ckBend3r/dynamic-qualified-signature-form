/*
 * Model dokumentu: fragmenty tekstu (runs), posiadacze tekstu i serializacja.
 *
 * Blok wczytany z serwera pozostaje nietknięty, dopóki użytkownik go nie zmieni. Starszy zapis
 * (HTML w polu content, komórki tabel jako napisy) jest tylko odczytywany do wyświetlenia,
 * więc otwarcie i zapis bez zmian oddaje dokładnie tę samą definicję.
 */
const BASE_MARKS = ["bold", "italic", "underline"];
export const MARKS = [...BASE_MARKS, "strike"];
/* Wartości dozwolone przez serwer (document_builder_service.py). Brak wartości oznacza wygląd domyślny. */
export const TEXT_VALUES = {
  script: ["super", "sub"],
  size: [8, 9, 10, 11, 12, 14, 16, 18, 20, 24, 28],
  color: ["black", "gray", "navy", "blue", "green", "red"],
};
const VALUE_NAMES = Object.keys(TEXT_VALUES);
export const SPACING_LIMITS = { line_spacing: [1, 3], space_before: [0, 72], space_after: [0, 72], indent_mm: [0, 80], first_line_mm: [0, 40] };
export const LIST_SPACING = ["line_spacing", "space_before", "space_after"];
export const ALIGNMENTS = ["left", "center", "right", "justify"];
export const TEXT_TYPES = ["heading", "paragraph", "statement"];
export const LIST_TYPES = ["ordered_list", "bullet_list"];
export const MAX_LIST_LEVEL = 3;
export const MAX_BLOCKS = 500;

const TOKEN_RE = /\{\{[\s\S]*?\}\}|\{%[\s\S]*?%\}|\{#[\s\S]*?#\}/g;
const SIMPLE_TOKEN_RE = /^\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}$/;
// Znaczniki karetki pozostawiane przez przeglądarki. Zwykłe i twarde spacje są treścią.
const EDITOR_MARKERS_RE = /[\u0000\u200B\u200C\u200D\u2060\uFEFF]/g;

let keyCounter = 0;
export const createEntry = (data) => ({ _key: `b${(keyCounter += 1)}`, data });

export const stripMarkers = (text) => String(text ?? "").replace(EDITOR_MARKERS_RE, "");
export const tokenName = (token) => SIMPLE_TOKEN_RE.exec(token)?.[1] || "";
export const tokenRanges = (text) =>
  [...text.matchAll(TOKEN_RE)].map((match) => ({ start: match.index, end: match.index + match[0].length, text: match[0] }));
export const runsText = (runs) => runs.map((run) => run.text).join("");
/* Dodatkowe formatowanie jest zapisywane tylko wtedy, gdy zostało użyte, więc starsze fragmenty się nie zmieniają. */
export function plainRun(text, marks = {}) {
  const run = { text, bold: marks.bold === true, italic: marks.italic === true, underline: marks.underline === true };
  if (marks.strike === true) run.strike = true;
  VALUE_NAMES.forEach((name) => {
    if (TEXT_VALUES[name].includes(marks[name])) run[name] = marks[name];
  });
  return run;
}
const sameMarks = (a, b) => MARKS.every((mark) => Boolean(a[mark]) === Boolean(b[mark])) && VALUE_NAMES.every((name) => a[name] === b[name]);
export const sameRuns = (a, b) =>
  a === b || (Boolean(a) && Boolean(b) && a.length === b.length && a.every((run, index) => run.text === b[index].text && sameMarks(run, b[index])));

export function normalizeRuns(source) {
  const result = [];
  (Array.isArray(source) ? source : []).forEach((item) => {
    if (!item || typeof item !== "object") return;
    const run = plainRun(stripMarkers(item.text), item);
    if (!run.text) return;
    const previous = result.at(-1);
    if (previous && sameMarks(previous, run)) previous.text += run.text;
    else result.push(run);
  });
  return result;
}

/* ---------- Starszy zapis HTML ---------- */

const SUPPORTED_HTML = new Set(["strong", "b", "em", "i", "u", "br", "span"]);
const UNDERLINE_CLASSES = ["document-inline-underline", "document-text-underline"];
const isUnderlineSpan = (node) => UNDERLINE_CLASSES.some((name) => node.classList.contains(name));

// Zawartość <template> jest obojętna: skrypty się nie wykonują, a obrazy się nie pobierają.
const parseHtml = (html) => {
  const template = document.createElement("template");
  template.innerHTML = String(html ?? "");
  return template.content;
};

function htmlToRuns(html, marks = {}) {
  const runs = [];
  const walk = (node, style) => {
    if (node.nodeType === Node.TEXT_NODE) runs.push({ ...style, text: node.nodeValue.replace(/[ \t]*\r?\n\s*/g, " ") });
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    const tag = node.tagName.toLowerCase();
    if (tag === "br") {
      runs.push({ ...style, text: "\n" });
      return;
    }
    const next = {
      bold: style.bold || tag === "strong" || tag === "b",
      italic: style.italic || tag === "em" || tag === "i",
      underline: style.underline || tag === "u" || isUnderlineSpan(node),
    };
    node.childNodes.forEach((child) => walk(child, next));
  };
  parseHtml(html).childNodes.forEach((node) => walk(node, { bold: marks.bold === true, italic: marks.italic === true, underline: marks.underline === true }));
  return normalizeRuns(runs);
}

/* Czy edycja tekstu usunęłaby formatowanie, którego model fragmentów nie zna (np. odnośniki, kolory)? */
function htmlIsLossy(html, { plain = false } = {}) {
  if (!String(html ?? "").includes("<")) return false;
  return [...parseHtml(html).querySelectorAll("*")].some((node) => {
    const tag = node.tagName.toLowerCase();
    if (plain || !SUPPORTED_HTML.has(tag)) return true;
    if ([...node.attributes].some((attribute) => attribute.name !== "class")) return true;
    return tag === "span" && !isUnderlineSpan(node);
  });
}

const escapeText = (text) =>
  text
    .split(/(\{\{[\s\S]*?\}\}|\{%[\s\S]*?%\}|\{#[\s\S]*?#\})/)
    .map((part, index) => (index % 2 ? part : part.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")))
    .join("");

/* ---------- Posiadacze tekstu ---------- */

/* rich – fragmenty z formatowaniem; html – napis HTML bez formatowania; label – zwykły napis. */
export const holderKind = (path) => (/^(content$|items\.|rows\.)/.test(path) ? "rich" : path === "number" || path === "title" ? "html" : "label");

export const cellSpan = (cell) => ({ rowspan: Math.max(1, Number(cell?.rowspan) || 1), colspan: Math.max(1, Number(cell?.colspan) || 1) });

/* Ścieżki komórek przykrytych scaleniem. Siatka tabeli pozostaje prostokątna, więc numer kolumny zawsze odpowiada pozycji w wierszu. */
const coveredCache = new WeakMap();
export function coveredCells(block) {
  const rows = block.rows || [];
  if (!coveredCache.has(rows)) {
    const covered = new Set();
    rows.forEach((row, r) =>
      (Array.isArray(row) ? row : []).forEach((cell, c) => {
        const { rowspan, colspan } = cellSpan(cell);
        for (let y = r; y < Math.min(r + rowspan, rows.length); y += 1)
          for (let x = c; x < Math.min(c + colspan, rows[y].length); x += 1) if (y !== r || x !== c) covered.add(`rows.${y}.${x}`);
      }),
    );
    coveredCache.set(rows, covered);
  }
  return coveredCache.get(rows);
}

export function textPaths(block) {
  if (TEXT_TYPES.includes(block.type)) return ["content"];
  if (LIST_TYPES.includes(block.type)) return (block.items || []).map((_item, index) => `items.${index}`);
  if (block.type === "table") {
    const covered = coveredCells(block);
    return (block.rows || []).flatMap((row, rowIndex) => (Array.isArray(row) ? row : []).map((_cell, cellIndex) => `rows.${rowIndex}.${cellIndex}`)).filter((path) => !covered.has(path));
  }
  if (block.type === "agreement_section") return ["number", "title"];
  if (["signatures", "dotted_fields"].includes(block.type)) return ["left_label", "right_label"];
  if (block.type === "participant_signature") return ["label"];
  return [];
}

const holderValue = (block, path) => {
  if (path === "content") return block;
  const [root, first, second] = path.split(".");
  if (root === "items") return block.items?.[Number(first)];
  if (root === "rows") return block.rows?.[Number(first)]?.[Number(second)];
  return block[path];
};

export function textFormat(block) {
  const raw = block.format && typeof block.format === "object" ? block.format : {};
  return {
    alignment: [raw.alignment, block.alignment].find((value) => ALIGNMENTS.includes(value)) || "left",
    bold: "bold" in raw ? raw.bold === true : block.type === "heading",
    italic: raw.italic === true,
    underline: raw.underline === true,
  };
}

const runsCache = new WeakMap();

export function readRuns(block, path) {
  let cached = runsCache.get(block);
  if (!cached) runsCache.set(block, (cached = new Map()));
  if (cached.has(path)) return cached.get(path);
  const value = holderValue(block, path);
  const kind = holderKind(path);
  let runs;
  if (kind === "label") runs = normalizeRuns([{ text: String(value ?? "") }]);
  else if (kind === "html") runs = normalizeRuns([{ text: runsText(htmlToRuns(value)) }]);
  else if (Array.isArray(value?.runs)) runs = normalizeRuns(value.runs);
  else runs = htmlToRuns(value && typeof value === "object" ? value.content : value, path === "content" ? textFormat(block) : {});
  cached.set(path, runs);
  return runs;
}

export const readText = (block, path) => runsText(readRuns(block, path));

function holderIsLossy(block, path) {
  const kind = holderKind(path);
  if (kind === "label") return false;
  const value = holderValue(block, path);
  if (kind === "html") return htmlIsLossy(value, { plain: true });
  if (Array.isArray(value?.runs)) return false;
  return htmlIsLossy(value && typeof value === "object" ? value.content : value);
}

const lossyCache = new WeakMap();
export function blockIsLossy(block) {
  if (!lossyCache.has(block)) lossyCache.set(block, textPaths(block).some((path) => holderIsLossy(block, path)));
  return lossyCache.get(block);
}

const replaceAt = (list, index, value) => list.map((item, position) => (position === index ? value : item));

export function writeRuns(block, path, source) {
  const runs = normalizeRuns(source);
  const content = runsText(runs);
  const kind = holderKind(path);
  if (kind === "label") return { ...block, [path]: content.replace(/\n/g, " ") };
  if (kind === "html") return { ...block, [path]: escapeText(content.replace(/\n/g, " ")) };
  if (path === "content") {
    // Formatowanie całego bloku ze starszych dokumentów zostało już przeniesione do fragmentów.
    const { alignment: _legacy, ...rest } = block;
    const { bold: _b, italic: _i, underline: _u, ...format } = block.format || {};
    return { ...rest, format: { ...format, alignment: textFormat(block).alignment }, content, runs };
  }
  const [root, first, second] = path.split(".").map((part, index) => (index ? Number(part) : part));
  const current = holderValue(block, path);
  const holder = { ...(current && typeof current === "object" ? current : {}), content, runs };
  if (root === "items") return { ...block, items: replaceAt(block.items, first, { level: 0, ...holder }) };
  return { ...block, rows: replaceAt(block.rows, first, replaceAt(block.rows[first], second, holder)) };
}

/* ---------- Operacje na fragmentach ---------- */

export function sliceRuns(runs, start, end) {
  const result = [];
  let cursor = 0;
  runs.forEach((run) => {
    const from = Math.max(start, cursor);
    const to = Math.min(end, cursor + run.text.length);
    if (from < to) result.push({ ...run, text: run.text.slice(from - cursor, to - cursor) });
    cursor += run.text.length;
  });
  return result;
}

export const replaceRange = (runs, start, end, inserted) =>
  normalizeRuns([...sliceRuns(runs, 0, start), ...inserted, ...sliceRuns(runs, end, Infinity)]);

export function marksAt(runs, offset) {
  let cursor = 0;
  for (const run of runs) {
    cursor += run.text.length;
    if (offset <= cursor) return plainRun("", run);
  }
  return plainRun("", runs.at(-1));
}

/* Zmienna jest niepodzielna: zaznaczenie jej części obejmuje całą. */
export function snapToTokens(text, start, end) {
  let [from, to] = [start, end];
  tokenRanges(text).forEach((token) => {
    if (from > token.start && from < token.end) from = token.start;
    if (to > token.start && to < token.end) to = token.end;
  });
  return { start: from, end: Math.max(from, to) };
}

export function marksInRange(runs, start, end) {
  return start === end ? marksAt(runs, start) : commonMarks(sliceRuns(runs, start, end));
}

/* Wspólne formatowanie fragmentów; null oznacza różne wartości w zaznaczeniu. */
export function commonMarks(selected) {
  const marks = Object.fromEntries(MARKS.map((mark) => [mark, selected.length > 0 && selected.every((run) => run[mark] === true)]));
  VALUE_NAMES.forEach((name) => {
    const value = selected[0]?.[name];
    marks[name] = selected.every((run) => run[name] === value) ? value : null;
  });
  return marks;
}

/* Odstępy i interlinia zapisane w bloku; pominięte wartości oznaczają układ domyślny. */
export const spacingOf = (block) =>
  Object.fromEntries(
    Object.entries(SPACING_LIMITS)
      .map(([name, [minimum, maximum]]) => [name, block.format?.[name], minimum, maximum])
      .filter(([, value, minimum, maximum]) => typeof value === "number" && value >= minimum && value <= maximum)
      .map(([name, value]) => [name, value]),
  );

export const applyMark = (runs, start, end, mark, value) =>
  replaceRange(runs, start, end, sliceRuns(runs, start, end).map((run) => ({ ...run, [mark]: value })));

/* ---------- Dokument ---------- */

export function parseDocument(value, documentType) {
  const source = value && typeof value === "object" && !Array.isArray(value) ? value : {};
  const { blocks, ...meta } = source;
  return {
    meta: { ...meta, version: 1, document_type: documentType },
    entries: (Array.isArray(blocks) ? blocks : []).filter((block) => block && typeof block === "object" && !Array.isArray(block)).map(createEntry),
  };
}

const jsonCache = new WeakMap();
const blockJson = (block) => {
  let json = jsonCache.get(block);
  if (json === undefined) jsonCache.set(block, (json = JSON.stringify(block)));
  return json;
};

/* Po zmianie jednego bloku serializowany jest tylko ten blok; pozostałe pochodzą z pamięci podręcznej. */
export const serializeDocument = (meta, entries) =>
  `${JSON.stringify(meta).slice(0, -1)}${Object.keys(meta).length ? "," : ""}"blocks":[${entries.map((entry) => blockJson(entry.data)).join(",")}]}`;

export const blockText = (block) =>
  textPaths(block)
    .map((path) => readText(block, path).trim())
    .filter(Boolean)
    .join(" · ");
