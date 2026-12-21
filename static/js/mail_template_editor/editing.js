/*
 * Tryby edycji treści (wizualny, HTML, tekst), pasek formatowania, bloki i kolejność bloków.
 * Formatowanie używa poleceń edycji przeglądarki (document.execCommand): działa we wszystkich
 * obsługiwanych przeglądarkach bez dodatkowej biblioteki, a wynik i tak przechodzi przez sanitizer serwera.
 * Historia zmian jest jedna: magazyn stanu. Natywne cofanie przeglądarki jest przechwytywane.
 */
import { blockCatalog, buttonHtml, conditionHtml, imageHtml } from "./blocks.js";
import { decorate, describeBlock, fromVisual, isLossless, toVisual, topBlock } from "./visual.js";
import { createSpacing } from "./spacing.js";
import { el } from "./util.js";

const SAFE_URL = /^(https?:\/\/|mailto:|tel:)/i;

export function createEditing({ root, state, store, notify }) {
  const visual = root.querySelector("[data-visual]");
  // Pola wiąże klucz stanu (data-field), a nie nazwa: szablony formularza wysyłają historyczne body_html i body_text.
  const htmlField = root.querySelector('[data-field="html_body"]');
  const textField = root.querySelector('[data-field="text_body"]');
  const subjectField = root.querySelector('[data-field="subject"]');
  const tabs = [...root.querySelectorAll("[data-mode]")];
  const lossyNote = root.querySelector("[data-lossy]");
  const structure = root.querySelector("[data-structure]");
  const labels = Object.fromEntries(state.variables.map((item) => [item.name, item.label]));
  const color = state.layout_color || "#1d2e5b";
  let mode = "html";
  let savedRange = null;
  let lastTarget = htmlField;
  let syncing = false;

  /* ---------- tryby ---------- */
  function renderVisual() {
    syncing = true;
    visual.innerHTML = toVisual(store.values.html_body, labels);
    decorate(visual);
    syncing = false;
    renderStructure();
  }

  function setMode(next, { focus = true } = {}) {
    if (next === "visual" && !isLossless(store.values.html_body, labels)) {
      lossyNote.hidden = false;
      lossyNote.textContent =
        "Tej treści nie da się bezpiecznie edytować wizualnie (np. warunek lub pętla między wierszami tabeli). Edytuj ją w trybie HTML. Nic nie zostało zmienione.";
      next = "html";
    } else {
      lossyNote.hidden = true;
    }
    mode = next;
    tabs.forEach((tab) => {
      const selected = tab.dataset.mode === next;
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
    });
    root.querySelectorAll("[data-panel]").forEach((panel) => {
      panel.hidden = panel.dataset.panel !== next;
    });
    if (next === "visual") renderVisual();
    if (focus) ({ visual, html: htmlField, text: textField })[next].focus();
    lastTarget = { visual, html: htmlField, text: textField }[next];
  }

  tabs.forEach((tab) => {
    tab.hidden = false;
    tab.addEventListener("click", () => setMode(tab.dataset.mode));
    tab.addEventListener("keydown", (event) => {
      const index = tabs.indexOf(tab);
      const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
      if (!step) return;
      event.preventDefault();
      const target = tabs[(index + step + tabs.length) % tabs.length];
      target.focus();
      setMode(target.dataset.mode, { focus: false });
    });
  });

  /* ---------- zapis zmian z pól ---------- */
  function commitVisual(group = "visual") {
    if (syncing) return;
    store.set({ html_body: fromVisual(visual) }, group);
    renderStructure();
  }

  visual.addEventListener("input", () => commitVisual("visual-typing"));
  // Pusta treść zaczyna się od akapitu: pierwszy wiersz nie jest gołym tekstem, a Enter tworzy kolejne akapity.
  visual.addEventListener("focus", () => {
    if (visual.childNodes.length && visual.textContent.trim()) return;
    if (visual.querySelector("img, hr, table")) return;
    visual.innerHTML = "<p><br></p>";
    const range = document.createRange();
    range.setStart(visual.firstChild, 0);
    range.collapse(true);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    savedRange = range.cloneRange();
  });
  [subjectField, htmlField, textField].forEach((field) =>
    field.addEventListener("input", () => store.set({ [field.dataset.field]: field.value }, `typing-${field.dataset.field}`)),
  );
  [subjectField, htmlField, textField, visual].forEach((field) =>
    field.addEventListener("focus", () => {
      lastTarget = field;
    }),
  );

  /* Zmiana z historii (cofnij/ponów) lub z zewnątrz trafia do pól, ale nie przestawia kursora w polu, w którym się pisze. */
  function sync(values) {
    if (subjectField.value !== values.subject) subjectField.value = values.subject;
    if (htmlField.value !== values.html_body) htmlField.value = values.html_body;
    if (textField.value !== values.text_body) textField.value = values.text_body;
    if (mode === "visual" && fromVisual(visual) !== values.html_body) {
      if (isLossless(values.html_body, labels)) renderVisual();
      else setMode("html", { focus: false });
    }
  }

  /* ---------- zaznaczenie w edytorze wizualnym ---------- */
  document.addEventListener("selectionchange", () => {
    const selection = window.getSelection();
    if (selection.rangeCount && visual.contains(selection.anchorNode)) {
      savedRange = selection.getRangeAt(0).cloneRange();
      updateToolbar();
      markBlock();
    }
  });

  // selectionchange is queued and may arrive after focus has moved; save synchronously too.
  function captureRange() {
    const selection = window.getSelection();
    if (selection.rangeCount && visual.contains(selection.anchorNode)) savedRange = selection.getRangeAt(0).cloneRange();
  }
  ["keyup", "mouseup", "focusout"].forEach((type) => visual.addEventListener(type, captureRange));

  function restoreRange() {
    visual.focus({ preventScroll: true });
    const selection = window.getSelection();
    if (savedRange && visual.contains(savedRange.startContainer)) {
      selection.removeAllRanges();
      selection.addRange(savedRange);
    } else {
      const range = document.createRange();
      range.selectNodeContents(visual);
      range.collapse(false);
      selection.removeAllRanges();
      selection.addRange(range);
    }
  }

  function insertInline(html) {
    restoreRange();
    document.execCommand("insertHTML", false, html);
    commitVisual("insert");
  }

  /* Bloki wstawiamy za blokiem z kursorem, nigdy do środka akapitu. */
  function insertBlock(html) {
    if (mode !== "visual") {
      const field = htmlField;
      const at = field.selectionEnd ?? field.value.length;
      field.setRangeText(html, at, at, "end");
      store.set({ html_body: field.value }, "insert");
      field.focus();
      return;
    }
    const holder = document.createElement("template");
    holder.innerHTML = toVisual(html, labels);
    const nodes = [...holder.content.childNodes];
    const anchor = savedRange && topBlock(visual, savedRange.startContainer);
    if (anchor) anchor.after(...nodes);
    else visual.append(...nodes);
    decorate(visual);
    const range = document.createRange();
    range.selectNodeContents(nodes[nodes.length - 1]);
    range.collapse(false);
    savedRange = range;
    restoreRange();
    commitVisual("insert");
  }

  /* ---------- pasek narzędzi ---------- */
  const toolbar = root.querySelector("[data-toolbar]");
  toolbar.addEventListener("mousedown", (event) => {
    if (event.target.closest("button")) event.preventDefault();
  });
  toolbar.querySelectorAll("[data-command]").forEach((button) =>
    button.addEventListener("click", () => {
      restoreRange();
      const command = button.dataset.command;
      // Przekreślenie i kolor jako style: znaczniki <strike> i <font> nie są dozwolone w wiadomościach.
      document.execCommand("styleWithCSS", false, command === "strikeThrough");
      document.execCommand(command, false, null);
      document.execCommand("styleWithCSS", false, false);
      commitVisual("format");
      updateToolbar();
    }),
  );
  toolbar.querySelector("[data-block-style]").addEventListener("change", (event) => {
    restoreRange();
    document.execCommand("formatBlock", false, `<${event.target.value}>`);
    commitVisual("format");
  });
  // Kolory jako style w atrybucie (styleWithCSS): tylko taki zapis przechodzi przez sanitizer i działa w programach pocztowych.
  [["[data-text-color]", "foreColor"], ["[data-back-color]", "hiliteColor"]].forEach(([selector, command]) =>
    toolbar.querySelector(selector)?.addEventListener("change", (event) => {
      restoreRange();
      if (!savedRange || savedRange.collapsed) {
        notify("Najpierw zaznacz tekst, którego kolor chcesz zmienić.");
        return;
      }
      document.execCommand("styleWithCSS", false, true);
      document.execCommand(command, false, event.target.value);
      document.execCommand("styleWithCSS", false, false);
      commitVisual("format");
    }),
  );
  toolbar.querySelector('[data-block-shortcut="button"]')?.addEventListener("click", () => {
    restoreRange();
    openLink({ button: true });
  });

  function updateToolbar() {
    toolbar.querySelectorAll("[data-command]").forEach((button) => {
      let active = false;
      try {
        active = document.queryCommandState(button.dataset.command);
      } catch (_error) {
        active = false;
      }
      button.setAttribute("aria-pressed", String(Boolean(active)));
    });
    const block = savedRange && topBlock(visual, savedRange.startContainer);
    const tag = block?.tagName?.toLowerCase();
    const select = toolbar.querySelector("[data-block-style]");
    if (["p", "h2", "h3", "blockquote"].includes(tag)) select.value = tag;
  }

  createSpacing({
    root,
    visual,
    color,
    insertBlock,
    commit: commitVisual,
    getRange: () => savedRange,
    setRange: (range) => {
      savedRange = range;
    },
    restoreRange,
    openSide: (name) => root.dispatchEvent(new CustomEvent("mte:open-side", { detail: { name } })),
    notify,
  });

  /* ---------- okna dialogowe ---------- */
  const dialogs = Object.fromEntries(
    ["link", "condition", "image", "html"].map((name) => [name, root.querySelector(`[data-${name}-dialog]`)]),
  );
  root.querySelectorAll("dialog [data-dialog-close]").forEach((button) => button.addEventListener("click", () => button.closest("dialog").close()));

  const urlVariables = state.variables.filter((item) => item.kind === "url");
  const linkSelect = dialogs.link.querySelector("[data-link-variable]");
  urlVariables.forEach((item) => linkSelect.append(el("option", { value: item.name }, item.label)));
  linkSelect.addEventListener("change", () => {
    dialogs.link.querySelector("[data-link-url]").disabled = Boolean(linkSelect.value);
  });

  function openLink({ button = false } = {}) {
    const selectionText = savedRange && visual.contains(savedRange.startContainer) ? savedRange.toString() : "";
    dialogs.link.querySelector("[data-link-text]").value = selectionText || (button ? "Przejdź dalej" : "");
    dialogs.link.querySelector("[data-link-url]").value = "";
    dialogs.link.querySelector("[data-link-url]").disabled = false;
    dialogs.link.querySelector("[data-link-error]").textContent = "";
    dialogs.link.querySelector("[data-link-button]").checked = button;
    linkSelect.value = "";
    dialogs.link.showModal();
  }
  root.querySelector("[data-link]").addEventListener("click", () => openLink());
  dialogs.link.querySelector("form").addEventListener("submit", (event) => {
    const text = dialogs.link.querySelector("[data-link-text]").value.trim() || "Link";
    const variable = linkSelect.value;
    const url = dialogs.link.querySelector("[data-link-url]").value.trim();
    const error = dialogs.link.querySelector("[data-link-error]");
    if (!variable && !SAFE_URL.test(url)) {
      event.preventDefault();
      error.textContent = "Podaj adres zaczynający się od https://, http://, mailto: albo tel:, lub wybierz adres z danych wiadomości.";
      dialogs.link.querySelector("[data-link-url]").focus();
      return;
    }
    const href = variable ? `{{ ${variable} }}` : url;
    if (dialogs.link.querySelector("[data-link-button]").checked) insertBlock(buttonHtml(href, text, color));
    else insertInline(`<a href="${href.replace(/"/g, "&quot;")}">${text.replace(/[&<>]/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" })[char])}</a>`);
  });

  const conditionSelect = dialogs.condition.querySelector("[data-condition-variable]");
  state.variables
    .filter((item) => item.kind !== "html")
    .forEach((item) => conditionSelect.append(el("option", { value: item.name }, item.label)));
  const valueField = dialogs.condition.querySelector("[data-condition-value]");
  const operator = dialogs.condition.querySelector("[data-condition-operator]");
  const toggleValue = () => {
    valueField.disabled = !["eq", "ne"].includes(operator.value);
  };
  operator.addEventListener("change", toggleValue);
  dialogs.condition.querySelector("form").addEventListener("submit", () => {
    insertBlock(conditionHtml(conditionSelect.value, operator.value, valueField.value, dialogs.condition.querySelector("[data-condition-text]").value));
  });

  const logoSelect = dialogs.image.querySelector("[data-image-logo]");
  state.logos.forEach((logo) => logoSelect.append(el("option", { value: logo.insert_url }, logo.name)));
  dialogs.image.querySelector("form").addEventListener("submit", (event) => {
    const alt = dialogs.image.querySelector("[data-image-alt]").value.trim();
    if (!alt) {
      event.preventDefault();
      dialogs.image.querySelector("[data-image-alt]").focus();
      return;
    }
    insertBlock(imageHtml(logoSelect.value, alt, dialogs.image.querySelector("[data-image-width]").value || 160, dialogs.image.querySelector("[data-image-align]").value));
  });

  dialogs.html.querySelector("form").addEventListener("submit", () => {
    const code = dialogs.html.querySelector("[data-html-code]").value.trim();
    if (code) insertBlock(code);
  });

  /* ---------- biblioteka bloków ---------- */
  const blockList = root.querySelector("[data-block-list]");
  const insertMenu = root.querySelector("[data-insert-menu]");
  blockCatalog({ variables: state.variables, color, logos: state.logos }).forEach((block) => {
    blockList.append(
      el(
        "button",
        {
          type: "button",
          "data-block": block.id,
          on: {
            mousedown: (event) => event.preventDefault(),
            click: () => {
              insertMenu.open = false;
              if (block.html) insertBlock(block.html);
              else if (block.dialog === "button") openLink({ button: true });
              else {
                if (block.dialog === "condition") toggleValue();
                dialogs[block.dialog].showModal();
              }
            },
          },
        },
        block.label,
      ),
    );
  });

  /* ---------- kolejność bloków ---------- */
  let dragged = null;
  let marked = null;

  function markBlock() {
    const block = savedRange && topBlock(visual, savedRange.startContainer);
    if (block === marked) return;
    marked = block?.nodeType === Node.ELEMENT_NODE ? block : null;
  }

  function moveBlock(node, step) {
    const sibling = step < 0 ? node.previousSibling : node.nextSibling;
    if (!sibling) return false;
    if (step < 0) sibling.before(node);
    else sibling.after(node);
    commitVisual("move");
    return true;
  }

  function blocks() {
    return [...visual.childNodes].filter((node) => node.nodeType === Node.ELEMENT_NODE || node.textContent.trim());
  }

  function renderStructure() {
    const items = blocks();
    structure.replaceChildren(
      ...items.map((node, index) => {
        const info = describeBlock(node);
        const name = `${info.name}${info.text ? `: ${info.text.slice(0, 40)}` : ""}`;
        const action = (label, handler, disabled = false) =>
          el("button", { type: "button", class: "mle-button", "aria-label": `${label}: ${name}`, title: label, disabled, on: { click: handler } }, label);
        return el(
          "li",
          {
            draggable: "true",
            "data-index": index,
            on: {
              dragstart: (event) => {
                dragged = node;
                event.dataTransfer.effectAllowed = "move";
                event.dataTransfer.setData("text/plain", String(index));
              },
              dragover: (event) => event.preventDefault(),
              drop: (event) => {
                event.preventDefault();
                if (dragged && dragged !== node) {
                  node.before(dragged);
                  commitVisual("move");
                }
                dragged = null;
              },
            },
          },
          el("span", { class: "mte-structure__name" }, name),
          action("W górę", () => moveBlock(node, -1) && focusStructure(index - 1), index === 0),
          action("W dół", () => moveBlock(node, 1) && focusStructure(index + 1), index === items.length - 1),
          action("Powiel", () => {
            node.after(node.cloneNode(true));
            commitVisual("duplicate");
          }),
          action("Usuń", () => {
            node.remove();
            commitVisual("remove");
            notify("Usunięto blok. Możesz to cofnąć (Ctrl+Z).");
          }),
        );
      }),
    );
  }

  function focusStructure(index) {
    structure.querySelectorAll("li")[index]?.querySelector("button:not([disabled])")?.focus();
  }

  visual.addEventListener("keydown", (event) => {
    if (event.altKey && (event.key === "ArrowUp" || event.key === "ArrowDown")) {
      const block = savedRange && topBlock(visual, savedRange.startContainer);
      if (block && moveBlock(block, event.key === "ArrowUp" ? -1 : 1)) {
        event.preventDefault();
        const range = document.createRange();
        range.selectNodeContents(block);
        range.collapse(true);
        savedRange = range;
        restoreRange();
      }
    }
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
      event.preventDefault();
      openLink();
    }
  });

  /* Wklejanie: tylko tekst z podziałem na akapity, bez obcych styli i skryptów. */
  visual.addEventListener("paste", (event) => {
    const text = event.clipboardData?.getData("text/plain");
    if (text === undefined) return;
    event.preventDefault();
    const html = text
      .split(/\n{2,}/)
      .map((part) => part.replace(/[&<>]/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" })[char]).replace(/\n/g, "<br>"))
      .join("</p><p>");
    document.execCommand("insertHTML", false, text.includes("\n\n") ? `<p>${html}</p>` : html);
  });

  /* ---------- zmienne w miejscu kursora ---------- */
  function insertVariable(syntax, name) {
    if (lastTarget === visual && mode === "visual") {
      // Range API, not execCommand: Chrome moves a contenteditable=false chip out of the paragraph at its end.
      restoreRange();
      const selection = window.getSelection();
      const range = selection.getRangeAt(0);
      range.deleteContents();
      const holder = document.createElement("template");
      holder.innerHTML = `${toVisual(syntax, labels)}\u200b`;
      const tail = holder.content.lastChild;
      range.insertNode(holder.content);
      range.setStartAfter(tail);
      range.collapse(true);
      selection.removeAllRanges();
      selection.addRange(range);
      commitVisual("insert");
      return true;
    }
    return false;
  }

  root.querySelector("[data-text-from-html]").addEventListener("click", () => {
    const holder = document.createElement("div");
    holder.innerHTML = store.values.html_body.replace(/<\/(p|h\d|li|tr|div|blockquote)>/gi, "\n$&").replace(/<br\s*\/?>/gi, "\n");
    holder.querySelectorAll("a[href]").forEach((link) => link.append(` (${link.getAttribute("href")})`));
    const text = holder.textContent.split("\n").map((line) => line.trim()).filter(Boolean).join("\n");
    store.set({ text_body: text }, "text-from-html");
    notify("Utworzono wersję tekstową z treści. Możesz ją poprawić.");
  });

  const startMode = isLossless(store.values.html_body, labels) ? "visual" : "html";
  setMode(startMode, { focus: false });
  if (startMode === "html" && store.values.html_body) {
    lossyNote.hidden = false;
    lossyNote.textContent = "Ta treść zawiera elementy, których edytor wizualny nie odtworzy bez zmian. Otwarto tryb HTML; nic nie zostało usunięte.";
  }

  return {
    sync,
    insertVariable,
    get mode() {
      return mode;
    },
    get lastTarget() {
      return lastTarget;
    },
    focusField(field) {
      if (field === "subject") return subjectField.focus();
      if (field === "text_body") {
        setMode("text");
        return;
      }
      setMode(mode === "text" ? "html" : mode);
    },
  };
}
