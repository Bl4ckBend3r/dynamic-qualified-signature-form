/* Łączy prawdziwe pola formularza ze stanem edytora: tylko zmienione kontrolki są aktualizowane. */
import { normalizeHex } from "./colors.js";

const PREFIX = "layout_";

export function createFields({ form, spec, store, onInvalidChange }) {
  const keys = Object.keys(spec.defaults);
  const controls = Object.fromEntries(keys.map((key) => [key, form.elements[PREFIX + key]]));
  const byAttribute = (name) =>
    Object.fromEntries([...form.querySelectorAll(`[data-${name}]`)].map((node) => [node.getAttribute(`data-${name}`), node]));
  const pickers = byAttribute("picker");
  const ranges = byAttribute("range");
  const errorNodes = byAttribute("error-for");
  const conditional = [...form.querySelectorAll("[data-when]")];
  const colors = new Set([...spec.colors, ...spec.optional_colors]);
  const optional = new Set(spec.optional_colors);
  const invalid = new Map();
  let shown = null;

  const inputOf = (key) => (controls[key] instanceof RadioNodeList ? controls[key][0] : controls[key]);

  function setError(key, message) {
    if ((invalid.get(key) || "") === message) return;
    if (message) invalid.set(key, message);
    else invalid.delete(key);
    errorNodes[key].textContent = message;
    errorNodes[key].hidden = !message;
    if (message) inputOf(key).setAttribute("aria-invalid", "true");
    else inputOf(key).removeAttribute("aria-invalid");
    onInvalidChange();
  }

  /* Sprawdza surowy tekst pola; błędna wartość nie trafia do stanu, podglądu ani zapisu. */
  function parse(key, raw) {
    if (colors.has(key)) {
      if (optional.has(key) && !raw.trim()) return { value: "" };
      const value = normalizeHex(raw);
      return value ? { value } : { error: "Podaj kolor w zapisie HEX, np. #1d2e5b." };
    }
    if (spec.numbers[key]) {
      const [minimum, maximum] = spec.numbers[key];
      const number = /^\d{1,4}$/.test(raw.trim()) ? Number(raw) : NaN;
      return number >= minimum && number <= maximum
        ? { value: String(number) }
        : { error: `Podaj liczbę całkowitą od ${minimum} do ${maximum}.` };
    }
    if (spec.choices[key]) return spec.choices[key].includes(raw) ? { value: raw } : { error: "Wybierz jedną z dostępnych opcji." };
    if (raw.length > spec.name_limit) return { error: `Nazwa może mieć najwyżej ${spec.name_limit} znaków.` };
    return { value: raw };
  }

  function change(key, raw, group) {
    const { value, error } = parse(key, raw);
    setError(key, error || "");
    if (error) return;
    const patch = { [key]: value };
    // Samo wskazanie logo bez położenia niczego by nie pokazało.
    if (key === "logo_id" && value && store.values.logo_position === "none") patch.logo_position = "header";
    store.set(patch, group);
  }

  const keyOf = ({ dataset, name }) => dataset.picker || dataset.range || (name?.startsWith(PREFIX) ? name.slice(PREFIX.length) : "");

  form.addEventListener("input", ({ target }) => {
    const key = keyOf(target);
    if (key) change(key, target.value, target.type === "radio" ? "" : key);
  });
  form.addEventListener("change", ({ target }) => {
    const key = keyOf(target);
    if (!key) return;
    store.closeGroup();
    // Po wyjściu z pola poprawny skrót (np. bez „#”) zamienia się w pełny zapis.
    if (target === controls[key] && !invalid.has(key) && target.value !== store.values[key]) target.value = store.values[key];
  });

  /* Kolory, których naprawdę użyje renderer, gdy pole ma wartość „automatyczny”. */
  function effective(values) {
    return {
      ...values,
      heading_color: values.heading_color || values.primary_color,
      content_text_color: values.content_text_color || values.primary_color,
      details_background: values.details_background || values.primary_color,
      button_background: values.button_background || values.primary_color,
      link_color: values.link_color || "#0000ee",
      card_text_color: values.content_text_color || "#1d2e5b",
    };
  }

  function reset(key) {
    setError(key, "");
    controls[key].value = store.values[key];
  }

  function render(values) {
    const used = effective(values);
    keys.forEach((key) => {
      const control = controls[key];
      if (!shown || shown[key] !== values[key]) {
        setError(key, "");
        // Nie ruszamy pola, w którym ktoś pisze, dopóki oznacza tę samą wartość.
        const typing = control === document.activeElement && parse(key, control.value).value === values[key];
        if (!typing && control.value !== values[key]) control.value = values[key];
      }
      if (pickers[key] && pickers[key].value !== used[key]) pickers[key].value = used[key];
      if (ranges[key] && ranges[key].value !== values[key]) ranges[key].value = values[key];
    });
    const visible = {
      logo: values.logo_id !== "",
      "logo-visible": values.logo_id !== "" && values.logo_position !== "none",
      button: values.action_style === "button",
    };
    shown = values;
    conditional.forEach((node) => {
      node.hidden = !visible[node.dataset.when];
      // Ukryte pole nie może blokować zapisu błędem, którego nie widać.
      if (node.hidden) [...invalid.keys()].filter((key) => node.contains(inputOf(key))).forEach(reset);
    });
  }

  return {
    invalid,
    effective,
    parse,
    render,
    discardInvalid: () => [...invalid.keys()].forEach(reset),
    showErrors: (errors) => Object.entries(errors).forEach(([key, message]) => keys.includes(key) && setError(key, message)),
    focusFirstError() {
      const key = keys.find((item) => invalid.has(item));
      if (!key) return;
      const input = inputOf(key);
      input.closest(".mle-section").open = true;
      input.focus();
    },
  };
}
