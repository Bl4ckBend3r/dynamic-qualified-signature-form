/*
 * Wyszukiwanie i zamiana w tekście dokumentu. Nazwy zmiennych, identyfikatory i warunki są pomijane.
 * Trafienia podświetla CSS Custom Highlight API, więc DOM pól edycji i karetka pozostają bez zmian.
 */
import { blockIsLossy, marksAt, readRuns, readText, replaceRange, textPaths, tokenRanges, writeRuns } from "./model.js";
import { cleanTemplate } from "./clipboard.js";
import { updateBlock } from "./operations.js";
import { rangeFor } from "./text-dom.js";

const supportsHighlights = () => typeof Highlight === "function" && Boolean(CSS.highlights);

export function createFind({ root, store, commands, view, readonly, reveal, notify }) {
  const bar = root.querySelector("[data-builder-find]");
  const query = bar.querySelector("[data-builder-find-query]");
  const replacement = bar.querySelector("[data-builder-find-replacement]");
  const counter = bar.querySelector("[data-builder-find-count]");
  let matches = [];
  let current = -1;

  function collect() {
    const needle = query.value.toLocaleLowerCase("pl");
    if (!needle) return [];
    const result = [];
    store.entries.forEach((entry) =>
      textPaths(entry.data).forEach((path) => {
        const text = readText(entry.data, path);
        const haystack = text.toLocaleLowerCase("pl");
        const tokens = tokenRanges(text);
        for (let start = haystack.indexOf(needle); start >= 0; start = haystack.indexOf(needle, start + needle.length)) {
          const end = start + needle.length;
          if (!tokens.some((token) => start < token.end && end > token.start)) result.push({ key: entry._key, path, start, end });
        }
      }),
    );
    return result;
  }

  function paint() {
    if (!supportsHighlights()) return;
    const range = (match) => {
      const element = view.field(match.key, match.path);
      return element ? rangeFor(element, match.start, match.end) : null;
    };
    CSS.highlights.set("db-find", new Highlight(...matches.slice(0, 2000).map(range).filter(Boolean)));
    const active = matches[current] && range(matches[current]);
    if (active) CSS.highlights.set("db-find-current", new Highlight(active));
    else CSS.highlights.delete("db-find-current");
  }

  function update({ keep = null } = {}) {
    matches = collect();
    if (!matches.length) current = -1;
    else if (keep) current = Math.max(0, matches.findIndex((match) => store.entries.findIndex((entry) => entry._key === match.key) >= keep.index && (match.key !== keep.key || match.path !== keep.path || match.start >= keep.start)));
    else current = Math.max(0, Math.min(current, matches.length - 1));
    counter.textContent = query.value ? (matches.length ? `${current + 1} z ${matches.length}` : "Brak wyników") : "";
    bar.querySelectorAll("[data-builder-find-action]").forEach((button) => {
      button.disabled = !matches.length || (readonly && button.dataset.builderFindAction.startsWith("replace"));
    });
    paint();
  }

  function show(step) {
    if (!matches.length) return;
    current = (current + step + matches.length) % matches.length;
    update();
    reveal(matches[current].key, matches[current].path);
  }

  function replacementText() {
    const { text, removed } = cleanTemplate(replacement.value);
    if (removed || /\{[{%#]|[}%#]\}/.test(text)) {
      notify("Zamiennik nie może zawierać zapisu zmiennych ani instrukcji szablonu. Zmienne wstawiaj z biblioteki.", "error");
      return null;
    }
    return text;
  }

  const replaceIn = (entries, match, text) =>
    updateBlock(entries, match.key, (block) => {
      const runs = readRuns(block, match.path);
      return writeRuns(block, match.path, replaceRange(runs, match.start, match.end, [{ ...marksAt(runs, match.start + 1), text }]));
    });
  const editable = (match) => !blockIsLossy(commands.entry(match.key).data);

  function replaceOne() {
    const match = matches[current];
    const text = match && replacementText();
    if (text === null || !match) return;
    if (!editable(match)) {
      notify("Ten blok ma formatowanie ze starszej wersji. Uprość je przed zamianą tekstu.", "error");
      return;
    }
    const index = store.entries.findIndex((entry) => entry._key === match.key);
    commands.apply(replaceIn(store.entries, match, text), { label: "Zamiana tekstu", activeKey: match.key });
    update({ keep: { ...match, index, start: match.start + text.length } });
    if (matches.length) reveal(matches[current].key, matches[current].path);
  }

  function replaceAll() {
    const text = replacementText();
    if (text === null) return;
    const targets = matches.filter(editable);
    const skipped = matches.length - targets.length;
    // Od końca, żeby wcześniejsze pozycje w tym samym polu pozostały aktualne.
    const entries = targets.reduceRight((result, match) => replaceIn(result, match, text), store.entries);
    commands.apply(entries, { label: "Zamiana wszystkich" });
    update();
    notify(`Zamieniono: ${targets.length}.${skipped ? ` Pominięto ${skipped} w blokach ze starszym formatowaniem.` : ""}`);
  }

  function close() {
    if (bar.hidden) return;
    bar.hidden = true;
    matches = [];
    if (supportsHighlights()) ["db-find", "db-find-current"].forEach((name) => CSS.highlights.delete(name));
    if (store.selection) commands.refocus();
  }

  query.addEventListener("input", () => {
    current = 0;
    update();
    if (matches.length) reveal(matches[0].key, matches[0].path);
  });
  bar.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && event.target.matches("input")) {
      event.preventDefault();
      if (event.target === replacement) replaceOne();
      else show(event.shiftKey ? -1 : 1);
    } else if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      close();
    }
  });
  bar.addEventListener("click", (event) => {
    if (event.target.closest("[data-builder-find-close]")) close();
    const action = event.target.closest("[data-builder-find-action]")?.dataset.builderFindAction;
    if (action === "next") show(1);
    if (action === "previous") show(-1);
    if (action === "replace") replaceOne();
    if (action === "replace-all") replaceAll();
  });

  return {
    open() {
      bar.hidden = false;
      const selected = window.getSelection()?.toString() || "";
      if (selected && selected.length < 80 && !/[\n{}]/.test(selected) && store.selection) query.value = selected;
      update();
      query.focus();
      query.select();
    },
    refresh: () => !bar.hidden && update(),
  };
}
