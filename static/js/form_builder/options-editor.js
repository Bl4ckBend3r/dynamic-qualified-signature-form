/*
 * Edytor opcji odpowiedzi.
 * Kontrakt danych backendu (_normalize_options):
 *  - select / radio: lista tekstów; tekst jest jednocześnie etykietą i wartością zapisywaną w zgłoszeniu,
 *  - checkbox: lista {value, label}; wartość techniczna i etykieta są niezależne.
 * Edytor nigdy samodzielnie nie zmienia zapisanych wartości technicznych.
 */
import { icon, optionLabel, optionValue } from "./field-catalog.js";

export function autosize(textarea) {
  textarea.style.height = "auto";
  textarea.style.height = `${Math.min(textarea.scrollHeight + 2, 420)}px`;
}

const uniqueValue = (values, base) => {
  let candidate = base;
  let suffix = 2;
  while (values.includes(candidate)) {
    candidate = `${base} ${suffix}`;
    suffix += 1;
  }
  return candidate;
};

export function createOptionsEditor(container, { field, savedValues, usedValues, onChange, onDefaultChange, announce }) {
  const pairs = field.type === "checkbox";
  const supportsDefault = ["select", "radio"].includes(field.type) && !field.multiple;
  let rows = (field.options || []).map((option) =>
    pairs ? { value: optionValue(option), label: optionLabel(option) } : { value: String(option ?? ""), label: String(option ?? "") },
  );
  let defaultValue = field.default ?? "";

  const output = () =>
    pairs ? rows.map((row) => ({ value: row.value, label: row.label })) : rows.map((row) => row.value);

  const emit = (group = null) => onChange(output(), { group });

  const duplicates = () => {
    const counts = new Map();
    rows.forEach((row) => counts.set(row.value, (counts.get(row.value) || 0) + 1));
    return counts;
  };

  const list = document.createElement("ol");
  list.className = "fb-options__list";
  const messages = document.createElement("div");
  messages.className = "fb-options__messages";
  messages.setAttribute("aria-live", "polite");

  const refreshMessages = () => {
    const counts = duplicates();
    const notes = [];
    list.querySelectorAll("[data-option-row]").forEach((rowElement) => {
      const row = rows[Number(rowElement.dataset.optionRow)];
      const duplicate = row && counts.get(row.value) > 1;
      const valueInput = rowElement.querySelector("[data-option-value]");
      valueInput?.setAttribute("aria-invalid", String(Boolean(duplicate)));
      rowElement.classList.toggle("is-duplicate", Boolean(duplicate));
    });
    if ([...counts.values()].some((count) => count > 1)) notes.push(["error", "Wartości opcji muszą być unikalne."]);
    const changedSaved = [...savedValues].filter((value) => !rows.some((row) => row.value === value));
    if (changedSaved.length) {
      notes.push([
        "warning",
        `Zmieniono lub usunięto zapisane wartości: ${changedSaved.map((value) => `„${value}”`).join(", ")}. ` +
          "Może to wpłynąć na istniejące zgłoszenia, warunki widoczności i dokumenty.",
      ]);
    }
    messages.replaceChildren(
      ...notes.map(([level, text]) => Object.assign(document.createElement("p"), { className: `fb-note fb-note--${level}`, textContent: text })),
    );
  };

  const toolButton = (iconName, label, onClick, disabled = false) => {
    const element = document.createElement("button");
    element.type = "button";
    element.className = "fb-tool fb-tool--small";
    element.setAttribute("aria-label", label);
    element.title = label;
    element.disabled = disabled;
    element.append(icon(iconName));
    element.addEventListener("click", onClick);
    return element;
  };

  const render = (focus = null) => {
    list.replaceChildren();
    rows.forEach((row, index) => {
      const item = document.createElement("li");
      item.className = "fb-options__row";
      item.dataset.optionRow = String(index);
      item.draggable = false;
      const grip = document.createElement("span");
      grip.className = "fb-options__grip";
      grip.setAttribute("aria-hidden", "true");
      grip.append(icon("grip"));
      grip.addEventListener("pointerdown", () => {
        item.draggable = true;
      });
      const fields = document.createElement("div");
      fields.className = "fb-options__fields";
      const labelInput = document.createElement("textarea");
      labelInput.className = "fb-input fb-options__label";
      labelInput.rows = 1;
      labelInput.value = pairs ? row.label : row.value;
      labelInput.setAttribute("aria-label", pairs ? `Etykieta opcji ${index + 1}` : `Opcja ${index + 1} (etykieta i wartość)`);
      labelInput.dataset.optionLabel = String(index);
      labelInput.addEventListener("input", () => {
        if (pairs) rows[index].label = labelInput.value;
        else {
          rows[index].value = labelInput.value;
          rows[index].label = labelInput.value;
        }
        autosize(labelInput);
        refreshMessages();
        emit(`options-text:${index}`);
      });
      labelInput.addEventListener("keydown", (event) => {
        if (event.key === "Enter" && !event.shiftKey && !pairs) {
          event.preventDefault();
          addRow(index + 1);
        }
      });
      fields.append(labelInput);
      if (pairs) {
        const valueInput = document.createElement("input");
        valueInput.className = "fb-input fb-options__value";
        valueInput.value = row.value;
        valueInput.spellcheck = false;
        valueInput.dataset.optionValue = String(index);
        valueInput.setAttribute("aria-label", `Wartość techniczna opcji ${index + 1}`);
        valueInput.placeholder = "wartość";
        valueInput.addEventListener("input", () => {
          rows[index].value = valueInput.value;
          refreshMessages();
          emit(`options-value:${index}`);
        });
        fields.append(valueInput);
      }
      const tools = document.createElement("div");
      tools.className = "fb-options__tools";
      if (supportsDefault) {
        const defaultLabel = document.createElement("label");
        defaultLabel.className = "fb-options__default";
        const radio = document.createElement("input");
        radio.type = "radio";
        radio.name = `fb-default-${field._key}`;
        radio.checked = defaultValue !== "" && defaultValue === row.value;
        radio.addEventListener("change", () => {
          defaultValue = row.value;
          onDefaultChange(defaultValue);
        });
        defaultLabel.append(radio, Object.assign(document.createElement("span"), { className: "fb-sr-only", textContent: `Ustaw opcję ${index + 1} jako domyślną` }));
        defaultLabel.title = "Wartość domyślna";
        tools.append(defaultLabel);
      }
      tools.append(
        toolButton("up", `Przenieś opcję ${index + 1} wyżej`, () => moveRow(index, index - 1), index === 0),
        toolButton("down", `Przenieś opcję ${index + 1} niżej`, () => moveRow(index, index + 1), index === rows.length - 1),
        toolButton("copy", `Duplikuj opcję ${index + 1}`, () => duplicateRow(index)),
        toolButton("trash", `Usuń opcję ${index + 1}`, () => removeRow(index)),
      );
      item.append(grip, fields, tools);
      list.append(item);
    });
    refreshMessages();
    requestAnimationFrame(() => list.querySelectorAll("textarea").forEach(autosize));
    if (focus !== null) list.querySelector(`[data-option-label="${focus}"]`)?.focus();
  };

  const addRow = (index = rows.length, label = null) => {
    const values = rows.map((row) => row.value);
    const text = label ?? uniqueValue(values, `Opcja ${rows.length + 1}`);
    rows.splice(index, 0, pairs ? { value: uniqueValue(values, text), label: text } : { value: uniqueValue(values, text), label: text });
    emit();
    render(index);
  };
  const moveRow = (from, to) => {
    if (to < 0 || to >= rows.length) return;
    const [row] = rows.splice(from, 1);
    rows.splice(to, 0, row);
    emit();
    render();
    list.querySelector(`[data-option-label="${to}"]`)?.focus();
    announce?.(`Opcja przeniesiona na pozycję ${to + 1} z ${rows.length}.`);
  };
  const duplicateRow = (index) => {
    const values = rows.map((row) => row.value);
    const source = rows[index];
    rows.splice(index + 1, 0, { value: uniqueValue(values, `${source.value} kopia`), label: pairs ? `${source.label} (kopia)` : uniqueValue(values, `${source.value} kopia`) });
    emit();
    render(index + 1);
  };
  const removeRow = (index) => {
    const row = rows[index];
    const doRemove = () => {
      rows.splice(index, 1);
      if (defaultValue === row.value) {
        defaultValue = "";
        onDefaultChange("");
      }
      emit();
      render(Math.min(index, rows.length - 1));
    };
    const usage = usedValues(row.value);
    if (savedValues.has(row.value) || usage.length) {
      const reasons = [
        savedValues.has(row.value) ? "wartość jest zapisana w formularzu i może występować w zgłoszeniach" : "",
        usage.length ? `jest używana w warunkach pól: ${usage.join(", ")}` : "",
      ].filter(Boolean);
      const text = `Usunąć opcję „${row.label || row.value}”? Uwaga: ${reasons.join("; ")}.`;
      if (window.AdminModal?.confirm) window.AdminModal.confirm(text, document.activeElement, doRemove);
      else if (window.confirm(text)) doRemove();
      return;
    }
    doRemove();
  };

  list.addEventListener("dragstart", (event) => {
    const item = event.target.closest("[data-option-row]");
    if (!item) return;
    event.stopPropagation();
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", `option:${item.dataset.optionRow}`);
    list.dataset.dragging = item.dataset.optionRow;
  });
  list.addEventListener("dragover", (event) => {
    if (list.dataset.dragging === undefined) return;
    event.preventDefault();
    event.stopPropagation();
  });
  list.addEventListener("drop", (event) => {
    if (list.dataset.dragging === undefined) return;
    event.preventDefault();
    event.stopPropagation();
    const from = Number(list.dataset.dragging);
    delete list.dataset.dragging;
    const target = event.target.closest("[data-option-row]");
    if (target) moveRow(from, Number(target.dataset.optionRow));
  });
  list.addEventListener("dragend", () => {
    delete list.dataset.dragging;
    list.querySelectorAll("[draggable=true]").forEach((item) => {
      item.draggable = false;
    });
  });

  const actions = document.createElement("div");
  actions.className = "fb-options__actions";
  const add = document.createElement("button");
  add.type = "button";
  add.className = "admin-button-secondary fb-button-small";
  add.append(icon("plus"), document.createTextNode("Dodaj opcję"));
  add.addEventListener("click", () => addRow());
  const bulkToggle = document.createElement("button");
  bulkToggle.type = "button";
  bulkToggle.className = "admin-link-button fb-link";
  bulkToggle.textContent = "Dodaj wiele z listy";
  bulkToggle.setAttribute("aria-expanded", "false");
  actions.append(add, bulkToggle);

  const bulk = document.createElement("div");
  bulk.className = "fb-options__bulk";
  bulk.hidden = true;
  const bulkId = `fb-bulk-${field._key}`;
  const bulkLabel = Object.assign(document.createElement("label"), {
    htmlFor: bulkId,
    textContent: pairs ? "Jedna opcja w wierszu (opcjonalnie: wartość|etykieta)" : "Jedna opcja w wierszu",
  });
  const bulkInput = document.createElement("textarea");
  bulkInput.id = bulkId;
  bulkInput.className = "fb-input";
  bulkInput.rows = 5;
  const bulkApply = document.createElement("button");
  bulkApply.type = "button";
  bulkApply.className = "admin-button-secondary fb-button-small";
  bulkApply.textContent = "Dodaj opcje";
  bulk.append(bulkLabel, bulkInput, bulkApply);
  bulkToggle.addEventListener("click", () => {
    bulk.hidden = !bulk.hidden;
    bulkToggle.setAttribute("aria-expanded", String(!bulk.hidden));
    if (!bulk.hidden) bulkInput.focus();
  });
  bulkApply.addEventListener("click", () => {
    const existing = new Set(rows.map((row) => row.value));
    let added = 0;
    let skipped = 0;
    bulkInput.value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean).forEach((line) => {
      let value = line;
      let label = line;
      if (pairs && line.includes("|")) {
        value = line.split("|")[0].trim();
        label = line.split("|").slice(1).join("|").trim() || value;
      }
      if (!value || existing.has(value)) {
        skipped += 1;
        return;
      }
      existing.add(value);
      rows.push({ value, label });
      added += 1;
    });
    bulkInput.value = "";
    emit();
    render();
    announce?.(`Dodano ${added} opcji${skipped ? `, pominięto ${skipped} duplikatów lub pustych wierszy` : ""}.`);
  });

  container.replaceChildren(list, messages, actions, bulk);
  if (supportsDefault) {
    const clear = document.createElement("button");
    clear.type = "button";
    clear.className = "admin-link-button fb-link";
    clear.textContent = "Usuń wartość domyślną";
    clear.addEventListener("click", () => {
      defaultValue = "";
      onDefaultChange("");
      render();
    });
    actions.append(clear);
  }
  render();
}
