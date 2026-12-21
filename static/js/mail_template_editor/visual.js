/*
 * Edytor wizualny treści wiadomości. Jedynym źródłem treści pozostaje HTML z pola „html_body”:
 * ta warstwa tylko go wyświetla i po każdej zmianie zapisuje z powrotem.
 * Zmienne i znaczniki Jinja są niezmiennymi „żetonami” z czytelną nazwą, a w zapisie wracają dokładnie w tej samej postaci.
 * Treść, której przeglądarka nie odtworzy bez przestawień (np. warunek między wierszami tabeli), zostaje w trybie HTML.
 */
const TOKEN = /\{\{[\s\S]*?\}\}|\{%[\s\S]*?%\}/g;
const MARK = (index) => `\uE000${index}\uE001`;
const MARKS = /\uE000(\d+)\uE001/g;

const escapeHtml = (value) =>
  String(value).replace(/[&<>"]/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[char]);

/* Kawałki HTML: znaczniki zostają bez zmian, żetony zamieniamy tylko w tekście (nie w atrybutach, np. href). */
function splitTags(html) {
  const parts = [];
  let last = 0;
  for (const match of html.matchAll(/<[^>]*>/g)) {
    if (match.index > last) parts.push({ tag: false, text: html.slice(last, match.index) });
    parts.push({ tag: true, text: match[0] });
    last = match.index + match[0].length;
  }
  if (last < html.length) parts.push({ tag: false, text: html.slice(last) });
  return parts;
}

export function tokenLabel(raw, labels) {
  const inner = raw.slice(2, -2).trim();
  const name = (value) => labels[value] || value;
  if (raw.startsWith("{{")) {
    const [variable, ...filters] = inner.split("|").map((part) => part.trim());
    return filters.length ? `${name(variable)} (format)` : name(variable);
  }
  const [keyword, ...rest] = inner.split(/\s+/);
  const subject = rest.join(" ").replace(/[A-Za-z_]\w*/g, (word) => (labels[word] ? `„${labels[word]}”` : word));
  return {
    if: `Jeśli ${subject}`,
    elif: `W przeciwnym razie, jeśli ${subject}`,
    else: "W przeciwnym razie",
    endif: "Koniec warunku",
    for: `Dla każdej pozycji: ${subject}`,
    endfor: "Koniec powtarzania",
  }[keyword] || "Kod szablonu";
}

export function toVisual(html, labels) {
  return splitTags(html)
    .map((part) =>
      part.tag
        ? part.text
        : part.text.replace(TOKEN, (raw) => {
            const kind = raw.startsWith("{{") ? "variable" : "logic";
            return `<span class="mte-token" data-kind="${kind}" contenteditable="false" data-raw="${escapeHtml(raw)}">${escapeHtml(tokenLabel(raw, labels))}</span>`;
          }),
    )
    .join("");
}

export function fromVisual(root) {
  const copy = root.cloneNode(true);
  const raws = [];
  copy.querySelectorAll(".mte-token").forEach((token) => {
    raws.push(token.dataset.raw);
    token.replaceWith(document.createTextNode(MARK(raws.length - 1)));
  });
  copy.querySelectorAll("[data-mte-selected]").forEach((node) => node.removeAttribute("data-mte-selected"));
  copy.querySelectorAll('[style=""]').forEach((node) => node.removeAttribute("style"));
  // Oznaczenia edytora (odstęp, zaznaczony element) nie trafiają do wiadomości.
  copy.querySelectorAll("[data-mte-spacer], [data-mte-target]").forEach((node) => {
    ["contenteditable", "data-mte-spacer", "data-mte-height", "data-mte-target"].forEach((name) => node.removeAttribute(name));
  });
  return copy.innerHTML.replace(MARKS, (_match, index) => raws[Number(index)]).replace(/\u200b/g, "");
}

const plain = (html) => {
  const holder = document.createElement("template");
  holder.innerHTML = html.replace(TOKEN, (raw) => ` ${raw} `);
  return holder.content.textContent.replace(/\s+/g, " ").trim();
};
const tokens = (html) => [...html.matchAll(TOKEN)].map((match) => match[0]).join("\n");

/* Czy przejście przez edytor wizualny zachowa kolejność całego tekstu i wszystkich znaczników Jinja. */
export function isLossless(html, labels) {
  const holder = document.createElement("div");
  holder.innerHTML = toVisual(html, labels);
  const back = fromVisual(holder);
  return tokens(back) === tokens(html) && plain(back) === plain(html);
}

/* Najbliższy blok najwyższego poziomu (dziecko obszaru edycji), w którym jest kursor. */
export function topBlock(root, node) {
  let current = node;
  while (current && current.parentNode !== root) current = current.parentNode;
  return current && current.parentNode === root ? current : null;
}

const BLOCK_NAMES = {
  H1: "Nagłówek", H2: "Nagłówek", H3: "Podtytuł", H4: "Podtytuł", P: "Akapit", UL: "Lista punktowana", OL: "Lista numerowana",
  TABLE: "Tabela", HR: "Separator", BLOCKQUOTE: "Cytat", IMG: "Obraz", DIV: "Blok",
};

export function describeBlock(node) {
  if (node.nodeType === Node.TEXT_NODE) return { name: "Tekst", text: node.textContent.trim() };
  const text = node.textContent.replace(/\s+/g, " ").trim();
  if (node.matches?.(".mte-token")) return { name: node.dataset.kind === "logic" ? "Warunek" : "Zmienna", text };
  if (node.querySelector?.("a[style*='inline-block']")) return { name: "Przycisk", text };
  if (spacerCell(node)) return { name: "Odstęp", text: `${spacerHeight(node)} px` };
  if (node.matches?.("table[role='presentation']")) return { name: "Sekcja", text };
  if (node.querySelector?.("img") && !text) return { name: "Obraz", text: node.querySelector("img").alt || "" };
  return { name: BLOCK_NAMES[node.tagName] || "Blok", text };
}

/* ---------- odstępy ---------- */
/* Blok odstępu jako tabela z jedną komórką o stałej wysokości: tak puste miejsce wygląda tak samo w Outlooku (Word), Gmailu
 * i Apple Mail. Puste akapity i spacje zależą od stylów programu pocztowego, a margines na <div> Outlook pomija. */
export function spacerHtml(height) {
  const value = Math.round(Math.min(200, Math.max(4, Number(height) || 24)));
  return (
    `<table role="presentation" width="100%" style="width:100%;border-collapse:collapse;"><tbody><tr>` +
    `<td style="height:${value}px;line-height:${value}px;font-size:0px;">&nbsp;</td></tr></tbody></table>`
  );
}

export function sectionHtml() {
  return (
    `<table role="presentation" width="100%" style="width:100%;border-collapse:collapse;margin:16px 0px;"><tbody><tr>` +
    `<td style="padding:24px;background-color:#f2f6fb;"><p style="margin:0px;">Treść sekcji.</p></td></tr></tbody></table>`
  );
}

const blank = (node) => !node.textContent.replace(/[\s\u00a0\u200b]/g, "");

/* Odstęp: nowy (tabela z komórką font-size:0) albo starszy <div style="height:…">. Zwraca komórkę/blok z wysokością. */
export function spacerCell(node) {
  if (node?.nodeType !== Node.ELEMENT_NODE) return null;
  if (node.matches("table[role='presentation']")) {
    const cells = node.querySelectorAll("td");
    const cell = cells[0];
    return cells.length === 1 && cell.style.fontSize === "0px" && blank(cell) ? cell : null;
  }
  if (node.matches("div") && node.style.height && blank(node) && !node.children.length) return node;
  return null;
}

export const spacerHeight = (node) => parseInt(spacerCell(node)?.style.height, 10) || 0;

/* W edytorze odstęp jest nieedytowalnym, opisanym obszarem; oznaczenia usuwa fromVisual. */
export function decorate(root) {
  root.querySelectorAll("table[role='presentation'], div").forEach((node) => {
    if (!spacerCell(node)) return;
    node.setAttribute("contenteditable", "false");
    node.setAttribute("data-mte-spacer", "");
    node.setAttribute("data-mte-height", `Odstęp ${spacerHeight(node)} px`);
  });
}
