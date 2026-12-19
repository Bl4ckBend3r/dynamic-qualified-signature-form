/* Układ obszaru roboczego. Zapamiętywane są wyłącznie ustawienia widoku, nigdy treść dokumentu. */
import { parseJson, storage } from "./dom.js";

const STORAGE_KEY = "document-builder:layout:v1";
const PAGE_WIDTH = 794;
const PAGE_HEIGHT = 1123;
const NARROW = 900;

const DEFAULTS = {
  viewMode: "split",
  variablesVisible: true,
  propertiesVisible: true,
  structureVisible: null,
  workspaceSizeMode: "balanced",
  previewZoom: 0.8,
  fitWidth: false,
  editorZoom: 1,
  editorFit: "width",
  structureWidth: 230,
  sideWidth: 300,
  technicalNames: false,
};

const clamp = (value, minimum, maximum) => Math.max(minimum, Math.min(value, maximum));

export function createLayout({ root, onPreviewVisibility }) {
  const node = (selector) => root.querySelector(selector);
  const workspace = node(".agreement-builder__workspace");
  const panes = {
    structure: node("[data-builder-structure-pane]"),
    editor: node("[data-builder-editor-pane]"),
    preview: node("[data-builder-preview-pane]"),
    side: node("[data-builder-side-pane]"),
    properties: node("[data-builder-properties-pane]"),
    variables: node("[data-agreement-builder-variable-panel]"),
  };
  const viewport = node("[data-builder-preview-viewport]");
  const canvas = node("[data-builder-preview-canvas]");
  const previewPage = node("[data-agreement-builder-preview-page]");
  const paper = node("[data-builder-paper]");

  const saved = parseJson(storage.get(STORAGE_KEY), {});
  const state = { ...DEFAULTS };
  Object.keys(DEFAULTS).forEach((name) => {
    if (name === "structureVisible" ? typeof saved[name] === "boolean" : typeof saved[name] === typeof DEFAULTS[name]) state[name] = saved[name];
  });
  if (!["split", "editor", "preview"].includes(state.viewMode)) state.viewMode = "split";
  if (!["balanced", "editor-wide", "preview-wide"].includes(state.workspaceSizeMode)) state.workspaceSizeMode = "balanced";
  // Przy pierwszym otwarciu na mniejszym ekranie cała szerokość strony ma być widoczna bez przewijania.
  if (saved.fitWidth === undefined && window.innerWidth < 1600) state.fitWidth = true;
  // Na wąskim ekranie panele są nakładkami, więc na początku nie zasłaniają dokumentu.
  let drawer = null;

  const narrow = () => window.innerWidth < NARROW;
  const mode = () => (narrow() && state.viewMode === "split" ? "editor" : state.viewMode);
  const isVisible = (panel) => {
    if (narrow()) return drawer === panel;
    if (panel === "structure") return state.structureVisible ?? window.innerWidth >= 1400;
    return state[`${panel}Visible`];
  };
  const persist = () => storage.set(STORAGE_KEY, JSON.stringify(state));
  const press = (selector, test) => root.querySelectorAll(selector).forEach((button) => button.setAttribute("aria-pressed", String(test(button))));

  function applyPreviewZoom() {
    if (state.fitWidth && viewport.clientWidth) state.previewZoom = clamp((viewport.clientWidth - 48) / PAGE_WIDTH, 0.25, 1.5);
    const zoom = state.previewZoom;
    const height = Math.max(node("[data-agreement-builder-preview]").offsetHeight, PAGE_HEIGHT);
    previewPage.style.transform = `scale(${zoom})`;
    previewPage.style.transformOrigin = "0 0";
    canvas.style.width = `${PAGE_WIDTH * zoom}px`;
    canvas.style.height = `${height * zoom}px`;
    node("[data-builder-zoom-value]").textContent = `${Math.round(zoom * 100)}%`;
    node('[data-builder-zoom="fit"]').setAttribute("aria-pressed", String(state.fitWidth));
  }

  /* Skala dotyczy wyłącznie wyświetlania: model i DOM bloków pozostają bez zmian. */
  function applyEditorZoom() {
    const width = panes.editor.clientWidth - 48;
    const height = panes.editor.clientHeight - 48;
    if (state.editorFit === "width" && width > 0) state.editorZoom = clamp(width / PAGE_WIDTH, 0.8, 1.25);
    if (state.editorFit === "page" && height > 0) state.editorZoom = clamp(Math.min(height / PAGE_HEIGHT, width / PAGE_WIDTH), 0.4, 1.25);
    paper.style.zoom = String(state.editorZoom);
    // W wąskim panelu strona zwęża się zamiast zmniejszać tekst poniżej czytelnego rozmiaru.
    paper.style.width = state.editorFit === "width" && width > 0 ? `${Math.min(PAGE_WIDTH, Math.floor(width / state.editorZoom))}px` : `${PAGE_WIDTH}px`;
    node("[data-builder-editor-zoom-value]").textContent = `${Math.round(state.editorZoom * 100)}%`;
    press("[data-builder-editor-zoom]", (button) => button.dataset.builderEditorZoom === state.editorFit);
  }

  function columns() {
    const view = mode();
    const weights = { balanced: ["1fr", "1fr"], "editor-wide": ["1.6fr", "1fr"], "preview-wide": ["1fr", "1.6fr"] }[state.workspaceSizeMode];
    const result = [];
    if (!panes.structure.hidden) result.push(`${state.structureWidth}px`);
    if (view !== "preview") result.push(`minmax(0, ${view === "split" ? weights[0] : "1fr"})`);
    if (view !== "editor") result.push(`minmax(0, ${view === "split" ? weights[1] : "1fr"})`);
    if (!panes.side.hidden) result.push(`${state.sideWidth}px`);
    return result.join(" ");
  }

  function applyBuilderLayout({ save = true } = {}) {
    const view = mode();
    const compact = narrow();
    root.dataset.viewMode = view;
    root.dataset.layout = state.workspaceSizeMode;
    root.dataset.variablesVisible = String(isVisible("variables"));
    root.dataset.compact = String(compact);
    root.classList.toggle("is-technical", state.technicalNames);
    const hide = (pane, hidden) => {
      pane.hidden = hidden;
      pane.setAttribute("aria-hidden", String(hidden));
    };
    hide(panes.structure, !isVisible("structure"));
    hide(panes.editor, view === "preview");
    hide(panes.preview, view === "editor");
    hide(panes.properties, !isVisible("properties"));
    hide(panes.variables, !isVisible("variables"));
    hide(panes.side, panes.properties.hidden && panes.variables.hidden);
    workspace.style.gridTemplateColumns = compact ? "minmax(0, 1fr)" : columns();
    press("[data-builder-view-mode]", (button) => button.dataset.builderViewMode === view);
    root.querySelectorAll('[data-builder-view-mode="split"]').forEach((button) => {
      button.disabled = compact;
    });
    press("[data-builder-size-mode]", (button) => button.dataset.builderSizeMode === state.workspaceSizeMode);
    press("[data-builder-variables-toggle]", () => isVisible("variables"));
    press("[data-builder-panel-toggle]", (button) => isVisible(button.dataset.builderPanelToggle));
    press("[data-builder-technical-toggle]", () => state.technicalNames);
    applyPreviewZoom();
    applyEditorZoom();
    if (save) persist();
    onPreviewVisibility(view !== "editor");
  }

  function togglePanel(panel, visible = !isVisible(panel)) {
    if (narrow()) drawer = visible ? panel : null;
    else state[`${panel}Visible`] = visible;
    applyBuilderLayout({ save: !narrow() });
  }

  function setPreviewZoom(zoom) {
    state.fitWidth = zoom === "fit";
    if (zoom === "in" || zoom === "out") state.previewZoom = clamp(Math.round((state.previewZoom + (zoom === "in" ? 0.1 : -0.1)) * 10) / 10, 0.5, 2);
    if (zoom === "100") state.previewZoom = 1;
    applyPreviewZoom();
    persist();
  }

  function setEditorZoom(zoom) {
    state.editorFit = zoom === "width" || zoom === "page" ? zoom : "none";
    if (zoom === "in" || zoom === "out") state.editorZoom = clamp(Math.round((state.editorZoom + (zoom === "in" ? 0.1 : -0.1)) * 10) / 10, 0.5, 2);
    if (zoom === "100") state.editorZoom = 1;
    applyEditorZoom();
    persist();
  }

  root.querySelectorAll("[data-builder-splitter]").forEach((splitter) => {
    const side = splitter.dataset.builderSplitter === "side";
    const key = side ? "sideWidth" : "structureWidth";
    const [minimum, maximum] = side ? [240, 520] : [170, 420];
    const resize = (value) => {
      state[key] = Math.round(clamp(value, minimum, maximum));
      splitter.setAttribute("aria-valuenow", String(state[key]));
      workspace.style.gridTemplateColumns = columns();
    };
    Object.entries({ "aria-valuemin": minimum, "aria-valuemax": maximum, "aria-valuenow": state[key] }).forEach(([name, value]) => splitter.setAttribute(name, String(value)));
    splitter.addEventListener("pointerdown", (event) => {
      event.preventDefault();
      splitter.setPointerCapture(event.pointerId);
      const origin = event.clientX;
      const initial = state[key];
      const move = (next) => resize(initial + (next.clientX - origin) * (side ? -1 : 1));
      splitter.addEventListener("pointermove", move);
      splitter.addEventListener("lostpointercapture", () => {
        splitter.removeEventListener("pointermove", move);
        persist();
      }, { once: true });
    });
    splitter.addEventListener("keydown", (event) => {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      event.preventDefault();
      resize(state[key] + (event.key === "ArrowRight" ? 16 : -16) * (side ? -1 : 1));
      persist();
    });
  });

  let width = window.innerWidth;
  window.addEventListener("resize", () => {
    if ((width < NARROW) !== narrow()) drawer = null;
    width = window.innerWidth;
    applyBuilderLayout({ save: false });
  });
  const observer = new ResizeObserver(() => {
    if (state.fitWidth && !panes.preview.hidden) applyPreviewZoom();
    if (state.editorFit !== "none" && !panes.editor.hidden) applyEditorZoom();
  });
  observer.observe(viewport);
  observer.observe(panes.editor);

  return {
    state,
    apply: applyBuilderLayout,
    applyPreviewZoom,
    togglePanel,
    setPreviewZoom,
    setEditorZoom,
    isVisible,
    closeDrawer: () => narrow() && drawer && togglePanel(drawer, false),
    setMode(next) {
      state.viewMode = next;
      applyBuilderLayout();
    },
    toggleSize(next) {
      state.workspaceSizeMode = state.workspaceSizeMode === next ? "balanced" : next;
      applyBuilderLayout();
    },
    toggleTechnicalNames() {
      state.technicalNames = !state.technicalNames;
      applyBuilderLayout();
    },
  };
}
