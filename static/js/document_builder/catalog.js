/* Katalog bloków: polskie nazwy, ikony i wartości domyślne. Typy odpowiadają services/documents/document_builder_service.py. */
import { plainRun } from "./model.js";

export const BLOCK_TYPES = {
  heading: ["Nagłówek", "heading"],
  paragraph: ["Akapit", "paragraph"],
  statement: ["Oświadczenie", "statement"],
  agreement_section: ["Paragraf", "agreement_section"],
  ordered_list: ["Lista numerowana", "ordered_list"],
  bullet_list: ["Lista punktowana", "bullet_list"],
  table: ["Tabela", "table"],
  training_table: ["Tabela szkoleń", "table"],
  participant_data: ["Dane uczestnika", "user"],
  participant_address: ["Adres uczestnika", "user"],
  participant_contact: ["Dane kontaktowe", "user"],
  form_field: ["Pole formularza", "form_field"],
  criteria_table: ["Tabela kryteriów", "criteria"],
  signatures: ["Podpisy stron", "signature"],
  participant_signature: ["Podpis uczestnika", "signature"],
  dotted_fields: ["Linie kropkowane", "dotted"],
  project_info: ["Informacje o projekcie", "info"],
  page_break: ["Podział strony", "page_break"],
  divider: ["Linia pozioma", "divider"],
};

export const blockLabel = (block) =>
  block.type === "heading" ? `Nagłówek ${Number(block.level) || 2}` : BLOCK_TYPES[block.type]?.[0] || "Nieobsługiwany blok";
export const blockIcon = (block) => BLOCK_TYPES[block.type]?.[1] || "alert";

/* ---------- Listy ---------- */

export const LIST_MARKERS = [
  ["decimal-dot", "1."],
  ["decimal-paren", "1)"],
  ["decimal-compound", "1.1"],
  ["alpha-paren", "a)"],
  ["alpha-dot", "a."],
  ["lower-roman-dot", "i."],
  ["upper-roman-dot", "I."],
];

export const defaultListStyles = () => [
  { level: 0, marker: "decimal-dot", indent_mm: 0 },
  { level: 1, marker: "decimal-compound", indent_mm: 7 },
  { level: 2, marker: "alpha-paren", indent_mm: 14 },
  { level: 3, marker: "lower-roman-dot", indent_mm: 21 },
];

export function listStyles(value) {
  const source = Array.isArray(value) ? value : [];
  return defaultListStyles().map((fallback) => {
    const raw = source.find((item) => Number(item?.level) === fallback.level) || {};
    const indent = Number(raw.indent_mm);
    return {
      level: fallback.level,
      marker: LIST_MARKERS.some(([name]) => name === raw.marker) ? raw.marker : fallback.marker,
      indent_mm: raw.indent_mm !== undefined && Number.isFinite(indent) ? Math.max(0, Math.min(indent, 60)) : fallback.indent_mm,
    };
  });
}

const alpha = (value) => {
  let number = Math.max(1, value);
  let result = "";
  while (number) {
    number -= 1;
    result = String.fromCharCode(97 + (number % 26)) + result;
    number = Math.floor(number / 26);
  }
  return result;
};

const ROMAN = [[1000, "M"], [900, "CM"], [500, "D"], [400, "CD"], [100, "C"], [90, "XC"], [50, "L"], [40, "XL"], [10, "X"], [9, "IX"], [5, "V"], [4, "IV"], [1, "I"]];
const roman = (value) => {
  let number = Math.max(1, value);
  let result = "";
  ROMAN.forEach(([amount, symbol]) => {
    while (number >= amount) {
      result += symbol;
      number -= amount;
    }
  });
  return result;
};

export const itemLevel = (item) => Math.max(0, Math.min(Number.parseInt(item?.level, 10) || 0, 3));

/* Ta sama numeracja co _render_list() po stronie serwera. */
export function listMarkers(block) {
  if (block.type !== "ordered_list") return (block.items || []).map(() => "•");
  const counters = [0, 0, 0, 0];
  const styles = listStyles(block.list_styles);
  return (block.items || []).map((item) => {
    const level = itemLevel(item);
    counters[level] += 1;
    counters.fill(0, level + 1);
    const value = counters[level];
    return {
      "decimal-dot": `${value}.`,
      "decimal-paren": `${value})`,
      "decimal-compound": counters.slice(0, level + 1).join("."),
      "alpha-paren": `${alpha(value)})`,
      "alpha-dot": `${alpha(value)}.`,
      "lower-roman-dot": `${roman(value).toLowerCase()}.`,
      "upper-roman-dot": `${roman(value)}.`,
    }[styles[level].marker];
  });
}

/* ---------- Bloki z danymi ---------- */

export const FIELD_CHOICES = {
  participant_data: [
    ["participant_name", "Imię i nazwisko"],
    ["pesel", "PESEL"],
    ["participant_address", "Adres"],
    ["telefon", "Telefon"],
    ["email", "E-mail"],
    ["data_urodzenia", "Data urodzenia"],
  ],
  participant_contact: [["email", "E-mail"], ["telefon", "Telefon"]],
  project_info: [
    ["project_name", "Nazwa projektu"],
    ["project_number", "Numer projektu"],
    ["project_program", "Program"],
    ["project_action", "Działanie"],
    ["funding_source", "Źródło finansowania"],
    ["institution_name", "Instytucja"],
  ],
  training_table: [
    ["index", "Lp."],
    ["name", "Nazwa szkolenia"],
    ["price", "Cena"],
    ["date", "Termin"],
    ["location", "Lokalizacja"],
  ],
};

export const TRAINING_SCOPES = [
  ["selected_trainings", "Bieżące szkolenie"],
  ["all_selected_trainings", "Wszystkie wybrane"],
  ["locked_trainings", "Zablokowane"],
];

export const CONDITION_OPERATORS = [
  ["not_empty", "ma wartość"],
  ["empty", "jest puste"],
  ["equals", "równa się"],
  ["not_equals", "nie równa się"],
];

const textBlock = (type, text, alignment = "left", extra = {}) => ({
  type,
  ...extra,
  format: { alignment },
  content: text,
  runs: text ? [plainRun(text, { bold: type === "heading" })] : [],
});

export const paragraphOf = (runs = []) => ({ ...textBlock("paragraph", ""), content: runs.map((run) => run.text).join(""), runs });
export const listItem = (runs = [], level = 0) => ({ content: runs.map((run) => run.text).join(""), runs, level });

export function createBlock(type, { formFields = [], nextSection = 1 } = {}) {
  const factories = {
    heading: () => textBlock("heading", "Nowy nagłówek", "left", { level: 2 }),
    paragraph: () => textBlock("paragraph", "Nowy akapit"),
    statement: () => textBlock("statement", "Treść oświadczenia", "justify"),
    agreement_section: () => ({ type, number: `§ ${nextSection}.`, title: "Tytuł paragrafu" }),
    ordered_list: () => ({ type, items: [listItem([plainRun("Pierwszy punkt")])], list_styles: defaultListStyles() }),
    bullet_list: () => ({ type, items: [listItem([plainRun("Pierwszy punkt")])] }),
    table: () => ({ type, header: true, rows: [["Nagłówek 1", "Nagłówek 2"], ["Treść", "Treść"]] }),
    training_table: () => ({ type, scope: "selected_trainings", columns: ["index", "name", "price"], show_total: true }),
    participant_data: () => ({ type, fields: ["participant_name", "pesel", "participant_address", "telefon"] }),
    signatures: () => ({ type, left_label: "Beneficjent", right_label: "Uczestnik projektu" }),
    dotted_fields: () => ({ type, left_label: "miejscowość i data", right_label: "podpis" }),
    form_field: () => ({ type, field: formFields[0]?.name || "", label: formFields[0]?.label || "Pole formularza", display: "display" }),
    participant_address: () => ({ type }),
    participant_contact: () => ({ type, fields: ["email", "telefon"] }),
    participant_signature: () => ({ type, label: "Czytelny podpis uczestnika" }),
    criteria_table: () => ({ type, criteria: [], show_number: true, show_header: true }),
    project_info: () => ({ type, fields: ["project_name", "project_number", "project_program", "funding_source"], show_logo: false }),
    page_break: () => ({ type }),
    divider: () => ({ type }),
  };
  return factories[type]?.() || null;
}
