/*
 * Podpowiedzi w trakcie edycji. O dopuszczeniu dokumentu decyduje serwer (validate_document_builder_document);
 * te same warunki są tu sprawdzane wcześniej, żeby wskazać blok bez czekania na zapis.
 */
import { blockIsLossy, LIST_TYPES, readText, TEXT_TYPES, textPaths, tokenName, tokenRanges } from "./model.js";
import { BLOCK_TYPES } from "./catalog.js";
import { sectionNumbers } from "./operations.js";

export function createValidator({ allowedTypes, knownVariables, conditionVariables }) {
  const cache = new WeakMap();
  const known = (name) => knownVariables.has(name);

  function blockIssues(block) {
    const issues = [];
    const add = (severity, message, path = null) => issues.push({ severity, message, path });
    if (!allowedTypes.has(block.type)) {
      add("error", BLOCK_TYPES[block.type] ? `Blok „${BLOCK_TYPES[block.type][0]}” nie jest dostępny w tym rodzaju dokumentu.` : "Nieobsługiwany rodzaj bloku.");
      return issues;
    }
    textPaths(block).forEach((path) => {
      const text = readText(block, path);
      tokenRanges(text).forEach((token) => {
        const name = tokenName(token.text);
        if (name && !known(name)) add("error", `Nieznana zmienna: {{ ${name} }}`, path);
      });
      const outside = tokenRanges(text).reduceRight((rest, token) => rest.slice(0, token.start) + rest.slice(token.end), text);
      if (/\{\{|\{%|\{#|\}\}|%\}/.test(outside)) add("warning", "Niedokończony zapis zmiennej — sprawdź nawiasy klamrowe.", path);
      if (text.trim()) return;
      if (block.type === "heading" || block.type === "statement") add("error", `${BLOCK_TYPES[block.type][0]} nie ma treści.`, path);
      else if (block.type === "paragraph" || LIST_TYPES.includes(block.type)) add("info", "Pusty akapit lub punkt zostanie pominięty przy zapisie.", path);
      else if (block.type === "agreement_section") add("error", path === "number" ? "Podaj numer paragrafu." : "Podaj tytuł paragrafu.", path);
      else if (["signatures", "dotted_fields"].includes(block.type)) add("error", "Uzupełnij podpisy obu linii.", path);
    });
    if (["participant_data", "participant_contact", "project_info"].includes(block.type) && !block.fields?.length) add("error", "Wybierz co najmniej jedną daną do wyświetlenia.");
    if (block.type === "training_table" && !block.columns?.length) add("error", "Wybierz co najmniej jedną kolumnę tabeli szkoleń.");
    if (block.type === "criteria_table" && !block.criteria?.length) add("error", "Wybierz co najmniej jedno kryterium kwalifikacyjne.");
    if (block.type === "form_field" && !known(block.field)) add("error", "Wybierz aktywne pole formularza.");
    if (block.type === "table" && (!block.rows?.length || block.rows.some((row) => !Array.isArray(row) || !row.length))) add("error", "Tabela musi mieć co najmniej jeden niepusty wiersz.");
    if (block.condition) {
      const name = String(block.condition.variable || "");
      if (!name) add("error", "Warunek wymaga wskazania zmiennej.");
      else if (!known(name.split(".")[0])) add("error", `Warunek używa nieznanej zmiennej: ${name}`);
      else if (!conditionVariables.has(name)) add("info", `Warunek używa zmiennej spoza listy: ${name}`);
      if (["equals", "not_equals"].includes(block.condition.operator) && !String(block.condition.value ?? "").trim()) add("warning", "Warunek porównuje z pustą wartością.");
    }
    if (blockIsLossy(block)) add("info", "Blok ma formatowanie ze starszej wersji edytora i jest zablokowany do edycji.");
    return issues;
  }

  return function validate(entries) {
    const result = [];
    entries.forEach((entry) => {
      if (!cache.has(entry.data)) cache.set(entry.data, blockIssues(entry.data));
      cache.get(entry.data).forEach((issue) => result.push({ ...issue, key: entry._key }));
    });
    if (!entries.length) result.push({ severity: "error", message: "Dokument nie zawiera treści.", key: null });
    const numbers = sectionNumbers(entries);
    if (numbers.some((number, index) => number && number !== index + 1)) {
      const sections = entries.filter((entry) => entry.data.type === "agreement_section");
      const first = numbers.findIndex((number, index) => number && number !== index + 1);
      result.push({ severity: "info", message: "Paragrafy nie są numerowane kolejno od 1.", key: sections[first]._key, path: "number" });
    }
    const empty = entries.some((entry) => TEXT_TYPES.includes(entry.data.type));
    if (entries.length && !empty && entries.every((entry) => entry.data.type === "page_break")) result.push({ severity: "error", message: "Dokument zawiera wyłącznie podziały stron.", key: entries[0]._key });
    return result;
  };
}

/* Zamienia ścieżki błędów serwera na bloki wysłanej wersji dokumentu. */
export function serverIssues(payload, sentEntries) {
  const missing = (payload?.missing_variables || []).filter(Boolean);
  const errors = payload?.errors?.length
    ? payload.errors
    : missing.length
      ? missing.map((name) => ({ message: `Brak zmiennej {{ ${name} }}` }))
      : [{ message: payload?.error || "Nie udało się wykonać operacji." }];
  return errors.map((error) => {
    const match = /^blocks\.(\d+)(?:\.(.+))?$/.exec(error.path || "");
    return { severity: "error", message: error.message, key: match ? sentEntries[Number(match[1])]?._key || null : null, path: match?.[2] || null };
  });
}
