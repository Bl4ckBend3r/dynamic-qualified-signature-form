import { sectionHtml, spacerHtml } from "./visual.js";
/*
 * Biblioteka bloków treści. Każdy blok to fragment HTML zgodny z sanitizerem wiadomości:
 * tylko style wstawiane w atrybut i elementy obsługiwane przez programy pocztowe.
 * Bloki dziedzinowe pojawiają się tylko wtedy, gdy dana wiadomość naprawdę ma potrzebne zmienne.
 */
export const BORDER = "#d0d7e2";
export const dividerHtml = () => `<hr style="border:0;border-top:1px solid ${BORDER};margin:16px 0;">`;
const cell = `padding:6px 8px;border:1px solid ${BORDER};text-align:left;vertical-align:top;`;

const has = (names, wanted) => wanted.every((name) => names.has(name));
const first = (names, options) => options.find((name) => names.has(name));
const quote = (value) => String(value).replace(/[\\']/g, (char) => `\\${char}`);
const escapeHtml = (value) =>
  String(value).replace(/[&<>"]/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[char]);

export function buttonHtml(href, label, color) {
  return (
    `<p style="margin:16px 0;"><a href="${escapeHtml(href)}" style="display:inline-block;padding:12px 20px;background:${color};` +
    `color:#ffffff;text-decoration:none;border-radius:6px;font-weight:bold;">${escapeHtml(label)}</a></p>`
  );
}

export function conditionHtml(variable, operator, value, text) {
  const test = {
    filled: variable,
    empty: `not ${variable}`,
    eq: `${variable} == '${quote(value)}'`,
    ne: `${variable} != '${quote(value)}'`,
  }[operator];
  const body = text
    .split(/\n+/)
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => `<p>${escapeHtml(line)}</p>`)
    .join("");
  return `{% if ${test} %}${body || "<p>Treść widoczna po spełnieniu warunku.</p>"}{% endif %}`;
}

export function imageHtml(url, alt, width, align) {
  const margin = { left: "0 auto 0 0", center: "0 auto", right: "0 0 0 auto" }[align] || "0";
  return (
    `<p style="text-align:${align};margin:16px 0;"><img src="${escapeHtml(url)}" alt="${escapeHtml(alt)}" width="${Number(width)}" ` +
    `style="display:block;max-width:100%;height:auto;width:${Number(width)}px;margin:${margin};"></p>`
  );
}

/* Zwraca bloki dostępne dla wiadomości: { id, label, html?, dialog? }. */
export function blockCatalog({ variables, color, logos }) {
  const names = new Set(variables.map((item) => item.name));
  const blocks = [
    { id: "heading", label: "Nagłówek", html: "<h2>Nagłówek</h2>" },
    { id: "text", label: "Tekst", html: "<p>Nowy akapit.</p>" },
    { id: "list", label: "Lista", html: "<ul><li>Pierwszy punkt</li><li>Drugi punkt</li></ul>" },
    { id: "button", label: "Przycisk", dialog: "button" },
    {
      id: "table",
      label: "Tabela",
      html:
        `<table style="border-collapse:collapse;width:100%;margin:16px 0;"><tbody>` +
        `<tr><th style="${cell}">Nazwa</th><td style="${cell}">Wartość</td></tr>` +
        `<tr><th style="${cell}">Nazwa</th><td style="${cell}">Wartość</td></tr></tbody></table>`,
    },
    { id: "divider", label: "Separator", html: dividerHtml() },
    { id: "spacer", label: "Odstęp (24 px)", html: spacerHtml(24) },
    { id: "section", label: "Sekcja treści", html: sectionHtml() },
    {
      id: "info",
      label: "Blok informacyjny",
      html: `<div style="margin:16px 0;padding:12px 16px;background:#f2f6fb;border-left:4px solid ${color};">Ważna informacja dla odbiorcy.</div>`,
    },
    {
      id: "warning",
      label: "Ostrzeżenie",
      html: '<div style="margin:16px 0;padding:12px 16px;background:#fff6e0;border-left:4px solid #b26a00;color:#3d2a00;"><strong>Uwaga:</strong> treść ostrzeżenia.</div>',
    },
  ];
  if (logos.length) blocks.push({ id: "image", label: "Obraz z biblioteki logo", dialog: "image" });
  if (has(names, ["submission_id", "form_name"])) {
    const date = first(names, ["submitted_at", "submission_date"]);
    blocks.push({
      id: "submission",
      label: "Dane zgłoszenia",
      html:
        "<p><strong>Numer zgłoszenia:</strong> {{ submission_id }}<br><strong>Formularz:</strong> {{ form_name }}" +
        (date ? `<br><strong>Data złożenia:</strong> {{ ${date} }}` : "") +
        "</p>",
    });
  }
  if (has(names, ["imie", "nazwisko"])) {
    blocks.push({ id: "participant", label: "Dane uczestnika", html: "<p><strong>Uczestnik:</strong> {{ imie }} {{ nazwisko }}</p>" });
  }
  const training = first(names, ["session_name", "survey_name", "selected_trainings_table"]);
  if (training) {
    blocks.push({
      id: "training",
      label: "Dane szkolenia",
      html: training.endsWith("_table")
        ? "{% if selected_trainings_table %}<h3>Wybrane szkolenia</h3>{{ selected_trainings_table }}{% endif %}"
        : `<p><strong>Szkolenie:</strong> {{ ${training} }}</p>`,
    });
  }
  const documentName = first(names, ["agreement_filename", "pdf_filename", "declaration_filename", "signed_pdf_filename"]);
  if (documentName) {
    blocks.push({
      id: "document",
      label: "Informacja o dokumencie",
      html: `{% if ${documentName} %}<p><strong>Dokument:</strong> {{ ${documentName} }}</p>{% endif %}`,
    });
  }
  const contact = first(names, ["reply_to", "contact_email", "support_email"]);
  blocks.push({
    id: "contact",
    label: "Kontakt",
    html: contact
      ? `<p><strong>Masz pytania?</strong> Napisz do nas: {{ ${contact} }}</p>`
      : "<p><strong>Masz pytania?</strong> Odpowiedz na tę wiadomość.</p>",
  });
  blocks.push({
    id: "footer",
    label: "Podpis",
    html: `<p style="margin-top:24px;">Pozdrawiamy,<br>${names.has("sender_name") ? "{{ sender_name }}" : "Zespół"}</p>`,
  });
  blocks.push({ id: "condition", label: "Sekcja warunkowa", dialog: "condition" });
  blocks.push({ id: "html", label: "Zaawansowany blok HTML", dialog: "html" });
  return blocks;
}
