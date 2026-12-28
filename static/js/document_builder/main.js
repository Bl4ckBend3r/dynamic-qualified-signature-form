/*
 * Wejście wizualnego edytora dokumentów: składa moduły w całość.
 *
 *   store      – treść, historia, zaznaczenie        commands – polecenia edycji
 *   block-view – strona dokumentu                    editor   – klawiatura, schowek, karetka, zaznaczanie bloków
 *   preview    – podgląd z serwera                   save     – zapis, aktywacja, konflikt
 *   layout     – preferencje widoku                  pozostałe – panele boczne i wyszukiwanie
 */
import { BLOCK_TYPES, listStyles } from "./catalog.js";
import { createBlockView } from "./block-view.js";
import { createCommands } from "./commands.js";
import { h, isMac, onNextFrame, parseJson, plural } from "./dom.js";
import { createDrafts } from "./drafts.js";
import { createEditor } from "./editor.js";
import { createFind } from "./find.js";
import { createLayout } from "./layout.js";
import { initializeMenus } from "./menu.js";
import { blockIsLossy, blockText, LIST_TYPES, marksInRange, parseDocument, readRuns, readText, textFormat, textPaths, TEXT_TYPES } from "./model.js";
import { canConvert, dropEmptyText, indexOfKey, levelLimits } from "./operations.js";
import { createPreview } from "./preview.js";
import { createProperties } from "./properties.js";
import { createSaver } from "./save.js";
import { createStore } from "./store.js";
import { createStructure } from "./structure.js";
import { createValidator, serverIssues } from "./validation.js";
import { createVariables } from "./variables.js";

const UNAVAILABLE_IN_CONDITIONS = ["html", "collection", "criterion", "repeatable_group"];
const ACTIVATION = {
  active: ["Aktywny", "Ta wersja dokumentu jest używana do generowania plików."],
  outdated: ["Aktywna starsza wersja", "Pliki powstają z wcześniej aktywowanej wersji. Zapisane zmiany zaczną działać po aktywacji."],
  inactive: ["Nieaktywny", "Dokument z kreatora nie jest używany do generowania plików."],
};

function initialize(root) {
  const $ = (selector) => root.querySelector(selector);
  const json = (selector, fallback) => parseJson($(selector)?.textContent, fallback);
  const { documentType } = root.dataset;
  const readonly = root.dataset.readonly === "true";
  const variables = json("[data-document-builder-variables]", []);
  const byName = new Map(variables.map((item) => [item.name, item]));
  const knownVariables = new Set([...json("[data-document-builder-known-variables]", []), ...byName.keys()]);
  const allowedTypes = new Set(json("[data-document-builder-types]", Object.keys(BLOCK_TYPES)));
  const criteria = variables.filter((item) => item.type === "criterion");
  const formFields = variables.filter((item) => item.category === "Pola formularza" && !/_(display|yes_no)$/.test(item.name) && item.type !== "repeatable_group");
  const conditionVariables = variables.filter((item) => !UNAVAILABLE_IN_CONDITIONS.includes(item.type));

  const container = $("[data-agreement-builder-blocks]");
  const jsonField = $("[data-agreement-builder-json]");
  const statusNode = $("[data-agreement-builder-status]");
  const dataSelect = $("[data-builder-preview-data]");
  const trainingSelect = $("[data-builder-preview-training]");
  const csrfToken = root.closest("form")?.querySelector('[name="csrf_token"]')?.value || document.querySelector('[name="csrf_token"]')?.value || "";
  const store = createStore(parseDocument(json("[data-agreement-builder-initial]", {}), documentType));

  let issues = [];
  let backendIssues = [];
  let issueMap = new Map();
  let leaving = false;

  /* ---------- Komunikaty ---------- */

  function setStatus(text, state) {
    statusNode.textContent = text;
    statusNode.dataset.state = state;
    $("[data-builder-save-retry]").hidden = state !== "error";
    root.querySelectorAll("[data-builder-save]").forEach((button) => {
      button.disabled = readonly || state === "saving";
    });
  }

  const toast = $("[data-builder-toast]");
  let toastTimer = null;
  function notify(message, level = "info") {
    if (level === "reveal") {
      view.blockNode(store.activeKey)?.scrollIntoView({ block: "nearest" });
      return;
    }
    toast.textContent = message;
    toast.dataset.level = level;
    toast.hidden = false;
    window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(() => {
      toast.hidden = true;
    }, 6000);
  }

  function showActivation(state) {
    const node = $("[data-builder-activation]");
    const [label, title] = ACTIVATION[state] || ACTIVATION.inactive;
    node.textContent = label;
    node.title = title;
    node.dataset.state = state;
  }

  /* ---------- Widok i edycja ---------- */

  const validate = createValidator({ allowedTypes, knownVariables, conditionVariables: new Set(conditionVariables.map((item) => item.name)) });
  const describeVariable = (name) => {
    const item = byName.get(name);
    return { label: item?.label || name, known: knownVariables.has(name), repeatable: item?.type === "repeatable_group" };
  };
  const view = createBlockView({
    container,
    readonly,
    describeVariable,
    formFieldLabel: (name) => formFields.find((item) => item.name === name)?.label || name || "nie wybrano pola",
    criterionLabel: (key) => criteria.find((item) => item.field_key === key)?.label || `Nieaktywne kryterium: ${key}`,
    getIssues: () => issueMap,
  });
  let editor = null;
  const commands = createCommands({
    store,
    allowedTypes,
    formFields,
    readonly,
    notify,
    focusSelection: (selection) => editor.focusSelection(selection),
    readSelection: () => editor.readSelection(),
  });
  editor = createEditor({ container, store, view, commands, notify, allowedTypes, readonly });
  // Bez zaznaczenia (np. po „Zamień wszystko”) fokus wraca do bloku, inaczej skróty klawiszowe przestają działać.
  commands.refocus = () => store.selection
    ? editor.focusSelection(store.selection)
    : view.blockNode(store.activeKey)?.focus({ preventScroll: true });

  const layout = createLayout({ root, onPreviewVisibility: (visible) => preview?.setVisible(visible) });

  function reveal(key, path = null) {
    if (root.dataset.viewMode === "preview") layout.setMode("editor");
    const node = (path && view.field(key, path)) || view.blockNode(key);
    node?.scrollIntoView({ block: "center" });
  }

  function navigate(key, { focus = true, path = null } = {}) {
    const entry = commands.entry(key);
    if (!entry) return;
    layout.closeDrawer();
    const field = path && textPaths(entry.data).includes(path) ? path : textPaths(entry.data)[0];
    const selection = field && !blockIsLossy(entry.data) ? { key, path: field, start: 0, end: 0 } : null;
    store.select(selection, key);
    reveal(key, field);
    if (!focus) return;
    if (selection && !readonly) editor.focusSelection(selection);
    else view.blockNode(key)?.focus({ preventScroll: true });
  }

  /* ---------- Podgląd ---------- */

  const getDocument = () => {
    const { entries } = dropEmptyText(store.entries);
    return { entries, json: entries === store.entries ? store.json : store.serialize(entries) };
  };
  function buildForm(documentJson) {
    const data = new FormData();
    data.set("csrf_token", csrfToken);
    data.set("builder_json", documentJson);
    data.set("preview_mode", dataSelect?.value ? "submission" : "example");
    if (dataSelect?.value) data.set("submission_id", dataSelect.value);
    if (trainingSelect?.value) data.set("training_id", trainingSelect.value);
    return data;
  }
  function setBackendIssues(payload, entries) {
    backendIssues = payload ? serverIssues(payload, entries) : [];
    refreshIssues();
  }
  const PREVIEW_STATES = { loading: "aktualizowanie…", success: "aktualny", error: "błąd", waiting: "oczekuje", stale: "nieaktualny" };
  let preview = null;
  preview = createPreview({
    root,
    getDocument,
    buildForm,
    onIssues: setBackendIssues,
    onStatus(state) {
      $("[data-builder-preview-freshness]").textContent = `Podgląd: ${PREVIEW_STATES[state]}`;
    },
    onRendered: () => layout.applyPreviewZoom(),
  });

  /* ---------- Panele ---------- */

  const structure = createStructure({ describeVariable, root, store, commands, readonly, getIssues: () => issueMap, onNavigate: navigate, onExtend: (anchorKey, key) => editor.selectBlocks(anchorKey, key) });
  const renumberDialog = $("[data-builder-renumber-dialog]");
  const properties = createProperties({
    panel: $("[data-builder-properties]"),
    store,
    commands,
    formFields,
    conditionVariables,
    criteria,
    readonly,
    confirmRenumber(references) {
      const note = renumberDialog.querySelector("[data-builder-renumber-references]");
      note.hidden = !references;
      note.textContent = `W treści ${references === 1 ? "jest" : "są"} ${references} ${plural(references, "odwołanie", "odwołania", "odwołań")} do paragrafów (np. „§ 3”). Nie zostaną zmienione — sprawdź je po numeracji.`;
      renumberDialog.showModal();
    },
  });
  const library = createVariables({ root, variables, storageKey: root.dataset.storageKey, notify, insert: (name) => commands.insertVariable(name) });
  const find = createFind({ root, store, commands, view, readonly, reveal, notify });
  initializeMenus(root);

  const problemsButton = $("[data-builder-problems-toggle]");
  const problemsPanel = $("[data-agreement-builder-errors]");
  const SEVERITIES = { error: "Błąd", warning: "Ostrzeżenie", info: "Informacja" };

  function refreshIssues() {
    issues = validate(store.entries);
    const keys = new Set(store.entries.map((entry) => entry._key));
    const extra = backendIssues.filter((issue) => !issue.key || keys.has(issue.key)).filter((issue) => !issues.some((item) => item.message === issue.message && item.key === issue.key));
    issues = [...extra, ...issues];
    const rank = { error: 3, warning: 2, info: 1 };
    issueMap = new Map();
    issues.forEach((issue) => {
      if (issue.key && rank[issue.severity] > (rank[issueMap.get(issue.key)] || 0)) issueMap.set(issue.key, issue.severity);
    });
    view.markIssues();
    const count = (severity) => issues.filter((issue) => issue.severity === severity).length;
    const errors = count("error");
    const warnings = count("warning");
    problemsButton.textContent = errors || warnings ? `${errors} ${plural(errors, "błąd", "błędy", "błędów")}, ${warnings} ${plural(warnings, "ostrzeżenie", "ostrzeżenia", "ostrzeżeń")}` : issues.length ? `Uwagi: ${issues.length}` : "Brak problemów";
    problemsButton.dataset.severity = errors ? "error" : warnings ? "warning" : "ok";
    problemsButton.disabled = !issues.length;
    if (!issues.length) toggleProblems(false);
    else if (!problemsPanel.hidden) renderProblems();
    structure.render();
  }

  function renderProblems() {
    const order = ["error", "warning", "info"];
    const sorted = [...issues].sort((a, b) => order.indexOf(a.severity) - order.indexOf(b.severity));
    problemsPanel.replaceChildren(
      h("strong", {}, "Sprawdzenie dokumentu"),
      h(
        "ul",
        {},
        sorted.map((issue) => {
          const position = issue.key ? ` (blok ${indexOfKey(store.entries, issue.key) + 1})` : "";
          const text = `${SEVERITIES[issue.severity]}: ${issue.message}${position}`;
          return h("li", { class: `is-${issue.severity}` }, issue.key ? h("button", { type: "button", class: "agreement-builder__error-link", "data-builder-issue": issue.key, "data-path": issue.path }, text) : text);
        }),
      ),
    );
  }
  function toggleProblems(open) {
    problemsPanel.hidden = !open;
    problemsButton.setAttribute("aria-expanded", String(open));
    if (open) renderProblems();
  }

  /* ---------- Pasek narzędzi i pasek stanu ---------- */

  const formatButtons = [...root.querySelectorAll("[data-builder-format]")];
  const scriptButtons = [...root.querySelectorAll("[data-builder-script]")];
  const sizeSelect = $("[data-builder-size]");
  const colorSelect = $("[data-builder-color]");
  const clearButtons = [...root.querySelectorAll(".agreement-builder__toolbar [data-builder-clear-format]")];
  const alignButtons = [...root.querySelectorAll("[data-builder-align]")];
  const levelButtons = [...root.querySelectorAll("[data-builder-list-level]")];
  const undoButton = $('[data-builder-action="undo"]');
  const redoButton = $('[data-builder-action="redo"]');
  const styleSelect = $("[data-builder-style]");

  const alignmentOf = (block) => (LIST_TYPES.includes(block.type) ? block.format?.alignment || "justify" : textFormat(block).alignment);
  const styleOf = (block) => (block.type === "heading" ? `heading:${Number(block.level) || 2}` : block.type);
  const commonValue = (values, fallback) => (values.length && values.every((value) => value === values[0]) ? values[0] : fallback);

  function refreshToolbar() {
    const entry = commands.entry();
    const position = commands.target();
    const many = commands.isMulti() ? commands.selectedBlocks() : null;
    const rich = many ? many.some((item) => !blockIsLossy(item) && (commands.hasLayout(item) || item.type === "table")) : position?.kind === "rich";
    const marks = many ? commands.selectedMarks() : rich ? commands.pendingMarks || marksInRange(readRuns(position.block, position.path), position.start, position.end) : {};
    formatButtons.forEach((button) => {
      button.setAttribute("aria-pressed", String(marks[button.dataset.builderFormat] === true));
      button.disabled = readonly || !rich;
    });
    scriptButtons.forEach((button) => {
      button.setAttribute("aria-pressed", String(marks.script === button.dataset.builderScript));
      button.disabled = readonly || !rich;
    });
    [[sizeSelect, marks.size], [colorSelect, marks.color]].forEach(([control, value]) => {
      control.disabled = readonly || !rich;
      control.value = value === null ? "mixed" : String(value ?? "");
    });
    clearButtons.forEach((button) => {
      button.disabled = readonly || !rich;
    });
    const block = entry?.data;
    const column = block?.type === "table" ? commands.tableColumn() : null;
    const laidOut = (many || []).filter(commands.hasLayout);
    const alignment = many ? (laidOut.length ? commonValue(laidOut.map(alignmentOf), "") : null) : !block ? null : commands.hasLayout(block) ? alignmentOf(block) : column !== null ? block.column_alignments?.[column] || "left" : null;
    alignButtons.forEach((button) => {
      button.setAttribute("aria-pressed", String(button.dataset.builderAlign === alignment));
      button.disabled = readonly || alignment === null;
    });
    const limits = position?.path.startsWith("items.") ? levelLimits(block, Number(position.path.split(".")[1])) : null;
    levelButtons.forEach((button) => {
      button.disabled = readonly || !limits || (button.dataset.builderListLevel === "increase" ? limits.level >= limits.maximum : limits.level === 0);
    });
    undoButton.disabled = readonly || !store.canUndo;
    redoButton.disabled = readonly || !store.canRedo;
    const candidates = (many || (block ? [block] : [])).filter((item) => canConvert(item) && !blockIsLossy(item));
    const convertible = candidates.length > 0;
    styleSelect.disabled = readonly || !convertible;
    styleSelect.value = commonValue(candidates.map(styleOf), "");
  }

  const wordCache = new WeakMap();
  const words = (block) => {
    if (!wordCache.has(block)) wordCache.set(block, (blockText(block).match(/[\p{L}\p{N}]+/gu) || []).length);
    return wordCache.get(block);
  };
  function refreshStatusBar() {
    const { entries } = store;
    const total = entries.reduce((sum, entry) => sum + words(entry.data), 0);
    const index = indexOfKey(entries, store.activeKey);
    const selected = store.selectedKeys.length;
    $("[data-builder-counts]").textContent = `${selected > 1 ? `Zaznaczono ${selected} z ${entries.length} bloków` : index >= 0 ? `Blok ${index + 1} z ${entries.length}` : `${entries.length} ${plural(entries.length, "blok", "bloki", "bloków")}`} · ${total} ${plural(total, "słowo", "słowa", "słów")}`;
    $("[data-builder-empty]").hidden = entries.length > 0;
  }

  const refreshPanels = onNextFrame(() => {
    refreshIssues();
    properties.render();
    refreshStatusBar();
    find.refresh();
  });
  const refreshSelection = onNextFrame(() => {
    structure.render();
    structure.revealActive();
    properties.render();
    refreshStatusBar();
  });

  const saveState = () => (store.dirty ? setStatus("Niezapisane zmiany", "dirty") : setStatus("Wszystkie zmiany zapisane", "saved"));

  store.subscribe((change) => {
    if (change.kind === "saved") return;
    if (change.kind === "selection") {
      if (change.moved) {
        view.activate(commands.entry(), store.selectedKeys);
        refreshSelection();
      } else if (commands.entry()?.data.type === "table") refreshSelection();
      refreshToolbar();
      return;
    }
    view.render(store.entries);
    view.activate(commands.entry(), store.selectedKeys);
    jsonField.value = store.json;
    // Przerysowanie pola zeruje zaznaczenie przeglądarki, więc trzeba je odtworzyć przed odczytem formatowania.
    if (store.selection && change.origin !== "typing") editor.focusSelection(store.selection);
    refreshToolbar();
    refreshPanels();
    if (!saver.busy) saveState();
    preview.schedule();
  });

  /* ---------- Zapis ---------- */

  const drafts = createDrafts({
    key: root.dataset.storageKey,
    legacyKey: root.dataset.legacyStorageKey,
    formId: Number(root.dataset.formId),
    documentType,
    backendUpdatedAt: root.dataset.backendUpdatedAt,
    backendIsNew: root.dataset.backendIsNew === "true",
  });
  const draftChoice = $("[data-builder-draft-choice]");
  const conflictBar = $("[data-builder-conflict]");
  let conflict = null;
  const saver = createSaver({
    root,
    store,
    getDocument,
    buildForm,
    setStatus,
    onIssues(payload, entries) {
      setBackendIssues(payload, entries);
      if (payload) toggleProblems(true);
    },
    onSaved({ action, updatedAt, activation }) {
      const time = new Date(updatedAt).toLocaleTimeString("pl-PL", { hour: "2-digit", minute: "2-digit" });
      conflict = null;
      conflictBar.hidden = true;
      drafts.discard();
      draftChoice.hidden = true;
      showActivation(activation || (action === "activate" ? "active" : $("[data-builder-activation]").dataset.state));
      $("[data-builder-last-saved]").textContent = `Ostatni zapis: ${time}`;
      if (store.dirty) setStatus("Niezapisane zmiany", "dirty");
      else setStatus(action === "activate" ? `Szablon zapisany i aktywny (${time})` : `Szablon zapisany ${time}`, "saved");
    },
    onConflict(updatedAt, action) {
      conflict = { updatedAt, action };
      conflictBar.hidden = false;
      conflictBar.querySelector("button").focus();
    },
  });
  const save = (action) => {
    if (readonly) return Promise.resolve(false);
    properties.flush();
    return saver.save(action);
  };

  function closeWindow() {
    leaving = true;
    if (window.opener && !window.opener.closed) window.close();
    else window.history.back();
  }
  window.addEventListener("beforeunload", (event) => {
    if (leaving || !store.dirty) return;
    event.preventDefault();
    event.returnValue = "";
  });

  async function downloadPdf(button) {
    button.disabled = true;
    notify("Generowanie PDF…");
    try {
      const { entries, json: documentJson } = getDocument();
      const response = await fetch(root.dataset.pdfUrl, { method: "POST", body: buildForm(documentJson) });
      if (!response.ok || !(response.headers.get("content-type") || "").includes("application/pdf")) {
        setBackendIssues(await response.json().catch(() => ({})), entries);
        toggleProblems(true);
        notify("Nie można wygenerować przykładowego PDF.", "error");
        return;
      }
      const url = URL.createObjectURL(await response.blob());
      const names = { agreement: "przykladowa-umowa.pdf", declaration: "przykladowa-deklaracja.pdf" };
      h("a", { href: url, download: names[documentType] || "przykladowy-dokument.pdf" }).click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      notify("PDF pobrany.");
    } catch (_error) {
      notify("Nie udało się pobrać PDF. Sprawdź połączenie i spróbuj ponownie.", "error");
    } finally {
      button.disabled = false;
    }
  }

  /* ---------- Zdarzenia ---------- */

  const closeDialog = $("[data-builder-close-dialog]");
  const activateDialog = $("[data-builder-activate-dialog]");
  const shortcutsDialog = $("[data-builder-shortcuts-dialog]");

  const actions = {
    "data-builder-draft-restore"() {
      const draft = drafts.load();
      draftChoice.hidden = true;
      if (!draft) return;
      preview.resetScroll();
      store.commit(parseDocument(draft, documentType).entries, { label: "Przywrócenie szkicu", activeKey: null });
      setStatus("Przywrócono lokalny szkic", "dirty");
    },
    "data-builder-draft-discard"() {
      drafts.discard();
      draftChoice.hidden = true;
      saveState();
    },
    "data-builder-conflict-reload"() {
      leaving = true;
      window.location.reload();
    },
    "data-builder-conflict-overwrite"() {
      if (!conflict) return;
      saver.acceptBase(conflict.updatedAt);
      save(conflict.action);
    },
    "data-builder-add": (button) => commands.addBlock(button.dataset.builderAdd),
    "data-builder-remove": () => commands.remove(),
    "data-builder-duplicate": () => commands.duplicate(),
    "data-builder-insert-below": () => commands.addParagraphBelow(),
    "data-builder-move": (button) => commands.moveBy(button.dataset.builderMove === "up" ? -1 : 1),
    "data-builder-simplify"(button) {
      const key = view.locate(button)?.key;
      commands.simplify(key || store.activeKey);
    },
    "data-builder-clear-format": () => commands.clearFormatting(),
    "data-builder-list-level": (button) => commands.changeLevel(button.dataset.builderListLevel === "increase" ? 1 : -1),
    "data-builder-add-item": () => commands.addItem(),
    "data-builder-format": (button) => commands.toggleMark(button.dataset.builderFormat),
    "data-builder-script": (button) => commands.toggleScript(button.dataset.builderScript),
    "data-builder-align": (button) => commands.align(button.dataset.builderAlign),
    "data-builder-action"(button) {
      const { builderAction: action } = button.dataset;
      if (action === "undo") store.undo();
      if (action === "redo") store.redo();
      if (action === "find") find.open();
      if (action === "shortcuts") shortcutsDialog.showModal();
      if (action === "variables") {
        layout.togglePanel("variables", true);
        library.focus();
      }
      if (action === "fullscreen") {
        if (document.fullscreenElement) document.exitFullscreen();
        else root.requestFullscreen?.().catch(() => notify("Przeglądarka nie zezwoliła na tryb pełnoekranowy.", "error"));
      }
    },
    "data-builder-save"(button) {
      if (button.dataset.builderSave === "activate") activateDialog.showModal();
      else save("draft");
    },
    "data-builder-save-retry": () => save("draft"),
    async "data-builder-activate-confirm"() {
      activateDialog.close();
      await save("activate");
    },
    "data-builder-renumber-confirm"() {
      renumberDialog.close();
      commands.renumber();
    },
    "data-builder-dialog-close": (button) => button.closest("dialog").close(),
    "data-builder-preview-now"() {
      if (root.dataset.viewMode === "editor") layout.setMode(root.dataset.compact === "true" ? "preview" : "split");
      preview.refresh({ force: true });
    },
    "data-builder-download-pdf": (button) => downloadPdf(button),
    "data-builder-view-mode": (button) => layout.setMode(button.dataset.builderViewMode),
    "data-builder-size-mode": (button) => layout.toggleSize(button.dataset.builderSizeMode),
    "data-builder-variables-toggle": () => layout.togglePanel("variables"),
    "data-builder-panel-toggle": (button) => layout.togglePanel(button.dataset.builderPanelToggle),
    "data-builder-technical-toggle": () => layout.toggleTechnicalNames(),
    "data-builder-zoom": (button) => layout.setPreviewZoom(button.dataset.builderZoom),
    "data-builder-editor-zoom": (button) => layout.setEditorZoom(button.dataset.builderEditorZoom),
    "data-builder-problems-toggle": () => toggleProblems(problemsPanel.hidden),
    "data-builder-issue"(button) {
      navigate(button.dataset.builderIssue, { path: button.dataset.path });
    },
    "data-builder-close"() {
      properties.flush();
      if (store.dirty) closeDialog.showModal();
      else closeWindow();
    },
    "data-builder-close-cancel": () => closeDialog.close(),
    "data-builder-close-discard"() {
      closeDialog.close();
      closeWindow();
    },
    async "data-builder-close-save"() {
      const saved = await save("draft");
      closeDialog.close();
      if (saved && !store.dirty) closeWindow();
    },
  };
  const actionSelector = Object.keys(actions).map((name) => `[${name}]`).join(",");

  root.addEventListener("click", (event) => {
    const control = event.target.closest(actionSelector);
    if (!control || control.disabled) return;
    Object.keys(actions).forEach((name) => {
      if (control.hasAttribute(name)) actions[name](control);
    });
    // Usunięcie bloku zabiera fokus klikniętemu przyciskowi. Bez przeniesienia fokusu skróty (np. Ctrl+Z) przestałyby działać.
    if (document.activeElement === document.body) (view.blockNode(store.activeKey) || container).focus({ preventScroll: true });
  });

  // Przyciski działające na zaznaczeniu nie mogą przejąć fokusu, bo karetka opuściłaby dokument.
  root.addEventListener("mousedown", (event) => {
    if (event.target.closest("[data-builder-format], [data-builder-script], [data-builder-align], [data-builder-list-level], [data-builder-insert-variable], [data-builder-action=undo], [data-builder-action=redo], [data-builder-add], [data-builder-menu-toggle], [data-builder-clear-format]"))
      event.preventDefault();
  });

  // Fokus wraca do dokumentu. Po operacji na wielu blokach nie ma karetki, więc przejmuje go aktywny blok; inaczej Ctrl+Z by nie działało.
  const returnToBlocks = () => !store.selection && view.blockNode(store.activeKey)?.focus({ preventScroll: true });
  styleSelect.addEventListener("change", () => {
    const [type, level] = styleSelect.value.split(":");
    if (type) commands.convert(type, Number(level) || undefined);
    returnToBlocks();
  });
  sizeSelect.addEventListener("change", () => {
    commands.setMark("size", () => Number(sizeSelect.value) || undefined);
    returnToBlocks();
  });
  colorSelect.addEventListener("change", () => {
    commands.setMark("color", () => colorSelect.value || undefined);
    returnToBlocks();
  });

  container.addEventListener("change", (event) => {
    const { builderListMarker, builderListIndent, level } = event.target.dataset;
    if (builderListMarker === undefined && builderListIndent === undefined) return;
    updateListStyle(Number(level), builderListMarker !== undefined ? { marker: event.target.value } : { indent_mm: Number(event.target.value) });
  });
  container.addEventListener("input", (event) => {
    if (event.target.dataset.builderListIndent !== undefined && event.target.value !== "")
      updateListStyle(Number(event.target.dataset.level), { indent_mm: Number(event.target.value) });
  });
  function updateListStyle(level, changes) {
    const entry = commands.entry();
    if (!entry || !LIST_TYPES.includes(entry.data.type)) return;
    const patch = changes.indent_mm === undefined ? changes : { indent_mm: Math.max(0, Math.min(changes.indent_mm || 0, 60)) };
    const styles = listStyles(entry.data.list_styles);
    if (Object.entries(patch).every(([name, value]) => styles[level][name] === value)) return;
    commands.edit(entry._key, (block) => ({ ...block, list_styles: styles.map((style) => (style.level === level ? { ...style, ...patch } : style)) }), { label: "Numeracja listy", group: `list-style:${entry._key}:${level}` });
  }

  root.addEventListener("keydown", (event) => {
    const modifier = isMac ? event.metaKey : event.ctrlKey;
    if (!modifier || event.altKey) return;
    const key = event.key.toLowerCase();
    const inDocument = container.contains(event.target);
    const inField = event.target.matches("input, textarea, select");
    const run = (callback) => {
      event.preventDefault();
      callback();
    };
    if (key === "s" && !event.shiftKey) run(() => !saver.busy && save("draft"));
    else if (key === "f" && !event.shiftKey && root.dataset.viewMode !== "preview") run(() => find.open());
    else if (inField) return;
    else if (key === "z") run(() => (event.shiftKey ? store.redo() : store.undo()));
    else if (key === "y" && !event.shiftKey) run(() => store.redo());
    else if (inDocument && !event.shiftKey && ["b", "i", "u"].includes(key)) run(() => commands.toggleMark({ b: "bold", i: "italic", u: "underline" }[key]));
  });

  dataSelect?.addEventListener("change", () => {
    const submissions = json("[data-document-builder-submissions]", []);
    const trainings = submissions.find((item) => item.submission_id === dataSelect.value)?.trainings || [];
    if (trainingSelect) {
      trainingSelect.replaceChildren(new Option("Wybierz szkolenie", ""), ...trainings.map((item) => new Option(item.label, item.id)));
      $("[data-builder-preview-training-field]").hidden = !dataSelect.value;
      if (trainings.length === 1) trainingSelect.value = trainings[0].id;
    }
    const source = $("[data-builder-preview-source]");
    source.textContent = dataSelect.value ? "Dane zgłoszenia" : "Dane przykładowe";
    source.dataset.source = dataSelect.value ? "submission" : "example";
    preview.resetScroll();
    preview.schedule();
  });
  trainingSelect?.addEventListener("change", () => {
    preview.resetScroll();
    preview.schedule();
  });
  root.addEventListener("agreement-builder-visible", () => preview.schedule());

  /* ---------- Start ---------- */

  container.tabIndex = -1;
  view.render(store.entries);
  jsonField.value = store.json;
  showActivation(root.dataset.activation);
  refreshToolbar();
  refreshIssues();
  properties.render({ force: true });
  refreshStatusBar();
  layout.apply({ save: false });
  if (readonly) setStatus("Tylko do odczytu", "readonly");
  else {
    const draft = drafts.load();
    draftChoice.hidden = !draft;
    if (draft) setStatus("Znaleziono niezapisany szkic.", "dirty");
    else setStatus(root.dataset.backendIsNew === "true" ? "Utworzono nowy szablon." : "Wczytano zapisany szablon.", "saved");
  }
  preview.schedule();
}

document.querySelectorAll("[data-document-builder]").forEach((root) => {
  try {
    initialize(root);
  } catch (error) {
    // Bez treści dokumentu w dzienniku: tylko rodzaj błędu.
    console.error("document-builder: inicjalizacja nie powiodła się", error?.name);
    const status = root.querySelector("[data-agreement-builder-status]");
    if (status) status.textContent = "Nie udało się uruchomić kreatora. Odśwież stronę.";
  }
});
