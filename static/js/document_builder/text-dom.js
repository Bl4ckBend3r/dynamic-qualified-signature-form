/*
 * Odwzorowanie fragmentów tekstu w polu contenteditable i z powrotem oraz pozycje karetki.
 *
 * Pozycja to liczba znaków modelu od początku pola. Nie zależy od podziału na węzły,
 * więc przetrwa zmianę formatowania i odświeżenie widoku.
 */
import { MARKS, normalizeRuns, TEXT_VALUES, runsText, stripMarkers, tokenName, tokenRanges } from "./model.js";
import { h } from "./dom.js";

/* Skrót formatowania, np. „bold size-14”. Jest zapisem w DOM i nazwą klas w jednym. */
const VALUE_NAMES = Object.keys(TEXT_VALUES);
const marksCode = (run) => [...MARKS.filter((mark) => run[mark]), ...VALUE_NAMES.filter((name) => run[name]).map((name) => `${name}-${run[name]}`)].join(" ");
const codeValue = (codes, name) => TEXT_VALUES[name].find((value) => codes.includes(`${name}-${value}`));

function tokenNode(text, describe) {
  const name = tokenName(text);
  const info = name ? describe(name) : null;
  const state = name ? (info?.known ? "" : " is-unknown") : " is-expression";
  const title = name ? `${info?.known ? info.label : "Nieznana zmienna"}: ${text}` : `Wyrażenie szablonu: ${text}`;
  return h(
    "span",
    {
      class: `db-token${state}${info?.repeatable ? " is-repeatable-variable" : ""}`,
      contenteditable: "false",
      "data-builder-token": name || "expression",
      "data-label": info?.label || name || text,
      title,
    },
    text,
  );
}

function appendText(parent, text, describe) {
  let cursor = 0;
  tokenRanges(text).forEach((token) => {
    if (token.start > cursor) parent.append(text.slice(cursor, token.start));
    parent.append(tokenNode(token.text, describe));
    cursor = token.end;
  });
  if (cursor < text.length) parent.append(text.slice(cursor));
}

export function renderRuns(element, runs, describe) {
  const fragment = document.createDocumentFragment();
  runs.forEach((run) => {
    const marks = marksCode(run);
    if (!marks) {
      appendText(fragment, run.text, describe);
      return;
    }
    const classes = marks.split(" ").map((code) => ` is-${code}`).join("");
    const span = h("span", { class: `document-builder-run${classes}`, "data-builder-run": marks });
    appendText(span, run.text, describe);
    fragment.append(span);
  });
  const text = runsText(runs);
  // Przeglądarka nie rysuje pustego ostatniego wiersza bez wypełniacza.
  if (!text || text.endsWith("\n")) fragment.append(h("br", { "data-builder-filler": true }));
  element.replaceChildren(fragment);
}

const isToken = (node) => node.nodeType === Node.ELEMENT_NODE && node.hasAttribute("data-builder-token");
const isFiller = (node, element) =>
  node.nodeName === "BR" && (node.hasAttribute("data-builder-filler") || !node.nextSibling) && (node.parentNode === element ? !node.nextSibling : true);

/* Przeglądarka potrafi sama dodać <b> lub styl, np. przy pisaniu po usunięciu pogrubionego tekstu. */
function elementMarks(node, inherited) {
  if (node.hasAttribute("data-builder-run")) {
    const own = node.getAttribute("data-builder-run").split(" ");
    return {
      ...Object.fromEntries(MARKS.map((mark) => [mark, Boolean(inherited[mark]) || own.includes(mark)])),
      ...Object.fromEntries(VALUE_NAMES.map((name) => [name, codeValue(own, name) ?? inherited[name]])),
    };
  }
  const tag = node.tagName;
  const { fontWeight, fontStyle, textDecorationLine, textDecoration } = node.style;
  return {
    ...inherited,
    bold: fontWeight ? fontWeight === "bold" || Number(fontWeight) >= 600 : inherited.bold || tag === "B" || tag === "STRONG",
    italic: fontStyle ? fontStyle === "italic" : inherited.italic || tag === "I" || tag === "EM",
    underline: inherited.underline || tag === "U" || /underline/.test(textDecorationLine || textDecoration || ""),
  };
}

export function readDom(element) {
  const runs = [];
  const walk = (node, marks) => {
    if (node.nodeType === Node.TEXT_NODE) {
      runs.push({ ...marks, text: node.nodeValue });
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    if (node.nodeName === "BR") {
      if (!isFiller(node, element)) runs.push({ ...marks, text: "\n" });
      return;
    }
    if (isToken(node)) {
      runs.push({ ...marks, text: node.textContent });
      return;
    }
    const next = elementMarks(node, marks);
    node.childNodes.forEach((child) => walk(child, next));
  };
  element.childNodes.forEach((node) => walk(node, { bold: false, italic: false, underline: false }));
  return normalizeRuns(runs);
}

/* Skrót budowy pola. Gdy DOM różni się od modelu tylko tekstem, nie trzeba go odtwarzać. */
function domShape(element) {
  let shape = "";
  const walk = (node) => {
    if (node.nodeType === Node.TEXT_NODE) {
      if (node.nodeValue && !shape.endsWith("t")) shape += "t";
    } else if (isToken(node)) shape += `<${node.textContent}>`;
    else if (node.nodeName === "BR") shape += "_";
    else if (node.nodeType === Node.ELEMENT_NODE && node.hasAttribute("data-builder-run")) {
      shape += `(${node.getAttribute("data-builder-run")}:`;
      node.childNodes.forEach(walk);
      shape += ")";
    } else shape += "?";
  };
  element.childNodes.forEach(walk);
  return shape;
}

function runsShape(runs) {
  const text = (value) => {
    let shape = "";
    let cursor = 0;
    tokenRanges(value).forEach((token) => {
      if (token.start > cursor) shape += "t";
      shape += `<${token.text}>`;
      cursor = token.end;
    });
    return cursor < value.length ? `${shape}t` : shape;
  };
  const all = runsText(runs);
  return runs.map((run) => (marksCode(run) ? `(${marksCode(run)}:${text(run.text)})` : text(run.text))).join("") + (!all || all.endsWith("\n") ? "_" : "");
}

export const matchesRuns = (element, runs) => domShape(element) === runsShape(runs);

/* ---------- Karetka ---------- */

const lengthBefore = (element, node, offset) => {
  const range = document.createRange();
  range.setStart(element, 0);
  range.setEnd(node, offset);
  return stripMarkers(range.toString()).length;
};

export function readOffsets(element) {
  const selection = window.getSelection();
  if (!selection?.rangeCount) return null;
  const range = selection.getRangeAt(0);
  if (!element.contains(range.startContainer) || !element.contains(range.endContainer)) return null;
  const start = lengthBefore(element, range.startContainer, range.startOffset);
  return { start, end: range.collapsed ? start : lengthBefore(element, range.endContainer, range.endOffset) };
}

function positionAt(element, offset) {
  let remaining = Math.max(0, offset);
  let last = { node: element, offset: 0 };
  const leaves = [];
  const collect = (node) => {
    if (node.nodeType === Node.TEXT_NODE || isToken(node)) leaves.push(node);
    else node.childNodes?.forEach(collect);
  };
  element.childNodes.forEach(collect);
  for (let index = 0; index < leaves.length; index += 1) {
    const node = leaves[index];
    const length = stripMarkers(node.textContent).length;
    if (isToken(node)) {
      const position = [...node.parentNode.childNodes].indexOf(node);
      if (remaining === 0) return index && last.node.nodeType === Node.TEXT_NODE ? last : { node: node.parentNode, offset: position };
      last = { node: node.parentNode, offset: position + 1 };
      if (remaining <= length) {
        // Początek następnego tekstu daje pewniejszą karetkę niż miejsce między elementami.
        const next = leaves[index + 1];
        return next?.nodeType === Node.TEXT_NODE && next.parentNode === node.parentNode ? { node: next, offset: 0 } : last;
      }
    } else {
      if (remaining <= length) return { node, offset: Math.min(remaining, node.nodeValue.length) };
      last = { node, offset: node.nodeValue.length };
    }
    remaining -= length;
  }
  return last;
}

export function writeOffsets(element, start, end = start) {
  const range = document.createRange();
  const from = positionAt(element, start);
  const to = end === start ? from : positionAt(element, end);
  range.setStart(from.node, from.offset);
  range.setEnd(to.node, to.offset);
  const selection = window.getSelection();
  selection.removeAllRanges();
  selection.addRange(range);
}

/* Zakres DOM bez zmiany zaznaczenia, używany przez wyszukiwanie. */
export function rangeFor(element, start, end) {
  const range = document.createRange();
  const from = positionAt(element, start);
  const to = positionAt(element, end);
  range.setStart(from.node, from.offset);
  range.setEnd(to.node, to.offset);
  return range;
}

export function caretRect(element) {
  const selection = window.getSelection();
  if (!selection?.rangeCount) return element.getBoundingClientRect();
  const range = selection.getRangeAt(0).cloneRange();
  range.collapse(true);
  return range.getClientRects()[0] || element.getBoundingClientRect();
}
