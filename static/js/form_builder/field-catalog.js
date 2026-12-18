/*
 * Katalog typów pól obsługiwanych przez backend (routes/admin/forms.py: FIELD_TYPES).
 * Biblioteka komponentów pokazuje wyłącznie typy przekazane z serwera,
 * więc nie powstają atrapy niewspieranych komponentów.
 */

const ICONS = {
  text: "M4 6h16M4 12h10M4 18h7",
  textarea: "M4 5h16v14H4zM7 9h10M7 13h10M7 16h6",
  number: "M9 4 7 20M17 4l-2 16M4 9h16M3 15h16",
  date: "M5 5h14v15H5zM5 9h14M9 3v4M15 3v4",
  time: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM12 7v5l3 2",
  email: "M3 6h18v12H3zM3 7l9 6 9-6",
  tel: "M6 3h4l2 5-3 2a11 11 0 0 0 5 5l2-3 5 2v4a2 2 0 0 1-2 2A17 17 0 0 1 4 5a2 2 0 0 1 2-2z",
  select: "M4 6h16v12H4zM14 11l2 2 2-2",
  radio: "M12 4a8 8 0 1 0 0 16 8 8 0 0 0 0-16zM12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6z",
  checkbox: "M4 4h16v16H4zM8 12l3 3 5-6",
  pesel: "M3 6h18v12H3zM7 10h4M7 14h6M15 10h2",
  file: "M6 3h8l4 4v14H6zM14 3v4h4",
  repeatable_group: "M4 4h12v6H4zM8 14h12v6H8zM6 10v4h2",
  static_text: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM12 8v.5M12 11v5",
  section: "M4 5h16M4 10h16M4 15h10M4 20h6",
  grip: "M9 6h.01M15 6h.01M9 12h.01M15 12h.01M9 18h.01M15 18h.01",
  plus: "M12 5v14M5 12h14",
  copy: "M8 8h12v12H8zM4 16V4h12",
  up: "M12 19V5M6 11l6-6 6 6",
  down: "M12 5v14M6 13l6 6 6-6",
  trash: "M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13",
  edit: "M4 20h4L19 9l-4-4L4 16zM14 6l4 4",
  undo: "M9 14 4 9l5-5M4 9h10a6 6 0 0 1 0 12h-3",
  redo: "M15 14l5-5-5-5M20 9H10a6 6 0 0 0 0 12h3",
  check: "M5 12l5 5 9-10",
  alert: "M12 3 2 20h20zM12 9v5M12 17v.5",
  eye: "M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12zM12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6z",
  desktop: "M3 4h18v12H3zM8 20h8M12 16v4",
  tablet: "M6 3h12v18H6zM11 18h2",
  phone: "M8 2h8v20H8zM11 19h2",
  search: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM20 20l-4-4",
  chevron: "M9 6l6 6-6 6",
  close: "M6 6l12 12M18 6 6 18",
  panel: "M4 4h16v16H4zM9 4v16",
  expand: "M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5",
  condition: "M6 4v6a4 4 0 0 0 4 4h8M14 10l4 4-4 4",
  lock: "M6 11h12v9H6zM9 11V7a3 3 0 0 1 6 0v4",
  back: "M15 6l-6 6 6 6",
  publish: "M12 16V4M7 9l5-5 5 5M4 20h16",
  save: "M5 4h11l3 3v13H5zM8 4v5h7M8 20v-6h8v6",
};

export function icon(name, className = "fb-icon") {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  svg.setAttribute("class", className);
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", ICONS[name] || ICONS.text);
  svg.append(path);
  return svg;
}

export const FIELD_TYPE_META = {
  text: { label: "Tekst", description: "Krótka odpowiedź w jednym wierszu.", category: "basic", defaultLabel: "Tekst" },
  textarea: { label: "Dłuższy tekst", description: "Odpowiedź w kilku wierszach.", category: "basic", defaultLabel: "Dłuższy tekst" },
  number: { label: "Liczba", description: "Wartość liczbowa.", category: "basic", defaultLabel: "Liczba" },
  date: { label: "Data", description: "Wybór daty z kalendarza.", category: "basic", defaultLabel: "Data" },
  time: { label: "Godzina", description: "Wybór godziny.", category: "basic", defaultLabel: "Godzina" },
  email: { label: "E-mail", description: "Adres e-mail ze sprawdzeniem formatu.", category: "basic", defaultLabel: "Adres e-mail" },
  tel: { label: "Telefon", description: "Numer telefonu ze sprawdzeniem formatu.", category: "basic", defaultLabel: "Telefon" },
  select: { label: "Lista rozwijana", description: "Wybór jednej lub wielu opcji z listy.", category: "choice", defaultLabel: "Wybierz opcję" },
  radio: { label: "Jednokrotny wybór", description: "Przyciski opcji – dokładnie jedna odpowiedź.", category: "choice", defaultLabel: "Jednokrotny wybór" },
  checkbox: { label: "Pole wyboru / zgoda", description: "Jedno pole wyboru, wielokrotny wybór lub oświadczenie.", category: "choice", defaultLabel: "Pole wyboru" },
  pesel: { label: "PESEL", description: "Numer PESEL z kontrolą sumy.", category: "special", defaultLabel: "PESEL" },
  file: { label: "Załącznik", description: "Przesłanie pliku z limitem formatów.", category: "special", defaultLabel: "Załącz plik" },
  static_text: { label: "Tekst informacyjny", description: "Instrukcja, klauzula lub opis bez odpowiedzi.", category: "structure", defaultLabel: "Tekst informacyjny" },
  repeatable_group: { label: "Grupa powtarzalna", description: "Zestaw pól, który użytkownik może powielać.", category: "structure", defaultLabel: "Grupa powtarzalna" },
};

export const FIELD_CATEGORIES = [
  { id: "basic", label: "Pola podstawowe" },
  { id: "choice", label: "Pola wyboru" },
  { id: "special", label: "Dane specjalistyczne" },
  { id: "structure", label: "Struktura formularza" },
];

export const OPTION_TYPES = new Set(["select", "radio", "checkbox"]);
export const PLACEHOLDER_TYPES = new Set(["text", "textarea", "email", "tel", "number", "pesel"]);
export const DEFAULT_VALUE_TYPES = new Set(["text", "textarea", "email", "tel", "number", "date", "time", "pesel", "select", "radio"]);
export const INPUT_TYPES = new Set(["text", "textarea", "email", "tel", "number", "date", "time", "pesel", "select", "radio", "checkbox", "file"]);

export const WIDTH_OPTIONS = [
  { key: "quarter", span: 3, label: "25%", name: "Ćwierć wiersza" },
  { key: "third", span: 4, label: "33%", name: "Jedna trzecia" },
  { key: "half", span: 6, label: "50%", name: "Połowa wiersza" },
  { key: "two-thirds", span: 8, label: "66%", name: "Dwie trzecie" },
  { key: "three-quarters", span: 9, label: "75%", name: "Trzy czwarte" },
  { key: "full", span: 12, label: "100%", name: "Cały wiersz" },
];

export function typeLabel(type) {
  return FIELD_TYPE_META[type]?.label || type;
}

export function optionValue(option) {
  if (option && typeof option === "object") return String(option.value ?? option.id ?? "");
  return String(option ?? "").split("|")[0].trim();
}

export function optionLabel(option) {
  if (option && typeof option === "object") return String(option.label ?? option.value ?? "");
  const raw = String(option ?? "");
  return raw.split("|").slice(1).join("|").trim() || optionValue(option);
}

export function isMultiChoice(field) {
  return (
    (field?.type === "checkbox" && (field.options?.length > 1 || field.multiple === true) && field.consent !== true) ||
    (field?.type === "select" && field.multiple === true)
  );
}

export function fieldDisplayLabel(field) {
  if (!field) return "";
  if (field.type === "static_text") {
    const text = String(field.content_html || "").replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim();
    return text ? text.slice(0, 80) : field.label || "Tekst informacyjny";
  }
  return field.label || field.name || "Pole bez etykiety";
}
