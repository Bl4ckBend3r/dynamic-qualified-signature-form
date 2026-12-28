/*
 * Odstępy i układ w treści wiadomości: blok odstępu, sekcja, podział wiersza, interlinia
 * oraz panel „Element” z właściwościami zaznaczonego elementu.
 * Wszystko zapisujemy jako style w atrybucie z wartościami w pikselach: tylko takie przechodzą przez sanitizer
 * wiadomości i są stabilne w Outlooku, Gmailu i Apple Mail. Panel pokazuje tylko właściwości działające dla danego
 * elementu (np. bez marginesu wewnętrznego akapitu, którego Outlook nie respektuje).
 */
import { BORDER, dividerHtml } from "./blocks.js";
import { decorate, sectionHtml, spacerCell, spacerHeight, spacerHtml, topBlock } from "./visual.js";
import { el } from "./util.js";

const SIDES = [["top", "Góra"], ["right", "Prawo"], ["bottom", "Dół"], ["left", "Lewo"]];
const KIND_NAMES = {
  paragraph: "Akapit", heading: "Nagłówek", list: "Lista", quote: "Cytat", box: "Blok", button: "Przycisk", image: "Obraz",
  table: "Tabela", section: "Sekcja treści", spacer: "Odstęp", divider: "Separator",
};
const SECTIONS = {
  paragraph: ["typography", "align", "margin", "colors"],
  heading: ["typography", "align", "margin", "colors"],
  list: ["typography", "margin", "colors"],
  quote: ["typography", "align", "margin", "padding", "border", "colors"],
  box: ["typography", "align", "margin", "padding", "border", "colors"],
  button: ["typography", "align", "margin", "padding", "border", "colors"],
  image: ["align", "size", "margin", "border"],
  table: ["typography", "size", "margin", "padding", "border", "colors"],
  section: ["typography", "align", "size", "margin", "padding", "border", "colors"],
  spacer: ["size"],
  divider: ["margin", "border"],
};
/* Wartości po „Przywróć domyślne”: style z bloków edytora albo brak stylu (wtedy obowiązuje układ wiadomości). */
const DEFAULTS = {
  button: { outer: "margin:16px 0px;", inner: "display:inline-block;padding:12px 20px;border-radius:6px;font-weight:bold;text-decoration:none;color:#ffffff;" },
  section: { outer: "width:100%;border-collapse:collapse;margin:16px 0px;", inner: "padding:24px;background-color:#f2f6fb;" },
  image: { outer: "margin:16px 0px;" },
  divider: { inner: `border:0;border-top:1px solid ${BORDER};margin:16px 0px;` },
  table: { outer: "border-collapse:collapse;width:100%;margin:16px 0px;" },
};
const px = (value) => (value === "" || value === null || Number.isNaN(Number(value)) ? "" : `${Math.max(0, Math.round(Number(value)))}px`);
const num = (value) => (value ? String(parseFloat(value)) : "");
const toHex = (value) => {
  const match = /rgba?\((\d+),\s*(\d+),\s*(\d+)/.exec(value || "");
  if (match) return `#${match.slice(1, 4).map((part) => Number(part).toString(16).padStart(2, "0")).join("")}`;
  return /^#[0-9a-f]{6}$/i.test(value || "") ? value : "";
};

/* Element, którego dotyczą właściwości, i miejsca, w które trafiają poszczególne style. */
export function describeTarget(visual, start) {
  let node = start?.nodeType === Node.TEXT_NODE ? start.parentNode : start;
  while (node && node !== visual) {
    if (node.matches?.("a") && /inline-block/.test(node.getAttribute("style") || "")) {
      const wrap = node.parentNode !== visual && node.parentNode.matches("p") ? node.parentNode : node;
      return { kind: "button", node, outer: wrap, inner: node, text: node, align: wrap };
    }
    if (node.matches?.("img")) {
      const wrap = node.parentNode !== visual && node.parentNode.matches("p") ? node.parentNode : node;
      return { kind: "image", node, outer: wrap, inner: node, align: wrap };
    }
    if (spacerCell(node)) return { kind: "spacer", node, outer: node, cell: spacerCell(node) };
    if (node.matches?.("hr")) return { kind: "divider", node, outer: node, inner: node };
    if (node.matches?.("table[role='presentation']")) {
      const cell = node.querySelector("td");
      return { kind: "section", node, outer: node, inner: cell, text: cell, align: cell, size: node };
    }
    if (node.matches?.("table")) return { kind: "table", node, outer: node, inner: node, cells: [...node.querySelectorAll("td, th")], text: node, size: node };
    if (node.matches?.("ul, ol")) return { kind: "list", node, outer: node, text: node, inner: node };
    if (node.matches?.("h1, h2, h3, h4")) return { kind: "heading", node, outer: node, text: node, align: node, inner: node };
    if (node.matches?.("p")) return { kind: "paragraph", node, outer: node, text: node, align: node, inner: node };
    if (node.matches?.("blockquote")) return { kind: "quote", node, outer: node, text: node, align: node, inner: node };
    if (node.matches?.("div")) return { kind: "box", node, outer: node, text: node, align: node, inner: node };
    node = node.parentNode;
  }
  return null;
}

export function createSpacing({ root, visual, color, insertBlock, commit, getRange, setRange, restoreRange, openSide, notify }) {
  const toolbar = root.querySelector("[data-toolbar]");
  const panel = root.querySelector("[data-element-panel]");
  let target = null;
  const linked = { margin: true, padding: true };

  /* ---------- Enter tworzy akapit, Shift+Enter podział wiersza ---------- */
  try {
    document.execCommand("defaultParagraphSeparator", false, "p");
  } catch (_error) {
    // Przeglądarka bez tego polecenia i tak tworzy nowy blok.
  }

  function done(group) {
    commit(group);
    decorate(visual);
    render();
  }

  /* ---------- pasek „Odstępy i układ” ---------- */
  const lineHeight = toolbar.querySelector("[data-line-height]");
  lineHeight.addEventListener("change", () => {
    const chosen = lineHeight.value; // Odczyt karetki pokazuje na liście interlinię akapitu.
    catchUpWithCaret();
    const current = target?.text || target?.inner;
    if (!current) {
      notify("Ustaw kursor w akapicie, którego interlinię chcesz zmienić.");
      lineHeight.value = "";
      return;
    }
    lineHeight.value = chosen;
    if (chosen) current.style.lineHeight = chosen;
    else current.style.removeProperty("line-height");
    done("spacing-line-height");
  });

  const spacerMenu = toolbar.querySelector("[data-spacer-menu]");
  toolbar.querySelectorAll("[data-insert-spacer]").forEach((button) =>
    button.addEventListener("click", () => {
      spacerMenu.open = false;
      insertSpacer(button.dataset.insertSpacer);
    }),
  );
  toolbar.querySelector("[data-insert-spacer-custom]").addEventListener("click", () => {
    const value = Number(toolbar.querySelector("[data-spacer-custom]").value);
    if (!(value >= 4 && value <= 200)) {
      notify("Wysokość odstępu musi mieścić się między 4 a 200 px.");
      return;
    }
    spacerMenu.open = false;
    insertSpacer(value);
  });
  function insertSpacer(height) {
    insertBlock(spacerHtml(height));
    decorate(visual);
    notify(`Wstawiono odstęp ${height} px. Wysokość zmienisz w panelu „Element”.`);
  }
  toolbar.querySelector("[data-insert-paragraph]").addEventListener("click", () => {
    insertBlock("<p><br></p>");
    const last = getRange() && topBlock(visual, getRange().startContainer);
    if (last) {
      const range = document.createRange();
      range.setStart(last, 0);
      range.collapse(true);
      setRange(range);
      restoreRange();
    }
  });
  toolbar.querySelector("[data-insert-break]").addEventListener("click", () => {
    restoreRange();
    document.execCommand("insertLineBreak");
    commit("format");
  });
  toolbar.querySelector("[data-insert-divider]").addEventListener("click", () => insertBlock(dividerHtml()));
  toolbar.querySelector("[data-insert-section]").addEventListener("click", () => insertBlock(sectionHtml()));
  toolbar.querySelector("[data-open-properties]").addEventListener("click", () => {
    openSide("element");
  });

  /* ---------- zaznaczony element ---------- */
  function select(next) {
    if (target?.node === next?.node) {
      if (!next) render();
      return;
    }
    target?.node.removeAttribute("data-mte-target");
    target = next;
    target?.node.setAttribute("data-mte-target", "");
    lineHeight.value = target?.text?.style.lineHeight || "";
    render();
  }
  // Tylko gdy kursor naprawdę jest w edytorze: praca w panelu „Element” nie może zmieniać zaznaczenia.
  let followed = null;
  function followCaret() {
    const selection = window.getSelection();
    if (!selection.rangeCount || !visual.contains(selection.anchorNode)) return;
    followed = selection.anchorNode;
    select(describeTarget(visual, followed));
  }
  document.addEventListener("selectionchange", () => {
    if (visual.contains(document.activeElement)) followCaret();
  });
  // selectionchange może przyjść dopiero po użyciu paska narzędzi: karetkę odczytujemy też przy wyjściu z edytora
  // i przed zmianą. Bez zmiany karetki zostaje element wybrany kliknięciem (odstęp, obraz, separator).
  function catchUpWithCaret() {
    if (window.getSelection().anchorNode !== followed) followCaret();
  }
  visual.addEventListener("focusout", catchUpWithCaret);
  // Odstęp, obraz i separator nie przyjmują kursora: zaznaczamy je kliknięciem.
  visual.addEventListener("mousedown", (event) => {
    const hit = event.target.closest("[data-mte-spacer], img, hr");
    if (hit && visual.contains(hit)) select(describeTarget(visual, hit));
  });
  /* Po cofnięciu lub zmianie w HTML treść jest renderowana na nowo: zaznaczenie znika. */
  const observer = new MutationObserver(() => {
    if (target && !visual.contains(target.node)) {
      target = null;
      render();
    }
  });
  observer.observe(visual, { childList: true, subtree: true });

  /* ---------- panel „Element” ---------- */
  const field = (label, input) => el("label", { class: "mte-prop" }, el("span", {}, label), input);
  const numberInput = (value, onInput, { min = 0, max = 200, step = 4, unit = "px", name }) =>
    el("span", { class: "mte-prop__number" },
      el("input", { type: "number", min, max, step, value, inputmode: "numeric", "aria-label": name, on: { input: (event) => onInput(event.target.value) } }),
      el("span", { "aria-hidden": "true" }, unit));
  const select_ = (value, options, onChange, name) =>
    el("select", { "aria-label": name, on: { change: (event) => onChange(event.target.value) } },
      ...options.map(([optionValue, label]) => {
        const option = el("option", { value: optionValue }, label);
        option.selected = String(optionValue) === String(value);
        return option;
      }));
  const colorInput = (value, onChange, name) =>
    el("span", { class: "mte-prop__color" },
      el("input", { type: "color", value: value || "#ffffff", "aria-label": name, on: { input: (event) => onChange(event.target.value) } }),
      el("button", { type: "button", class: "mle-button", "aria-label": `${name}: domyślny`, on: { click: () => onChange("") } }, "Domyślny"));

  const set = (nodes, prop, value, group) => {
    [nodes].flat().filter(Boolean).forEach((node) => {
      if (value === "" || value === null) node.style.removeProperty(prop);
      else node.style.setProperty(prop, value);
    });
    commit(group);
    decorate(visual);
  };

  function boxSection(kind, title, nodes) {
    const first = [nodes].flat()[0];
    const inputs = [];
    const apply = (side, value) => {
      const sides = linked[kind] ? SIDES.map(([name]) => name) : [side];
      sides.forEach((name) => {
        [nodes].flat().forEach((node) => {
          if (value === "") node.style.removeProperty(`${kind}-${name}`);
          else node.style.setProperty(`${kind}-${name}`, px(value));
        });
      });
      if (linked[kind]) inputs.forEach((input) => { if (input.value !== value) input.value = value; });
      commit(`spacing-${kind}`);
    };
    const grid = el("div", { class: "mte-prop__sides" },
      ...SIDES.map(([side, label]) => {
        const wrap = numberInput(num(first.style.getPropertyValue(`${kind}-${side}`)), (value) => apply(side, value), { name: `${title}: ${label}`, max: 120 });
        inputs.push(wrap.querySelector("input"));
        return field(label, wrap);
      }));
    const link = el("button", {
      type: "button", class: "mle-button mte-prop__link", "aria-pressed": String(linked[kind]),
      title: "Ta sama wartość dla wszystkich stron",
      on: { click: () => { linked[kind] = !linked[kind]; link.setAttribute("aria-pressed", String(linked[kind])); } },
    }, "Połącz wartości");
    return el("fieldset", { class: "mte-prop-group" }, el("legend", {}, title), link, grid);
  }

  function render() {
    if (!panel) return;
    if (!target) {
      panel.replaceChildren(
        el("p", { class: "mle-help" }, "Kliknij w edytorze wizualnym akapit, przycisk, obraz, tabelę, sekcję lub odstęp, aby zmienić jego odstępy, rozmiar, obramowanie i kolory."),
      );
      return;
    }
    const sections = SECTIONS[target.kind];
    const parts = [el("p", { class: "mte-prop__name" }, el("strong", {}, KIND_NAMES[target.kind]))];
    if (sections.includes("typography")) {
      const text = target.text;
      const rows = [
        field("Rozmiar tekstu", select_(num(text.style.fontSize), [["", "Domyślny"], ...[12, 14, 16, 18, 20, 24, 28, 32].map((v) => [v, `${v} px`])],
          (value) => set(text, "font-size", px(value), "spacing-font"), "Rozmiar tekstu")),
      ];
      if (target.kind !== "button" && target.kind !== "table") {
        rows.push(field("Interlinia", select_(text.style.lineHeight, [["", "Domyślna"], ["1.2", "1,2"], ["1.4", "1,4"], ["1.6", "1,6"], ["1.8", "1,8"], ["2", "2,0"]],
          (value) => { set(text, "line-height", value, "spacing-line-height"); lineHeight.value = value; }, "Interlinia")));
      }
      if (target.kind === "paragraph") {
        rows.push(field("Wcięcie akapitu", numberInput(num(text.style.textIndent), (value) => set(text, "text-indent", px(value), "spacing-indent"), { name: "Wcięcie akapitu", max: 80 })));
      }
      if (target.kind === "list") {
        const items = [...target.node.querySelectorAll(":scope > li")];
        rows.push(field("Odstęp między punktami", numberInput(num(items[0]?.style.marginBottom), (value) => set(items, "margin-bottom", px(value), "spacing-list"), { name: "Odstęp między punktami listy", max: 48 })));
      }
      parts.push(el("fieldset", { class: "mte-prop-group" }, el("legend", {}, "Typografia"), ...rows));
    }
    if (sections.includes("align")) {
      const node = target.align;
      parts.push(el("fieldset", { class: "mte-prop-group" }, el("legend", {}, "Wyrównanie"),
        field("Wyrównanie", select_(node.style.textAlign, [["", "Domyślne"], ["left", "Do lewej"], ["center", "Do środka"], ["right", "Do prawej"]], (value) => {
          if (target.kind === "image") target.inner.style.margin = { left: "0px auto 0px 0px", center: "0px auto", right: "0px 0px 0px auto" }[value] || "0px";
          set(node, "text-align", value, "spacing-align");
        }, "Wyrównanie"))));
    }
    if (sections.includes("size")) {
      let row;
      if (target.kind === "spacer") {
        const height = spacerHeight(target.node);
        const apply = (value) => {
          const next = Math.round(Math.min(200, Math.max(4, Number(value) || 4)));
          target.cell.style.height = `${next}px`;
          target.cell.style.lineHeight = `${next}px`;
          commit("spacing-spacer");
          decorate(visual);
        };
        row = [
          field("Wysokość", select_([8, 16, 24, 32, 48, 64].includes(height) ? height : "", [["", "Własna"], ...[8, 16, 24, 32, 48, 64].map((v) => [v, `${v} px`])],
            (value) => { if (value) { apply(value); render(); } }, "Wysokość odstępu – gotowe wartości")),
          field("Własna wysokość", numberInput(height, apply, { name: "Wysokość odstępu w pikselach", min: 4, max: 200 })),
        ];
      } else if (target.kind === "image") {
        row = [field("Szerokość", numberInput(parseInt(target.node.getAttribute("width"), 10) || "", (value) => {
          if (!value) return;
          target.node.setAttribute("width", String(Math.round(value)));
          set(target.node, "width", px(value), "spacing-size");
        }, { name: "Szerokość obrazu w pikselach", min: 16, max: 600, step: 8 }))];
      } else {
        const node = target.size;
        row = [field("Szerokość", numberInput(parseInt(node.style.width, 10) || 100, (value) => {
          const percent = Math.min(100, Math.max(10, Number(value) || 100));
          node.setAttribute("width", `${percent}%`);
          set(node, "width", `${percent}%`, "spacing-size");
        }, { name: "Szerokość w procentach", min: 10, max: 100, step: 5, unit: "%" }))];
      }
      parts.push(el("fieldset", { class: "mte-prop-group" }, el("legend", {}, "Rozmiar"), ...row));
    }
    if (sections.includes("margin")) parts.push(boxSection("margin", "Odstępy zewnętrzne", target.outer));
    if (sections.includes("padding")) parts.push(boxSection("padding", "Odstępy wewnętrzne", target.cells || target.inner));
    if (sections.includes("border")) {
      const nodes = target.cells || target.inner;
      const first = [nodes].flat()[0];
      const prop = target.kind === "divider" ? "border-top" : "border";
      const width = num(first.style.getPropertyValue(`${prop}-width`) || first.style.borderTopWidth);
      const color = toHex(first.style.getPropertyValue(`${prop}-color`) || first.style.borderTopColor) || BORDER;
      const write = (nextWidth, nextColor) => {
        if (!Number(nextWidth)) set(nodes, prop, target.kind === "divider" ? "0px" : "", "spacing-border");
        else set(nodes, prop, `${px(nextWidth)} solid ${nextColor}`, "spacing-border");
      };
      let currentWidth = width;
      let currentColor = color;
      const rows = [
        field("Grubość", numberInput(width, (value) => { currentWidth = value; write(currentWidth, currentColor); }, { name: "Grubość obramowania", max: 8, step: 1 })),
        field("Kolor obramowania", el("input", { type: "color", value: color, "aria-label": "Kolor obramowania", on: { input: (event) => { currentColor = event.target.value; write(currentWidth || 1, currentColor); } } })),
      ];
      if (target.kind !== "divider") {
        rows.push(field("Zaokrąglenie", numberInput(num(first.style.borderTopLeftRadius), (value) => set(nodes, "border-radius", px(value), "spacing-radius"), { name: "Zaokrąglenie narożników", max: 32, step: 2 })));
      }
      parts.push(el("fieldset", { class: "mte-prop-group" }, el("legend", {}, "Obramowanie"), ...rows));
    }
    if (sections.includes("colors")) {
      const textNode = target.text || target.inner;
      const backNode = target.kind === "table" ? target.node : target.inner;
      parts.push(el("fieldset", { class: "mte-prop-group" }, el("legend", {}, "Kolorystyka"),
        field("Kolor tekstu", colorInput(toHex(textNode.style.color), (value) => set(textNode, "color", value, "spacing-color"), "Kolor tekstu elementu")),
        field("Tło", colorInput(toHex(backNode.style.backgroundColor || backNode.style.background), (value) => {
          backNode.style.removeProperty("background");
          set(backNode, "background-color", value, "spacing-color");
        }, "Kolor tła elementu"))));
    }
    // Element zagnieżdżony (np. akapit w sekcji lub komórce tabeli): przejście do elementu nadrzędnego.
    const parent = target.outer.parentNode && target.outer.parentNode !== visual ? describeTarget(visual, target.outer.parentNode) : null;
    if (parent) {
      parts.push(el("button", { type: "button", class: "mle-button", "data-select-parent": "", on: { click: () => select(parent) } },
        `Zaznacz element nadrzędny: ${KIND_NAMES[parent.kind]}`));
    }
    parts.push(blockActions());
    parts.push(el("button", { type: "button", class: "mle-button", "data-reset-element": "", on: { click: reset } }, "Przywróć domyślne"));
    panel.replaceChildren(...parts);
  }

  /* Kolejność, powielanie i usuwanie bloku najwyższego poziomu, w którym jest zaznaczony element. */
  function blockActions() {
    const block = topBlock(visual, target.node) || target.node;
    const action = (label, handler, disabled) => el("button", { type: "button", class: "mle-button", disabled, on: { click: handler } }, label);
    return el("div", { class: "mte-prop__actions", role: "group", "aria-label": "Blok" },
      action("W górę", () => { block.previousElementSibling?.before(block); done("move"); }, !block.previousElementSibling),
      action("W dół", () => { block.nextElementSibling?.after(block); done("move"); }, !block.nextElementSibling),
      action("Powiel", () => {
        const copy = block.cloneNode(true);
        copy.removeAttribute("data-mte-target");
        copy.querySelectorAll("[data-mte-target]").forEach((node) => node.removeAttribute("data-mte-target"));
        block.after(copy);
        done("duplicate");
      }),
      action("Usuń", () => {
        block.remove();
        target = null;
        done("remove");
        notify("Usunięto blok. Możesz to cofnąć (Ctrl+Z).");
      }));
  }

  function reset() {
    const defaults = DEFAULTS[target.kind] || {};
    const managed = ["margin", "padding", "line-height", "font-size", "text-indent", "border", "border-radius", "color", "background", "background-color", "text-align", "width"];
    if (target.kind === "spacer") {
      target.cell.style.height = "24px";
      target.cell.style.lineHeight = "24px";
    } else {
      const backgroundOf = target.inner?.style.background;
      [target.outer, target.inner, target.text, target.align, ...(target.cells || [])].filter(Boolean).forEach((node) => managed.forEach((prop) => node.style.removeProperty(prop)));
      if (defaults.outer) target.outer.setAttribute("style", `${target.outer.getAttribute("style") || ""};${defaults.outer}`.replace(/^;+/, ""));
      if (defaults.inner) target.inner.setAttribute("style", `${target.inner.getAttribute("style") || ""};${defaults.inner}`.replace(/^;+/, ""));
      // Przycisk zachowuje kolor tła z układu wiadomości.
      if (target.kind === "button" && backgroundOf) target.inner.style.background = backgroundOf;
      if (target.kind === "button" && !target.inner.style.background) target.inner.style.backgroundColor = color;
      if (target.kind === "list") target.node.querySelectorAll(":scope > li").forEach((item) => item.style.removeProperty("margin-bottom"));
      if (target.kind === "image") target.inner.style.margin = "0px";
    }
    done("spacing-reset");
    notify("Przywrócono domyślne odstępy i wygląd elementu.");
  }

  /* Wąski edytor: rzadziej używane grupy narzędzi chowają się za „Więcej narzędzi” (CSS @container). */
  const more = toolbar.querySelector("[data-toolbar-more]");
  more.addEventListener("click", () => {
    const open = toolbar.dataset.expanded !== "true";
    toolbar.dataset.expanded = String(open);
    more.setAttribute("aria-expanded", String(open));
    more.textContent = open ? "Mniej narzędzi" : "Więcej narzędzi";
  });

  render();
  decorate(visual);
  return { decorate: () => decorate(visual) };
}
