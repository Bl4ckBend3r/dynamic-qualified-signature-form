/*
 * Kopiowanie całych bloków, także między dokumentami i kartami.
 * Dane ze schowka są niezaufane: przyjmowane są wyłącznie znane rodzaje bloków, a treść i tak sprawdza serwer przy podglądzie i zapisie.
 */
import { createEntry, LIST_TYPES, readRuns, readText, serializeDocument, textFormat, textPaths, TEXT_TYPES } from "./model.js";
import { blockLabel, listMarkers } from "./catalog.js";
import { h } from "./dom.js";

export const BLOCKS_MIME = "application/x-document-builder-blocks+json";
const MAX_LENGTH = 5_000_000;
const LIST_KEYS = ["items", "runs", "rows", "fields", "columns", "criteria", "column_widths", "column_alignments"];

function runsToNodes(runs) {
  return runs.flatMap((run) =>
    run.text.split("\n").flatMap((text, index) => {
      let node = document.createTextNode(text);
      [["underline", "u"], ["strike", "s"], ["italic", "em"], ["bold", "strong"]].forEach(([mark, tag]) => {
        if (run[mark]) node = h(tag, {}, node);
      });
      if (run.script) node = h(run.script === "super" ? "sup" : "sub", {}, node);
      return index ? [h("br"), node] : [node];
    }),
  );
}

/* Wersja dla innych programów (np. Worda): prosty HTML bez stylów edytora. */
function blockNode(block) {
  const content = (path) => runsToNodes(readRuns(block, path));
  if (TEXT_TYPES.includes(block.type)) return h(block.type === "heading" ? `h${Math.max(1, Math.min(Number(block.level) || 2, 3))}` : "p", { style: `text-align: ${textFormat(block).alignment}` }, content("content"));
  if (LIST_TYPES.includes(block.type)) {
    const markers = listMarkers(block);
    return h("div", {}, block.items.map((_item, index) => h("p", {}, `${markers[index]} `, content(`items.${index}`))));
  }
  if (block.type === "table") {
    const visible = new Set(textPaths(block));
    return h("table", {}, h("tbody", {}, block.rows.map((row, r) => h("tr", {}, row.map((cell, c) => visible.has(`rows.${r}.${c}`) && h("td", { rowspan: cell?.rowspan, colspan: cell?.colspan }, content(`rows.${r}.${c}`)))))));
  }
  const paths = textPaths(block);
  return h("p", {}, paths.length ? paths.map((path) => readText(block, path)).join(" ") : `[${blockLabel(block)}]`);
}

const blockPlainText = (block) => {
  const paths = textPaths(block);
  if (block.type === "table") return block.rows.map((row, r) => row.map((_cell, c) => (paths.includes(`rows.${r}.${c}`) ? readText(block, `rows.${r}.${c}`) : "")).join("\t")).join("\n");
  const markers = LIST_TYPES.includes(block.type) ? listMarkers(block).map((marker) => `${marker} `) : [];
  return paths.map((path, index) => `${markers[index] || ""}${readText(block, path)}`).join(block.type === "agreement_section" ? " " : "\n");
};

export function writeBlocks(transfer, blocks) {
  transfer.setData(BLOCKS_MIME, serializeDocument({}, blocks.map(createEntry)));
  transfer.setData("text/html", h("div", {}, blocks.map(blockNode)).outerHTML);
  transfer.setData("text/plain", blocks.map(blockPlainText).filter(Boolean).join("\n"));
}

/* Zwraca null, gdy w schowku nie ma bloków edytora. */
export function readBlocks(transfer, allowedTypes) {
  const source = transfer.getData(BLOCKS_MIME);
  if (!source || source.length > MAX_LENGTH) return null;
  let blocks;
  try {
    ({ blocks } = JSON.parse(source));
  } catch (_error) {
    return null;
  }
  if (!Array.isArray(blocks)) return null;
  const isList = (value) => value === undefined || Array.isArray(value);
  const valid = blocks.filter(
    (block) => block && typeof block === "object" && allowedTypes.has(block.type) && LIST_KEYS.every((name) => isList(block[name])) && (block.rows || []).every(Array.isArray),
  );
  return { blocks: valid, skipped: blocks.length - valid.length };
}
