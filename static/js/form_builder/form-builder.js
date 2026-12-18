/*
 * Orkiestrator wizualnego edytora formularzy.
 * Odpowiedzialności są rozdzielone na moduły: store (stan i historia), form-canvas / field-item
 * (obszar roboczy), field-palette (biblioteka), structure-tree (drzewo), properties-panel
 * (właściwości), drag-and-drop, validation, save-manager, preview i layout-preferences.
 */
import { FIELD_CATEGORIES, FIELD_TYPE_META, OPTION_TYPES, fieldDisplayLabel, icon, optionValue, typeLabel } from "./field-catalog.js";
import {
  conditionDependents,
  createField,
  duplicateField,
  insertField,
  locate,
  moveBy,
  moveField,
  moveToSection,
  removeField,
  renameSectionRun,
  sectionNames,
  splitSection,
  updateField,
} from "./field-operations.js";
import { initializeFieldPalette } from "./field-palette.js";
import { renderCanvas, updateCanvasItem } from "./form-canvas.js";
import { initializeDragAndDrop } from "./drag-and-drop.js";
import { createLayoutPreferences } from "./layout-preferences.js";
import { createPreview } from "./preview.js";
import { initializePropertiesPanel } from "./properties-panel.js";
import { createSaveManager, SAVE_STATES } from "./save-manager.js";
import { readBuilderConfig, serializeFields } from "./serialization.js";
import { createStore } from "./store.js";
import { createStructureTree } from "./structure-tree.js";
import { issuesByKey, serverIssues, summarizeIssues, validateFields } from "./validation.js";
import { sanitizeStaticTextPreview } from "./field-item.js";

const builder = document.querySelector("[data-form-builder]");

if (builder) initializeFormBuilder(builder);

function initializeFormBuilder(root) {
  const config = readBuilderConfig(document);
  const editor = {
    revision: "",
    autosave: false,
    save_url: root.getAttribute("action") || window.location.href,
    ...config.editor,
  };
  const store = createStore(config.fields);
  const canvas = root.querySelector("[data-form-canvas]");
  const stateInput = root.querySelector("[data-builder-state]");
  const statusLine = root.querySelector("[data-builder-status]");
  const announcer = root.querySelector("[data-builder-announcer]") || statusLine;
  const csrfToken = () => root.querySelector('input[name="csrf_token"]')?.value || "";
  const prefersReducedMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
  const savedOptions = new Map(config.fields.filter((field) => field.id).map((field) => [field.id, (field.options || []).map(optionValue)]));
  let issues = [];
  let remoteIssues = [];
  let remoteStale = false;
  let readonly = false;
  let panelOrigin = false;

  const announce = (message) => {
    if (!announcer) return;
    announcer.textContent = "";
    window.setTimeout(() => {
      announcer.textContent = message;
    }, 30);
  };

  const prefs = createLayoutPreferences(root);
  const fieldsNow = () => store.fields;
  const selectedLocation = () => (store.selectedKey ? locate(store.fields, store.selectedKey) : null);
  const issueMap = () => issuesByKey([...issues, ...remoteIssues]);
  let currentIssueMap = new Map();

  const commit = (next, options = {}) => {
    if (readonly) {
      announce("Edytor działa w trybie tylko do odczytu.");
      return false;
    }
    store.commit(next, options);
    return true;
  };

  /* ---------- Operacje ---------- */
  const revealField = (key, { focus = false } = {}) => {
    window.requestAnimationFrame(() => {
      const element = canvas.querySelector(`[data-field-key="${CSS.escape(key)}"]`);
      if (!element) return;
      element.scrollIntoView({ block: "nearest", behavior: prefersReducedMotion ? "auto" : "smooth" });
      if (focus) element.focus({ preventScroll: true });
    });
  };

  const addField = (type, { index = null, section = null, parentKey = null } = {}) => {
    if (!config.types.includes(type)) return;
    if (parentKey && type === "repeatable_group") {
      announce("Grupa powtarzalna nie może zawierać innej grupy.");
      return;
    }
    const siblings = parentKey ? locate(store.fields, parentKey)?.field.fields || [] : store.fields;
    const field = createField(type, siblings, config.workflowSteps, { nested: Boolean(parentKey) });
    let targetIndex = index;
    if (!parentKey) {
      if (section !== null && section !== undefined) field.section = section;
      if (targetIndex === null) {
        const selected = selectedLocation();
        if (selected && !selected.parentKey) {
          targetIndex = selected.index + 1;
          if (section === null) field.section = selected.field.section || "";
        } else {
          targetIndex = store.fields.length;
          if (section === null) field.section = store.fields[store.fields.length - 1]?.section || "";
        }
      }
    }
    const next = insertField(store.fields, field, { parentKey, index: targetIndex });
    if (commit(next, { label: `Dodanie pola ${typeLabel(type)}`, select: field._key })) {
      announce(`Dodano pole ${typeLabel(type)}.`);
      revealField(field._key);
    }
  };

  const addFromPalette = (type) => {
    const selected = selectedLocation();
    if (selected && type !== "repeatable_group") {
      if (selected.parentKey) return addField(type, { parentKey: selected.parentKey, index: selected.index + 1 });
      if (selected.field.type === "repeatable_group") return addField(type, { parentKey: selected.field._key });
    }
    addField(type);
  };

  const removeKey = (key) => {
    const found = locate(store.fields, key);
    if (!found) return;
    const field = found.field;
    const doRemove = () => {
      const next = removeField(store.fields, key);
      const neighbour = found.siblings[found.index + 1] || found.siblings[found.index - 1] || (found.parentKey ? { _key: found.parentKey } : null);
      if (commit(next, { label: `Usunięcie pola ${fieldDisplayLabel(field)}`, select: neighbour?._key || null })) {
        announce(`Usunięto pole ${fieldDisplayLabel(field)}. Ctrl+Z cofa operację.`);
        if (neighbour) revealField(neighbour._key, { focus: true });
      }
    };
    const reasons = [];
    if (field.id) reasons.push("pole jest zapisane – dane historycznych zgłoszeń pozostaną, ale pole zniknie z nowej wersji formularza");
    const dependents = found.parentKey ? [] : conditionDependents(store.fields, field.name);
    if (dependents.length) reasons.push(`od pola zależą warunki: ${dependents.map(fieldDisplayLabel).join(", ")}`);
    if (field.document_label || field.document_usage?.declaration) reasons.push("pole jest używane w dokumentach");
    if (field.type === "repeatable_group" && field.fields?.length) reasons.push(`grupa zawiera ${field.fields.length} pól`);
    if (!reasons.length) return doRemove();
    const message = `Usunąć pole „${fieldDisplayLabel(field)}”? Uwaga: ${reasons.join("; ")}.`;
    if (window.AdminModal?.confirm) window.AdminModal.confirm(message, document.activeElement, doRemove);
    else if (window.confirm(message)) doRemove();
  };

  const duplicateKey = (key) => {
    const result = duplicateField(store.fields, key);
    if (result.key && commit(result.fields, { label: "Duplikowanie pola", select: result.key })) {
      announce("Pole zostało zduplikowane.");
      revealField(result.key);
    }
  };

  const moveKey = (key, delta) => {
    const found = locate(store.fields, key);
    if (!found) return;
    const next = moveBy(store.fields, key, delta);
    if (next === store.fields) {
      announce(delta < 0 ? "Pole jest już na początku." : "Pole jest już na końcu.");
      return;
    }
    commit(next, { label: "Zmiana kolejności", select: key });
    const after = locate(store.fields, key);
    const sectionInfo = after.field.section ? `, sekcja „${after.field.section}”` : "";
    announce(`Przeniesiono „${fieldDisplayLabel(after.field)}” na pozycję ${after.index + 1} z ${after.siblings.length}${sectionInfo}.`);
    revealField(key, { focus: document.activeElement?.closest?.("[data-field-key]") !== null });
  };

  const moveTo = (key, { index, section }) => {
    const found = locate(store.fields, key);
    if (!found || found.parentKey) return;
    const target = Math.min(index, store.fields.length);
    const patch = section !== null && section !== undefined && section !== (found.field.section || "") ? { section } : null;
    const next = moveField(store.fields, key, target, patch);
    if (commit(next, { label: "Przeniesienie pola", select: key })) announce("Przeniesiono pole.");
  };

  const editKey = (key) => {
    store.select(key);
    if (prefs.get("rightCollapsed")) prefs.set("rightCollapsed", false);
    root.classList.add("is-properties-open");
    window.requestAnimationFrame(() => renderProperties.focusLabel());
  };

  const updateSelected = (patch, { group = null, rerender = false, label = "Zmiana właściwości" } = {}) => {
    const key = store.selectedKey;
    if (!key) return;
    const next = updateField(store.fields, key, patch);
    if (next === store.fields) return;
    panelOrigin = !rerender;
    const structural = "section" in patch;
    commit(next, { kind: structural ? "structure" : "field", key, group, label });
    panelOrigin = false;
  };

  const changeType = (type) => {
    const found = selectedLocation();
    if (!found) return;
    const patch = { type };
    if (OPTION_TYPES.has(type) && !(found.field.options || []).length) {
      patch.options = type === "checkbox" ? [{ value: "Tak", label: "Opcja 1" }] : ["Opcja 1", "Opcja 2"];
    }
    if (!OPTION_TYPES.has(type)) {
      patch.options = [];
      patch.default = found.field.default && OPTION_TYPES.has(found.field.type) ? "" : found.field.default;
    }
    if (type !== "checkbox") patch.consent = false;
    if (type === "checkbox" && (found.field.options || []).some((option) => typeof option !== "object")) {
      patch.options = (found.field.options || []).map((option) => ({ value: optionValue(option), label: optionValue(option) }));
    }
    if (OPTION_TYPES.has(type) && type !== "checkbox" && (found.field.options || []).some((option) => typeof option === "object")) {
      patch.options = (found.field.options || []).map(optionValue);
    }
    if (type === "static_text" && found.field.content_html === undefined) patch.content_html = "";
    if (type === "repeatable_group") Object.assign(patch, { fields: found.field.fields || [], min_items: 1, max_items: 20, add_label: "Dodaj", item_label: "Element" });
    if (type === "file" && !found.field.allowed_extensions) patch.allowed_extensions = ["pdf"];
    updateSelected(patch, { rerender: true, label: "Zmiana typu pola" });
  };

  const setRequired = (checked) => {
    const found = selectedLocation();
    if (!found) return;
    if (found.parentKey || !config.workflowSteps.length) {
      updateSelected({ required: checked }, { rerender: true });
      return;
    }
    const firstStep = config.workflowSteps[0].id;
    const availability = config.workflowSteps.map((step) => {
      const entry = { step: step.id, visible: false, editable: false, required: false, ...((found.field.availability || []).find((item) => item.step === step.id) || {}) };
      if (step.id === firstStep) {
        entry.required = checked;
        if (checked) {
          entry.visible = true;
          entry.editable = true;
        }
      }
      return entry;
    });
    updateSelected({ availability, required: checked }, { rerender: true });
  };

  const setAvailability = (stepId, permission, checked) => {
    const found = selectedLocation();
    if (!found) return;
    const field = found.field;
    const entries = new Map((field.availability || []).map((entry) => [entry.step, { ...entry }]));
    const entry = entries.get(stepId) || { step: stepId, visible: false, editable: false, required: false };
    entry[permission] = checked;
    if (field.type === "static_text") {
      entry.editable = false;
      entry.required = false;
    } else {
      if (checked && (permission === "required" || permission === "editable")) entry.visible = true;
      if (checked && permission === "required") entry.editable = true;
      if (!entry.visible) {
        entry.editable = false;
        entry.required = false;
      }
      if (!entry.editable) entry.required = false;
    }
    entries.set(stepId, entry);
    const availability = config.workflowSteps.map((step) => entries.get(step.id) || { step: step.id, visible: false, editable: false, required: false });
    updateSelected({ availability, required: Boolean(entries.get(config.workflowSteps[0]?.id)?.required) }, { rerender: true });
  };

  const changeSection = (name) => {
    const found = selectedLocation();
    if (!found || found.parentKey || (found.field.section || "") === name) return;
    const exists = store.fields.some((field) => field._key !== found.field._key && (field.section || "") === name);
    const next = exists ? moveToSection(store.fields, found.field._key, name) : updateField(store.fields, found.field._key, { section: name });
    if (commit(next, { label: "Zmiana sekcji", select: found.field._key })) {
      announce(exists ? `Przeniesiono pole do sekcji „${name || "bez sekcji"}”.` : `Utworzono sekcję „${name}”.`);
      revealField(found.field._key);
    }
  };

  /* ---------- Okno długiego tekstu ---------- */
  const longTextDialog = root.querySelector("[data-longtext-dialog]");
  const openLongText = ({ title, value, html = false, onSave }) => {
    if (!longTextDialog?.showModal) return;
    const textarea = longTextDialog.querySelector("[data-longtext-input]");
    const preview = longTextDialog.querySelector("[data-longtext-preview]");
    longTextDialog.querySelector("[data-longtext-title]").textContent = title;
    textarea.value = value || "";
    const refresh = () => {
      preview.hidden = !html;
      if (html) preview.innerHTML = sanitizeStaticTextPreview(textarea.value);
    };
    textarea.oninput = refresh;
    refresh();
    longTextDialog.querySelector("[data-longtext-save]").onclick = () => {
      onSave(textarea.value);
      longTextDialog.close();
    };
    longTextDialog.returnFocusTarget = document.activeElement;
    longTextDialog.showModal();
    textarea.focus();
  };
  longTextDialog?.addEventListener("close", () => longTextDialog.returnFocusTarget?.focus?.());
  longTextDialog?.querySelector("[data-longtext-cancel]")?.addEventListener("click", () => longTextDialog.close());

  /* ---------- Panel właściwości ---------- */
  const renderProperties = initializePropertiesPanel(root.querySelector("[data-properties-panel]"), config, {
    preferences: prefs,
    getFields: fieldsNow,
    update: updateSelected,
    breakGroup: () => store.breakGroup(),
    changeType,
    setRequired,
    setAvailability,
    changeSection,
    sectionNames: () => sectionNames(store.fields),
    dependents: (field) => conditionDependents(store.fields, field.name),
    optionUsage: (field, value) =>
      conditionDependents(store.fields, field.name)
        .filter((candidate) => JSON.stringify([candidate.visible_if, candidate.required_if]).includes(JSON.stringify(value)))
        .map(fieldDisplayLabel),
    savedOptionValues: (field) => savedOptions.get(field.id) || [],
    openLongText,
    announce,
  });
  const propertiesPanel = root.querySelector("[data-properties-panel]");
  propertiesPanel.querySelector("[data-properties-duplicate]")?.addEventListener("click", () => store.selectedKey && duplicateKey(store.selectedKey));
  propertiesPanel.querySelector("[data-properties-delete]")?.addEventListener("click", () => store.selectedKey && removeKey(store.selectedKey));
  propertiesPanel.querySelector("[data-close-properties]")?.addEventListener("click", () => {
    root.classList.remove("is-properties-open");
    const key = store.selectedKey;
    store.select(null);
    if (key) revealField(key, { focus: true });
  });

  /* ---------- Menu wstawiania ---------- */
  const insertMenu = root.querySelector("[data-insert-menu]");
  let insertContext = null;
  let insertTrigger = null;
  const buildInsertMenu = () => {
    if (!insertMenu) return;
    insertMenu.replaceChildren();
    FIELD_CATEGORIES.forEach((category) => {
      const types = config.types.filter((type) => (FIELD_TYPE_META[type]?.category || "special") === category.id);
      if (!types.length) return;
      insertMenu.append(Object.assign(document.createElement("p"), { className: "fb-menu__heading", textContent: category.label }));
      types.forEach((type) => {
        const item = document.createElement("button");
        item.type = "button";
        item.className = "fb-menu__item";
        item.setAttribute("role", "menuitem");
        item.dataset.insertType = type;
        item.append(icon(type), document.createTextNode(typeLabel(type)));
        insertMenu.append(item);
      });
    });
  };
  const closeInsertMenu = (restore = true) => {
    if (!insertMenu || insertMenu.hidden) return;
    insertMenu.hidden = true;
    insertTrigger?.setAttribute("aria-expanded", "false");
    if (restore) insertTrigger?.focus();
    insertContext = null;
  };
  const openInsertMenu = (trigger, context) => {
    if (!insertMenu || readonly) return;
    insertContext = context;
    insertTrigger = trigger;
    insertMenu.querySelectorAll("[data-insert-type]").forEach((item) => {
      item.hidden = Boolean(context.parentKey) && item.dataset.insertType === "repeatable_group";
    });
    insertMenu.hidden = false;
    trigger.setAttribute("aria-haspopup", "menu");
    trigger.setAttribute("aria-expanded", "true");
    const rect = trigger.getBoundingClientRect();
    const width = insertMenu.offsetWidth || 240;
    const height = insertMenu.offsetHeight || 320;
    insertMenu.style.left = `${Math.max(8, Math.min(window.innerWidth - width - 8, rect.left))}px`;
    insertMenu.style.top = `${window.innerHeight - rect.bottom > height + 8 ? rect.bottom + 4 : Math.max(8, rect.top - height - 4)}px`;
    insertMenu.querySelector("[data-insert-type]:not([hidden])")?.focus();
  };
  buildInsertMenu();
  insertMenu?.addEventListener("click", (event) => {
    const item = event.target.closest("[data-insert-type]");
    if (!item || !insertContext) return;
    const context = insertContext;
    closeInsertMenu(false);
    const type = item.dataset.insertType;
    if (context.parentKey) addField(type, { parentKey: context.parentKey });
    else if (context.beforeKey) {
      const found = locate(store.fields, context.beforeKey);
      if (found?.parentKey) addField(type, { parentKey: found.parentKey, index: found.index });
      else if (found) addField(type, { index: found.index, section: found.field.section || "" });
    } else addField(type, { index: context.index, section: context.section ?? "" });
  });
  insertMenu?.addEventListener("keydown", (event) => {
    const items = [...insertMenu.querySelectorAll("[data-insert-type]:not([hidden])")];
    const current = items.indexOf(document.activeElement);
    if (event.key === "Escape") {
      event.preventDefault();
      closeInsertMenu();
    } else if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
      event.preventDefault();
      const next = event.key === "Home" ? 0 : event.key === "End" ? items.length - 1 : (current + (event.key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
      items[next]?.focus();
    } else if (event.key === "Tab") closeInsertMenu(false);
  });
  document.addEventListener("click", (event) => {
    if (insertMenu && !insertMenu.hidden && !insertMenu.contains(event.target) && event.target !== insertTrigger) closeInsertMenu(false);
  });

  /* ---------- Obszar roboczy, drzewo, biblioteka ---------- */
  const canvasActions = {
    select: (key) => store.select(key),
    edit: editKey,
    duplicate: duplicateKey,
    remove: removeKey,
    move: moveKey,
    openInsertMenu,
    selectedKey: () => store.selectedKey,
    issueLevel: (key) => currentIssueMap.get(key) || "",
  };

  const tree = createStructureTree(root.querySelector("[data-structure-panel]"), {
    select: (key, { reveal } = {}) => {
      store.select(key);
      if (prefs.get("rightCollapsed") === false) root.classList.add("is-properties-open");
      if (reveal) revealField(key);
    },
    moveTo,
    moveToSection: (key, section) => {
      if (commit(moveToSection(store.fields, key, section), { label: "Przeniesienie do sekcji", select: key })) {
        announce(`Przeniesiono pole do sekcji „${section || "bez sekcji"}”.`);
      }
    },
    renameSection: (start, name) => {
      if (commit(renameSectionRun(store.fields, start, name), { label: "Zmiana nazwy sekcji" })) announce(`Zmieniono nazwę sekcji na „${name}”.`);
    },
    issueLevel: (key) => currentIssueMap.get(key) || "",
  });
  root.querySelector("[data-split-section]")?.addEventListener("click", () => {
    const found = selectedLocation();
    if (!found || found.parentKey) {
      announce("Zaznacz pole, od którego ma zaczynać się nowa sekcja.");
      return;
    }
    const name = window.prompt("Nazwa nowej sekcji (zacznie się od zaznaczonego pola):", "Nowa sekcja");
    if (name && name.trim()) {
      commit(splitSection(store.fields, found.field._key, name.trim()), { label: "Nowa sekcja", select: found.field._key });
      announce(`Utworzono sekcję „${name.trim()}”.`);
    }
  });

  initializeFieldPalette(root.querySelector("[data-field-palette]"), { addField: addFromPalette, types: config.types });

  initializeDragAndDrop(canvas, {
    moveField: (key, target) => moveTo(key, target),
    addField: (type, { index, section }) => addField(type, { index: Math.min(index, store.fields.length), section: section ?? null }),
    addNestedField: (groupKey, type, index) => addField(type, { parentKey: groupKey, index }),
    moveNestedField: (groupKey, key, index) => {
      if (commit(moveField(store.fields, key, index), { label: "Zmiana kolejności w grupie", select: key })) announce("Przeniesiono pole w grupie.");
    },
    sectionOf: (key) => locate(store.fields, key)?.field.section || "",
  });

  /* Lewy panel: zakładki Biblioteka / Struktura (wzorzec ARIA tabs). */
  const tabs = [...root.querySelectorAll("[data-left-tab]")];
  const selectTab = (name, focus = false) => {
    tabs.forEach((tab) => {
      const active = tab.dataset.leftTab === name;
      tab.setAttribute("aria-selected", String(active));
      tab.tabIndex = active ? 0 : -1;
      const panel = document.getElementById(tab.getAttribute("aria-controls"));
      if (panel) panel.hidden = !active;
      if (active && focus) tab.focus();
    });
    prefs.set("leftTab", name);
    if (name === "structure") tree.render(store.fields, store.selectedKey);
  };
  tabs.forEach((tab, index) => {
    tab.addEventListener("click", () => selectTab(tab.dataset.leftTab));
    tab.addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
      event.preventDefault();
      selectTab(tabs[(index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length].dataset.leftTab, true);
    });
  });
  selectTab(prefs.get("leftTab") === "structure" ? "structure" : "library");

  /* ---------- Walidacja ---------- */
  const validationPanel = root.querySelector("[data-validation-panel]");
  const validationList = root.querySelector("[data-validation-list]");
  const validationButton = root.querySelector("[data-validate]");
  const renderValidation = () => {
    const all = [...issues.filter((issue) => issue.level !== "info" || !issue.key), ...remoteIssues];
    const summary = summarizeIssues([...issues, ...remoteIssues]);
    const count = root.querySelector("[data-issue-count]");
    if (count) {
      count.textContent = String(summary.errors + summary.warnings);
      count.dataset.level = summary.errors ? "error" : summary.warnings ? "warning" : "ok";
    }
    validationButton?.setAttribute(
      "aria-label",
      `Walidacja formularza: ${summary.errors} błędów, ${summary.warnings} ostrzeżeń`,
    );
    if (!validationList) return;
    const groups = [["error", "Błędy blokujące"], ["warning", "Ostrzeżenia"], ["info", "Informacje"]];
    const fragment = document.createDocumentFragment();
    groups.forEach(([level, title]) => {
      const items = all.filter((issue) => issue.level === level);
      if (!items.length) return;
      fragment.append(Object.assign(document.createElement("h3"), { className: `fb-issues__title is-${level}`, textContent: `${title} (${items.length})` }));
      const list = document.createElement("ul");
      list.className = "fb-issues__list";
      items.forEach((issue) => {
        const item = document.createElement("li");
        const field = issue.key ? locate(store.fields, issue.key)?.field : null;
        const content = document.createElement(issue.key ? "button" : "div");
        content.className = `fb-issue is-${level}`;
        if (issue.key) {
          content.type = "button";
          content.dataset.issueKey = issue.key;
        }
        content.append(icon(level === "info" ? "check" : "alert"));
        const text = document.createElement("span");
        text.append(
          Object.assign(document.createElement("strong"), { textContent: field ? fieldDisplayLabel(field) : issue.source === "server" ? "Walidacja publikacji" : "Formularz" }),
          document.createTextNode(` – ${issue.message}`),
        );
        content.append(text);
        item.append(content);
        list.append(item);
      });
      fragment.append(list);
    });
    if (!all.length) fragment.append(Object.assign(document.createElement("p"), { className: "fb-note fb-note--success", textContent: "Nie wykryto problemów w konfiguracji." }));
    const stale = root.querySelector("[data-validation-stale]");
    if (stale) stale.hidden = !(remoteStale && remoteIssues.length);
    validationList.replaceChildren(fragment);
  };
  validationList?.addEventListener("click", (event) => {
    const button = event.target.closest("[data-issue-key]");
    if (!button) return;
    const key = button.dataset.issueKey;
    if (!locate(store.fields, key)) return;
    store.select(key);
    revealField(key, { focus: true });
    if (window.matchMedia("(max-width: 1100px)").matches) toggleValidation(false);
  });
  const runServerValidation = async () => {
    if (!editor.validate_url) return;
    const status = root.querySelector("[data-validation-status]");
    if (status) status.textContent = "Sprawdzanie zgodnie z regułami publikacji…";
    const body = new URLSearchParams();
    body.set("csrf_token", csrfToken());
    body.set("builder_state", JSON.stringify(saveManager.serialize()));
    if (editor.version_id) body.set("form_version_id", String(editor.version_id));
    try {
      const response = await window.fetch(editor.validate_url, {
        method: "POST",
        body,
        credentials: "same-origin",
        headers: { Accept: "application/json", "X-Form-Builder": "1" },
      });
      const payload = (response.headers.get("content-type") || "").includes("application/json") ? await response.json() : null;
      if (!payload) throw new Error("no-json");
      if (payload.status === "readonly") {
        setReadonly(payload.message);
        return;
      }
      remoteIssues = payload.errors ? payload.errors.map((message) => ({ level: "error", key: null, message, source: "server", blocksSave: true })) : serverIssues(payload, store.fields);
      remoteStale = false;
      if (status) status.textContent = `Sprawdzono regułami publikacji: ${new Date().toLocaleTimeString("pl-PL", { hour: "2-digit", minute: "2-digit" })}.`;
    } catch (_error) {
      if (status) status.textContent = "Nie udało się wykonać walidacji serwera. Spróbuj ponownie.";
    }
    refreshIssues();
  };
  const toggleValidation = (open) => {
    if (!validationPanel) return;
    validationPanel.hidden = !open;
    validationButton?.setAttribute("aria-expanded", String(open));
    if (open) {
      renderValidation();
      validationPanel.querySelector("h2")?.focus();
      runServerValidation();
    } else validationButton?.focus();
  };
  validationButton?.addEventListener("click", () => toggleValidation(validationPanel?.hidden ?? true));
  root.querySelector("[data-validation-close]")?.addEventListener("click", () => toggleValidation(false));

  const refreshIssues = () => {
    issues = validateFields(store.fields, config);
    currentIssueMap = issueMap();
    renderValidation();
  };

  /* ---------- Zapis ---------- */
  const saveStatus = root.querySelector("[data-builder-save-state]");
  const saveButton = root.querySelector("[data-builder-save]");
  const retryButton = root.querySelector("[data-save-retry]");
  const conflictBox = root.querySelector("[data-conflict-actions]");
  const time = (date) => date?.toLocaleTimeString("pl-PL", { hour: "2-digit", minute: "2-digit" });
  const renderSaveState = ({ state, message, lastSavedAt, serverErrors }) => {
    if (saveStatus) {
      saveStatus.dataset.state = state;
      const label = saveStatus.querySelector("[data-save-label]") || saveStatus;
      label.textContent = state === "saved" && lastSavedAt ? `Zapisano o ${time(lastSavedAt)}` : SAVE_STATES[state] || state;
      saveStatus.title = message || label.textContent;
    }
    if (statusLine) statusLine.textContent = message || SAVE_STATES[state] || "";
    if (retryButton) retryButton.hidden = state !== "error";
    if (conflictBox) conflictBox.hidden = state !== "conflict";
    if (saveButton) saveButton.disabled = state === "saving" || state === "readonly";
    if (serverErrors?.length) {
      remoteIssues = serverErrors.map((text) => ({ level: "error", key: null, message: text, source: "server", blocksSave: true }));
      refreshIssues();
    }
    if (state === "readonly") setReadonly(message);
    if (["error", "conflict", "readonly", "invalid"].includes(state) && message) announce(message);
    if (state === "saved" && lastSavedAt) announce("Zmiany zapisane.");
  };
  const saveManager = createSaveManager({
    store,
    editor,
    csrfToken,
    getBlockingIssues: () => validateFields(store.fields, config).filter((issue) => issue.blocksSave),
    onChange: renderSaveState,
  });
  saveButton?.addEventListener("click", () => saveManager.save());
  retryButton?.addEventListener("click", () => saveManager.save());
  root.querySelector("[data-conflict-reload]")?.addEventListener("click", () => {
    const go = () => {
      store.markSaved(store.fields);
      window.location.reload();
    };
    if (window.AdminModal?.confirm) window.AdminModal.confirm("Wczytać aktualną wersję z serwera? Twoje niezapisane zmiany zostaną utracone.", document.activeElement, go);
    else if (window.confirm("Wczytać aktualną wersję? Niezapisane zmiany zostaną utracone.")) go();
  });
  root.querySelector("[data-conflict-overwrite]")?.addEventListener("click", () => {
    const go = () => saveManager.overwrite();
    const text = "Zapisać Twoją wersję i nadpisać zmiany wprowadzone w międzyczasie przez inną osobę?";
    if (window.AdminModal?.confirm) window.AdminModal.confirm(text, document.activeElement, go);
    else if (window.confirm(text)) go();
  });
  root.addEventListener("submit", (event) => {
    event.preventDefault();
    saveManager.save();
  });
  root.querySelector("[data-publish]")?.addEventListener("click", async (event) => {
    event.preventDefault();
    const href = event.currentTarget.getAttribute("href");
    if (store.dirty || saveManager.state !== "saved") {
      const ok = await saveManager.save();
      if (!ok) {
        announce("Zapisz zmiany przed przejściem do publikacji.");
        return;
      }
    }
    window.location.assign(href);
  });

  const setReadonly = (message) => {
    if (readonly) return;
    readonly = true;
    root.classList.add("is-readonly");
    root.querySelectorAll("[data-field-palette], [data-properties-body]").forEach((element) => {
      element.inert = true;
    });
    const banner = root.querySelector("[data-readonly-banner]");
    if (banner) {
      banner.hidden = false;
      banner.querySelector("[data-readonly-message]").textContent = message || SAVE_STATES.readonly;
    }
  };

  /* ---------- Historia ---------- */
  const undoButton = root.querySelector("[data-undo]");
  const redoButton = root.querySelector("[data-redo]");
  const doUndo = () => {
    if (readonly) return;
    const label = store.undo();
    announce(label ? `Cofnięto: ${label}.` : "Brak operacji do cofnięcia.");
  };
  const doRedo = () => {
    if (readonly) return;
    const label = store.redo();
    announce(label ? `Ponowiono: ${label}.` : "Brak operacji do ponowienia.");
  };
  undoButton?.addEventListener("click", doUndo);
  redoButton?.addEventListener("click", doRedo);
  const renderHistoryButtons = () => {
    if (undoButton) undoButton.disabled = !store.canUndo || readonly;
    if (redoButton) redoButton.disabled = !store.canRedo || readonly;
  };

  /* ---------- Panele i tryb szeroki ---------- */
  root.querySelectorAll("[data-toggle-panel]").forEach((button) =>
    button.addEventListener("click", () => {
      const side = button.dataset.togglePanel;
      if (window.matchMedia("(max-width: 1100px)").matches) {
        root.classList.toggle(side === "left" ? "is-library-open" : "is-properties-open");
        return;
      }
      prefs.toggle(`${side}Collapsed`);
    }),
  );
  root.querySelector("[data-drawer-backdrop]")?.addEventListener("click", () => root.classList.remove("is-library-open", "is-properties-open"));
  root.querySelector("[data-empty-add]")?.addEventListener("click", (event) => {
    event.stopPropagation();
    openInsertMenu(event.currentTarget, { index: 0, section: "" });
  });
  root.querySelectorAll("[data-close-drawer]").forEach((button) =>
    button.addEventListener("click", () => root.classList.remove(button.dataset.closeDrawer === "left" ? "is-library-open" : "is-properties-open")),
  );
  root.querySelector("[data-toggle-wide]")?.addEventListener("click", () => {
    const wide = prefs.toggle("wide");
    announce(wide ? "Włączono tryb rozszerzonego obszaru roboczego." : "Wyłączono tryb rozszerzonego obszaru roboczego.");
  });

  const preview = createPreview(root, {
    editor,
    csrfToken,
    serialize: () => saveManager.serialize(),
    announce,
  });

  /* ---------- Skróty klawiaturowe ---------- */
  const isEditable = (element) =>
    element && (element.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(element.tagName));
  document.addEventListener("keydown", (event) => {
    const mod = event.ctrlKey || event.metaKey;
    const key = event.key.toLowerCase();
    if (document.querySelector("dialog[open]")) return;
    if (mod && key === "s") {
      event.preventDefault();
      saveManager.save();
      return;
    }
    if (mod && !event.altKey && (key === "z" || key === "y")) {
      if (isEditable(event.target)) return;
      event.preventDefault();
      if (key === "y" || event.shiftKey) doRedo();
      else doUndo();
      return;
    }
    if (event.altKey && !mod && (event.key === "ArrowUp" || event.key === "ArrowDown")) {
      const holder = event.target.closest?.("[data-field-key], [data-tree-key]");
      if (!holder || (isEditable(event.target) && !event.target.closest("[data-tree-key]"))) return;
      event.preventDefault();
      const fieldKey = holder.dataset.fieldKey || holder.dataset.treeKey;
      moveKey(fieldKey, event.key === "ArrowUp" ? -1 : 1);
      if (holder.dataset.treeKey) window.requestAnimationFrame(() => tree.focus(fieldKey));
      return;
    }
    if (event.key === "Delete" && event.target.matches?.("[data-field-key]")) {
      event.preventDefault();
      removeKey(event.target.dataset.fieldKey);
    }
    if (event.key === "Escape" && validationPanel && !validationPanel.hidden && validationPanel.contains(event.target)) {
      toggleValidation(false);
      return;
    }
    if (event.key === "Escape" && (root.classList.contains("is-library-open") || root.classList.contains("is-properties-open"))) {
      const side = root.classList.contains("is-properties-open") ? "right" : "left";
      root.classList.remove("is-library-open", "is-properties-open");
      const card = side === "right" && store.selectedKey ? canvas.querySelector(`[data-field-key="${CSS.escape(store.selectedKey)}"]`) : null;
      (card || root.querySelector(`[data-toggle-panel="${side}"]`))?.focus();
    }
  });

  /* ---------- Renderowanie ---------- */
  let treeFrame = null;
  let validationTimer = null;
  const scheduleTree = () => {
    if (treeFrame) return;
    treeFrame = window.requestAnimationFrame(() => {
      treeFrame = null;
      if (prefs.get("leftTab") === "structure") tree.render(store.fields, store.selectedKey);
    });
  };
  const renderEmpty = () => {
    root.querySelector("[data-builder-empty]")?.classList.toggle("is-visible", store.fields.length === 0);
    const count = root.querySelector("[data-field-count]");
    if (count) count.textContent = `${store.fields.length} ${store.fields.length === 1 ? "pole" : "pól"}`;
  };
  /* Pola warunkowe są pokazywane bezpośrednio pod opcją, która je odsłania (wspólny moduł z formularzem publicznym). */
  const layoutConditionalFields = () => {
    if (typeof window.createConditionalFieldLayout !== "function") return;
    const walker = document.createTreeWalker(canvas, NodeFilter.SHOW_COMMENT);
    const staleAnchors = [];
    while (walker.nextNode()) if (walker.currentNode.data === "conditional-field-position") staleAnchors.push(walker.currentNode);
    staleAnchors.forEach((anchor) => anchor.remove());
    canvas.querySelectorAll(".has-conditional-children").forEach((element) => element.classList.remove("has-conditional-children"));
    const byKey = new Map(store.fields.map((field) => [field._key, field]));
    const rows = Array.from(canvas.querySelectorAll(".fb-field[data-field-key]:not([data-nested-field])"));
    window.createConditionalFieldLayout(
      rows,
      (row) => byKey.get(row.dataset.fieldKey)?.name,
      (row) => byKey.get(row.dataset.fieldKey)?.visible_if,
      (row) => row.querySelector(":scope > .form-builder__option-preview"),
    )();
  };
  const involvesConditionalLayout = (key) => {
    const element = canvas.querySelector(`[data-field-key="${CSS.escape(key)}"]`);
    return Boolean(
      locate(store.fields, key)?.field?.visible_if ||
        element?.classList.contains("has-conditional-children") ||
        element?.parentElement?.closest(".form-builder__option-preview"),
    );
  };
  const updateCard = (key) => {
    const updated = updateCanvasItem(canvas, store.fields, key, canvasActions);
    if (updated) layoutConditionalFields();
    return updated;
  };
  const renderAll = () => {
    renderCanvas(canvas, store.fields, canvasActions);
    layoutConditionalFields();
    renderEmpty();
  };
  const renderPanel = () => {
    const found = selectedLocation();
    renderProperties(found?.field || null, Boolean(found?.parentKey));
  };

  let previousSelection = store.selectedKey;
  store.subscribe((change) => {
    if (change.kind === "selection") {
      [previousSelection, store.selectedKey].filter(Boolean).forEach((key) => updateCard(key));
      previousSelection = store.selectedKey;
      renderPanel();
      scheduleTree();
      return;
    }
    if (change.kind === "saved") {
      saveManager.schedule();
      return;
    }
    if (change.kind === "field" && change.key && !change.undo && !change.redo && !involvesConditionalLayout(change.key)) {
      updateCard(change.key);
      if (!panelOrigin) renderPanel();
    } else if (change.kind === "field" && change.key && !change.undo && !change.redo) {
      renderAll();
      if (!panelOrigin) renderPanel();
    } else {
      renderAll();
      renderPanel();
    }
    previousSelection = store.selectedKey;
    if (stateInput) stateInput.value = JSON.stringify(serializeFields(store.fields));
    scheduleTree();
    renderHistoryButtons();
    remoteStale = remoteIssues.length > 0;
    window.clearTimeout(validationTimer);
    validationTimer = window.setTimeout(() => {
      const before = currentIssueMap;
      refreshIssues();
      const changedKeys = new Set([...before.keys(), ...currentIssueMap.keys()].filter((key) => before.get(key) !== currentIssueMap.get(key)));
      changedKeys.forEach((key) => updateCard(key));
      if (changedKeys.size) scheduleTree();
    }, 250);
    if (!change.silent) {
      saveManager.schedule();
      preview.invalidate();
    }
  });

  refreshIssues();
  renderAll();
  renderPanel();
  renderHistoryButtons();
  if (stateInput) stateInput.value = JSON.stringify(serializeFields(store.fields));
  renderSaveState({ state: "saved", message: "", lastSavedAt: null });
  if (!editor.autosave) {
    root.querySelector("[data-autosave-note]")?.removeAttribute("hidden");
  }
  const toolbar = root.querySelector(".fb-toolbar");
  if (toolbar && "ResizeObserver" in window) {
    new ResizeObserver(() => root.style.setProperty("--fb-toolbar-h", `${Math.ceil(toolbar.getBoundingClientRect().height)}px`)).observe(toolbar);
  }
  root.classList.add("is-ready");
  window.formBuilder = { store, saveManager, preview };
}
