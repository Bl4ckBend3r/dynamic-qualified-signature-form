import { createFieldItem } from "./field-item.js";
import { icon } from "./field-catalog.js";
import { sectionRuns } from "./field-operations.js";

function itemActions(field, actions) {
  const key = field._key;
  return {
    select: () => actions.select(key),
    edit: () => actions.edit(key),
    duplicate: () => actions.duplicate(key),
    remove: () => actions.remove(key),
    moveUp: () => actions.move(key, -1),
    moveDown: () => actions.move(key, 1),
    insertBefore: (trigger) => actions.openInsertMenu(trigger, { beforeKey: key }),
    addNested: (trigger) => actions.openInsertMenu(trigger, { parentKey: key }),
    selectNested: (_groupKey, childKey) => actions.select(childKey),
    editNested: (_groupKey, childKey) => actions.edit(childKey),
    duplicateNested: (_groupKey, childKey) => actions.duplicate(childKey),
    removeNested: (_groupKey, childKey) => actions.remove(childKey),
    moveNested: (_groupKey, childKey, delta) => actions.move(childKey, delta),
    isNestedSelected: (_groupKey, childKey) => actions.selectedKey() === childKey,
    issueLevelOf: (childKey) => actions.issueLevel(childKey),
  };
}

export function buildFieldElement(fields, field, index, actions) {
  return createFieldItem(field, index, actions.selectedKey() === field._key, itemActions(field, actions), {
    isFirst: index === 0,
    isLast: index === fields.length - 1,
    issueLevel: actions.issueLevel(field._key),
  });
}

export function renderCanvas(canvas, fields, actions) {
  const fragment = document.createDocumentFragment();
  const runs = sectionRuns(fields);
  const hasSections = runs.some((run) => run.section);
  runs.forEach((run) => {
    const section = document.createElement("section");
    section.className = "fb-section";
    section.dataset.sectionStart = String(run.start);
    section.dataset.sectionName = run.section;
    if (hasSections) {
      const header = document.createElement("header");
      header.className = "fb-section__header";
      const title = document.createElement("h3");
      title.className = "form-builder__section-title fb-section__title";
      title.id = `fb-section-${run.start}`;
      title.textContent = run.section || "Pola bez sekcji";
      if (!run.section) title.classList.add("is-unnamed");
      section.setAttribute("aria-labelledby", title.id);
      const count = document.createElement("span");
      count.className = "fb-section__count";
      count.textContent = `${run.keys.length} ${run.keys.length === 1 ? "pole" : "pól"}`;
      header.append(icon("section"), title, count);
      section.append(header);
    }
    const grid = document.createElement("div");
    grid.className = "fb-section__grid";
    run.keys.forEach((_key, offset) => {
      const index = run.start + offset;
      grid.append(buildFieldElement(fields, fields[index], index, actions));
    });
    section.append(grid);
    const add = document.createElement("button");
    add.type = "button";
    add.className = "fb-section__add";
    add.dataset.sectionAdd = String(run.start + run.keys.length);
    add.append(icon("plus"), document.createTextNode(run.section ? `Dodaj pole w sekcji „${run.section}”` : "Dodaj pole"));
    add.addEventListener("click", (event) => {
      event.stopPropagation();
      actions.openInsertMenu(add, { index: run.start + run.keys.length, section: run.section });
    });
    section.append(add);
    fragment.append(section);
  });
  canvas.replaceChildren(fragment);
}

/* Aktualizacja jednej karty bez przebudowy całego obszaru roboczego. */
export function updateCanvasItem(canvas, fields, key, actions) {
  const element = canvas.querySelector(`[data-field-key="${CSS.escape(key)}"]`);
  if (!element) return false;
  const index = fields.findIndex((field) => field._key === key);
  if (index < 0) {
    const parent = fields.find((field) => (field.fields || []).some((child) => child._key === key));
    if (!parent) return false;
    return updateCanvasItem(canvas, fields, parent._key, actions);
  }
  const replacement = buildFieldElement(fields, fields[index], index, actions);
  const hadFocus = element.contains(document.activeElement) && document.activeElement === element;
  // Pola warunkowe osadzone pod opcją tej karty (conditional_field_layout.js) nie mogą zniknąć razem z nią:
  // wracają za kartę, a układ warunkowy ponownie umieszcza je pod właściwą opcją.
  const nestedConditional = element.querySelectorAll(":scope > .form-builder__option-preview > [data-field-key]");
  if (nestedConditional.length) element.after(...nestedConditional);
  element.replaceWith(replacement);
  if (hadFocus) replacement.focus({ preventScroll: true });
  return true;
}
