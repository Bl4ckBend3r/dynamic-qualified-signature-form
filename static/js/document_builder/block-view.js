/*
 * Widok dokumentu na stronie A4. Każdy blok ma stabilny klucz; odświeżany jest tylko blok, który się zmienił,
 * a w nim tylko pole, którego tekst różni się od wyświetlonego.
 */
import { blockIsLossy, cellSpan, readRuns, sameRuns, spacingOf, textFormat, textPaths, TEXT_TYPES, LIST_TYPES } from "./model.js";
import { blockLabel, FIELD_CHOICES, itemLevel, LIST_MARKERS, listMarkers, listStyles, TRAINING_SCOPES } from "./catalog.js";
import { button, createKeyedList, h, icon, select } from "./dom.js";
import { renderRuns } from "./text-dom.js";

/* Stałe szkielety bez treści dokumentu. Pola uzupełnia prepareEditable(). */
const SKELETONS = {
  signatures: `<div class="db-signatures"><div><span class="db-signature-line"></span><div data-builder-field="left_label"></div></div><div><span class="db-signature-line"></span><div data-builder-field="right_label"></div></div></div>`,
  dotted_fields: `<div class="db-signatures db-signatures--dotted"><div><span class="db-signature-line"></span><div data-builder-field="left_label"></div></div><div><span class="db-signature-line"></span><div data-builder-field="right_label"></div></div></div>`,
  participant_signature: `<div class="db-signatures db-signatures--single"><div><span class="db-signature-line"></span><div data-builder-field="label"></div></div></div>`,
  agreement_section: `<div class="db-section"><div class="db-section__number" data-builder-field="number"></div><div class="db-section__title" data-builder-field="title"></div></div>`,
  divider: `<div class="db-divider"></div>`,
  page_break: `<div class="db-page-break"><span>Podział strony</span></div>`,
};

/* Jeden wspólny pasek narzędzi dla aktywnego bloku zamiast przycisków w każdym bloku. */
const BLOCK_BAR = `
  <span class="db-block-bar__label"></span>
  <span class="db-block-bar__grip" data-builder-drag-block draggable="true" title="Przeciągnij, aby zmienić kolejność" aria-hidden="true"></span>
  <button type="button" class="db-block-bar__button" data-builder-move="up" aria-label="Przesuń blok w górę" title="Przesuń w górę (Alt+Shift+↑)"></button>
  <button type="button" class="db-block-bar__button" data-builder-move="down" aria-label="Przesuń blok w dół" title="Przesuń w dół (Alt+Shift+↓)"></button>
  <button type="button" class="db-block-bar__button" data-builder-duplicate aria-label="Powiel blok" title="Powiel blok"></button>
  <button type="button" class="db-block-bar__button" data-builder-insert-below aria-label="Wstaw akapit poniżej" title="Wstaw akapit poniżej"></button>
  <button type="button" class="db-block-bar__button db-block-bar__button--danger" data-builder-remove aria-label="Usuń blok" title="Usuń blok"></button>`;

const FIELD_LABELS = {
  content: "Treść bloku",
  number: "Numer paragrafu",
  title: "Tytuł paragrafu",
  left_label: "Podpis lewej linii",
  right_label: "Podpis prawej linii",
  label: "Podpis linii",
};

const fieldLabel = (path) => {
  const [root, first, second] = path.split(".");
  if (root === "items") return `Punkt ${Number(first) + 1}`;
  if (root === "rows") return `Wiersz ${Number(first) + 1}, kolumna ${Number(second) + 1}`;
  return FIELD_LABELS[path] || "Treść";
};

/* Te same odstępy co _spacing_style() po stronie serwera. */
const SPACING_CSS = { line_spacing: ["line-height", ""], space_before: ["margin-top", "pt"], space_after: ["margin-bottom", "pt"], indent_mm: ["margin-left", "mm"], first_line_mm: ["text-indent", "mm"] };
function spacingAttributes(block, className) {
  const values = Object.entries(spacingOf(block));
  if (!values.length) return { class: className };
  return { class: `${className} has-spacing`, style: values.map(([name, value]) => `${SPACING_CSS[name][0]}: ${value}${SPACING_CSS[name][1]}`).join("; ") };
}

/* Wszystko poza tekstem: zmiana skrótu wymaga przebudowy bloku, zmiana samego tekstu nie. */
function structureOf(block) {
  const shared = [block.type, block.condition ? 1 : 0, blockIsLossy(block)];
  if (TEXT_TYPES.includes(block.type)) return JSON.stringify([...shared, block.level, textFormat(block).alignment, spacingOf(block)]);
  if (LIST_TYPES.includes(block.type)) return JSON.stringify([...shared, (block.items || []).map(itemLevel), block.list_styles, block.format]);
  if (block.type === "table")
    return JSON.stringify([...shared, (block.rows || []).map((row) => (row || []).map((cell) => [cell?.rowspan, cell?.colspan])), block.header, block.column_widths, block.column_alignments, block.borders]);
  return JSON.stringify(textPaths(block).length ? shared : block);
}

export function createBlockView({ container, readonly, describeVariable, formFieldLabel, criterionLabel, getIssues }) {
  const rendered = new WeakMap();

  function prepareEditable(element, block, path) {
    const locked = readonly || blockIsLossy(block);
    element.dataset.builderField = path;
    element.setAttribute("contenteditable", locked ? "false" : "true");
    element.setAttribute("role", "textbox");
    element.setAttribute("aria-multiline", String(/^(content|items|rows)/.test(path)));
    element.setAttribute("aria-label", fieldLabel(path));
    if (locked) element.setAttribute("aria-readonly", "true");
    element.classList.add("agreement-builder-block__editable");
    // Zachowuje wielokrotne spacje i nowe wiersze oraz zapobiega wstawianiu twardych spacji przez przeglądarkę.
    element.style.whiteSpace = "pre-wrap";
    return element;
  }

  const editable = (tag, block, path, attributes = {}) => prepareEditable(h(tag, attributes), block, path);

  function fromSkeleton(block) {
    const template = document.createElement("template");
    template.innerHTML = SKELETONS[block.type];
    template.content.querySelectorAll("[data-builder-field]").forEach((node) => prepareEditable(node, block, node.dataset.builderField));
    return template.content.firstElementChild;
  }

  const placeholder = (name) => {
    const info = describeVariable(name);
    return h("span", { class: "db-token", title: `{{ ${name} }}` }, info?.label || name);
  };
  const dataRows = (rows) => h("div", { class: "db-data" }, rows.length ? rows.map(([label, value]) => h("div", {}, h("span", {}, `${label}: `), value)) : h("em", {}, "Nie wybrano żadnych danych."));

  function listConfig(block) {
    const styles = listStyles(block.list_styles);
    return h(
      "details",
      { class: "agreement-builder-list-config-collapse" },
      h("summary", {}, "Numeracja i wcięcia"),
      h(
        "div",
        { class: "agreement-builder-list-config" },
        styles.map((style) =>
          h(
            "div",
            {},
            h("strong", {}, `Poziom ${style.level + 1}`),
            h("label", {}, "Oznaczenie", select({ "data-builder-list-marker": true, "data-level": style.level }, LIST_MARKERS, style.marker)),
            h(
              "label",
              {},
              "Wcięcie (mm)",
              h("input", { type: "number", min: 0, max: 60, step: 1, "data-builder-list-indent": true, "data-level": style.level, value: String(style.indent_mm) }),
            ),
          ),
        ),
      ),
    );
  }

  function tableBody(block) {
    const alignments = block.column_alignments || [];
    const visible = new Set(textPaths(block));
    const rows = (block.rows || []).map((row, rowIndex) =>
      h(
        "tr",
        {},
        (row || []).map((cell, column) =>
          visible.has(`rows.${rowIndex}.${column}`) && editable(rowIndex === 0 && block.header !== false ? "th" : "td", block, `rows.${rowIndex}.${column}`, {
            "data-builder-table-cell": true,
            ...Object.fromEntries(Object.entries(cellSpan(cell)).filter(([, size]) => size > 1)),
            class: alignments[column] ? `is-align-${alignments[column]}` : "",
          }),
        ),
      ),
    );
    const widths = block.column_widths || [];
    return h(
      "table",
      { class: `db-table${block.borders === "none" ? " db-table--borderless" : ""}` },
      widths.length ? h("colgroup", {}, widths.map((width) => h("col", { style: `width: ${Number(width)}%` }))) : null,
      h("tbody", {}, rows),
    );
  }

  function buildBody(block) {
    if (TEXT_TYPES.includes(block.type)) {
      const tag = block.type === "heading" ? `h${Math.max(1, Math.min(Number(block.level) || 2, 3))}` : "p";
      return [editable(tag, block, "content", spacingAttributes(block, `is-align-${textFormat(block).alignment}${block.type === "statement" ? " db-statement" : ""}`))];
    }
    if (LIST_TYPES.includes(block.type)) {
      const markers = listMarkers(block);
      const styles = listStyles(block.list_styles);
      const items = (block.items || []).map((item, index) => {
        const level = itemLevel(item);
        const indent = block.type === "ordered_list" ? styles[level].indent_mm : level * 7;
        return h(
          "li",
          { "data-level": level, style: `--builder-list-indent: ${indent}mm` },
          h("span", { class: "agreement-builder-list__marker", "aria-hidden": "true" }, markers[index]),
          editable("div", block, `items.${index}`, { "data-builder-list-item": true, class: block.format?.alignment ? `is-align-${textFormat(block).alignment}` : "" }),
        );
      });
      return [h(block.type === "ordered_list" ? "ol" : "ul", spacingAttributes(block, "agreement-builder-list"), items)];
    }
    if (SKELETONS[block.type]) return [fromSkeleton(block)];
    if (block.type === "table") return [tableBody(block)];
    if (block.type === "training_table") {
      const columns = FIELD_CHOICES.training_table.filter(([name]) => (block.columns || []).includes(name));
      const scope = TRAINING_SCOPES.find(([name]) => name === block.scope)?.[1] || TRAINING_SCOPES[0][1];
      return [
        h(
          "table",
          { class: "db-table db-table--data" },
          h("thead", {}, h("tr", {}, columns.map(([, label]) => h("th", {}, label)))),
          h("tbody", {}, h("tr", {}, h("td", { colspan: Math.max(1, columns.length) }, `${scope} — wiersze uzupełni system`))),
          block.show_total === false ? null : h("tfoot", {}, h("tr", {}, h("td", { colspan: Math.max(1, columns.length) }, "Razem"))),
        ),
      ];
    }
    if (FIELD_CHOICES[block.type]) {
      const rows = FIELD_CHOICES[block.type].filter(([name]) => (block.fields || []).includes(name)).map(([name, label]) => [label, placeholder(name)]);
      return [dataRows(block.show_logo ? [["Logo", "logo projektu"], ...rows] : rows)];
    }
    if (block.type === "participant_address") return [dataRows([["Adres", placeholder("participant_address")]])];
    if (block.type === "form_field") return [dataRows([[block.label || block.field || "Pole", h("span", { class: "db-token", title: String(block.field || "") }, formFieldLabel(block.field))]])];
    if (block.type === "criteria_table") {
      const criteria = (block.criteria || []).map((item, index) =>
        h("tr", {}, block.show_number === false ? null : h("td", {}, `${index + 1}.`), h("td", {}, criterionLabel(item.field_key)), h("td", {}, "☐"), h("td", {}, "☐")),
      );
      return [
        h(
          "table",
          { class: "db-table db-table--data" },
          block.show_header === false ? null : h("thead", {}, h("tr", {}, block.show_number === false ? null : h("th", {}, "Lp."), h("th", {}, "Kryterium"), h("th", {}, "TAK"), h("th", {}, "NIE"))),
          h("tbody", {}, criteria.length ? criteria : h("tr", {}, h("td", { colspan: 4 }, "Nie wybrano kryteriów — dodaj je we właściwościach bloku."))),
        ),
      ];
    }
    return [h("p", { class: "db-notice" }, `Ten blok (${String(block.type || "brak typu")}) nie jest obsługiwany w tym dokumencie. Jego dane pozostają bez zmian.`)];
  }

  const list = createKeyedList(container, {
    create: (entry) => h("article", { class: "agreement-builder-block", "data-builder-block": true, "data-key": entry._key, tabindex: "-1", role: "group" }),
    update(record, entry) {
      const block = entry.data;
      if (record.item?.data === block) return;
      const { node } = record;
      const structure = structureOf(block);
      if (structure !== record.structure) {
        record.structure = structure;
        const bar = node.contains(activeBar) ? activeBar : null;
        const extras = node.contains(activeExtras) ? activeExtras : null;
        node.dataset.blockType = block.type;
        node.setAttribute("aria-label", blockLabel(block));
        node.classList.toggle("has-condition", Boolean(block.condition));
        const lossy = blockIsLossy(block)
          ? h(
              "div",
              { class: "db-notice" },
              "Ten blok ma formatowanie ze starszej wersji (np. odnośnik lub kolor). Zostanie zachowane, dopóki nie rozpoczniesz edycji. ",
              readonly ? null : button("Uprość formatowanie i edytuj", { "data-builder-simplify": true }),
            )
          : null;
        node.replaceChildren(
          ...[bar, block.condition ? h("span", { class: "db-condition-badge", title: "Blok wyświetlany warunkowo" }, icon("condition"), "Warunek") : null, h("div", { class: "agreement-builder-block__body" }, buildBody(block)), lossy, extras].filter(Boolean),
        );
        record.fields = new Map([...node.querySelectorAll("[data-builder-field]")].map((element) => [element.dataset.builderField, element]));
      }
      record.fields.forEach((element, path) => {
        const runs = readRuns(block, path);
        if (sameRuns(rendered.get(element), runs)) return;
        renderRuns(element, runs, describeVariable);
        rendered.set(element, runs);
      });
    },
  });

  let activeBar = null;
  let activeExtras = null;
  let activeKey = null;
  let marked = [];
  if (!readonly) {
    activeBar = h("div", { class: "db-block-bar", role: "group", "aria-label": "Operacje na bloku" });
    activeBar.innerHTML = BLOCK_BAR;
    [["[data-builder-drag-block]", "grip"], ['[data-builder-move="up"]', "up"], ['[data-builder-move="down"]', "down"], ["[data-builder-duplicate]", "copy"], ["[data-builder-insert-below]", "plus"], ["[data-builder-remove]", "trash"]].forEach(
      ([selector, name]) => activeBar.querySelector(selector).append(icon(name)),
    );
  }

  const view = {
    render: (entries) => list.render(entries),
    blockNode: (key) => list.records.get(key)?.node || null,
    field: (key, path) => list.records.get(key)?.fields?.get(path) || null,
    /* Tekst wpisany bezpośrednio w polu jest już na ekranie. */
    acknowledge: (element, runs) => rendered.set(element, runs),
    repaint(element, runs) {
      renderRuns(element, runs, describeVariable);
      rendered.set(element, runs);
    },
    locate(node) {
      const element = node?.nodeType === Node.ELEMENT_NODE ? node : node?.parentElement;
      const article = element?.closest?.("[data-builder-block]");
      if (!article || !container.contains(article)) return null;
      const field = element.closest("[data-builder-field]");
      return { key: article.dataset.key, path: field?.dataset.builderField || null, element: field };
    },
    activate(entry, selectedKeys = []) {
      const key = entry?._key || null;
      const range = selectedKeys.length > 1 ? selectedKeys : [];
      marked.forEach((item) => !range.includes(item) && list.records.get(item)?.node.classList.remove("is-in-range"));
      range.forEach((item) => list.records.get(item)?.node.classList.add("is-in-range"));
      marked = range;
      if (key !== activeKey) {
        const previous = list.records.get(activeKey)?.node;
        previous?.classList.remove("is-selected");
        previous?.removeAttribute("aria-current");
      }
      activeKey = key;
      const node = list.records.get(key)?.node;
      if (!node) {
        activeBar?.remove();
        activeExtras?.remove();
        activeExtras = null;
        return;
      }
      node.classList.add("is-selected");
      node.setAttribute("aria-current", "true");
      if (readonly) return;
      activeBar.firstElementChild.textContent = range.length ? `Zaznaczono bloki: ${range.length}` : blockLabel(entry.data);
      if (activeBar.parentNode !== node) node.prepend(activeBar);
      const isList = LIST_TYPES.includes(entry.data.type);
      const signature = isList ? JSON.stringify([key, entry.data.type, entry.data.list_styles]) : "";
      if (activeExtras && activeExtras.dataset.signature !== signature) {
        const wasOpen = activeExtras.dataset.key === key && activeExtras.querySelector("details")?.open;
        const focused = activeExtras.contains(document.activeElement) ? document.activeElement.dataset : null;
        activeExtras.remove();
        activeExtras = null;
        if (isList) {
          mountExtras(node, entry, signature);
          const details = activeExtras.querySelector("details");
          if (details && wasOpen) details.open = true;
          if (focused?.level !== undefined) {
            const name = focused.builderListMarker !== undefined ? "marker" : "indent";
            activeExtras.querySelector(`[data-builder-list-${name}][data-level="${focused.level}"]`)?.focus();
          }
        }
      } else if (isList && !activeExtras) mountExtras(node, entry, signature);
    },
    markIssues() {
      const issues = getIssues();
      list.records.forEach(({ node }, key) => node.classList.toggle("has-error", issues.get(key) === "error"));
    },
  };

  function mountExtras(node, entry, signature) {
    activeExtras = h(
      "div",
      { class: "db-list-tools", "data-key": entry._key, "data-signature": signature },
      button("Dodaj punkt", { "data-builder-add-item": true }, "plus"),
      entry.data.type === "ordered_list" ? listConfig(entry.data) : null,
    );
    node.append(activeExtras);
  }

  return view;
}
