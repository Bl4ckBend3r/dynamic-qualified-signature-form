/*
 * Podgląd niezapisanego układu z serwera: ten sam renderer, który tworzy wysyłane wiadomości.
 * Ramka zachowuje pełny sandbox, więc jej treści nie da się odczytać. Przewija się kontener edytora,
 * a nowa wersja ładuje się obok i zastępuje poprzednią dopiero po wczytaniu.
 */
import { debounce } from "../document_builder/dom.js";

const DELAY_MS = 150;
const CACHE_LIMIT = 30;
const WIDTHS = { tablet: 768, phone: 375 };
const DESKTOP_MIN = 700;

const parseHtml = (html) => new DOMParser().parseFromString(html, "text/html");

export function createPreview({ root, buildForm, getValues, hasInvalid, onErrors }) {
  const stage = root.querySelector("[data-stage]");
  const canvas = root.querySelector("[data-canvas]");
  const stateNode = root.querySelector("[data-preview-state]");
  const subjectNode = root.querySelector("[data-subject]");
  const sizeNode = root.querySelector("[data-size]");
  const typeSelect = root.querySelector("[data-mail-type]");
  let frame = root.querySelector("[data-frame]");
  let incoming = null;
  let controller = null;
  let generation = 0;
  let device = "desktop";
  let marks = "";
  let current = { html: frame.srcdoc, subject: subjectNode.textContent };
  const fingerprint = () => JSON.stringify([typeSelect.value, getValues()]);
  // Przeglądarka może przywrócić wybór z poprzedniej wizyty, a serwer zawsze zaczyna od pierwszej wiadomości.
  typeSelect.selectedIndex = 0;
  let shown = fingerprint();
  // Wyniki zawierają wyłącznie dane przykładowe; pamięć znika razem z kartą przeglądarki.
  const cache = new Map([[shown, current]]);

  function setState(state, text) {
    if (stateNode.textContent !== text) stateNode.textContent = text;
    stateNode.dataset.state = state;
    canvas.setAttribute("aria-busy", String(state === "loading"));
  }

  function settled() {
    if (hasInvalid()) setState("stale", "Popraw zaznaczone pole. Podgląd pokazuje ostatnie poprawne wartości.");
    else setState("current", "Podgląd aktualny");
  }

  /*
   * Wysokości strony w pełnym sandboxie nie da się odczytać, więc jest szacowana z treści wierszy karty.
   * Zapas jest celowy: za niska ramka miałaby drugi, własny pasek przewijania.
   */
  function estimatedHeight(width) {
    const px = Object.fromEntries(Object.entries(getValues()).map(([key, value]) => [key, Number(value)]));
    const card = Math.min(width, px.container_width_px) - 2 * px.content_padding_px;
    const rows = parseHtml(current.html).querySelectorAll(".platform-mail-card > tbody > tr");
    let height = 2 * px.outer_margin_px + px.card_top_padding_px;
    rows.forEach((row) => {
      const inset = row.matches(".platform-mail-details, .platform-mail-body, .platform-instruction, .platform-footer-note") ? 2 * px.block_padding_px : 0;
      height += px.section_gap_px + inset;
      row.querySelectorAll("h1, h2, h3, h4, p, li, td, div, img").forEach((node) => {
        if (node.matches("img")) {
          height += node.closest(".platform-logo") ? px.logo_height_px : Number.parseInt(node.style.height, 10) || 160;
          return;
        }
        const text = [...node.childNodes].filter((child) => !child.querySelector?.("p, li, td, div")).map((child) => child.textContent).join("").trim();
        if (!text) return;
        const size = node.matches("h1") ? px.title_size_px : node.matches("h2, h3, h4") ? px.section_heading_size_px : px.text_size_px;
        const lines = Math.ceil(text.length / Math.max(8, (card - inset) / (size * 0.5))) + node.querySelectorAll("br").length;
        height += (lines * size * px.line_height_percent) / 100 + (node.matches("p, li") ? px.text_size_px : 8);
      });
    });
    return Math.ceil(height * 0.93 + 20);
  }

  function fit() {
    const available = stage.clientWidth;
    if (!available) return;
    const width = WIDTHS[device] || Math.max(available, DESKTOP_MIN);
    const scale = Math.min(1, available / width);
    const height = Math.max(Math.floor(stage.clientHeight / scale), estimatedHeight(width));
    [frame, incoming].filter(Boolean).forEach((node) => {
      node.style.width = `${width}px`;
      node.style.height = `${height}px`;
      node.style.transform = scale < 1 ? `scale(${scale})` : "";
    });
    canvas.style.width = `${Math.floor(width * scale)}px`;
    canvas.style.height = `${Math.floor(height * scale)}px`;
    sizeNode.textContent = `${Math.round(width)} px${scale < 1 ? `, skala ${Math.round(scale * 100)}%` : ""}`;
  }

  function withMarks(html) {
    if (!marks) return html;
    const style = `<style>${marks}{outline:3px dashed #d6005c !important;outline-offset:2px}body{outline-offset:-4px !important}</style>`;
    return html.replace("</head>", `${style}</head>`);
  }

  function show(result) {
    incoming?.remove();
    const next = frame.cloneNode(false);
    incoming = next;
    current = result;
    next.removeAttribute("data-frame");
    next.setAttribute("aria-hidden", "true");
    next.classList.add("is-incoming");
    return new Promise((resolve) => {
      next.addEventListener(
        "load",
        () => {
          if (incoming === next) {
            frame.remove();
            next.classList.remove("is-incoming");
            next.removeAttribute("aria-hidden");
            next.setAttribute("data-frame", "");
            frame = next;
            incoming = null;
            subjectNode.textContent = result.subject;
          }
          resolve();
        },
        { once: true },
      );
      next.srcdoc = withMarks(result.html);
      canvas.append(next);
      fit();
    });
  }

  function remember(key, result) {
    cache.set(key, result);
    if (cache.size > CACHE_LIMIT) cache.delete(cache.keys().next().value);
  }

  async function load(wanted, request, signal) {
    const body = buildForm();
    body.set("mail_type", typeSelect.value);
    const response = await fetch(root.dataset.previewUrl, { method: "POST", body, signal, headers: { Accept: "application/json" } });
    const payload = await response.json().catch(() => null);
    if (request !== generation) return null;
    if (response.ok && payload?.ok) {
      const result = { html: payload.html, subject: payload.subject };
      remember(wanted, result);
      return result;
    }
    if (payload?.errors) onErrors(payload.errors);
    setState("error", `${payload?.error || "Nie udało się odświeżyć podglądu. Zaloguj się ponownie w nowej karcie."} Widać poprzednią wersję.`);
    return null;
  }

  async function refresh() {
    schedule.cancel();
    controller?.abort();
    controller = null;
    const wanted = fingerprint();
    const request = (generation += 1);
    if (wanted === shown && !incoming) {
      settled();
      return;
    }
    let result = cache.get(wanted);
    if (!result) {
      const active = new AbortController();
      controller = active;
      setState("loading", "Aktualizowanie podglądu…");
      try {
        result = await load(wanted, request, active.signal);
      } catch (error) {
        if (error.name !== "AbortError" && request === generation) setState("error", "Brak połączenia z serwerem. Widać poprzednią wersję.");
      } finally {
        if (controller === active) controller = null;
      }
      if (!result || request !== generation) return;
    }
    await show(result);
    if (request !== generation) return;
    shown = wanted;
    settled();
  }

  const schedule = debounce(refresh, DELAY_MS);
  typeSelect.addEventListener("change", () => {
    stage.scrollTop = 0;
    refresh();
  });
  new ResizeObserver(fit).observe(stage);

  return {
    update() {
      const wanted = fingerprint();
      if (wanted === shown && !controller && !incoming) {
        schedule.cancel();
        settled();
        return;
      }
      setState("loading", "Aktualizowanie podglądu…");
      schedule();
    },
    setDevice(next) {
      device = next;
      stage.scrollTop = 0;
      fit();
    },
    /* Obrys pokazuje, gdzie w tej wiadomości występuje wybrany kolor; false oznacza, że nigdzie. */
    highlight(selector) {
      marks = selector;
      show(current);
      return !selector || Boolean(parseHtml(current.html).querySelector(selector));
    },
  };
}
