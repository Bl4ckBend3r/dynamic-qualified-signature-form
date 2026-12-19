/* Panel struktury: nawigacja i kolejność bloków. Paragraf grupuje bloki do następnego paragrafu. */
import { blockText } from "./model.js";
import { blockIcon, blockLabel } from "./catalog.js";
import { createKeyedList, h, icon } from "./dom.js";
import { indexOfKey } from "./operations.js";

export function createStructure({ describeVariable, root, store, commands, getIssues, onNavigate, onExtend, readonly }) {
  const list = root.querySelector("[data-builder-structure]");
  const search = root.querySelector("[data-builder-structure-search]");
  const empty = root.querySelector("[data-builder-structure-empty]");
  const collapsed = new Set();
  const excerpts = new WeakMap();

  const excerpt = (block) => {
    if (!excerpts.has(block)) excerpts.set(block, blockText(block).replace(/\{\{\s*([\w.]+)\s*\}\}/g, (_token, name) => `[${describeVariable(name).label}]`).slice(0, 90));
    return excerpts.get(block);
  };

  const keyed = createKeyedList(list, {
    create(entry) {
      const node = h(
        "li",
        { class: "db-tree__item", "data-tree-key": entry._key, draggable: readonly ? null : "true" },
        h("button", { type: "button", class: "db-tree__toggle", "data-tree-toggle": true, hidden: true }, icon("chevron")),
        h("button", { type: "button", class: "db-tree__select", "data-tree-select": true }, h("span", { class: "db-tree__icon" }), h("span", { class: "db-tree__text" }, h("strong"), h("span")), h("span", { class: "db-tree__flags" })),
      );
      return node;
    },
    update(record, entry) {
      const { node } = record;
      const block = entry.data;
      if (record.item?.data !== block) {
        const [toggle, select] = node.children;
        const [iconNode, text] = select.children;
        if (record.type !== block.type) iconNode.replaceChildren(icon(blockIcon(block)));
        record.type = block.type;
        text.children[0].textContent = blockLabel(block);
        text.children[1].textContent = excerpt(block);
        toggle.hidden = block.type !== "agreement_section";
        node.classList.toggle("is-section", block.type === "agreement_section");
      }
      const severity = getIssues().get(entry._key) || "";
      const flags = `${block.condition ? "c" : ""}${severity}`;
      if (record.flags !== flags) {
        record.flags = flags;
        const marks = [];
        if (block.condition) marks.push(h("span", { class: "db-tree__flag", title: "Wyświetlany warunkowo" }, icon("condition"), h("span", { class: "db-sr-only" }, "Wyświetlany warunkowo")));
        if (severity === "error" || severity === "warning")
          marks.push(h("span", { class: `db-tree__flag is-${severity}`, title: "Wymaga poprawy" }, icon("alert"), h("span", { class: "db-sr-only" }, "Wymaga poprawy")));
        node.querySelector(".db-tree__flags").replaceChildren(...marks);
      }
    },
  });

  function render() {
    keyed.render(store.entries);
    const query = search.value.trim().toLocaleLowerCase("pl");
    let parent = null;
    let visible = 0;
    const selected = new Set(store.selectedKeys);
    store.entries.forEach((entry) => {
      const { node } = keyed.records.get(entry._key);
      const isSection = entry.data.type === "agreement_section";
      if (isSection) parent = entry._key;
      const matches = !query || `${blockLabel(entry.data)} ${excerpt(entry.data)}`.toLocaleLowerCase("pl").includes(query);
      node.hidden = !matches || (!query && !isSection && parent !== null && collapsed.has(parent));
      node.classList.toggle("is-nested", !isSection && parent !== null);
      if (!node.hidden) visible += 1;
      if (isSection) {
        const open = !collapsed.has(entry._key);
        node.firstElementChild.setAttribute("aria-expanded", String(open));
        node.firstElementChild.setAttribute("aria-label", open ? "Zwiń paragraf" : "Rozwiń paragraf");
      }
      const active = entry._key === store.activeKey;
      node.classList.toggle("is-active", active || (selected.size > 1 && selected.has(entry._key)));
      if (active) node.children[1].setAttribute("aria-current", "true");
      else node.children[1].removeAttribute("aria-current");
    });
    empty.hidden = visible > 0;
    empty.textContent = store.entries.length ? "Brak bloków pasujących do wyszukiwania." : "Dokument nie ma jeszcze bloków.";
  }

  function revealActive() {
    const node = keyed.records.get(store.activeKey)?.node;
    if (!node || node.hidden || list.offsetParent === null) return;
    const bounds = list.getBoundingClientRect();
    const rect = node.getBoundingClientRect();
    if (rect.top < bounds.top) list.scrollTop -= bounds.top - rect.top;
    else if (rect.bottom > bounds.bottom) list.scrollTop += rect.bottom - bounds.bottom;
  }

  const keyOf = (node) => node?.closest?.("[data-tree-key]")?.dataset.treeKey || null;

  search.addEventListener("input", render);
  list.addEventListener("click", (event) => {
    const key = keyOf(event.target);
    if (!key) return;
    if (event.target.closest("[data-tree-toggle]")) {
      if (!collapsed.delete(key)) collapsed.add(key);
      render();
      return;
    }
    if (event.shiftKey && store.activeKey !== null && store.activeKey !== key) {
      onExtend(store.anchorKey ?? store.activeKey, key);
      return;
    }
    onNavigate(key, { focus: event.detail > 0 });
  });
  list.addEventListener("keydown", (event) => {
    const key = keyOf(event.target);
    if (!key || !event.target.matches("[data-tree-select]")) return;
    const step = { ArrowUp: -1, ArrowDown: 1 }[event.key];
    if (step && event.altKey && event.shiftKey) {
      event.preventDefault();
      commands.moveBy(step, key);
      render();
      keyed.records.get(key).node.children[1].focus();
    } else if (step) {
      event.preventDefault();
      const buttons = [...list.querySelectorAll("li:not([hidden]) > [data-tree-select]")];
      buttons[buttons.indexOf(event.target) + step]?.focus();
    } else if (event.key === "Delete" && !readonly) {
      event.preventDefault();
      commands.remove(key);
      render();
      keyed.records.get(store.activeKey)?.node.children[1].focus();
    }
  });

  let over = null;
  const clear = () => {
    over?.classList.remove("is-drop-before", "is-drop-after");
    over = null;
  };
  list.addEventListener("dragstart", (event) => {
    event.dataTransfer.setData("text/agreement-block", keyOf(event.target));
    event.dataTransfer.effectAllowed = "move";
  });
  list.addEventListener("dragover", (event) => {
    if (!event.dataTransfer.types.includes("text/agreement-block")) return;
    event.preventDefault();
    clear();
    over = event.target.closest("[data-tree-key]");
    if (!over) return;
    const bounds = over.getBoundingClientRect();
    over.classList.add(event.clientY < bounds.top + bounds.height / 2 ? "is-drop-before" : "is-drop-after");
  });
  list.addEventListener("dragleave", clear);
  list.addEventListener("dragend", clear);
  list.addEventListener("drop", (event) => {
    const key = event.dataTransfer.getData("text/agreement-block");
    const target = keyOf(event.target);
    const after = over?.classList.contains("is-drop-after");
    clear();
    if (!key || !target) return;
    event.preventDefault();
    if (commands.entry(key)) commands.moveTo(key, indexOfKey(store.entries, target) + (after ? 1 : 0));
  });

  return { render, revealActive };
}
