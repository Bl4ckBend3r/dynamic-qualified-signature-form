/*
 * Wklejanie z Worda, Dokumentów Google, LibreOffice i zwykłego tekstu.
 * HTML ze schowka jest tylko czytany w obojętnym dokumencie (DOMParser) i zamieniany na bloki modelu.
 * Do edytora nie trafia żaden wklejony element, styl, odnośnik ani zasób.
 */
import { LIST_TYPES, normalizeRuns, runsText, tokenName } from "./model.js";
import { defaultListStyles, listItem, paragraphOf } from "./catalog.js";
import { repairLevels } from "./operations.js";

const MAX_LENGTH = 2_000_000;
const SKIPPED = new Set(["script", "style", "head", "meta", "link", "title", "object", "embed", "iframe", "svg", "img", "template", "noscript"]);
const BLOCK_TAGS = new Set(["p", "div", "section", "article", "main", "header", "footer", "blockquote", "pre", "address", "figure", "center", "dd", "dt", "dl", "body"]);
const WORD_MARKER = /mso-list:\s*ignore/i;
const WORD_LIST = /mso-list:\s*l\d+\s+level(\d+)/i;

/* Proste zmienne zostają; instrukcje, komentarze i wyrażenia Jinja są usuwane. */
export function cleanTemplate(text) {
  let removed = 0;
  const cleaned = text.replace(/\{\{[\s\S]*?\}\}|\{%[\s\S]*?%\}|\{#[\s\S]*?#\}/g, (token) => {
    if (tokenName(token)) return token;
    removed += 1;
    return "";
  });
  return { text: cleaned, removed };
}

const collapse = (text) => text.replace(/[\s\u00a0]+/g, " ");

function marksOf(node, inherited) {
  const tag = node.tagName.toLowerCase();
  const { fontWeight, fontStyle, textDecoration, textDecorationLine } = node.style;
  return {
    bold: fontWeight ? fontWeight === "bold" || Number(fontWeight) >= 600 : inherited.bold || tag === "b" || tag === "strong",
    italic: fontStyle ? fontStyle === "italic" : inherited.italic || tag === "i" || tag === "em",
    underline: inherited.underline || tag === "u" || /underline/.test(`${textDecorationLine} ${textDecoration}`),
  };
}

const trimRuns = (runs) => {
  const result = normalizeRuns(runs).map((run) => ({ ...run, text: run.text.replace(/ *\n */g, "\n") }));
  if (result.length) {
    result[0].text = result[0].text.replace(/^\s+/, "");
    result.at(-1).text = result.at(-1).text.replace(/\s+$/, "");
  }
  return normalizeRuns(result);
};

function alignmentOf(node) {
  const value = node.style.textAlign || node.getAttribute("align") || "";
  return ["center", "right", "justify"].includes(value) ? value : "left";
}

function htmlToBlocks(html) {
  const body = new DOMParser().parseFromString(html, "text/html").body;
  const blocks = [];
  let runs = [];
  let alignment = "left";

  const flush = () => {
    const ready = trimRuns(runs);
    runs = [];
    if (runsText(ready).trim()) blocks.push({ ...paragraphOf(ready), format: { alignment } });
    alignment = "left";
  };
  const pushItem = (type, item) => {
    const previous = blocks.at(-1);
    if (previous?.type === type && previous.open) previous.items.push(item);
    else blocks.push({ type, open: true, items: [item], ...(type === "ordered_list" ? { list_styles: defaultListStyles() } : {}) });
  };
  const inlineRuns = (root, marks) => {
    const collected = [];
    const walk = (node, style) => {
      if (node.nodeType === Node.TEXT_NODE) {
        collected.push({ ...style, text: collapse(node.nodeValue) });
        return;
      }
      if (node.nodeType !== Node.ELEMENT_NODE) return;
      const tag = node.tagName.toLowerCase();
      if (SKIPPED.has(tag) || WORD_MARKER.test(node.getAttribute("style") || "")) return;
      if (tag === "br") collected.push({ ...style, text: "\n" });
      else {
        if (BLOCK_TAGS.has(tag) && collected.length) collected.push({ ...style, text: "\n" });
        node.childNodes.forEach((child) => walk(child, marksOf(node, style)));
      }
    };
    root.childNodes.forEach((node) => walk(node, marks));
    return trimRuns(collected);
  };
  const listWalk = (list, level, marks) => {
    const type = list.tagName.toLowerCase() === "ol" ? "ordered_list" : "bullet_list";
    [...list.children].forEach((child) => {
      if (["ol", "ul"].includes(child.tagName.toLowerCase())) {
        listWalk(child, level + 1, marks);
        return;
      }
      const nested = [...child.querySelectorAll("ol, ul")].filter((node) => node.parentElement.closest("li") === child);
      const copy = child.cloneNode(true);
      copy.querySelectorAll("ol, ul").forEach((node) => node.remove());
      const item = inlineRuns(copy, marksOf(child, marks));
      const root = blocks.at(-1)?.open && LIST_TYPES.includes(blocks.at(-1).type) ? blocks.at(-1).type : type;
      if (runsText(item).trim()) pushItem(level ? root : type, listItem(item, Math.min(level, 3)));
      nested.forEach((node) => listWalk(node, level + 1, marks));
    });
  };
  const closeList = () => {
    if (blocks.at(-1)?.open) blocks.at(-1).open = false;
  };

  const walk = (node, marks) => {
    if (node.nodeType === Node.TEXT_NODE) {
      const text = collapse(node.nodeValue);
      if (text.trim()) closeList();
      runs.push({ ...marks, text });
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    const tag = node.tagName.toLowerCase();
    if (SKIPPED.has(tag)) return;
    if (tag === "br") {
      runs.push({ ...marks, text: "\n" });
      return;
    }
    if (tag === "ol" || tag === "ul") {
      flush();
      closeList();
      listWalk(node, 0, marks);
      closeList();
      return;
    }
    if (tag === "table") {
      flush();
      closeList();
      const rows = [...node.rows].map((row) => [...row.cells].map((cell) => {
        const content = inlineRuns(cell, marksOf(cell, { bold: false, italic: false, underline: false }));
        return { content: runsText(content), runs: content };
      })).filter((row) => row.length);
      const columns = Math.max(0, ...rows.map((row) => row.length));
      rows.forEach((row) => {
        while (row.length < columns) row.push({ content: "", runs: [] });
      });
      if (rows.length) blocks.push({ type: "table", header: Boolean(node.querySelector("th")), rows });
      return;
    }
    const heading = /^h([1-6])$/.exec(tag);
    const wordLevel = tag === "p" && WORD_LIST.exec(node.getAttribute("style") || "");
    if (heading || wordLevel) {
      flush();
      const content = inlineRuns(node, marksOf(node, { ...marks, bold: Boolean(heading) || marks.bold }));
      if (!runsText(content).trim()) return;
      if (heading) {
        closeList();
        blocks.push({ type: "heading", level: Math.min(Number(heading[1]), 3), format: { alignment: alignmentOf(node) }, content: runsText(content), runs: content });
      } else {
        const marker = [...node.querySelectorAll("[style]")].find((item) => WORD_MARKER.test(item.getAttribute("style")))?.textContent.trim() || "";
        pushItem(/^[\da-z]+[.)]/i.test(marker) ? "ordered_list" : "bullet_list", listItem(content, Math.min(Number(wordLevel[1]) - 1, 3)));
      }
      return;
    }
    const isBlock = BLOCK_TAGS.has(tag);
    if (isBlock) {
      flush();
      alignment = alignmentOf(node);
    }
    node.childNodes.forEach((child) => walk(child, marksOf(node, marks)));
    if (isBlock) flush();
  };
  // Dokumenty Google owijają całość w <b style="font-weight: normal">; marksOf() to uwzględnia.
  body.childNodes.forEach((node) => walk(node, { bold: false, italic: false, underline: false }));
  flush();
  return blocks.map(({ open: _open, ...block }) => (block.items ? { ...block, items: repairLevels(block.items) } : block));
}

const textToBlocks = (text) =>
  text
    .replace(/\r\n?/g, "\n")
    .split("\n")
    .filter((line) => line.trim())
    .map((line) => paragraphOf(normalizeRuns([{ text: line }])));

/* Zwraca bloki modelu i informację, co zostało pominięte. */
export function blocksFromClipboard({ html, text }) {
  const notes = [];
  if ((html || "").length > MAX_LENGTH || (text || "").length > MAX_LENGTH) return { blocks: [], notes: ["Wklejany fragment jest zbyt duży. Wklej go w częściach."], failed: true };
  const source = html ? html.slice(0, MAX_LENGTH) : "";
  const template = cleanTemplate(text || "");
  let blocks = source ? htmlToBlocks(source) : [];
  if (!blocks.length) blocks = textToBlocks(template.text);
  let removed = 0;
  const clean = (holder) => {
    // Konstrukcja szablonu może być rozbita między fragmenty, dlatego sprawdzany jest cały tekst pola.
    const result = cleanTemplate(runsText(holder.runs));
    if (!result.removed) return holder;
    removed += result.removed;
    return { ...holder, content: result.text, runs: normalizeRuns([{ text: result.text }]) };
  };
  blocks = blocks
    .map((block) => {
      if (block.items) return { ...block, items: block.items.map(clean) };
      if (block.rows) return { ...block, rows: block.rows.map((row) => row.map(clean)) };
      return clean(block);
    })
    .filter((block) => !block.runs || runsText(block.runs).trim());
  removed = Math.max(removed, source ? 0 : template.removed);
  if (removed) notes.push(`Pominięto nieobsługiwane konstrukcje szablonu: ${removed}.`);
  if (/<img|<svg|<object/i.test(source)) notes.push("Pominięto obrazy i osadzone obiekty.");
  return { blocks, notes, failed: false };
}
