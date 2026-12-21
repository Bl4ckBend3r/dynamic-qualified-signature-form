/*
 * Edytor wiadomości systemowej. Stan to temat, treść HTML i wersja tekstowa; wszystko inne jest z nich liczone.
 * Bez JavaScriptu strona działa jako zwykły formularz (pola HTML i TXT, przycisk „Aktywuj”).
 */
import { createStore } from "../mail_layout_editor/store.js";
import { createEditing } from "./editing.js";
import { createPreview } from "./preview.js";
import { createVersions } from "./versions.js";
import { el, postForm } from "./util.js";

const root = document.querySelector("[data-mail-template]");
const form = root.querySelector("[data-mte-form]");
const state = JSON.parse(document.getElementById("mail-template-state").textContent);
const RECOVERY_KEY = `mte-unsaved:${state.type}`;
const statusNode = root.querySelector("[data-status]");
const message = root.querySelector("[data-message]");
let messageTimer = 0;

const store = createStore(state.content);

function notify(text) {
  message.textContent = text;
  message.dataset.visible = "true";
  window.clearTimeout(messageTimer);
  messageTimer = window.setTimeout(() => {
    message.dataset.visible = "false";
  }, 10000);
}

let statusLock = "";
function setStatus(kind, text) {
  statusLock = ["saving", "conflict", "error"].includes(kind) ? kind : "";
  statusNode.dataset.state = kind;
  statusNode.textContent = text;
}
function refreshStatus() {
  if (statusLock) return;
  if (store.dirty || settingsDirty()) {
    statusNode.dataset.state = "dirty";
    statusNode.textContent = "Niezapisane zmiany";
  } else if (statusNode.dataset.state === "dirty") {
    statusNode.dataset.state = "saved";
    statusNode.textContent = versions?.draft ? "Wersja robocza zapisana" : "Brak niezapisanych zmian";
  }
}

/* ---------- edycja ---------- */
const editing = createEditing({ root, state, store, notify });

function applyContent(content, { saved = false } = {}) {
  store.set({ subject: content.subject ?? store.values.subject, html_body: content.html_body ?? "", text_body: content.text_body ?? "" }, "apply");
  store.closeGroup();
  if (saved) store.markSaved(store.values);
}

/* ---------- walidacja ---------- */
const issuesList = root.querySelector("[data-issues]");
const issuesCount = root.querySelector("[data-validation-count]");
let validation = state.validation;
function showValidation(result, focus = false) {
  validation = result;
  issuesCount.textContent = result.errors ? `· ${result.errors} ${result.errors === 1 ? "błąd" : "błędy"}` : result.warnings ? `· ${result.warnings} ostrz.` : "· bez błędów";
  const items = result.issues.map((issue) =>
    el(
      "li",
      { "data-level": issue.level },
      el("strong", {}, issue.level === "error" ? "Błąd" : "Ostrzeżenie"),
      ` · ${issue.field_label}${issue.line ? `, wiersz ${issue.line}` : ""}: ${issue.message} `,
      el("button", { type: "button", class: "mte-link-button", on: { click: () => editing.focusField(issue.field) } }, "Przejdź"),
    ),
  );
  issuesList.replaceChildren(...(items.length ? items : [el("li", { "data-level": "ok" }, "Nie znaleziono problemów.")]));
  if (focus) showSide("check", { focus: true });
}
showValidation(validation);

/* ---------- dane przykładowe ---------- */
const samples = {};
const sampleBox = root.querySelector("[data-sample-fields]");
state.variables
  .filter((item) => item.kind === "text" || item.kind === "date" || item.kind === "number")
  .forEach((item) => {
    const id = `mte-sample-${item.name}`;
    sampleBox.append(
      el(
        "div",
        { class: "mte-sample" },
        el("label", { for: id }, item.label),
        el("input", {
          id,
          maxlength: 200,
          placeholder: item.example || "",
          on: {
            input: (event) => {
              if (event.target.value) samples[item.name] = event.target.value;
              else delete samples[item.name];
              preview.update();
            },
          },
        }),
      ),
    );
  });
const scenario = root.querySelector("[data-scenario]");
scenario.value = "standard";

/* Ustawienia wpływające na wygląd wiadomości (tytuł, notatki, sekcje) też trafiają do podglądu. */
const previewFields = [...root.querySelectorAll("[data-preview-field]")];
function previewSettings() {
  return previewFields.map((field) => [field.name, field.type === "checkbox" ? (field.checked ? "on" : "off") : field.value]);
}
const initialSettings = JSON.stringify(previewSettings());
function settingsDirty() {
  return previewFields.length > 0 && JSON.stringify(previewSettings()) !== initialSettings;
}
function contentForm(extra = {}) {
  const data = new FormData();
  data.set("csrf_token", form.elements.csrf_token.value);
  Object.entries(store.values).forEach(([key, value]) => data.set(key, value));
  previewSettings().forEach(([key, value]) => data.set(key, value));
  data.set("scenario", scenario.value);
  data.set("sample_values", JSON.stringify(samples));
  Object.entries(extra).forEach(([key, value]) => data.set(key, value));
  return data;
}

/* ---------- podgląd ---------- */
const preview = createPreview({
  root,
  url: state.urls.preview,
  buildForm: () => contentForm(),
  fingerprintOf: () => JSON.stringify([store.values, scenario.value, samples, previewSettings()]),
  onResult: (result) => showValidation(result),
});
scenario.addEventListener("change", () => preview.now());
previewFields.forEach((field) =>
  field.addEventListener(field.type === "checkbox" || field.tagName === "SELECT" ? "change" : "input", () => {
    preview.update();
    refreshStatus();
  }),
);

/* Jeden przełącznik widoku: komputer i telefon pokazują wiadomość, tekst i kod HTML — wynik renderowania. */
let device = "desktop";
root.querySelectorAll("[data-view-mode]").forEach((button) =>
  button.addEventListener("click", () => {
    const view = button.dataset.viewMode;
    root.querySelectorAll("[data-view-mode]").forEach((item) => item.setAttribute("aria-pressed", String(item === button)));
    const output = view === "text" || view === "html" ? view : "mail";
    root.querySelectorAll("[data-output-pane]").forEach((pane) => {
      pane.hidden = pane.dataset.outputPane !== output;
    });
    if (output === "mail") {
      device = view;
      preview.setDevice(device);
    }
  }),
);
const darkToggle = root.querySelector("[data-dark]");
darkToggle.addEventListener("change", () => {
  root.querySelector("[data-preview-pane]").dataset.dark = String(darkToggle.checked);
  notify(darkToggle.checked ? "Symulacja ciemnej skrzynki: kolory odwrócone w przybliżeniu. Programy pocztowe robią to różnie." : "Wyłączono symulację ciemnej skrzynki.");
});
const zoomButton = root.querySelector("[data-zoom]");
function setZoom(on) {
  root.dataset.zoom = String(on);
  zoomButton.setAttribute("aria-pressed", String(on));
  zoomButton.textContent = on ? "Zamknij pełny ekran" : "Pełny ekran";
  preview.setDevice(device);
  if (on) zoomButton.focus();
}
zoomButton.addEventListener("click", () => setZoom(root.dataset.zoom !== "true"));

/* ---------- panel boczny: karty, zwijanie, tryb skupienia, szerokość podglądu ---------- */
const sideTabs = [...root.querySelectorAll("[data-side-tab]")];
function showSide(name, { focus = false } = {}) {
  setSideVisible(true);
  sideTabs.forEach((tab) => {
    const on = tab.dataset.sideTab === name;
    tab.setAttribute("aria-selected", String(on));
    tab.tabIndex = on ? 0 : -1;
    if (on && focus) tab.focus();
  });
  root.querySelectorAll("[data-side-panel]").forEach((panel) => {
    const was = panel.hidden;
    panel.hidden = panel.dataset.sidePanel !== name;
    if (was && !panel.hidden) panel.dispatchEvent(new CustomEvent("mte:show"));
  });
}
sideTabs.forEach((tab, index) => {
  tab.addEventListener("click", () => showSide(tab.dataset.sideTab));
  tab.addEventListener("keydown", (event) => {
    const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key];
    const target = step ? sideTabs[(index + step + sideTabs.length) % sideTabs.length]
      : event.key === "Home" ? sideTabs[0] : event.key === "End" ? sideTabs[sideTabs.length - 1] : null;
    if (!target) return;
    event.preventDefault();
    showSide(target.dataset.sideTab, { focus: true });
  });
});
root.addEventListener("mte:open-side", (event) => showSide(event.detail.name, { focus: true }));
root.querySelectorAll("[data-open-side]").forEach((button) =>
  button.addEventListener("click", () => {
    button.closest("details")?.removeAttribute("open");
    showSide(button.dataset.openSide, { focus: true });
  }),
);
const sideToggle = root.querySelector("[data-side-toggle]");
function setSideVisible(on) {
  root.dataset.side = on ? "open" : "closed";
  sideToggle.setAttribute("aria-expanded", String(on));
  const sideLabel = on ? "Ukryj panel boczny" : "Pokaż panel boczny";
  sideToggle.setAttribute("aria-label", sideLabel);
  sideToggle.title = sideLabel;
}
sideToggle.addEventListener("click", () => {
  setSideVisible(root.dataset.side === "closed");
  preview.setDevice(device);
});
const focusButton = root.querySelector("[data-focus-mode]");
function setFocusMode(on) {
  root.dataset.focus = String(on);
  focusButton.setAttribute("aria-pressed", String(on));
  const focusLabel = on ? "Zamknij tryb pełnoekranowy" : "Tryb pełnoekranowy";
  focusButton.setAttribute("aria-label", focusLabel);
  focusButton.title = `${focusLabel} (Esc wraca)`;
  document.documentElement.classList.toggle("mte-focus-lock", on);
  preview.setDevice(device);
}
focusButton.addEventListener("click", () => setFocusMode(root.dataset.focus !== "true"));

const workspace = root.querySelector("[data-workspace]");
const splitter = root.querySelector("[data-splitter]");
function setPreviewShare(percent) {
  const value = Math.round(Math.min(65, Math.max(25, percent)));
  workspace.style.setProperty("--mte-preview-share", `${value}%`);
  splitter.setAttribute("aria-valuenow", String(value));
  splitter.setAttribute("aria-valuetext", `Podgląd: ${value}% szerokości`);
  preview.setDevice(device);
}
splitter.addEventListener("pointerdown", (event) => {
  event.preventDefault();
  splitter.setPointerCapture(event.pointerId);
  const box = workspace.getBoundingClientRect();
  const move = (moveEvent) => setPreviewShare(((box.right - moveEvent.clientX) / box.width) * 100);
  const stop = () => {
    splitter.removeEventListener("pointermove", move);
    splitter.removeEventListener("pointerup", stop);
  };
  splitter.addEventListener("pointermove", move);
  splitter.addEventListener("pointerup", stop);
});
splitter.addEventListener("keydown", (event) => {
  const now = Number(splitter.getAttribute("aria-valuenow"));
  const next = { ArrowLeft: now + 5, ArrowRight: now - 5, Home: 65, End: 25 }[event.key];
  if (next === undefined) return;
  event.preventDefault();
  setPreviewShare(next);
});

root.querySelectorAll("[data-view-button]").forEach((button) =>
  button.addEventListener("click", () => {
    root.dataset.view = button.dataset.viewButton;
    root.querySelectorAll("[data-view-button]").forEach((item) => item.setAttribute("aria-pressed", String(item.dataset.viewButton === root.dataset.view)));
  }),
);

/* ---------- historia zmian ---------- */
const undoButton = root.querySelector("[data-undo]");
const redoButton = root.querySelector("[data-redo]");
const discardChanges = root.querySelector("[data-discard-changes]");
let recoveryTimer = 0;
store.subscribe((values) => {
  editing.sync(values);
  undoButton.disabled = !store.canUndo;
  redoButton.disabled = !store.canRedo;
  discardChanges.disabled = !store.dirty;
  refreshStatus();
  preview.update();
  window.clearTimeout(recoveryTimer);
  recoveryTimer = window.setTimeout(() => {
    try {
      if (store.dirty) localStorage.setItem(RECOVERY_KEY, JSON.stringify({ values: store.values, at: Date.now() }));
      else localStorage.removeItem(RECOVERY_KEY);
    } catch (_error) {
      // Bez localStorage edytor działa normalnie, tylko bez odzyskiwania pracy.
    }
  }, 800);
});
undoButton.addEventListener("click", () => store.undo());
redoButton.addEventListener("click", () => store.redo());
discardChanges.addEventListener("click", () => {
  applyContent(store.saved);
  notify("Odrzucono niezapisane zmiany. Możesz to cofnąć.");
});

/* ---------- zapis ---------- */
// Wiadomość systemowa: wersje robocze i aktywacja. Szablon formularza: klasyczny zapis formularza (bez wersji).
const versioned = state.kind !== "form";
const versions = versioned
  ? createVersions({ root, state, store, form, setStatus, notify, onValidation: showValidation, applyContent })
  : null;
let submitting = false;
function save() {
  if (versioned) return versions.saveDraft();
  return saveForm();
}
function saveForm() {
  const enabled = form.elements.is_active?.checked;
  if (enabled && !validation.ok) {
    notify("Szablon jest włączony, a zawiera błędy — popraw je albo wyłącz szablon przed zapisem. Lista jest w karcie „Sprawdzenie”.");
    showValidation(validation, true);
    return false;
  }
  if (!form.elements.name.value.trim()) {
    notify("Podaj nazwę szablonu.");
    form.elements.name.focus();
    return false;
  }
  submitting = true;
  setStatus("saving", "Zapisywanie…");
  root.querySelectorAll("[data-save-form]").forEach((button) => (button.disabled = true));
  try {
    localStorage.removeItem(RECOVERY_KEY);
  } catch (_error) {
    // Brak dostępu do pamięci lokalnej nie blokuje zapisu.
  }
  form.submit();
  return true;
}
root.querySelector("[data-save-form]")?.addEventListener("click", (event) => {
  event.preventDefault();
  saveForm();
});
root.querySelector("[data-save-draft]")?.addEventListener("click", () => versions.saveDraft());

const activateDialog = root.querySelector("[data-activate-dialog]");
root.querySelector("[data-activate]")?.addEventListener("click", async (event) => {
  event.preventDefault();
  if (store.dirty || !versions.draft) {
    if (!(await versions.saveDraft())) return;
  }
  if (!validation.ok) {
    notify("Wersja zawiera błędy, które blokują aktywację. Popraw je — lista jest w karcie „Sprawdzenie”.");
    showValidation(validation, true);
    return;
  }
  const using = root.querySelectorAll("#uzycie .mte-forms")[0]?.children.length || 0;
  activateDialog.querySelector("[data-activate-summary]").textContent =
    `Wersja robocza ${versions.draft.number} zacznie być wysyłana od razu${using ? ` we wszystkich ${using} formularzach, które używają tej wiadomości` : ""}. ` +
    "Dotychczasowa treść trafi do historii i można ją przywrócić." +
    (validation.warnings ? ` Uwaga: ${validation.warnings} ostrzeżeń w karcie „Sprawdzenie”.` : "");
  activateDialog.showModal();
});
activateDialog?.querySelector("form").addEventListener("submit", (event) => {
  if (event.submitter?.value !== "ok") return;
  versions.activate(activateDialog.querySelector("[data-activate-note]").value);
});

root.querySelector("[data-load-default]")?.addEventListener("click", async () => {
  const response = await fetch(state.urls.load_default, { method: "POST", body: contentForm(), headers: { Accept: "application/json" } });
  const payload = await response.json().catch(() => null);
  if (!payload?.ok) return notify(payload?.error || "Nie udało się wczytać treści domyślnej.");
  applyContent(payload.content);
  notify("Wczytano treść domyślną z plików jako niezapisaną zmianę. Zapisz wersję roboczą, aby ją zachować, albo cofnij.");
});

root.querySelector("[data-remove-override]")?.addEventListener("click", (event) => {
  if (!window.confirm("Wiadomość od razu wróci do treści domyślnej z plików. Własna treść zostanie w historii. Kontynuować?")) event.preventDefault();
});

/* ---------- import ---------- */
const importInput = root.querySelector("[data-import-file]");
const importResult = root.querySelector("[data-import-result]");
root.querySelector("[data-import-open]").addEventListener("click", () => importInput.click());

async function analyse(file) {
  const data = new FormData();
  data.set("csrf_token", form.elements.csrf_token.value);
  data.set("file", file);
  importResult.hidden = false;
  importResult.replaceChildren(el("p", { role: "status" }, `Analiza pliku ${file.name}…`));
  const { payload } = await postForm(state.urls.import, data);
  if (!payload.ok) {
    importResult.replaceChildren(el("p", { class: "mte-error", role: "alert" }, payload.error || "Nie udało się odczytać pliku."));
    return;
  }
  const errors = payload.validation.issues.filter((item) => item.level === "error");
  importResult.replaceChildren(
    el("h3", {}, `Plik ${file.name}`),
    el("p", {}, `Wykryte zmienne: ${[...new Set((payload.content.html_body + payload.content.text_body + payload.content.subject).match(/\{\{\s*\w+/g) || [])].map((item) => item.replace(/\{\{\s*/, "")).join(", ") || "brak"}.`),
    ...payload.warnings.map((text) => el("p", { class: "mte-muted" }, text)),
    el("p", {}, errors.length ? `Błędy do poprawienia po wczytaniu: ${errors.map((item) => item.message).join(" ")}` : "Nie wykryto błędów blokujących."),
    el(
      "div",
      { class: "mte-actions-list" },
      el(
        "button",
        {
          type: "button",
          class: "admin-button",
          on: {
            click: () => {
              applyContent({ ...payload.content, subject: payload.content.subject || store.values.subject });
              importResult.hidden = true;
              notify("Wczytano treść z pliku jako niezapisaną zmianę. Sprawdź podgląd i zapisz wersję roboczą.");
            },
          },
        },
        "Wczytaj do edytora",
      ),
      el("button", { type: "button", class: "mle-button", on: { click: () => (importResult.hidden = true) } }, "Anuluj"),
    ),
  );
  importResult.querySelector(".admin-button").focus();
}
importInput.addEventListener("change", () => {
  if (importInput.files[0]) analyse(importInput.files[0]);
  importInput.value = "";
});
/* Plik można upuścić w dowolnym miejscu edytora; treść trafia najpierw do analizy, nigdy od razu do zapisu. */
const dropZone = root;
dropZone.addEventListener("dragover", (event) => {
  if (!event.dataTransfer?.types?.includes("Files")) return;
  event.preventDefault();
  root.dataset.dropping = "true";
});
dropZone.addEventListener("dragleave", (event) => {
  if (!root.contains(event.relatedTarget)) delete root.dataset.dropping;
});
dropZone.addEventListener("drop", (event) => {
  delete root.dataset.dropping;
  const file = event.dataTransfer?.files?.[0];
  if (!file) return;
  event.preventDefault();
  analyse(file);
});

/* ---------- wysyłka testowa ---------- */
const testDialog = root.querySelector("[data-test-dialog]");
const testResult = testDialog.querySelector("[data-test-result]");
const testScenario = testDialog.querySelector("[data-test-scenario]");
const testSubject = testDialog.querySelector("[data-test-subject]");
const testFrame = testDialog.querySelector("[data-test-frame]");
async function refreshTestPreview() {
  testSubject.textContent = "Przygotowywanie…";
  try {
    const { payload } = await postForm(state.urls.preview, contentForm({ scenario: testScenario.value }));
    testSubject.textContent = payload.subject ? `[TEST] ${payload.subject}` : payload.error || "Nie można przygotować wiadomości.";
    testFrame.srcdoc = payload.html || "";
  } catch (_error) {
    testSubject.textContent = "Brak połączenia z serwerem.";
  }
}
testScenario.addEventListener("change", refreshTestPreview);
root.querySelector("[data-open-test]").addEventListener("click", () => {
  testResult.textContent = "";
  // Wiadomość testowa zawsze na danych przykładowych; prawdziwe zgłoszenie nie jest w niej dostępne.
  testScenario.value = [...testScenario.options].some((option) => option.value === scenario.value) ? scenario.value : testScenario.options[0].value;
  testDialog.showModal();
  refreshTestPreview();
});
testDialog.querySelector("form").addEventListener("submit", async (event) => {
  if (event.submitter?.value !== "ok") return;
  event.preventDefault();
  const button = testDialog.querySelector("[data-test-send]");
  button.disabled = true;
  testResult.textContent = "Wysyłanie…";
  try {
    const { payload } = await postForm(state.urls.test_send, contentForm({ recipient: testDialog.querySelector("[data-test-recipient]").value, scenario: testScenario.value }));
    testResult.textContent = payload.ok ? payload.message : payload.error || "Nie udało się wysłać wiadomości.";
    testResult.dataset.ok = String(Boolean(payload.ok));
  } catch (_error) {
    testResult.textContent = "Brak połączenia z serwerem.";
  } finally {
    button.disabled = false;
  }
});
if (window.location.hash === "#test") root.querySelector("[data-open-test]").click();
if (window.location.hash === "#historia") showSide("history");
if (window.location.hash === "#sprawdzenie") showSide("check");
if (window.location.hash === "#przywroc") {
  const menu = root.querySelector("[data-more-actions]");
  menu.open = true;
  (menu.querySelector("[data-remove-override]") || menu.querySelector("[data-load-default]"))?.focus();
}
if (window.location.hash === "#ustawienia" || window.location.hash === "#uzycie") showSide("settings");

/* ---------- zmienne z biblioteki ---------- */
const variablePanel = root.querySelector("[data-variable-panel]");
variablePanel.addEventListener("mousedown", (event) => {
  if (event.target.closest("[data-insert-variable]") && editing.mode === "visual") event.preventDefault();
});
// Faza przechwytywania: w trybie wizualnym zmienną wstawia ten edytor, a nie wspólny skrypt pól tekstowych.
variablePanel.addEventListener(
  "click",
  (event) => {
    const button = event.target.closest("[data-insert-variable]");
    if (button && editing.insertVariable(button.dataset.insertVariable, button.dataset.variableName)) {
      event.stopPropagation();
      variablePanel.querySelector("[data-variable-feedback]").textContent = `Wstawiono: ${button.getAttribute("aria-label").replace("Wstaw: ", "")}.`;
    }
  },
  true,
);

/* ---------- menu „Więcej”: zamyka się kliknięciem obok i klawiszem Esc ---------- */
const moreMenu = root.querySelector("[data-more-actions]");
document.addEventListener("click", (event) => {
  if (moreMenu?.open && !moreMenu.contains(event.target)) moreMenu.open = false;
});
moreMenu?.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || !moreMenu.open) return;
  event.stopPropagation();
  moreMenu.open = false;
  moreMenu.querySelector("summary").focus();
});
moreMenu?.querySelectorAll("li > button, li > a").forEach((item) =>
  item.addEventListener("click", () => {
    if (item.type !== "submit") moreMenu.open = false;
  }),
);

/* ---------- klawiatura, wyjście, odzyskiwanie ---------- */
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !document.querySelector("dialog[open]")) {
    if (root.dataset.zoom === "true") return setZoom(false);
    if (root.dataset.focus === "true") return setFocusMode(false);
  }
  if (!(event.ctrlKey || event.metaKey) || event.altKey) return;
  const key = event.key.toLowerCase();
  if (key === "s") {
    event.preventDefault();
    save();
  } else if (key === "z" && !event.target.closest("dialog")) {
    event.preventDefault();
    if (event.shiftKey) store.redo();
    else store.undo();
  } else if (key === "y" && !event.target.closest("dialog")) {
    event.preventDefault();
    store.redo();
  }
});
form.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && event.target.matches("input:not([type=submit])")) event.preventDefault();
});
window.addEventListener("beforeunload", (event) => {
  if (!store.dirty && !settingsDirty() || submitting) return;
  event.preventDefault();
  event.returnValue = "";
});

try {
  const saved = JSON.parse(localStorage.getItem(RECOVERY_KEY) || "null");
  const differs = saved && Object.keys(store.values).some((key) => saved.values[key] !== store.values[key]);
  if (differs) {
    const banner = el(
      "div",
      { class: "mle-banner", role: "alert", "data-recovery": "" },
      el("p", {}, el("strong", {}, "Znaleziono niezapisaną pracę"), ` z ${new Date(saved.at).toLocaleString("pl-PL")}.`),
      el("button", { type: "button", class: "mle-button", on: { click: () => { applyContent(saved.values); banner.remove(); notify("Przywrócono niezapisaną pracę."); } } }, "Przywróć"),
      el("button", { type: "button", class: "mle-button", on: { click: () => { localStorage.removeItem(RECOVERY_KEY); banner.remove(); } } }, "Odrzuć"),
    );
    root.querySelector("[data-conflict]").before(banner);
  }
} catch (_error) {
  // Uszkodzony zapis lokalny nie może blokować edytora.
}

root.classList.add("is-ready");
