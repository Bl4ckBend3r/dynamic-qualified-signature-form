/* Małe narzędzia DOM wspólne dla modułów edytora dokumentów. */
const ICON_PATHS = {
  heading: "M5 5v14M15 5v14M5 12h10M19 11v8",
  paragraph: "M4 6h16M4 10h16M4 14h16M4 18h9",
  statement: "M4 5h16v11H9l-5 4zM8 9h8M8 12h5",
  agreement_section: "M15 7a3 3 0 0 0-6 0c0 4 6 3 6 7a3 3 0 0 1-6 0M12 4v1M12 19v1",
  ordered_list: "M10 6h10M10 12h10M10 18h10M4 4l1.5-.5V8M4 13a1 1 0 1 1 2 0c0 1-2 2-2 3h2",
  bullet_list: "M10 6h10M10 12h10M10 18h10M5 6h.01M5 12h.01M5 18h.01",
  table: "M4 5h16v14H4zM4 10h16M4 14.5h16M12 5v14",
  user: "M12 4a4 4 0 1 0 0 8 4 4 0 0 0 0-8zM4 20a8 8 0 0 1 16 0",
  signature: "M3 20h18M5 15c3-9 6-11 6-6s-3 6-2 6 3-4 4-4 0 3 2 3 2-1 4-1",
  dotted: "M4 15h.01M8 15h.01M12 15h.01M16 15h.01M20 15h.01M8 19h8",
  form_field: "M4 7h16v10H4zM8 10v4",
  criteria: "M4 6l2 2 3-3M4 15l2 2 3-3M12 7h8M12 16h8",
  info: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM12 8v.5M12 11v5",
  page_break: "M6 3v6h12V3M6 21v-6h12v6M3 12h3M9 12h2M14 12h2M19 12h2",
  divider: "M3 12h18M6 7h12M6 17h12",
  up: "M12 19V5M6 11l6-6 6 6",
  down: "M12 5v14M6 13l6 6 6-6",
  copy: "M8 8h12v12H8zM4 16V4h12",
  trash: "M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13",
  plus: "M12 5v14M5 12h14",
  grip: "M9 6h.01M15 6h.01M9 12h.01M15 12h.01M9 18h.01M15 18h.01",
  condition: "M6 4v6a4 4 0 0 0 4 4h8M14 10l4 4-4 4",
  alert: "M12 3 2 20h20zM12 9v5M12 17v.5",
  chevron: "M9 6l6 6-6 6",
  star: "M12 4l2.4 5 5.6.8-4 3.9.9 5.5-4.9-2.6-4.9 2.6.9-5.5-4-3.9 5.6-.8z",
};

const SVG = "http://www.w3.org/2000/svg";

export function icon(name) {
  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  svg.setAttribute("class", "db-icon");
  const path = document.createElementNS(SVG, "path");
  path.setAttribute("d", ICON_PATHS[name] || ICON_PATHS.paragraph);
  svg.append(path);
  return svg;
}

/* Teksty trafiają do DOM wyłącznie jako węzły tekstowe, więc treść dokumentu nigdy nie jest parsowana jako HTML. */
export function h(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  Object.entries(attributes || {}).forEach(([name, value]) => {
    if (value === undefined || value === null || value === false) return;
    if (name === "class") node.className = value;
    else if (["checked", "selected", "value", "disabled"].includes(name)) node[name] = value;
    else node.setAttribute(name, value === true ? "" : String(value));
  });
  node.append(...children.flat(3).filter((child) => child !== null && child !== undefined && child !== false));
  return node;
}

export function button(label, attributes = {}, iconName = "") {
  const { class: extra = "", ...rest } = attributes;
  const iconOnly = Boolean(iconName) && Boolean(rest["aria-label"]);
  return h(
    "button",
    {
      type: "button",
      class: `builder-button builder-button--secondary builder-button--compact${iconOnly ? " builder-button--icon" : ""} ${extra}`.trim(),
      title: rest["aria-label"],
      ...rest,
    },
    iconName ? icon(iconName) : null,
    iconOnly ? null : label,
  );
}

export const select = (attributes, options, current) =>
  h("select", attributes, options.map(([value, label]) => h("option", { value, selected: String(value) === String(current) }, label)));

/* Uzgadnia listę po stabilnych kluczach: niezmienione węzły zostają na miejscu razem z kursorem i przewinięciem. */
export function createKeyedList(container, { create, update }) {
  const records = new Map();
  return {
    records,
    render(items) {
      const keys = new Set(items.map((item) => item._key));
      records.forEach((record, key) => {
        if (keys.has(key)) return;
        record.node.remove();
        records.delete(key);
      });
      let cursor = container.firstElementChild;
      items.forEach((item, index) => {
        let record = records.get(item._key);
        if (!record) {
          record = { node: create(item, index), item: null };
          records.set(item._key, record);
        }
        update(record, item, index);
        record.item = item;
        if (record.node === cursor) cursor = cursor.nextElementSibling;
        else container.insertBefore(record.node, cursor);
      });
    },
  };
}

export function debounce(callback, delay) {
  let timer = null;
  const run = () => {
    window.clearTimeout(timer);
    timer = window.setTimeout(() => {
      timer = null;
      callback();
    }, delay);
  };
  run.cancel = () => {
    window.clearTimeout(timer);
    timer = null;
  };
  return run;
}

/* Łączy wiele zmian w jednej klatce w jedno odświeżenie. */
export function onNextFrame(callback) {
  let pending = false;
  return () => {
    if (pending) return;
    pending = true;
    window.requestAnimationFrame(() => {
      pending = false;
      callback();
    });
  };
}

export function parseJson(text, fallback) {
  try {
    return JSON.parse(text) ?? fallback;
  } catch (_error) {
    return fallback;
  }
}

/* localStorage bywa niedostępny (tryb prywatny, polityka przeglądarki); edytor działa wtedy bez preferencji. */
export const storage = {
  get(key) {
    try {
      return window.localStorage.getItem(key);
    } catch (_error) {
      return null;
    }
  },
  set(key, value) {
    try {
      window.localStorage.setItem(key, value);
    } catch (_error) {
      /* Brak preferencji nie blokuje edycji. */
    }
  },
  remove(key) {
    try {
      if (key) window.localStorage.removeItem(key);
    } catch (_error) {
      /* jw. */
    }
  },
};

export const plural = (count, one, few, many) => {
  if (count === 1) return one;
  const tens = count % 100;
  return count % 10 >= 2 && count % 10 <= 4 && (tens < 12 || tens > 14) ? few : many;
};

export const isMac = /Mac|iPhone|iPad/.test(navigator.platform || "");
