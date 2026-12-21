/* Ocena par kolorów, które renderer wiadomości naprawdę zestawia ze sobą. */
import { h } from "../document_builder/dom.js";
import { contrast, readableColor } from "./colors.js";

const NORMAL = 4.5;
const LARGE = 3;
const format = (ratio) => `${(Math.floor(ratio * 100) / 100).toFixed(2).replace(".", ",")}:1`;

/* `fix` wskazuje pole zmieniane przez propozycję, `also` inne tła, na których ten sam kolor też występuje. */
function contrastPairs(colors) {
  const { card_background: card, light_panel_background: panel, details_background: details } = colors;
  const heading = { text: colors.heading_color, on: card, fix: "heading_color" };
  const pairs = [
    // Tytuł ma co najmniej 22 px i pogrubienie, więc jest dużym tekstem; propozycja i tak pasuje do mniejszych nagłówków.
    { ...heading, id: "title", label: "Tytuł na tle karty", minimum: LARGE, target: NORMAL },
    { ...heading, id: "name", label: "Nazwa platformy na tle karty" },
    { id: "content", label: "Treść na tle bloku", text: colors.content_text_color, on: panel, also: [card], fix: "content_text_color" },
    { id: "card", label: "Dokumenty, działania i stopka na tle karty", text: colors.card_text_color, on: card, also: [panel], fix: "content_text_color" },
    { id: "link-panel", label: "Linki w treści", text: colors.link_color, on: panel, also: [card], fix: "link_color" },
    { id: "link-card", label: "Linki na tle karty", text: colors.link_color, on: card, also: [panel], fix: "link_color" },
    { id: "details", label: "Tekst w danych zgłoszenia", text: colors.details_text_color, on: details, fix: "details_text_color" },
    { id: "accent", label: "Wartości w danych zgłoszenia", text: colors.accent_color, on: details, fix: "accent_color" },
  ];
  if (colors.action_style === "button")
    pairs.push({ id: "button", label: "Napis na przycisku", text: colors.button_text_color, on: colors.button_background, fix: "button_text_color" });
  return pairs.map((pair) => {
    const minimum = pair.minimum || NORMAL;
    const ratio = contrast(pair.text, pair.on);
    const ok = ratio >= minimum;
    return { ...pair, minimum, ratio, ok, suggestion: ok ? null : readableColor(pair.text, [pair.on, ...(pair.also || [])], pair.target || minimum) };
  });
}

function correction(pair) {
  if (pair.ok) return null;
  if (!pair.suggestion) return h("small", {}, "Żaden kolor tekstu nie pasuje do obu teł naraz. Zmień tło karty lub bloku.");
  return h(
    "button",
    {
      type: "button",
      class: "mle-button mle-button--small",
      "data-fix": pair.fix,
      "data-color": pair.suggestion,
      "aria-label": `Zastosuj ${pair.suggestion}: ${pair.label}`,
    },
    h("i", { class: "mle-dot", style: `background:${pair.suggestion}`, "aria-hidden": "true" }),
    `Zastosuj ${pair.suggestion}`,
  );
}

export function createContrastPanel({ list, flag, effective, onApply }) {
  let signature = "";
  list.addEventListener("click", (event) => {
    const button = event.target.closest("[data-fix]");
    if (button) onApply(button.dataset.fix, button.dataset.color);
  });
  return {
    render(values) {
      const pairs = contrastPairs(effective(values));
      const next = JSON.stringify(pairs);
      if (next === signature) return;
      signature = next;
      const failing = pairs.filter((pair) => !pair.ok).length;
      flag.hidden = !failing;
      flag.textContent = `Kontrast do poprawy: ${failing}`;
      list.replaceChildren(
        ...pairs.map((pair) =>
          h(
            "li",
            { "data-pair": pair.id, "data-ok": String(pair.ok) },
            h("span", { class: "mle-contrast__sample", "aria-hidden": "true", style: `color:${pair.text};background:${pair.on}` }, "Aa"),
            h(
              "span",
              { class: "mle-contrast__text" },
              pair.label,
              h("small", {}, `${pair.ok ? "Kontrast prawidłowy" : "Kontrast niewystarczający"}: ${format(pair.ratio)}, minimum ${format(pair.minimum)}`),
            ),
            correction(pair),
          ),
        ),
      );
    },
  };
}
