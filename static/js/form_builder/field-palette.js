import { FIELD_CATEGORIES, FIELD_TYPE_META, icon } from "./field-catalog.js";

const normalize = (value) =>
  String(value || "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase();

export function initializeFieldPalette(palette, { addField, types = null }) {
  if (!palette) return;
  const list = palette.querySelector("[data-field-palette-list]");
  const search = palette.querySelector("[data-palette-search]");
  const empty = palette.querySelector("[data-palette-empty]");

  if (list && types) {
    list.replaceChildren();
    FIELD_CATEGORIES.forEach((category) => {
      const categoryTypes = types.filter((type) => (FIELD_TYPE_META[type]?.category || "special") === category.id);
      if (!categoryTypes.length) return;
      const section = document.createElement("section");
      section.className = "fb-palette__group";
      section.dataset.paletteGroup = category.id;
      const heading = document.createElement("h3");
      heading.className = "fb-palette__group-title";
      heading.id = `fb-palette-${category.id}`;
      heading.textContent = category.label;
      const items = document.createElement("ul");
      items.className = "fb-palette__items";
      items.setAttribute("aria-labelledby", heading.id);
      categoryTypes.forEach((type) => {
        const meta = FIELD_TYPE_META[type] || { label: type, description: "" };
        const item = document.createElement("li");
        const button = document.createElement("button");
        button.type = "button";
        button.className = "fb-palette__item";
        button.draggable = true;
        button.dataset.addField = type;
        button.dataset.search = normalize(`${meta.label} ${meta.description} ${type}`);
        const descriptionId = `fb-palette-desc-${type}`;
        button.setAttribute("aria-describedby", descriptionId);
        const text = document.createElement("span");
        text.className = "fb-palette__text";
        const name = document.createElement("span");
        name.className = "fb-palette__name";
        name.textContent = meta.label;
        const description = document.createElement("span");
        description.className = "fb-palette__description";
        description.id = descriptionId;
        description.textContent = meta.description;
        text.append(name, description);
        button.append(icon(type, "fb-icon fb-palette__icon"), text);
        item.append(button);
        items.append(item);
      });
      section.append(heading, items);
      list.append(section);
    });
  }

  search?.addEventListener("input", () => {
    const query = normalize(search.value.trim());
    let visible = 0;
    palette.querySelectorAll("[data-add-field]").forEach((button) => {
      const match = !query || button.dataset.search?.includes(query);
      button.closest("li").hidden = !match;
      if (match) visible += 1;
    });
    palette.querySelectorAll("[data-palette-group]").forEach((group) => {
      group.hidden = !group.querySelector("li:not([hidden])");
    });
    if (empty) empty.hidden = visible > 0;
  });

  palette.addEventListener("click", (event) => {
    const button = event.target.closest("[data-add-field]");
    if (button) addField(button.dataset.addField);
  });
  palette.addEventListener("dragstart", (event) => {
    const button = event.target.closest("[data-add-field]");
    if (!button) return;
    event.dataTransfer.effectAllowed = "copy";
    event.dataTransfer.setData("text/plain", `new:${button.dataset.addField}`);
  });
}
