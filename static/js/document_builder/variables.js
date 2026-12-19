/* Biblioteka zmiennych. W preferencjach zapisywane są wyłącznie nazwy zmiennych, bez wartości i treści dokumentu. */
import { button, icon, parseJson, storage } from "./dom.js";

const RECENT_LIMIT = 6;

export function createVariables({ root, variables, storageKey, insert, notify }) {
  const panel = root.querySelector("[data-agreement-builder-variable-panel]");
  const list = panel.querySelector(".agreement-builder__variable-list");
  const search = panel.querySelector("[data-builder-variable-search]");
  const empty = panel.querySelector("[data-builder-variable-empty]");
  const byName = new Map(variables.map((item) => [item.name, item]));
  const recentKey = `${storageKey}-recent-variables`;
  const favouriteKey = `${storageKey}-favourite-variables`;
  const load = (key) => {
    const value = parseJson(storage.get(key), []);
    return Array.isArray(value) ? value.filter((name) => byName.has(name)) : [];
  };
  let recent = load(recentKey);
  let favourites = load(favouriteKey);
  const cards = [...list.querySelectorAll("[data-builder-variable]")];
  const categories = [...list.querySelectorAll("[data-builder-variable-category]")];

  function chips(selector, names) {
    const wrapper = panel.querySelector(selector);
    wrapper.hidden = !names.length;
    wrapper.querySelector("[data-builder-variable-chips]").replaceChildren(
      ...names.map((name) => button(byName.get(name).label, { "data-builder-insert-variable": name, title: `Wstaw {{ ${name} }}` })),
    );
  }

  function render() {
    chips("[data-builder-recent-variables]", recent);
    chips("[data-builder-favourite-variables]", favourites);
    cards.forEach((card) => {
      const star = card.querySelector("[data-builder-favourite-variable]");
      const active = favourites.includes(card.dataset.builderVariable);
      star.setAttribute("aria-pressed", String(active));
    });
  }

  const textOf = (card) => card.dataset.builderVariableSearchText;
  search.addEventListener("input", () => {
    const words = search.value.trim().toLocaleLowerCase("pl").split(/\s+/).filter(Boolean);
    let visible = 0;
    cards.forEach((card) => {
      const hidden = !words.every((word) => textOf(card).includes(word));
      if (card.hidden !== hidden) card.hidden = hidden;
      if (!hidden) visible += 1;
    });
    categories.forEach((category) => {
      category.hidden = !category.querySelector("[data-builder-variable]:not([hidden])");
      if (words.length && !category.hidden) category.open = true;
    });
    empty.hidden = visible > 0;
  });

  async function copy(name) {
    try {
      await navigator.clipboard.writeText(`{{ ${name} }}`);
      notify(`Skopiowano {{ ${name} }}.`);
    } catch (_error) {
      notify("Przeglądarka nie pozwoliła skopiować nazwy zmiennej.", "error");
    }
  }

  function use(name) {
    if (!byName.has(name) || !insert(name)) return;
    recent = [name, ...recent.filter((item) => item !== name)].slice(0, RECENT_LIMIT);
    storage.set(recentKey, JSON.stringify(recent));
    render();
  }

  panel.addEventListener("click", (event) => {
    const insertButton = event.target.closest("[data-builder-insert-variable]");
    if (insertButton) use(insertButton.dataset.builderInsertVariable);
    const copyButton = event.target.closest("[data-builder-copy-variable]");
    if (copyButton) copy(copyButton.dataset.builderCopyVariable);
    const star = event.target.closest("[data-builder-favourite-variable]");
    if (!star) return;
    const name = star.dataset.builderFavouriteVariable;
    favourites = favourites.includes(name) ? favourites.filter((item) => item !== name) : [...favourites, name];
    storage.set(favouriteKey, JSON.stringify(favourites));
    render();
  });
  panel.addEventListener("dragstart", (event) => {
    const card = event.target.closest?.("[data-builder-variable]");
    if (!card) return;
    event.dataTransfer.setData("text/agreement-variable", card.dataset.builderVariable);
    event.dataTransfer.effectAllowed = "copy";
  });
  root.addEventListener("builder-insert-variable", (event) => use(event.detail));

  panel.querySelectorAll("[data-builder-favourite-variable]").forEach((star) => star.append(icon("star")));
  render();
  return {
    focus() {
      search.focus();
      search.select();
    },
  };
}
