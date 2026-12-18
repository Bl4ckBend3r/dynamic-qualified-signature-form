/*
 * Preferencje układu edytora (wyłącznie ustawienia interfejsu, bez danych formularza).
 */
const STORAGE_KEY = "form-builder-layout-v1";
const LIMITS = { left: [232, 460, 296], right: [320, 640, 400] };

const read = () => {
  try {
    return JSON.parse(window.localStorage.getItem(STORAGE_KEY) || "{}") || {};
  } catch (_error) {
    return {};
  }
};

export function createLayoutPreferences(root) {
  const prefs = {
    left: null,
    right: null,
    leftCollapsed: false,
    rightCollapsed: false,
    leftTab: "library",
    wide: false,
    groups: {},
    ...read(),
  };
  const clamp = (side, value) => Math.max(LIMITS[side][0], Math.min(LIMITS[side][1], Math.round(value)));
  // Szerokość zapisujemy dopiero po ręcznej zmianie; wcześniej domyślną szerokość dobiera CSS do rozmiaru ekranu.
  prefs.left = Number(prefs.left) ? clamp("left", Number(prefs.left)) : null;
  prefs.right = Number(prefs.right) ? clamp("right", Number(prefs.right)) : null;
  const panelOf = (side) => root.querySelector(side === "left" ? "#fb-left-panel" : "#fb-properties-panel");
  const widthOf = (side) => prefs[side] ?? clamp(side, panelOf(side)?.getBoundingClientRect().width || LIMITS[side][2]);

  const persist = () => {
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(prefs));
    } catch (_error) {
      /* Brak localStorage nie blokuje pracy edytora. */
    }
  };

  const apply = () => {
    ["left", "right"].forEach((side) => {
      if (prefs[side]) root.style.setProperty(`--fb-${side}-width`, `${prefs[side]}px`);
      else root.style.removeProperty(`--fb-${side}-width`);
    });
    root.classList.toggle("is-left-collapsed", Boolean(prefs.leftCollapsed));
    root.classList.toggle("is-right-collapsed", Boolean(prefs.rightCollapsed));
    root.classList.toggle("is-wide", Boolean(prefs.wide));
    root.querySelectorAll("[data-resizer]").forEach((handle) => {
      const side = handle.dataset.resizer;
      handle.setAttribute("aria-valuenow", String(widthOf(side)));
      handle.setAttribute("aria-valuemin", String(LIMITS[side][0]));
      handle.setAttribute("aria-valuemax", String(LIMITS[side][1]));
    });
    root.querySelectorAll("[data-toggle-panel]").forEach((button) => {
      const side = button.dataset.togglePanel;
      const collapsed = Boolean(prefs[`${side}Collapsed`]);
      button.setAttribute("aria-expanded", String(!collapsed));
    });
    root.querySelector("[data-toggle-wide]")?.setAttribute("aria-pressed", String(Boolean(prefs.wide)));
  };

  root.querySelectorAll("[data-resizer]").forEach((handle) => {
    const side = handle.dataset.resizer;
    const direction = side === "left" ? 1 : -1;
    handle.addEventListener("pointerdown", (event) => {
      event.preventDefault();
      const startX = event.clientX;
      const startWidth = widthOf(side);
      handle.setPointerCapture?.(event.pointerId);
      root.classList.add("is-resizing");
      const onMove = (moveEvent) => {
        prefs[side] = clamp(side, startWidth + (moveEvent.clientX - startX) * direction);
        apply();
      };
      const onUp = () => {
        root.classList.remove("is-resizing");
        handle.removeEventListener("pointermove", onMove);
        handle.removeEventListener("pointerup", onUp);
        handle.removeEventListener("pointercancel", onUp);
        persist();
      };
      handle.addEventListener("pointermove", onMove);
      handle.addEventListener("pointerup", onUp);
      handle.addEventListener("pointercancel", onUp);
    });
    handle.addEventListener("keydown", (event) => {
      const steps = { ArrowLeft: -16 * direction, ArrowRight: 16 * direction };
      if (event.key in steps) prefs[side] = clamp(side, widthOf(side) + steps[event.key]);
      else if (event.key === "Home") prefs[side] = LIMITS[side][0];
      else if (event.key === "End") prefs[side] = LIMITS[side][1];
      else return;
      event.preventDefault();
      apply();
      persist();
    });
  });

  apply();
  return {
    get: (name) => prefs[name],
    set(name, value) {
      prefs[name] = value;
      apply();
      persist();
    },
    toggle(name) {
      prefs[name] = !prefs[name];
      apply();
      persist();
      return prefs[name];
    },
    groupOpen(id, fallback) {
      return id in prefs.groups ? Boolean(prefs.groups[id]) : fallback;
    },
    setGroupOpen(id, open) {
      prefs.groups = { ...prefs.groups, [id]: open };
      persist();
    },
  };
}
