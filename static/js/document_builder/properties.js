/* Panel właściwości aktywnego bloku. Pokazuje tylko ustawienia, które obsługuje model i wspólny renderer. */
import { blockIsLossy, cellSpan, LIST_SPACING, LIST_TYPES, SPACING_LIMITS, TEXT_TYPES, textFormat } from "./model.js";
import { blockIcon, blockLabel, CONDITION_OPERATORS, FIELD_CHOICES, TRAINING_SCOPES } from "./catalog.js";
import { button, h, icon, select } from "./dom.js";
import { columnCount, indexOfKey, sectionReferences, setColumnAlignment, setColumnWidth, setTableHeader } from "./operations.js";

const ALIGNMENTS = [["left", "Do lewej"], ["center", "Wyśrodkuj"], ["right", "Do prawej"], ["justify", "Wyjustuj"]];
const LINE_SPACINGS = [["", "Domyślna"], [1, "1,0"], [1.15, "1,15"], [1.5, "1,5"], [2, "2,0"]];
const SPACING_LABELS = [["space_before", "Odstęp przed (pt)"], ["space_after", "Odstęp po (pt)"], ["indent_mm", "Wcięcie z lewej (mm)"], ["first_line_mm", "Wcięcie 1. wiersza (mm)"]];
// Atrybuty, po których po przebudowie panelu odnajdywany jest element z fokusem.
const FOCUS_KEYS = ["prop", "index", "propsTable", "propsCriterion", "builderMove", "builderDuplicate", "builderRemove", "builderClearFormat"];

export function createProperties({ panel, store, commands, formFields, conditionVariables, criteria, readonly, confirmRenumber }) {
  let signature = null;
  const openSections = { Treść: true, Układ: true, "Warunek wyświetlania": false, Operacje: false };

  const row = (label, control) => h("label", { class: "db-prop" }, h("span", {}, label), control);
  const check = (name, label, checked, value = null) => h("label", { class: "db-check" }, h("input", { type: "checkbox", "data-prop": name, checked, ...(value === null ? {} : { value }) }), label);
  const section = (title, ...content) => {
    const items = content.flat().filter(Boolean);
    if (!items.length) return null;
    const node = h("details", { class: "db-props__section", "data-section": title }, h("summary", {}, title), h("div", {}, items));
    node.open = openSections[title];
    return node;
  };
  const isBoolean = (field) => ["checkbox", "boolean", "bool"].includes(String(field?.type || "").toLowerCase());

  function contentControls(block) {
    if (blockIsLossy(block)) return [h("p", { class: "db-hint" }, "Blok zachowuje formatowanie ze starszej wersji."), button("Uprość formatowanie i edytuj", { "data-builder-simplify": true })];
    if (block.type === "heading") return [row("Poziom nagłówka", select({ "data-prop": "level" }, [[1, "1 — tytuł"], [2, "2 — rozdział"], [3, "3 — podrozdział"]], Number(block.level) || 2))];
    if (block.type === "agreement_section")
      return [
        h("p", { class: "db-hint" }, "Numer jest zwykłym tekstem i nie zmienia się samoczynnie po przestawieniu paragrafów."),
        button("Ponumeruj paragrafy od § 1", { "data-props-renumber": true }),
      ];
    if (block.type === "table") return [check("header", "Pierwszy wiersz to nagłówek", block.header !== false), h("p", { class: "db-hint" }, "Nagłówek powtarza się w PDF na każdej stronie tabeli."), check("borders", "Obramowanie", block.borders !== "none")];
    if (block.type === "training_table")
      return [
        row("Zakres", select({ "data-prop": "scope" }, TRAINING_SCOPES, block.scope || "selected_trainings")),
        h("fieldset", {}, h("legend", {}, "Kolumny"), FIELD_CHOICES.training_table.map(([value, label]) => check("columns", label, (block.columns || []).includes(value), value))),
        check("show_total", "Pokaż sumę", block.show_total !== false),
      ];
    if (FIELD_CHOICES[block.type])
      return [
        h("fieldset", {}, h("legend", {}, "Wyświetlane dane"), FIELD_CHOICES[block.type].map(([value, label]) => check("fields", label, (block.fields || []).includes(value), value))),
        block.type === "project_info" ? check("show_logo", "Logo projektu", Boolean(block.show_logo)) : null,
      ];
    if (block.type === "form_field") {
      const current = formFields.find((item) => item.name === block.field);
      const options = [...(current ? [] : [[block.field || "", block.field ? `Niedostępne pole: ${block.field}` : "Wybierz pole"]]), ...formFields.map((item) => [item.name, item.label])];
      const displays = [["display", "Czytelna"], ["value", "Surowa"], ...(isBoolean(current) || block.display === "yes_no" ? [["yes_no", "Tak / Nie"]] : [])];
      return [
        row("Pole", select({ "data-prop": "field" }, options, block.field)),
        row("Etykieta", h("input", { type: "text", "data-prop": "label", value: String(block.label || "") })),
        row("Prezentacja", select({ "data-prop": "display" }, displays, block.display || "display")),
      ];
    }
    if (block.type === "criteria_table") {
      const chosen = new Set((block.criteria || []).map((item) => item.field_key));
      const available = criteria.filter((item) => !chosen.has(item.field_key));
      const last = (block.criteria || []).length - 1;
      return [
        check("show_number", "Kolumna Lp.", block.show_number !== false),
        check("show_header", "Wiersz nagłówka", block.show_header !== false),
        h("ol", { class: "db-criteria" }, (block.criteria || []).map((item, index) => {
          const label = criteria.find((option) => option.field_key === item.field_key)?.label || `Nieaktywne kryterium: ${item.field_key}`;
          return h("li", {}, h("span", {}, label), h("span", {},
            button("", { "data-props-criterion": "up", "data-index": index, "aria-label": `Przesuń w górę: ${label}`, disabled: index === 0 }, "up"),
            button("", { "data-props-criterion": "down", "data-index": index, "aria-label": `Przesuń w dół: ${label}`, disabled: index === last }, "down"),
            button("", { "data-props-criterion": "remove", "data-index": index, "aria-label": `Usuń: ${label}` }, "trash")));
        })),
        available.length ? row("Dodaj kryterium", select({ "data-prop": "add_criterion" }, [["", "Wybierz kryterium…"], ...available.map((item) => [item.field_key, item.label])], "")) : h("p", { class: "db-hint" }, "Wszystkie dostępne kryteria są już w tabeli."),
      ];
    }
    return [];
  }

  /* Wspólne ustawienia jednego lub wielu bloków tekstowych i list. Różne wartości w zaznaczeniu są pokazywane jako puste. */
  function textLayout(blocks) {
    const common = (read) => (blocks.every((block) => read(block) === read(blocks[0])) ? read(blocks[0]) : null);
    const alignment = common((block) => (LIST_TYPES.includes(block.type) ? block.format?.alignment || "justify" : textFormat(block).alignment));
    const spacing = (name) => common((block) => block.format?.[name] ?? "");
    const line = spacing("line_spacing");
    const lines = [...(line === null ? [["mixed", "Różne"]] : []), ...LINE_SPACINGS, ...(line && !LINE_SPACINGS.some(([value]) => value === line) ? [[line, String(line).replace(".", ",")]] : [])];
    const names = blocks.every((block) => LIST_TYPES.includes(block.type)) ? LIST_SPACING : Object.keys(SPACING_LIMITS);
    return [
      row("Wyrównanie", select({ "data-prop": "alignment" }, [...(alignment === null ? [["mixed", "Różne"]] : []), ...ALIGNMENTS], alignment ?? "mixed")),
      row("Interlinia", select({ "data-prop": "line_spacing" }, lines, line ?? "mixed")),
      ...SPACING_LABELS.filter(([name]) => names.includes(name)).map(([name, label]) =>
        row(label, h("input", { type: "number", min: SPACING_LIMITS[name][0], max: SPACING_LIMITS[name][1], step: 1, "data-prop": name, placeholder: spacing(name) === null ? "różne" : "domyślnie", value: String(spacing(name) ?? "") }))),
    ];
  }

  function layoutControls(block) {
    if (blockIsLossy(block)) return [];
    if (commands.hasLayout(block)) return textLayout([block]);
    if (block.type !== "table") return [];
    const columns = columnCount(block);
    const cell = commands.tableCell();
    const action = (name, label, disabled = false) => button(label, { "data-props-table": name, disabled });
    const span = cellSpan(block.rows[cell?.row ?? 0]?.[cell?.column ?? 0]);
    return [
      h("fieldset", { class: "db-table-actions" }, h("legend", {}, `Wiersz ${(cell?.row ?? 0) + 1}`), action("row-above", "Wstaw powyżej"), action("row-below", "Wstaw poniżej"), action("row-duplicate", "Powiel"), action("row-up", "W górę"), action("row-down", "W dół"), action("row-remove", "Usuń")),
      h("fieldset", { class: "db-table-actions" }, h("legend", {}, `Kolumna ${(cell?.column ?? 0) + 1}`), action("column-left", "Wstaw z lewej"), action("column-right", "Wstaw z prawej"), action("column-remove", "Usuń")),
      h("fieldset", { class: "db-table-actions" }, h("legend", {}, "Scalanie komórek"), action("merge-right", "Scal z prawą"), action("merge-down", "Scal z dolną"), action("split", "Rozdziel", span.rowspan * span.colspan === 1)),
      h("div", { class: "db-columns" }, h("strong", {}, "Szerokość (%) i wyrównanie kolumn"), Array.from({ length: columns }, (_item, index) =>
        h("div", {},
          h("input", { type: "number", min: 5, max: 95, step: 1, "data-prop": "column_width", "data-index": index, "aria-label": `Szerokość kolumny ${index + 1} w procentach`, value: String(block.column_widths?.[index] ?? Math.round(1000 / columns) / 10) }),
          select({ "data-prop": "column_alignment", "data-index": index, "aria-label": `Wyrównanie kolumny ${index + 1}` }, ALIGNMENTS, block.column_alignments?.[index] || "left")))),
      block.column_widths ? button("Wyrównaj szerokości", { "data-props-reset-widths": true }) : null,
    ];
  }

  function conditionControls(block, mixed = false) {
    const condition = block.condition || {};
    const known = conditionVariables.some((item) => item.name === condition.variable);
    const options = [...(mixed ? [["mixed", "Różne"]] : []), ["", "Zawsze wyświetlaj"], ...(condition.variable && !known ? [[condition.variable, `Spoza listy: ${condition.variable}`]] : []), ...conditionVariables.map((item) => [item.name, item.label])];
    const operator = condition.operator || "not_empty";
    return [
      row("Pokaż blok, gdy", select({ "data-prop": "condition_variable" }, options, mixed ? "mixed" : condition.variable || "")),
      condition.variable ? row("Porównanie", select({ "data-prop": "condition_operator" }, CONDITION_OPERATORS, operator)) : null,
      condition.variable && ["equals", "not_equals"].includes(operator) ? row("Wartość", h("input", { type: "text", "data-prop": "condition_value", value: String(condition.value ?? "") })) : null,
    ];
  }

  function render({ force = false } = {}) {
    const entry = commands.entry();
    const cell = entry?.data.type === "table" ? commands.tableCell() : null;
    const { content: _c, runs: _r, items: _i, ...shape } = entry?.data || {};
    if (shape.rows) shape.rows = [shape.rows.length, columnCount(entry.data), cellSpan(entry.data.rows[cell?.row]?.[cell?.column])];
    const many = commands.isMulti();
    const selection = many && commands.selectedBlocks();
    const next = entry ? JSON.stringify([entry._key, shape, blockIsLossy(entry.data), cell?.row, cell?.column, indexOfKey(store.entries, entry._key), store.entries.length, many && [store.selectedKeys, selection.map((block) => [block.format, block.condition])]]) : "";
    if (!force && next === signature) return;
    signature = next;
    const focused = panel.contains(document.activeElement) ? document.activeElement : null;
    const memory = focused && FOCUS_KEYS.map((name) => focused.dataset[name]);
    const value = focused?.type === "checkbox" ? focused.value : null;
    if (!entry) {
      panel.replaceChildren(h("p", { class: "db-hint" }, "Kliknij element dokumentu, aby zobaczyć jego ustawienia."));
      return;
    }
    const block = entry.data;
    const index = indexOfKey(store.entries, entry._key);
    if (many) {
      const laidOut = selection.filter((item) => commands.hasLayout(item) && !blockIsLossy(item));
      const sameCondition = selection.every((item) => JSON.stringify(item.condition || null) === JSON.stringify(block.condition || null));
      panel.replaceChildren(
        h("div", { class: "db-props__title" }, icon("copy"), h("strong", {}, `Zaznaczono bloki: ${selection.length}`)),
        ...[
          section("Układ", laidOut.length ? textLayout(laidOut) : []),
          section("Warunek wyświetlania", sameCondition ? null : h("p", { class: "db-hint" }, "Zaznaczone bloki mają różne warunki. Wybór poniżej zastąpi wszystkie."), conditionControls(sameCondition ? block : {}, !sameCondition)),
          section("Operacje", operations(block, store.selectedKeys)),
        ].filter(Boolean),
      );
      finish(memory, value);
      return;
    }
    const openConditions = Boolean(block.condition) || openSections["Warunek wyświetlania"];
    const sections = [
      section("Treść", contentControls(block)),
      section("Układ", layoutControls(block)),
      section("Warunek wyświetlania", conditionControls(block)),
      section("Operacje", operations(block, [entry._key])),
    ].filter(Boolean);
    panel.replaceChildren(h("div", { class: "db-props__title" }, icon(blockIcon(block)), h("strong", {}, blockLabel(block)), h("small", {}, `${index + 1} z ${store.entries.length}`)), ...sections);
    const conditions = panel.querySelector('[data-section="Warunek wyświetlania"]');
    if (conditions) conditions.open = openConditions;
    finish(memory, value);
  }

  function operations(block, keys) {
    const many = keys.length > 1;
    return h("div", { class: "db-actions" },
      button("W górę", { "data-builder-move": "up", disabled: indexOfKey(store.entries, keys[0]) === 0 }, "up"),
      button("W dół", { "data-builder-move": "down", disabled: indexOfKey(store.entries, keys.at(-1)) === store.entries.length - 1 }, "down"),
      button("Powiel", { "data-builder-duplicate": true }, "copy"),
      many || TEXT_TYPES.includes(block.type) ? button(many ? "Usuń formatowanie tekstu" : "Usuń formatowanie zaznaczenia", { "data-builder-clear-format": true }) : null,
      button(many ? "Usuń bloki" : "Usuń blok", { "data-builder-remove": true, class: "builder-button--danger" }, "trash"));
  }

  function finish(memory, value) {
    if (readonly) panel.querySelectorAll("input, select, button").forEach((control) => {
      control.disabled = true;
    });
    if (memory) {
      [...panel.querySelectorAll("input, select, button")]
        .find((control) => FOCUS_KEYS.every((name, position) => control.dataset[name] === memory[position]) && (value === null || control.value === value))
        ?.focus();
    }
  }

  function setCondition(block, changes) {
    const condition = { operator: "not_empty", ...(block.condition || {}), ...changes };
    if (!condition.variable) {
      const { condition: _condition, ...rest } = block;
      return rest;
    }
    return { ...block, condition };
  }

  function toggleValue(block, name, value, checked) {
    const order = FIELD_CHOICES[block.type].map(([option]) => option);
    const current = (block[name] || []).filter((item) => item !== value);
    if (checked) current.push(value);
    const unknown = current.filter((item) => !order.includes(item));
    return { ...block, [name]: [...order.filter((item) => current.includes(item)), ...unknown] };
  }

  panel.addEventListener("toggle", (event) => {
    const title = event.target.dataset?.section;
    if (title) openSections[title] = event.target.open;
  }, true);

  panel.addEventListener("change", (event) => {
    const control = event.target;
    const name = control.dataset.prop;
    const entry = commands.entry();
    if (!name || !entry) return;
    const index = Number(control.dataset.index);
    const { value, checked } = control;
    if (value === "mixed") return;
    const updaters = {
      level: (block) => ({ ...block, level: Number(value) }),
      alignment: () => null,
      header: (block) => setTableHeader(block, checked),
      borders: (block) => ({ ...block, borders: checked ? "all" : "none" }),
      column_width: (block) => setColumnWidth(block, index, value),
      column_alignment: (block) => setColumnAlignment(block, index, value),
      columns: (block) => toggleValue(block, "columns", value, checked),
      fields: (block) => toggleValue(block, "fields", value, checked),
      field(block) {
        const next = formFields.find((item) => item.name === value);
        return { ...block, field: value, display: block.display === "yes_no" && !isBoolean(next) ? "display" : block.display };
      },
      add_criterion: (block) => (value ? { ...block, criteria: [...(block.criteria || []), { field_key: value }] } : block),
      condition_variable: (block) => setCondition(block, { variable: value }),
      condition_operator: (block) => setCondition(block, { operator: value }),
      condition_value: (block) => setCondition(block, { value }),
    };
    if (name === "alignment") commands.align(value);
    else if (SPACING_LIMITS[name]) {
      const [minimum, maximum] = SPACING_LIMITS[name];
      const number = value === "" ? null : Math.max(minimum, Math.min(Number(value) || 0, maximum));
      commands.setSpacing(name, number);
      if (control.type === "number") control.value = number === null ? "" : String(number);
    } else if (name.startsWith("condition_")) commands.editSelected(updaters[name], { label: "Warunek wyświetlania" });
    else commands.edit(entry._key, updaters[name] || ((block) => ({ ...block, [name]: control.type === "checkbox" ? checked : value })), { label: "Właściwości bloku" });
  });

  panel.addEventListener("click", (event) => {
    const entry = commands.entry();
    const target = event.target.closest("button");
    if (!target || !entry) return;
    if (target.dataset.propsTable) commands.tableAction(target.dataset.propsTable);
    if (target.hasAttribute("data-props-reset-widths"))
      commands.edit(entry._key, ({ column_widths: _widths, ...block }) => block, { label: "Szerokości kolumn" });
    if (target.hasAttribute("data-props-renumber")) confirmRenumber(sectionReferences(store.entries));
    const action = target.dataset.propsCriterion;
    if (!action) return;
    const index = Number(target.dataset.index);
    commands.edit(entry._key, (block) => {
      const items = block.criteria.slice();
      const [item] = items.splice(index, 1);
      if (action !== "remove") items.splice(index + (action === "up" ? -1 : 1), 0, item);
      return { ...block, criteria: items };
    }, { label: "Kryteria tabeli" });
  });

  return {
    render,
    /* Wartość wpisana, ale jeszcze niezatwierdzona opuszczeniem pola, musi trafić do zapisu. */
    flush() {
      const control = document.activeElement;
      if (panel.contains(control) && control.matches("input")) control.dispatchEvent(new Event("change", { bubbles: true }));
    },
  };
}
