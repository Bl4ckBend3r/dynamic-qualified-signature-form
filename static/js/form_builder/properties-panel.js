/*
 * Kontekstowy panel właściwości.
 * Ustawienia są podzielone na rozwijane grupy; widoczne są tylko grupy właściwe dla typu pola.
 * Zmiany tekstu trafiają do magazynu stanu bez przebudowy panelu (fokus i kursor zostają),
 * a przebudowa następuje wyłącznie po zmianie zaznaczenia lub właściwości wpływających na układ panelu.
 * Panel nie usuwa właściwości, których nie wyświetla – edytuje wyłącznie wskazane klucze.
 */
import {
  DEFAULT_VALUE_TYPES,
  FIELD_TYPE_META,
  OPTION_TYPES,
  PLACEHOLDER_TYPES,
  WIDTH_OPTIONS,
  fieldDisplayLabel,
  icon,
  isMultiChoice,
  optionLabel,
  optionValue,
  typeLabel,
} from "./field-catalog.js";
import { sanitizeStaticTextPreview } from "./field-item.js";
import { autosize, createOptionsEditor } from "./options-editor.js";

const CONDITION_OPERATORS = [
  ["equals", "równa się"],
  ["not_equals", "nie równa się"],
  ["in", "jest jedną z"],
  ["not_in", "nie jest żadną z"],
  ["is_empty", "jest puste"],
  ["is_not_empty", "nie jest puste"],
  ["contains", "zawiera"],
  ["not_contains", "nie zawiera"],
  ["contains_any", "zawiera dowolną z"],
  ["contains_all", "zawiera wszystkie"],
  ["contains_none", "nie zawiera żadnej"],
];
const LIST_OPERATORS = new Set(["in", "not_in", "contains_any", "contains_all", "contains_none"]);
const EMPTY_OPERATORS = new Set(["is_empty", "is_not_empty"]);
const MULTI_OPERATORS = new Set(["contains", "not_contains", "contains_any", "contains_all", "contains_none"]);
const HANDLED_KEYS = new Set([
  "_key", "id", "name", "label", "type", "required", "width", "width_span", "placeholder", "section", "document_label",
  "availability", "document_usage", "options", "content_html", "visible_if", "required_if", "consent", "multiple",
  "data_classification", "allowed_extensions", "verify_electronic_signature", "fields", "min_items", "max_items",
  "add_label", "item_label", "help_text", "description", "default", "readonly", "max_size_mb", "max_files",
]);
const TYPE_RULES = {
  email: "Adres e-mail jest sprawdzany automatycznie (format adresu).",
  tel: "Numer telefonu jest sprawdzany automatycznie (polski format 9 cyfr, opcjonalnie +48).",
  pesel: "PESEL jest sprawdzany automatycznie (długość, data i suma kontrolna).",
  number: "Pole przyjmuje wyłącznie wartości liczbowe.",
  date: "Pole przyjmuje datę wybraną z kalendarza.",
  time: "Pole przyjmuje godzinę.",
};

let uid = 0;
const nextId = (prefix) => `${prefix}-${(uid += 1)}`;

export function initializePropertiesPanel(panel, config, callbacks) {
  const body = panel.querySelector("[data-properties-body]") || panel.querySelector("[data-properties-content]");
  const empty = panel.querySelector("[data-properties-empty]");
  const heading = panel.querySelector("[data-properties-title]");
  const prefs = callbacks.preferences;
  let current = null;
  let currentNested = false;

  const getFields = () => callbacks.getFields?.() || config.fields || [];
  const update = (patch, options = {}) => callbacks.update(patch, options);

  const group = (id, title, { open = false, iconName = "chevron" } = {}) => {
    const details = document.createElement("details");
    details.className = "fb-group-panel";
    details.dataset.propertyGroup = id;
    details.open = prefs ? prefs.groupOpen(id, open) : open;
    const summary = document.createElement("summary");
    summary.className = "fb-group-panel__summary";
    summary.append(icon(iconName, "fb-icon fb-group-panel__chevron"), Object.assign(document.createElement("span"), { textContent: title }));
    details.append(summary);
    const content = document.createElement("div");
    content.className = "fb-group-panel__body";
    details.append(content);
    details.addEventListener("toggle", () => prefs?.setGroupOpen(id, details.open));
    return { details, content };
  };

  const fieldRow = (labelText, control, { hint = "", wide = true } = {}) => {
    const wrapper = document.createElement("div");
    wrapper.className = `fb-prop${wide ? "" : " fb-prop--inline"}`;
    const id = control.id || nextId("fb-prop");
    control.id = id;
    const label = Object.assign(document.createElement("label"), { htmlFor: id, className: "fb-prop__label", textContent: labelText });
    wrapper.append(label, control);
    if (hint) {
      const hintElement = Object.assign(document.createElement("p"), { className: "fb-prop__hint", id: nextId("fb-hint"), textContent: hint });
      control.setAttribute("aria-describedby", hintElement.id);
      wrapper.append(hintElement);
    }
    return wrapper;
  };

  const textInput = (property, { multiline = false, rows = 1, placeholder = "", type = "text", readOnly = false } = {}) => {
    const control = document.createElement(multiline ? "textarea" : "input");
    control.className = "fb-input";
    if (multiline) control.rows = rows;
    else control.type = type;
    control.value = current[property] ?? "";
    control.placeholder = placeholder;
    control.readOnly = readOnly;
    control.dataset.property = property;
    control.addEventListener("input", () => {
      if (multiline) autosize(control);
      update({ [property]: control.value }, { group: `${property}:${current._key}` });
    });
    control.addEventListener("blur", () => callbacks.breakGroup?.());
    if (multiline) requestAnimationFrame(() => autosize(control));
    return control;
  };

  const checkbox = (labelText, checked, onToggle, { hint = "", property = null } = {}) => {
    const wrapper = document.createElement("label");
    wrapper.className = "fb-check";
    const input = document.createElement("input");
    input.type = "checkbox";
    input.checked = Boolean(checked);
    if (property) input.dataset.property = property;
    input.addEventListener("change", () => onToggle(input.checked));
    wrapper.append(input, Object.assign(document.createElement("span"), { textContent: labelText }));
    if (hint) wrapper.append(Object.assign(document.createElement("small"), { className: "fb-prop__hint", textContent: hint }));
    return wrapper;
  };

  const note = (text, level = "info") => Object.assign(document.createElement("p"), { className: `fb-note fb-note--${level}`, textContent: text });

  /* ---------- Ogólne ---------- */
  const generalGroup = (field, isNested) => {
    const { details, content } = group("general", "Ogólne", { open: true });
    if (field.type === "static_text") {
      content.append(staticTextEditor(field));
    } else {
      const label = textInput("label", { multiline: true, rows: 1 });
      label.classList.add("fb-input--label");
      content.append(fieldRow(field.consent ? "Etykieta (krótki tytuł zgody)" : "Etykieta", label, {
        hint: field.consent ? "Pełną treść oświadczenia edytujesz w sekcji „Opcje odpowiedzi”." : "",
      }));
    }
    const name = textInput("name", { readOnly: Boolean(field.id) });
    name.spellcheck = false;
    name.classList.add("fb-input--mono");
    content.append(fieldRow("Nazwa techniczna", name, {
      hint: field.id
        ? "Nazwy zapisanego pola nie można zmienić – jest powiązana z danymi zgłoszeń, dokumentami i warunkami."
        : "Litery, cyfry i podkreślenia. Po zapisie nazwa zostanie zablokowana.",
    }));
    const typeSelect = document.createElement("select");
    typeSelect.className = "fb-input";
    typeSelect.dataset.property = "type";
    config.types
      .filter((type) => !(isNested && type === "repeatable_group"))
      .forEach((type) => typeSelect.add(new Option(typeLabel(type), type, false, type === field.type)));
    typeSelect.addEventListener("change", () => {
      const next = typeSelect.value;
      const apply = () => callbacks.changeType(next);
      const risky = field.id || (OPTION_TYPES.has(field.type) && !OPTION_TYPES.has(next)) || field.type === "repeatable_group";
      if (!risky) return apply();
      const text = field.id
        ? `Zmienić typ zapisanego pola na „${typeLabel(next)}”? Istniejące odpowiedzi w zgłoszeniach mogą nie pasować do nowego typu.`
        : `Zmienić typ pola na „${typeLabel(next)}”? Ustawienia właściwe dla obecnego typu (np. opcje) zostaną usunięte przy zapisie.`;
      const cancel = () => {
        typeSelect.value = field.type;
      };
      if (window.AdminModal?.confirm) {
        window.AdminModal.confirm(text, typeSelect, apply);
        document.getElementById("admin-global-confirm-dialog")?.addEventListener("close", () => {
          if (typeSelect.isConnected && current?.type !== typeSelect.value) cancel();
        }, { once: true });
      } else if (window.confirm(text)) apply();
      else cancel();
    });
    content.append(fieldRow("Typ pola", typeSelect));

    if (field.type !== "static_text" && field.type !== "repeatable_group") {
      content.append(checkbox("Pole wymagane", field.required, (checked) => callbacks.setRequired(checked), {
        property: "required",
        hint: isNested || !config.workflowSteps.length ? "" : "Dotyczy pierwszego etapu. Pozostałe etapy ustawisz w „Dostępność w etapach”.",
      }));
    }
    if (PLACEHOLDER_TYPES.has(field.type)) {
      content.append(fieldRow("Tekst zastępczy (placeholder)", textInput("placeholder")));
    }
    if (field.type !== "static_text" && field.type !== "repeatable_group") {
      const help = textInput("help_text", { multiline: true, rows: 2 });
      content.append(fieldRow("Tekst pomocniczy", help, { hint: "Wyświetlany pod polem. Możesz użyć prostego HTML (pogrubienie, listy, linki)." }));
    }
    if (DEFAULT_VALUE_TYPES.has(field.type) && !OPTION_TYPES.has(field.type)) {
      const type = { number: "number", date: "date", time: "time", email: "email" }[field.type] || "text";
      content.append(fieldRow("Wartość domyślna", textInput("default", { type })));
    }
    if (!isNested) {
      const section = document.createElement("input");
      section.className = "fb-input";
      section.value = field.section || "";
      section.dataset.property = "section";
      section.setAttribute("list", "fb-section-names");
      section.addEventListener("change", () => callbacks.changeSection(section.value.trim()));
      content.append(fieldRow("Sekcja", section, { hint: "Wybierz istniejącą sekcję, aby przenieść do niej pole, albo wpisz nową nazwę." }));
    }
    return details;
  };

  const staticTextEditor = (field) => {
    const wrapper = document.createElement("div");
    wrapper.className = "fb-richtext";
    const toolbar = document.createElement("div");
    toolbar.className = "fb-richtext__toolbar";
    toolbar.setAttribute("role", "toolbar");
    toolbar.setAttribute("aria-label", "Formatowanie treści");
    const textarea = textInput("content_html", { multiline: true, rows: 6 });
    textarea.classList.add("fb-input--content");
    const preview = document.createElement("div");
    preview.className = "fb-richtext__preview form-builder__static-text-preview";
    preview.setAttribute("aria-label", "Podgląd treści");
    const refresh = () => {
      preview.innerHTML = sanitizeStaticTextPreview(textarea.value) || "<p><em>Brak treści</em></p>";
    };
    textarea.addEventListener("input", refresh);
    const wrap = (before, after, fallback) => {
      const { selectionStart: start, selectionEnd: end, value } = textarea;
      const selected = value.slice(start, end) || fallback;
      textarea.setRangeText(`${before}${selected}${after}`, start, end, "end");
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
      textarea.focus();
    };
    [
      ["B", "Pogrubienie", () => wrap("<strong>", "</strong>", "tekst")],
      ["I", "Kursywa", () => wrap("<em>", "</em>", "tekst")],
      ["¶", "Akapit", () => wrap("<p>", "</p>", "Akapit")],
      ["•", "Lista punktowana", () => wrap("<ul>\n  <li>", "</li>\n</ul>", "Punkt")],
      ["H", "Nagłówek", () => wrap("<h3>", "</h3>", "Nagłówek")],
      ["🔗", "Odnośnik", () => wrap('<a href="https://" target="_blank">', "</a>", "odnośnik")],
    ].forEach(([text, label, action]) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "fb-tool fb-tool--text";
      button.textContent = text;
      button.setAttribute("aria-label", label);
      button.title = label;
      button.addEventListener("click", action);
      toolbar.append(button);
    });
    const expand = document.createElement("button");
    expand.type = "button";
    expand.className = "fb-tool fb-tool--text";
    expand.setAttribute("aria-label", "Edytuj w dużym oknie");
    expand.title = "Edytuj w dużym oknie";
    expand.append(icon("expand"));
    expand.addEventListener("click", () =>
      callbacks.openLongText({
        title: "Treść tekstu informacyjnego",
        value: textarea.value,
        html: true,
        onSave: (value) => {
          textarea.value = value;
          textarea.dispatchEvent(new Event("input", { bubbles: true }));
          autosize(textarea);
        },
      }),
    );
    toolbar.append(expand);
    refresh();
    wrapper.append(fieldRow("Treść informacji", textarea, { hint: "Dozwolone: akapity, nagłówki, pogrubienie, kursywa, listy i odnośniki. Inne znaczniki są usuwane." }), toolbar, preview);
    return wrapper;
  };

  /* ---------- Opcje ---------- */
  const optionsGroup = (field) => {
    const { details, content } = group("options", "Opcje odpowiedzi");
    if (field.type === "checkbox") {
      content.append(checkbox("Zgoda lub oświadczenie", field.consent, (checked) => update({ consent: checked }, { rerender: true }), {
        property: "consent",
        hint: "Pojedyncze potwierdzenie (np. zgoda RODO). Nie jest to wersjonowana zgoda z modułu zgód – ta pozostaje bez zmian.",
      }));
    }
    if (["checkbox", "select"].includes(field.type) && !field.consent) {
      content.append(checkbox("Wybór wielu opcji", field.multiple, (checked) => update({ multiple: checked }, { rerender: true }), { property: "multiple" }));
    }
    const holder = document.createElement("div");
    holder.className = "fb-options";
    holder.dataset.optionsEditor = "";
    content.append(holder);
    const savedValues = new Set(field.id ? (callbacks.savedOptionValues?.(field) || []) : []);
    createOptionsEditor(holder, {
      field,
      savedValues,
      usedValues: (value) => callbacks.optionUsage(field, value),
      onChange: (options, { group: groupKey }) =>
        update({ options }, { group: groupKey ? `${groupKey}:${field._key}` : null, label: "Zmiana opcji" }),
      onDefaultChange: (value) => update({ default: value }),
      announce: callbacks.announce,
    });
    if (field.type === "select" || field.type === "radio") {
      content.append(note("W polach listy i jednokrotnego wyboru tekst opcji jest jednocześnie wartością zapisywaną w zgłoszeniu.", "info"));
    }
    return details;
  };

  /* ---------- Wygląd i układ ---------- */
  const layoutGroup = (field) => {
    const { details, content } = group("layout", "Wygląd i układ");
    const fieldset = document.createElement("fieldset");
    fieldset.className = "fb-widths";
    fieldset.dataset.widthSetting = "";
    fieldset.append(Object.assign(document.createElement("legend"), { className: "fb-prop__label", textContent: "Szerokość w wierszu" }));
    const options = document.createElement("div");
    options.className = "fb-widths__options";
    options.dataset.widthOptions = "";
    const name = nextId("fb-width");
    WIDTH_OPTIONS.filter((option) => option.key in config.widths).forEach((option) => {
      const label = document.createElement("label");
      label.className = "fb-width";
      const input = document.createElement("input");
      input.type = "radio";
      input.name = name;
      input.value = option.key;
      input.checked = (field.width || "full") === option.key;
      input.addEventListener("change", () => update({ width: option.key, width_span: config.widths[option.key] }, { label: "Zmiana szerokości" }));
      const bar = document.createElement("span");
      bar.className = "fb-width__bar";
      bar.setAttribute("aria-hidden", "true");
      const fill = document.createElement("span");
      fill.className = "fb-width__fill";
      fill.style.setProperty("--fb-width-span", String(option.span));
      bar.append(fill);
      label.append(input, bar, Object.assign(document.createElement("span"), { className: "fb-width__text", textContent: option.label }));
      label.title = option.name;
      label.setAttribute("aria-label", `${option.name} (${option.label})`);
      options.append(label);
    });
    fieldset.append(options, note("Pola o łącznej szerokości do 100% układają się w jednym wierszu; kolejne przechodzą do następnego. Na telefonie każde pole zajmuje cały wiersz.", "info"));
    content.append(fieldset);
    return details;
  };

  /* ---------- Walidacja ---------- */
  const validationGroup = (field) => {
    const { details, content } = group("validation", "Walidacja");
    if (TYPE_RULES[field.type]) content.append(note(TYPE_RULES[field.type]));
    if (field.type === "file") {
      const extensions = document.createElement("input");
      extensions.className = "fb-input";
      extensions.value = (field.allowed_extensions || []).join(", ");
      extensions.dataset.property = "allowed_extensions";
      extensions.placeholder = "pdf, docx, jpg, png";
      extensions.addEventListener("input", () =>
        update(
          { allowed_extensions: extensions.value.split(",").map((item) => item.trim().toLowerCase().replace(/^\./, "")).filter(Boolean) },
          { group: `ext:${field._key}` },
        ),
      );
      content.append(fieldRow("Dozwolone formaty plików", extensions, { hint: "Rozszerzenia oddziel przecinkami." }));
      ["max_size_mb", "max_files"].forEach((property) => {
        const input = document.createElement("input");
        input.type = "number";
        input.min = "1";
        input.max = property === "max_size_mb" ? "100" : "20";
        input.className = "fb-input fb-input--short";
        input.value = field[property] ?? "";
        input.placeholder = "domyślnie";
        input.addEventListener("input", () => {
          const value = input.value === "" ? "" : Number.parseInt(input.value, 10);
          if (value === "" || Number.isInteger(value)) update({ [property]: value }, { group: `${property}:${field._key}` });
        });
        content.append(fieldRow(property === "max_size_mb" ? "Maksymalny rozmiar pliku (MB)" : "Maksymalna liczba plików", input));
      });
      content.append(checkbox("Weryfikuj podpis elektroniczny", field.verify_electronic_signature, (checked) => update({ verify_electronic_signature: checked }), { property: "verify_electronic_signature" }));
    }
    if (field.type === "repeatable_group") {
      [["min_items", "Minimalna liczba elementów", 0], ["max_items", "Maksymalna liczba elementów", 1]].forEach(([property, labelText, min]) => {
        const input = document.createElement("input");
        input.type = "number";
        input.min = String(min);
        input.className = "fb-input fb-input--short";
        input.value = field[property] ?? "";
        input.dataset.property = property;
        input.addEventListener("input", () => {
          const value = Number.parseInt(input.value, 10);
          if (!Number.isNaN(value)) update({ [property]: value }, { group: `${property}:${field._key}` });
        });
        content.append(fieldRow(labelText, input));
      });
      content.append(fieldRow("Tekst przycisku dodawania", textInput("add_label", { placeholder: "Dodaj" })));
      content.append(fieldRow("Nazwa pojedynczego elementu", textInput("item_label", { placeholder: "Element" })));
    }
    if (field.type !== "static_text" && field.type !== "repeatable_group") {
      content.append(checkbox("Tylko do odczytu", field.readonly, (checked) => update({ readonly: checked }), {
        property: "readonly",
        hint: "Użytkownik zobaczy wartość, ale nie będzie mógł jej zmienić.",
      }));
    }
    if (!content.children.length) content.append(note("Ten typ pola nie ma dodatkowych reguł walidacji."));
    return details;
  };

  /* ---------- Logika warunkowa ---------- */
  const conditionEditor = (field, kind, title) => {
    const wrapper = document.createElement("div");
    wrapper.className = "fb-condition";
    wrapper.dataset.condition = kind;
    wrapper.append(Object.assign(document.createElement("h4"), { className: "fb-condition__title", textContent: title }));
    const rule = field[kind];
    const simple = !rule || (typeof rule === "object" && !Array.isArray(rule) && typeof rule.field === "string");
    if (!simple) {
      wrapper.append(
        note("Warunek złożony (np. kilka reguł). Edytor zachowuje go bez zmian.", "info"),
        Object.assign(document.createElement("pre"), { className: "fb-condition__raw", textContent: JSON.stringify(rule, null, 2) }),
      );
      const remove = Object.assign(document.createElement("button"), { type: "button", className: "admin-link-button fb-link", textContent: "Usuń warunek" });
      remove.addEventListener("click", () => update({ [kind]: null }, { rerender: true }));
      wrapper.append(remove);
      return wrapper;
    }
    const candidates = getFields().filter((candidate) => candidate.name && candidate.name !== field.name && !["repeatable_group", "static_text"].includes(candidate.type));
    const fieldControl = document.createElement("select");
    fieldControl.className = "fb-input";
    fieldControl.dataset.conditionPart = "field";
    fieldControl.add(new Option("— brak warunku —", ""));
    candidates.forEach((candidate) => fieldControl.add(new Option(fieldDisplayLabel(candidate), candidate.name)));
    if (rule?.field && !candidates.some((candidate) => candidate.name === rule.field)) {
      fieldControl.add(new Option(`Nieistniejące pole: ${rule.field}`, rule.field));
    }
    fieldControl.value = rule?.field || "";
    const operatorControl = document.createElement("select");
    operatorControl.className = "fb-input";
    operatorControl.dataset.conditionPart = "operator";
    CONDITION_OPERATORS.forEach(([value, text]) => operatorControl.add(new Option(text, value)));
    const operator = rule?.operator || CONDITION_OPERATORS.map(([value]) => value).find((key) => rule && key in rule) || "equals";
    operatorControl.value = operator;
    const valueInput = document.createElement("input");
    valueInput.className = "fb-input";
    valueInput.dataset.conditionPart = "value";
    const valueSelect = document.createElement("select");
    valueSelect.className = "fb-input";
    valueSelect.dataset.conditionOptionValue = "";
    valueSelect.setAttribute("aria-label", "Wartość warunku");
    const valueRow = fieldRow("Wartość", valueInput);
    valueRow.dataset.conditionValueSetting = "";
    valueRow.append(valueSelect);
    const details = document.createElement("div");
    details.className = "fb-condition__details";
    details.append(fieldRow("Operator", operatorControl), valueRow);

    const source = () => getFields().find((candidate) => candidate.name === fieldControl.value);
    const refresh = (value) => {
      const sourceField = source();
      details.hidden = !fieldControl.value;
      operatorControl.querySelectorAll("option").forEach((option) => {
        option.disabled = MULTI_OPERATORS.has(option.value) && !isMultiChoice(sourceField);
      });
      const hasOptions = OPTION_TYPES.has(sourceField?.type) && Boolean(sourceField?.options?.length);
      valueRow.hidden = EMPTY_OPERATORS.has(operatorControl.value);
      valueInput.hidden = hasOptions;
      valueRow.querySelector("label").htmlFor = hasOptions ? (valueSelect.id ||= nextId("fb-cond")) : valueInput.id;
      valueSelect.hidden = !hasOptions;
      if (!hasOptions) {
        valueInput.value = Array.isArray(value) ? value.join(", ") : value ?? "";
        return;
      }
      valueSelect.multiple = LIST_OPERATORS.has(operatorControl.value);
      valueSelect.replaceChildren();
      sourceField.options.forEach((item) => {
        const choice = new Option(optionLabel(item), optionValue(item));
        choice.selected = Array.isArray(value) ? value.includes(choice.value) : value === choice.value;
        valueSelect.add(choice);
      });
    };
    const save = () => {
      const selectedOperator = operatorControl.value;
      const raw = valueSelect.hidden ? valueInput.value : valueSelect.value;
      const value = EMPTY_OPERATORS.has(selectedOperator)
        ? null
        : valueSelect.hidden
          ? LIST_OPERATORS.has(selectedOperator) ? raw.split(",").map((part) => part.trim()).filter(Boolean) : raw
          : LIST_OPERATORS.has(selectedOperator) ? Array.from(valueSelect.selectedOptions).map((option) => option.value) : raw;
      update({ [kind]: fieldControl.value ? { field: fieldControl.value, operator: selectedOperator, value } : null }, { group: `${kind}:${field._key}` });
    };
    fieldControl.addEventListener("change", () => {
      refresh("");
      save();
    });
    operatorControl.addEventListener("change", () => {
      refresh(LIST_OPERATORS.has(operatorControl.value) ? [] : "");
      save();
    });
    valueInput.addEventListener("input", save);
    valueSelect.addEventListener("change", save);
    wrapper.append(fieldRow("Pole sterujące", fieldControl), details);
    refresh(rule ? rule.values ?? rule.value ?? rule[operator] ?? "" : "");
    return wrapper;
  };

  const logicGroup = (field) => {
    const { details, content } = group("logic", "Logika warunkowa");
    details.dataset.conditionsSetting = "";
    content.append(conditionEditor(field, "visible_if", "Pokaż pole, gdy"));
    if (field.type !== "static_text") content.append(conditionEditor(field, "required_if", "Pole wymagane, gdy"));
    const dependents = callbacks.dependents(field);
    if (dependents.length) {
      content.append(note(`Od tego pola zależą warunki: ${dependents.map(fieldDisplayLabel).join(", ")}.`, "warning"));
    }
    return details;
  };

  /* ---------- Dostępność w etapach ---------- */
  const availabilityGroup = (field) => {
    const { details, content } = group("availability", "Dostępność w etapach");
    if (!config.workflowSteps.length) {
      content.append(note("Formularz nie ma zdefiniowanych etapów procesu."));
      return details;
    }
    const table = document.createElement("table");
    table.className = "fb-availability";
    table.dataset.availabilitySettings = "";
    const permissions = field.type === "static_text" ? [["visible", "Widoczne"]] : [["visible", "Widoczne"], ["editable", "Edytowalne"], ["required", "Wymagane"]];
    const head = table.createTHead().insertRow();
    head.append(Object.assign(document.createElement("th"), { scope: "col", textContent: "Etap" }));
    permissions.forEach(([, text]) => head.append(Object.assign(document.createElement("th"), { scope: "col", textContent: text })));
    const tbody = table.createTBody();
    config.workflowSteps.forEach((step) => {
      const entry = (field.availability || []).find((candidate) => candidate.step === step.id) || {};
      const row = tbody.insertRow();
      const stepName = step.admin_label || step.user_label || step.label || step.id;
      row.append(Object.assign(document.createElement("th"), { scope: "row", textContent: stepName }));
      permissions.forEach(([permission, text]) => {
        const cell = row.insertCell();
        const input = document.createElement("input");
        input.type = "checkbox";
        input.checked = Boolean(entry[permission]);
        input.setAttribute("aria-label", `${text} – ${stepName}`);
        input.disabled = permission !== "visible" && !entry.visible;
        input.addEventListener("change", () => callbacks.setAvailability(step.id, permission, input.checked));
        cell.append(input);
      });
    });
    content.append(table, note("Pole może być wymagane tylko w etapie, w którym jest widoczne i edytowalne."));
    return details;
  };

  /* ---------- Dane i bezpieczeństwo ---------- */
  const dataGroup = (field) => {
    const { details, content } = group("data", "Dane i bezpieczeństwo");
    const classification = document.createElement("select");
    classification.className = "fb-input";
    classification.dataset.property = "data_classification";
    [["normal", "Zwykłe"], ["personal", "Osobowe"], ["sensitive", "Wrażliwe (szczególna kategoria)"]].forEach(([value, text]) =>
      classification.add(new Option(text, value, false, (field.data_classification || "normal") === value)),
    );
    classification.addEventListener("change", () => update({ data_classification: classification.value }));
    content.append(fieldRow("Klasyfikacja danych", classification, { hint: "Wpływa na ochronę i dostęp do danych w zgłoszeniach." }));
    content.append(fieldRow("Etykieta w dokumentach", textInput("document_label"), { hint: "Opcjonalna etykieta używana w generowanych dokumentach." }));
    content.append(checkbox("Użyj w deklaracji", field.document_usage?.declaration, (checked) => update({ document_usage: { ...(field.document_usage || {}), declaration: checked } }), {}));
    const flags = ["hidden", "system", "technical"].filter((flag) => field[flag]);
    if (flags.length) content.append(note(`Pole oznaczone jako: ${flags.join(", ")} – nie jest wypełniane przez użytkownika. Ustawienie jest zachowywane.`, "warning"));
    return details;
  };

  /* ---------- Zaawansowane ---------- */
  const advancedGroup = (field) => {
    const { details, content } = group("advanced", "Zaawansowane");
    const list = document.createElement("dl");
    list.className = "fb-meta";
    const add = (term, value) => list.append(Object.assign(document.createElement("dt"), { textContent: term }), Object.assign(document.createElement("dd"), { textContent: value }));
    add("Identyfikator", field.id ? String(field.id) : "nowe pole (nadany po zapisie)");
    add("Typ techniczny", field.type);
    const extra = Object.keys(field).filter((key) => !HANDLED_KEYS.has(key));
    add("Inne zachowywane właściwości", extra.length ? extra.join(", ") : "brak");
    content.append(list);
    if (field.type === "radio" || field.type === "file") {
      const description = textInput("description", { multiline: true, rows: 2 });
      content.append(fieldRow("Opis nad polem", description, { hint: "Dodatkowy opis wyświetlany przed opcjami lub przyciskiem wyboru pliku." }));
    }
    return details;
  };

  const render = (field, isNested = false) => {
    current = field;
    currentNested = isNested;
    if (empty) empty.hidden = Boolean(field);
    body.hidden = !field;
    panel.classList.toggle("has-selection", Boolean(field));
    if (!field) {
      if (heading) heading.textContent = "Właściwości";
      body.replaceChildren();
      return;
    }
    if (heading) {
      heading.replaceChildren(icon(field.type, "fb-icon"), document.createTextNode(` ${FIELD_TYPE_META[field.type]?.label || field.type}`));
    }
    const sections = [generalGroup(field, isNested)];
    if (OPTION_TYPES.has(field.type)) sections.push(optionsGroup(field));
    sections.push(layoutGroup(field));
    if (field.type !== "static_text") sections.push(validationGroup(field));
    if (!isNested) {
      sections.push(logicGroup(field), availabilityGroup(field));
      if (field.type !== "static_text") sections.push(dataGroup(field));
    }
    sections.push(advancedGroup(field));
    const datalist = document.createElement("datalist");
    datalist.id = "fb-section-names";
    callbacks.sectionNames().forEach((name) => datalist.append(new Option(name)));
    body.replaceChildren(...sections, datalist);
  };

  return Object.assign(render, {
    focusLabel() {
      const target = body.querySelector('[data-property="label"]:not([readonly]), [data-property="content_html"]');
      const general = body.querySelector('[data-property-group="general"]');
      if (general) general.open = true;
      target?.focus();
      target?.scrollIntoView({ block: "nearest" });
    },
    get current() {
      return current;
    },
    get nested() {
      return currentNested;
    },
  });
}
