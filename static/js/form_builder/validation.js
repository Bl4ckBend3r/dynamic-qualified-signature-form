/*
 * Walidacja konfiguracji w edytorze.
 * Reguły "blocksSave" odpowiadają 1:1 regułom apply_builder_state (backend odrzuciłby zapis).
 * Pełną walidację publikacji wykonuje serwer wspólnym walidatorem (validate_admin_form_config)
 * – patrz requestServerValidation; frontend nie tworzy własnych, sprzecznych reguł publikacji.
 */
import { OPTION_TYPES, optionLabel, optionValue } from "./field-catalog.js";
import { conditionFieldNames, flatFields } from "./field-operations.js";

const NAME_PATTERN = /^[\p{L}\p{N}_]+$/u;
const HAS_ALNUM = /[\p{L}\p{N}]/u;

export function validateFields(fields, config) {
  const issues = [];
  const add = (level, key, message, extra = {}) => issues.push({ level, key, message, source: "editor", ...extra });
  const topNames = new Map();
  fields.forEach((field) => topNames.set(field.name, (topNames.get(field.name) || 0) + 1));
  const allNames = new Set(fields.map((field) => field.name));
  const allowedTypes = new Set(config.types);

  flatFields(fields).forEach(({ field, parentKey }) => {
    const key = field._key;
    const name = String(field.name || "").trim();
    if (!name || !NAME_PATTERN.test(name) || !HAS_ALNUM.test(name)) {
      add("error", key, "Nazwa techniczna może zawierać tylko litery, cyfry i podkreślenia.", { blocksSave: true });
    }
    if (!allowedTypes.has(field.type) || (parentKey && field.type === "repeatable_group")) {
      add("error", key, `Nieobsługiwany typ pola: ${field.type}.`, { blocksSave: true });
    }
    if (!parentKey && topNames.get(field.name) > 1) {
      add("error", key, `Nazwa techniczna „${field.name}” występuje więcej niż raz.`, { blocksSave: true });
    }
    if (field.type !== "static_text" && !String(field.label || "").trim()) {
      add("warning", key, "Pole nie ma etykiety – użytkownik zobaczy nazwę techniczną.");
    }
    if (field.type === "static_text" && !String(field.content_html || "").replace(/<[^>]+>/g, "").trim()) {
      add("warning", key, "Tekst informacyjny jest pusty.");
    }
    if (OPTION_TYPES.has(field.type)) {
      const options = field.options || [];
      if (!options.length) add("error", key, "Pole wyboru nie ma żadnej opcji odpowiedzi.");
      const seen = new Map();
      options.forEach((option) => {
        const value = optionValue(option);
        if (!value) add("warning", key, "Opcja bez wartości zostanie pominięta przy zapisie.");
        else seen.set(value, (seen.get(value) || 0) + 1);
        if (!optionLabel(option).trim()) add("warning", key, "Opcja bez etykiety.");
      });
      [...seen].filter(([, count]) => count > 1).forEach(([value]) => {
        add("error", key, `Wartość opcji „${value}” powtarza się.`);
      });
      if (field.type === "checkbox" && field.consent && options.length > 1) {
        add("warning", key, "Zgoda lub oświadczenie powinno mieć jedną opcję potwierdzenia.");
      }
      if (field.default && ["select", "radio"].includes(field.type) && !field.multiple) {
        if (!options.some((option) => optionValue(option) === field.default)) {
          add("warning", key, "Wartość domyślna nie odpowiada żadnej opcji.");
        }
      }
    }
    if (field.type === "repeatable_group") {
      const min = Number(field.min_items ?? 1);
      const max = Number(field.max_items ?? 20);
      if (!Number.isInteger(min) || !Number.isInteger(max) || min < 0 || max < min) {
        add("error", key, "Nieprawidłowy zakres liczby elementów grupy.", { blocksSave: true });
      }
      if (!(field.fields || []).length) add("warning", key, "Grupa powtarzalna nie zawiera pól.");
      const childNames = new Map();
      (field.fields || []).forEach((child) => childNames.set(child.name, (childNames.get(child.name) || 0) + 1));
      (field.fields || []).forEach((child) => {
        if (childNames.get(child.name) > 1) {
          add("error", child._key, `Nazwa „${child.name}” występuje w grupie więcej niż raz.`, { blocksSave: true });
        }
      });
    }
    if (field.type === "file" && !(field.allowed_extensions || []).length) {
      add("warning", key, "Nie wskazano dozwolonych formatów plików.");
    }
    if (!parentKey) {
      ["visible_if", "required_if"].forEach((kind) => {
        conditionFieldNames(field[kind]).forEach((reference) => {
          if (reference === field.name) add("error", key, "Warunek pola nie może odwoływać się do niego samego.");
          else if (!allNames.has(reference)) {
            add("error", key, `Warunek odwołuje się do nieistniejącego pola „${reference}”.`);
          }
        });
      });
      const availability = field.availability || [];
      if (config.workflowSteps.length && availability.length && !availability.some((entry) => entry.visible)) {
        add("warning", key, "Pole nie jest widoczne na żadnym etapie procesu.");
      }
      availability.forEach((entry) => {
        if (entry.required && (!entry.visible || !entry.editable)) {
          add("error", key, `Pole nie może być wymagane w etapie „${entry.step}”, jeśli nie jest widoczne i edytowalne.`, { blocksSave: true });
        }
      });
      if (field.type !== "static_text" && !field.consent && String(field.label || "").length > 220) {
        add("info", key, "Bardzo długa etykieta – rozważ krótszą etykietę i tekst pomocniczy.");
      }
    }
  });
  if (!fields.length) add("info", null, "Formularz nie ma jeszcze pól.");
  return issues;
}

export function summarizeIssues(issues) {
  return {
    errors: issues.filter((issue) => issue.level === "error").length,
    warnings: issues.filter((issue) => issue.level === "warning").length,
    infos: issues.filter((issue) => issue.level === "info").length,
    blocksSave: issues.some((issue) => issue.blocksSave),
  };
}

export function issuesByKey(issues) {
  const map = new Map();
  issues.forEach((issue) => {
    if (!issue.key) return;
    const current = map.get(issue.key);
    const rank = { error: 3, warning: 2, info: 1 };
    if (!current || rank[issue.level] > rank[current]) map.set(issue.key, issue.level);
  });
  return map;
}

/* Wynik serwera (wspólny walidator publikacji) przypisany do kluczy pól edytora. */
export function serverIssues(payload, fields) {
  const keyByName = new Map(fields.map((field) => [field.name, field._key]));
  const toIssue = (level, blocksSave) => (entry) => ({
    level,
    key: entry.field ? keyByName.get(entry.field) || null : null,
    message: entry.message,
    source: "server",
    blocksSave,
  });
  return [
    ...(payload.save_errors || []).map(toIssue("error", true)),
    ...(payload.publish_errors || []).map(toIssue("error", false)),
  ];
}
