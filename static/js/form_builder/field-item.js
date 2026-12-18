import { fieldDisplayLabel, icon, optionLabel, optionValue, typeLabel } from "./field-catalog.js";

export function sanitizeStaticTextPreview(value) {
  const allowedTags = new Set(["P", "H1", "H2", "H3", "H4", "H5", "H6", "BR", "STRONG", "B", "EM", "I", "U", "UL", "OL", "LI", "A"]);
  const discardedTags = new Set(["SCRIPT", "STYLE", "IFRAME", "OBJECT", "EMBED", "SVG", "MATH", "TEMPLATE"]);
  const template = document.createElement("template");
  template.innerHTML = String(value || "");

  const sanitizeNode = (node) => {
    [...node.children].forEach((element) => {
      const tagName = element.tagName.toUpperCase();
      if (discardedTags.has(tagName)) {
        element.remove();
        return;
      }
      sanitizeNode(element);
      if (!allowedTags.has(tagName)) {
        element.replaceWith(...element.childNodes);
        return;
      }
      [...element.attributes].forEach((attribute) => {
        const allowed = tagName === "A" && ["href", "target", "title"].includes(attribute.name);
        if (!allowed) element.removeAttribute(attribute.name);
      });
      if (tagName === "A") {
        const href = String(element.getAttribute("href") || "").trim();
        if (href && !href.startsWith("https://") && !href.startsWith("http://") && !href.startsWith("mailto:")) {
          element.removeAttribute("href");
        }
        if (element.getAttribute("target") === "_blank") element.setAttribute("rel", "noopener noreferrer");
      }
    });
  };
  sanitizeNode(template.content);
  return template.innerHTML;
}

const button = (iconName, label, className, onClick) => {
  const element = document.createElement("button");
  element.type = "button";
  element.className = className;
  element.setAttribute("aria-label", label);
  element.title = label;
  element.append(icon(iconName));
  element.addEventListener("click", (event) => {
    event.stopPropagation();
    onClick?.(event);
  });
  return element;
};

/*
 * Karta pola w obszarze roboczym.
 * actions: select, duplicate, remove, moveUp, moveDown, edit, insertBefore(trigger),
 *          addNested(trigger) oraz akcje dzieci grupy (selectNested, ...).
 */
export function createFieldItem(field, index, selected, actions = {}, context = {}) {
  const item = document.createElement("article");
  item.className = `form-builder__field fb-field${selected ? " is-selected" : ""}`;
  item.draggable = true;
  item.dataset.fieldKey = field._key;
  item.dataset.fieldName = field.name;
  item.dataset.fieldIndex = String(index);
  item.dataset.fieldType = field.type;
  if (field.type === "repeatable_group") item.dataset.repeatableGroup = field._key;
  const span = field.width_span || 12;
  item.style.setProperty("--field-span", String(span));
  item.dataset.span = String(span);
  item.style.setProperty("--field-width", `${(span / 12) * 100}%`);
  item.tabIndex = 0;
  if (selected) item.setAttribute("aria-current", "true");
  const issueLevel = context.issueLevel || "";
  if (issueLevel) item.dataset.issue = issueLevel;
  item.setAttribute(
    "aria-label",
    `${fieldDisplayLabel(field)}, ${typeLabel(field.type)}${field.required ? ", wymagane" : ""}${
      issueLevel === "error" ? ", błąd konfiguracji" : issueLevel === "warning" ? ", ostrzeżenie" : ""
    }`,
  );

  if (actions.insertBefore) {
    const insert = button("plus", "Wstaw pole przed tym polem", "fb-field__insert", (event) =>
      actions.insertBefore(event.currentTarget),
    );
    insert.tabIndex = -1;
    item.append(insert);
  }

  const head = document.createElement("div");
  head.className = "form-builder__field-head fb-field__head";
  const grip = document.createElement("span");
  grip.className = "form-builder__drag-handle fb-field__grip";
  grip.setAttribute("aria-hidden", "true");
  grip.append(icon("grip"));
  const label = document.createElement("span");
  label.className = "form-builder__field-label fb-field__label";
  label.textContent = field.type === "static_text" ? typeLabel(field.type) : field.label || field.name;
  if (field.required || field.required_if) {
    const marker = document.createElement("span");
    marker.className = "form-builder__field-required";
    marker.textContent = " *";
    marker.hidden = !field.required;
    marker.setAttribute("aria-hidden", "true");
    label.append(marker);
  }
  const badges = document.createElement("span");
  badges.className = "fb-field__badges";
  const badge = (iconName, text, modifier) => {
    const element = document.createElement("span");
    element.className = `fb-badge fb-badge--${modifier}`;
    element.title = text;
    element.append(icon(iconName), Object.assign(document.createElement("span"), { className: "fb-sr-only", textContent: text }));
    badges.append(element);
  };
  if (field.visible_if || field.required_if) badge("condition", "Pole warunkowe", "condition");
  if (field.consent) badge("check", "Zgoda lub oświadczenie", "consent");
  if (field.readonly) badge("lock", "Tylko do odczytu", "muted");
  if (issueLevel === "error") badge("alert", "Błąd konfiguracji", "error");
  else if (issueLevel === "warning") badge("alert", "Ostrzeżenie", "warning");
  const type = document.createElement("span");
  type.className = "fb-field__type";
  type.textContent = typeLabel(field.type);
  head.append(grip, label, badges, type);
  item.append(head);

  if (field.type !== "static_text" && field.content_html) {
    const information = document.createElement("div");
    information.className = "form-builder__static-text-preview";
    information.innerHTML = sanitizeStaticTextPreview(field.content_html);
    item.append(information);
  }
  item.append(previewControl(field, actions));
  if (field.help_text) {
    const help = document.createElement("p");
    help.className = "fb-field__help";
    help.textContent = String(field.help_text).replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim();
    item.append(help);
  }

  if (selected && actions.duplicate) item.append(fieldToolbar(field, actions, context));

  item.addEventListener("click", (event) => {
    event.stopPropagation();
    if (item.closest("[data-form-builder]")?.classList.contains("is-preview")) return;
    actions.select?.();
  });
  item.addEventListener("dblclick", (event) => {
    event.stopPropagation();
    if (item.closest("[data-form-builder]")?.classList.contains("is-preview")) return;
    actions.edit?.();
  });
  item.addEventListener("keydown", (event) => {
    if (event.target !== item) return;
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      event.stopPropagation();
      if (selected && event.key === "Enter") actions.edit?.();
      else actions.select?.();
    }
  });
  return item;
}

function fieldToolbar(field, actions, context) {
  const toolbar = document.createElement("div");
  toolbar.className = "fb-field__toolbar";
  toolbar.setAttribute("role", "toolbar");
  toolbar.setAttribute("aria-label", `Operacje pola ${fieldDisplayLabel(field)}`);
  toolbar.append(
    button("edit", "Edytuj właściwości", "fb-tool", actions.edit),
    button("copy", "Duplikuj pole", "fb-tool", actions.duplicate),
    button("up", "Przenieś wyżej (Alt+↑)", "fb-tool", actions.moveUp),
    button("down", "Przenieś niżej (Alt+↓)", "fb-tool", actions.moveDown),
  );
  if (field.type === "repeatable_group" && actions.addNested) {
    toolbar.append(button("plus", "Dodaj pole do grupy", "fb-tool", (event) => actions.addNested(event.currentTarget)));
  }
  toolbar.append(button("trash", "Usuń pole", "fb-tool fb-tool--danger", actions.remove));
  toolbar.querySelectorAll("button")[2].disabled = Boolean(context.isFirst);
  toolbar.querySelectorAll("button")[3].disabled = Boolean(context.isLast);
  toolbar.addEventListener("keydown", (event) => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    const items = [...toolbar.querySelectorAll("button:not([disabled])")];
    const current = items.indexOf(document.activeElement);
    if (current < 0) return;
    event.preventDefault();
    event.stopPropagation();
    const next =
      event.key === "Home" ? 0 : event.key === "End" ? items.length - 1 : (current + (event.key === "ArrowRight" ? 1 : -1) + items.length) % items.length;
    items[next].focus();
  });
  return toolbar;
}

function previewControl(field, actions) {
  if (field.type === "static_text") {
    const text = document.createElement("div");
    text.className = "form-builder__static-text-preview";
    text.innerHTML = sanitizeStaticTextPreview(field.content_html || "");
    if (!text.textContent.trim()) {
      text.classList.add("is-empty");
      text.textContent = "Uzupełnij treść w panelu właściwości.";
    }
    return text;
  }
  if (field.type === "repeatable_group") return repeatableGroupEditor(field, actions);
  if (["radio", "checkbox"].includes(field.type)) {
    const list = document.createElement("div");
    list.className = "form-builder__option-preview";
    const options = field.options?.length ? field.options : ["Opcja 1"];
    options.forEach((option) => {
      const label = document.createElement("label");
      const input = document.createElement("input");
      const text = document.createElement("span");
      input.type = field.type;
      input.value = optionValue(option);
      input.dataset.previewControl = "";
      input.tabIndex = -1;
      if (field.type === "radio") input.name = `preview-${field._key}`;
      input.disabled = true;
      text.textContent = optionLabel(option);
      label.append(input, text);
      list.append(label);
    });
    return list;
  }
  const control =
    field.type === "textarea"
      ? document.createElement("textarea")
      : field.type === "select"
        ? document.createElement("select")
        : document.createElement("input");
  control.className = "form-builder__control";
  control.disabled = true;
  control.tabIndex = -1;
  control.dataset.previewControl = "";
  control.setAttribute("aria-hidden", "true");
  if (["time", "date", "number", "email", "tel"].includes(field.type)) control.type = field.type;
  if (field.type === "textarea") control.rows = 2;
  if (field.type === "file") {
    control.type = "text";
    control.value = `Wybierz plik (${(field.allowed_extensions || ["pdf"]).join(", ")})`;
  } else if (field.type === "select") {
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = "— wybierz —";
    control.append(placeholder);
    (field.options || []).forEach((item) => {
      const choice = document.createElement("option");
      choice.value = optionValue(item);
      choice.textContent = optionLabel(item);
      control.append(choice);
    });
    control.multiple = field.multiple === true;
    if (field.default) control.value = field.default;
  } else {
    control.placeholder = field.placeholder || "";
    if (field.default && field.type !== "date" && field.type !== "time") control.value = String(field.default);
  }
  return control;
}

function repeatableGroupEditor(group, actions) {
  const container = document.createElement("div");
  container.className = "form-builder__nested-canvas fb-group";
  container.dataset.repeatableGroup = group._key;
  container.addEventListener("click", (event) => event.stopPropagation());
  const summary = document.createElement("div");
  summary.className = "form-builder__repeatable-summary fb-group__summary";
  summary.textContent = `${group.item_label || "Element"} · od ${group.min_items ?? 1} do ${group.max_items ?? 20}`;
  container.append(summary);
  const fieldsContainer = document.createElement("div");
  fieldsContainer.className = "form-builder__nested-fields fb-group__fields";
  fieldsContainer.dataset.nestedFields = group._key;
  const children = Array.isArray(group.fields) ? group.fields : [];
  if (!children.length) {
    const empty = document.createElement("div");
    empty.className = "form-builder__nested-empty fb-group__empty";
    empty.textContent = "Przeciągnij tutaj pole albo użyj przycisku „Dodaj pole do grupy”.";
    fieldsContainer.append(empty);
  }
  children.forEach((child, index) => {
    const childItem = createFieldItem(
      child,
      index,
      actions.isNestedSelected?.(group._key, child._key) || false,
      {
        select: () => actions.selectNested?.(group._key, child._key),
        edit: () => actions.editNested?.(group._key, child._key),
        duplicate: actions.duplicateNested ? () => actions.duplicateNested(group._key, child._key) : null,
        remove: () => actions.removeNested?.(group._key, child._key),
        moveUp: () => actions.moveNested?.(group._key, child._key, -1),
        moveDown: () => actions.moveNested?.(group._key, child._key, 1),
      },
      { isFirst: index === 0, isLast: index === children.length - 1, issueLevel: actions.issueLevelOf?.(child._key) },
    );
    childItem.dataset.parentGroupKey = group._key;
    childItem.dataset.nestedField = "true";
    fieldsContainer.append(childItem);
  });
  container.append(fieldsContainer);
  return container;
}
