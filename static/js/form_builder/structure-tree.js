import { fieldDisplayLabel, icon, typeLabel } from "./field-catalog.js";
import { sectionRuns } from "./field-operations.js";

const normalize = (value) =>
  String(value || "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase();

/*
 * Drzewo struktury formularza: sekcje → pola → pola grupy.
 * actions: select(key), moveTo(key, {index, section}), moveToSection(key, section),
 *          renameSection(start, name), issueLevel(key)
 */
export function createStructureTree(root, actions) {
  const list = root.querySelector("[data-structure-tree]");
  const search = root.querySelector("[data-tree-search]");
  const collapsed = new Set();
  let lastFields = [];
  let lastSelected = null;
  let dragKey = null;

  const node = (field, index, parentKey) => {
    const item = document.createElement("li");
    item.className = "fb-tree__node";
    const button = document.createElement("button");
    button.type = "button";
    button.className = "fb-tree__item";
    button.dataset.treeKey = field._key;
    if (!parentKey) {
      button.draggable = true;
      button.dataset.treeIndex = String(index);
    }
    if (field._key === lastSelected) button.setAttribute("aria-current", "true");
    const label = document.createElement("span");
    label.className = "fb-tree__label";
    label.textContent = fieldDisplayLabel(field);
    button.title = `${fieldDisplayLabel(field)} · ${typeLabel(field.type)} · ${field.name}`;
    const marks = document.createElement("span");
    marks.className = "fb-tree__marks";
    const describe = [typeLabel(field.type)];
    if (field.required) {
      marks.append(Object.assign(document.createElement("span"), { className: "fb-tree__required", textContent: "*" }));
      describe.push("wymagane");
    }
    if (field.visible_if || field.required_if) {
      marks.append(icon("condition", "fb-icon fb-tree__mark"));
      describe.push("warunkowe");
    }
    const issue = actions.issueLevel(field._key);
    if (issue === "error" || issue === "warning") {
      marks.append(icon("alert", `fb-icon fb-tree__mark is-${issue}`));
      describe.push(issue === "error" ? "błąd konfiguracji" : "ostrzeżenie");
    }
    const sr = Object.assign(document.createElement("span"), { className: "fb-sr-only", textContent: `, ${describe.join(", ")}` });
    button.append(icon(field.type, "fb-icon fb-tree__type"), label, sr, marks);
    item.append(button);
    if (Array.isArray(field.fields) && field.fields.length) {
      const children = document.createElement("ul");
      children.className = "fb-tree__children";
      field.fields.forEach((child, childIndex) => children.append(node(child, childIndex, field._key)));
      item.append(children);
    }
    return item;
  };

  const matches = (field, query) =>
    !query ||
    normalize(`${fieldDisplayLabel(field)} ${field.name} ${typeLabel(field.type)}`).includes(query) ||
    (field.fields || []).some((child) => matches(child, query));

  const render = (fields = lastFields, selectedKey = lastSelected) => {
    lastFields = fields;
    lastSelected = selectedKey;
    const query = normalize(search?.value.trim());
    const fragment = document.createDocumentFragment();
    sectionRuns(fields).forEach((run) => {
      const runFields = run.keys.map((_key, offset) => ({ field: fields[run.start + offset], index: run.start + offset }));
      const visible = runFields.filter(({ field }) => matches(field, query));
      if (query && !visible.length) return;
      const sectionItem = document.createElement("li");
      sectionItem.className = "fb-tree__section";
      sectionItem.dataset.treeSection = run.section;
      sectionItem.dataset.treeSectionEnd = String(run.start + run.keys.length);
      const header = document.createElement("div");
      header.className = "fb-tree__section-header";
      const toggle = document.createElement("button");
      toggle.type = "button";
      toggle.className = "fb-tree__toggle";
      const id = `${run.start}:${run.section}`;
      const isCollapsed = collapsed.has(id) && !query;
      toggle.setAttribute("aria-expanded", String(!isCollapsed));
      toggle.append(icon("chevron", "fb-icon fb-tree__chevron"));
      const title = document.createElement("span");
      title.className = "fb-tree__section-title";
      title.textContent = run.section || "Bez sekcji";
      const count = Object.assign(document.createElement("span"), { className: "fb-tree__count", textContent: String(run.keys.length) });
      toggle.append(title, count);
      toggle.addEventListener("click", () => {
        if (collapsed.has(id)) collapsed.delete(id);
        else collapsed.add(id);
        render();
      });
      header.append(toggle);
      if (run.section) {
        const rename = document.createElement("button");
        rename.type = "button";
        rename.className = "fb-tree__rename";
        rename.setAttribute("aria-label", `Zmień nazwę sekcji ${run.section}`);
        rename.title = "Zmień nazwę sekcji";
        rename.append(icon("edit"));
        rename.addEventListener("click", () => beginRename(header, run));
        header.append(rename);
      }
      sectionItem.append(header);
      if (!isCollapsed) {
        const children = document.createElement("ul");
        children.className = "fb-tree__children";
        visible.forEach(({ field, index }) => children.append(node(field, index, null)));
        sectionItem.append(children);
      }
      fragment.append(sectionItem);
    });
    list.replaceChildren(fragment);
    const empty = root.querySelector("[data-tree-empty]");
    if (empty) empty.hidden = Boolean(list.children.length);
  };

  const beginRename = (header, run) => {
    const input = document.createElement("input");
    input.className = "fb-input fb-tree__rename-input";
    input.value = run.section;
    input.setAttribute("aria-label", "Nowa nazwa sekcji");
    header.replaceChildren(input);
    input.focus();
    input.select();
    let done = false;
    const finish = (commit) => {
      if (done) return;
      done = true;
      const value = input.value.trim();
      if (commit && value && value !== run.section) actions.renameSection(run.start, value);
      else render();
    };
    input.addEventListener("keydown", (event) => {
      event.stopPropagation();
      if (event.key === "Enter") {
        event.preventDefault();
        finish(true);
      } else if (event.key === "Escape") finish(false);
    });
    input.addEventListener("blur", () => finish(true));
  };

  search?.addEventListener("input", () => render());

  list.addEventListener("click", (event) => {
    const button = event.target.closest("[data-tree-key]");
    if (button) actions.select(button.dataset.treeKey, { reveal: true });
  });

  list.addEventListener("keydown", (event) => {
    if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key) || event.altKey) return;
    const items = [...list.querySelectorAll(".fb-tree__item, .fb-tree__toggle")];
    const current = items.indexOf(document.activeElement);
    if (current < 0) return;
    event.preventDefault();
    const next =
      event.key === "Home" ? 0 : event.key === "End" ? items.length - 1 : Math.max(0, Math.min(items.length - 1, current + (event.key === "ArrowDown" ? 1 : -1)));
    items[next].focus();
  });

  list.addEventListener("dragstart", (event) => {
    const button = event.target.closest("[data-tree-key][draggable=true]");
    if (!button) return;
    dragKey = button.dataset.treeKey;
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", `tree:${dragKey}`);
  });
  list.addEventListener("dragend", () => {
    dragKey = null;
    list.querySelectorAll(".is-drop-before, .is-drop-after, .is-drop-target").forEach((element) =>
      element.classList.remove("is-drop-before", "is-drop-after", "is-drop-target"),
    );
  });
  list.addEventListener("dragover", (event) => {
    if (!dragKey) return;
    event.preventDefault();
    list.querySelectorAll(".is-drop-before, .is-drop-after, .is-drop-target").forEach((element) =>
      element.classList.remove("is-drop-before", "is-drop-after", "is-drop-target"),
    );
    const target = event.target.closest("[data-tree-index]");
    if (target) {
      const rect = target.getBoundingClientRect();
      target.classList.add(event.clientY > rect.top + rect.height / 2 ? "is-drop-after" : "is-drop-before");
      return;
    }
    event.target.closest(".fb-tree__section")?.classList.add("is-drop-target");
  });
  list.addEventListener("drop", (event) => {
    if (!dragKey) return;
    event.preventDefault();
    const key = dragKey;
    dragKey = null;
    const target = event.target.closest("[data-tree-index]");
    if (target) {
      const after = target.classList.contains("is-drop-after");
      const targetField = lastFields[Number(target.dataset.treeIndex)];
      actions.moveTo(key, { index: Number(target.dataset.treeIndex) + (after ? 1 : 0), section: targetField?.section || "" });
      return;
    }
    const section = event.target.closest(".fb-tree__section");
    if (section) actions.moveToSection(key, section.dataset.treeSection);
  });

  return {
    render,
    reveal(key) {
      const button = list.querySelector(`[data-tree-key="${CSS.escape(key)}"]`);
      button?.scrollIntoView({ block: "nearest" });
    },
    focus(key) {
      list.querySelector(`[data-tree-key="${CSS.escape(key)}"]`)?.focus();
    },
  };
}
