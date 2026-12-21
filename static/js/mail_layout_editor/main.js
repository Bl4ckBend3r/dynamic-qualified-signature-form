/* Edytor układu wiadomości: składa moduły i obsługuje pasek narzędzi. */
import { createContrastPanel } from "./contrast.js";
import { createFields } from "./fields.js";
import { createPreview } from "./preview.js";
import { createSaver } from "./save.js";
import { createStore } from "./store.js";
import { exportLayout, readLayoutFile } from "./transfer.js";

const STATUS = {
  saved: "Wszystkie zmiany zapisane",
  dirty: "Niezapisane zmiany",
  saving: "Zapisywanie…",
  done: "Zapisano",
  conflict: "Konflikt zmian",
};

const MESSAGE_MS = 10_000;

const form = document.querySelector("[data-mail-layout]");
const spec = JSON.parse(document.getElementById("mail-layout-spec").textContent);
const $ = (selector) => form.querySelector(selector);
const $$ = (selector) => [...form.querySelectorAll(selector)];
const restoreMenu = $("[data-restore-menu]");
const defaults = Object.fromEntries(Object.entries(spec.defaults).map(([key, value]) => [key, value === null ? "" : String(value)]));
const press = (selector, isPressed) => $$(selector).forEach((node) => node.setAttribute("aria-pressed", String(isPressed(node))));
const isPressed = (node) => node.getAttribute("aria-pressed") === "true";
let status = "saved";
let leaving = false;
let messageTimer = 0;

const store = createStore(Object.fromEntries(Object.keys(spec.defaults).map((key) => [key, form.elements[`layout_${key}`].value])));
const fields = createFields({
  form,
  spec,
  store,
  onInvalidChange() {
    if (status === "error" && !fields.invalid.size) status = "dirty";
    refreshStatus();
  },
});

function buildForm() {
  const body = new FormData();
  body.set("csrf_token", form.elements.csrf_token.value);
  Object.entries(store.values).forEach(([key, value]) => body.set(`layout_${key}`, value));
  return body;
}

function setStatus(next, text = STATUS[next]) {
  status = next;
  const node = $("[data-status]");
  node.dataset.state = next;
  if (node.textContent !== text) node.textContent = text;
  $("[data-save]").disabled = next === "saving";
}

function refreshStatus() {
  const unsaved = store.dirty || fields.invalid.size > 0;
  if (!["saving", "conflict", "error"].includes(status)) {
    if (unsaved) setStatus("dirty");
    else if (status !== "done") setStatus("saved");
  }
  $("[data-undo]").disabled = !store.canUndo;
  $("[data-redo]").disabled = !store.canRedo;
  $("[data-discard]").disabled = !unsaved;
  preview.update();
}

function say(text) {
  const node = $("[data-message]");
  window.clearTimeout(messageTimer);
  node.textContent = text;
  node.dataset.visible = String(Boolean(text));
  if (text) messageTimer = window.setTimeout(() => say(""), MESSAGE_MS);
}

const contrast = createContrastPanel({
  list: $("[data-contrast]"),
  flag: $("[data-contrast-flag]"),
  effective: fields.effective,
  onApply(key, color) {
    store.set({ [key]: color });
    say(`Zmieniono kolor na ${color}. Możesz to cofnąć.`);
    // Przycisk propozycji właśnie zniknął, więc fokus przechodzi na listę wyników.
    $(".mle-contrast").focus();
  },
});

const preview = createPreview({
  root: form,
  buildForm,
  getValues: () => store.values,
  hasInvalid: () => fields.invalid.size > 0,
  onErrors: (errors) => fields.showErrors(errors),
});

const saver = createSaver({
  form,
  store,
  buildForm,
  setStatus,
  onErrors(errors) {
    fields.showErrors(errors);
    fields.focusFirstError();
  },
  onConflict() {
    $("[data-conflict]").hidden = false;
    $("[data-conflict-reload]").focus();
  },
});

/* Elementy wiadomości, które korzystają z danego koloru przy bieżących ustawieniach. */
function colorTargets(key) {
  const { values } = store;
  const title = ".platform-name,.platform-title h1";
  const headings = ".platform-documents h2,.platform-action h2,.platform-instruction-title";
  const details = ".platform-mail-details>td>table,.platform-footer-note>td>table";
  const content = ".platform-mail-body>td>table,.platform-instruction>td>table";
  const button = ".platform-button td";
  const primary = [
    !values.heading_color && title,
    !values.details_background && details,
    !values.content_text_color && content,
    !values.button_background && button,
  ];
  return {
    primary_color: primary.filter(Boolean).join(",") || ".platform-unused",
    accent_color: ".platform-mail-details strong+strong,.platform-instruction>td>table",
    body_background: "body",
    card_background: ".platform-mail-card",
    light_panel_background: content,
    heading_color: values.heading_color ? `${title},${headings}` : title,
    content_text_color: values.content_text_color ? `${content},.platform-documents>td,.platform-action>td,.platform-layout-footer` : content,
    link_color: ".platform-mail-body a,.platform-instruction a,.platform-layout-footer a,.platform-action>td>a",
    details_background: details,
    details_text_color: details,
    button_background: button,
    button_text_color: ".platform-button a",
    border_soft: `.platform-mail-body>td>table,.platform-footer-separator td td${values.card_border_px === "0" ? "" : ",.platform-mail-card"}`,
  }[key];
}

function showColor(key) {
  press("[data-show-color]", (node) => node.dataset.showColor === key);
  const found = preview.highlight(key ? colorTargets(key) : "");
  if (!key) say("");
  else say(found ? "Podgląd obrysowuje elementy w tym kolorze." : "Ten kolor nie występuje w wybranej wiadomości. Zmień przykładową wiadomość.");
}

function setView(view) {
  form.dataset.view = view;
  press("[data-view-button]", (node) => node.dataset.viewButton === view);
}

function setExpanded(expanded) {
  form.classList.toggle("is-expanded", expanded);
  press("[data-expand]", () => expanded);
  $("[data-expand]").textContent = expanded ? "Pokaż ustawienia" : "Powiększ";
}

function apply(patch, text) {
  fields.discardInvalid();
  const changed = store.set(patch);
  refreshStatus();
  say(changed ? text : "Te ustawienia są już w edytorze.");
}

function undo() {
  // Niedokończony wpis (np. połowa koloru) jest wycofywany jako pierwszy.
  if (fields.invalid.size) fields.discardInvalid();
  else store.undo();
}

async function save(options = {}) {
  if (fields.invalid.size) {
    setStatus("error", "Błąd zapisu: popraw zaznaczone pole.");
    setExpanded(false);
    setView("settings");
    fields.focusFirstError();
    return;
  }
  if (!store.dirty && !options.overwrite) return;
  $("[data-conflict]").hidden = true;
  say("");
  await saver.save(options);
}

function renderPalettes(values) {
  press("[data-palette]", (node) => {
    const { colors } = spec.palettes.find((item) => item.id === node.dataset.palette);
    return Object.keys(colors).every((key) => colors[key] === values[key]);
  });
}

function render(values) {
  if (status === "done" || status === "error") status = "dirty";
  fields.render(values);
  contrast.render(values);
  renderPalettes(values);
  refreshStatus();
}
store.subscribe(render);

const actions = {
  "[data-undo]": undo,
  "[data-redo]": () => store.redo(),
  "[data-discard]": () => apply(store.saved, "Przywrócono ostatnio zapisany układ."),
  "[data-defaults]": () => apply(defaults, "Wczytano ustawienia domyślne. Zaczną działać dopiero po zapisaniu."),
  "[data-palette]"(node) {
    const palette = spec.palettes.find((item) => item.id === node.dataset.palette);
    apply(palette.colors, `Zastosowano paletę „${palette.name}”. Możesz ją cofnąć.`);
  },
  "[data-reset]"(node) {
    fields.discardInvalid();
    store.set({ [node.dataset.reset]: defaults[node.dataset.reset] });
  },
  "[data-show-color]": (node) => showColor(isPressed(node) ? "" : node.dataset.showColor),
  "[data-device]"(node) {
    press("[data-device]", (item) => item === node);
    preview.setDevice(node.dataset.device);
  },
  "[data-dark]"(node) {
    const dark = !isPressed(node);
    press("[data-dark]", () => dark);
    $("[data-canvas]").classList.toggle("is-dark-simulation", dark);
    say(dark ? "To przybliżona symulacja. Każdy program pocztowy odwraca kolory po swojemu, a część nie zmienia ich wcale." : "");
  },
  "[data-expand]": () => setExpanded(!form.classList.contains("is-expanded")),
  "[data-goto]"(node) {
    setExpanded(false);
    setView("settings");
    const section = document.getElementById(node.dataset.goto);
    section.open = true;
    section.scrollIntoView({ block: "start" });
    section.querySelector("summary").focus({ preventScroll: true });
  },
  "[data-view-button]": (node) => setView(node.dataset.viewButton),
  "[data-export]"() {
    exportLayout(store.values, spec);
    say(store.dirty ? "Wyeksportowano wygląd widoczny w edytorze, także niezapisane zmiany." : "Wyeksportowano wygląd.");
  },
  "[data-import]": () => $("[data-import-file]").click(),
  "[data-conflict-reload]"() {
    leaving = true;
    window.location.reload();
  },
  "[data-conflict-overwrite]": () => save({ overwrite: true }),
};

function closeMenu({ focus = false } = {}) {
  restoreMenu.open = false;
  if (focus) restoreMenu.querySelector("summary").focus();
}

form.addEventListener("click", (event) => {
  const selector = Object.keys(actions).find((item) => event.target.closest(item));
  if (!selector) return;
  const node = event.target.closest(selector);
  if (restoreMenu.contains(node)) closeMenu({ focus: true });
  actions[selector](node);
});

form.addEventListener("submit", (event) => {
  event.preventDefault();
  save();
});

$("[data-import-file]").addEventListener("change", async ({ target }) => {
  const [file] = target.files;
  if (!file) return;
  const { patch, skipped, error } = await readLayoutFile(file, spec, fields.parse);
  target.value = "";
  if (error) {
    say(error);
    return;
  }
  apply(patch, `Wczytano wygląd z pliku. Sprawdź podgląd i zapisz układ.${skipped.length ? ` Pominięto: ${skipped.join(", ").slice(0, 300)}.` : ""}`);
});

$("[data-logo-search]")?.addEventListener("input", ({ target }) => {
  const query = target.value.trim().toLocaleLowerCase("pl");
  const logos = $$("[data-logo-name]");
  logos.forEach((node) => {
    node.hidden = !node.dataset.logoName.includes(query);
  });
  $("[data-logo-empty]").hidden = logos.some((node) => !node.hidden);
});

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    if (restoreMenu.open) closeMenu({ focus: true });
    else if (form.classList.contains("is-expanded")) setExpanded(false);
    return;
  }
  // Enter w polu nie może przypadkiem zapisać ustawień całej platformy.
  if (event.key === "Enter" && event.target.matches("[data-mail-layout] input")) {
    event.preventDefault();
    return;
  }
  if (!(event.ctrlKey || event.metaKey) || event.altKey) return;
  const key = event.key.toLowerCase();
  if (key === "s") save();
  else if (key === "y" || (key === "z" && event.shiftKey)) store.redo();
  else if (key === "z") undo();
  else return;
  event.preventDefault();
});

document.addEventListener("click", (event) => {
  if (restoreMenu.open && !restoreMenu.contains(event.target)) closeMenu();
});

window.addEventListener("beforeunload", (event) => {
  if (!leaving && (store.dirty || fields.invalid.size || saver.busy)) event.preventDefault();
});

$(".mle-contrast").tabIndex = -1;
render(store.values);
if (window.matchMedia("(max-width: 640px)").matches) $("[data-device=phone]").click();
form.classList.add("is-ready");
