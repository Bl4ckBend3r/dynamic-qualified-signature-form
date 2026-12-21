/*
 * Podgląd niezapisanej treści: serwer składa wiadomość tym samym rendererem co wysyłka, z danymi przykładowymi.
 * Jedno żądanie naraz, starsze jest przerywane, a odpowiedź dotycząca starszego stanu jest pomijana.
 * Nowa wersja wczytuje się obok poprzedniej i zastępuje ją dopiero po załadowaniu, więc ekran nie miga.
 */
import { debounce } from "../document_builder/dom.js";

const DELAY_MS = 300;
const CACHE_LIMIT = 30;
const WIDTHS = { tablet: 768, phone: 375 };
const DESKTOP_MIN = 680;

export function createPreview({ root, url, buildForm, fingerprintOf, onResult }) {
  const pane = root.querySelector("[data-preview-pane]");
  const stage = pane.querySelector("[data-stage]");
  const canvas = pane.querySelector("[data-canvas]");
  const stateNode = pane.querySelector("[data-preview-state]");
  const subjectNode = pane.querySelector("[data-subject]");
  const textOut = pane.querySelector("[data-text-out]");
  const htmlOut = pane.querySelector("[data-html-out]");
  let frame = canvas.querySelector("[data-frame]");
  let incoming = null;
  let controller = null;
  let generation = 0;
  let device = "desktop";
  let shown = fingerprintOf();
  let current = { html: frame.srcdoc, text: textOut.textContent, subject: subjectNode.textContent, source_html: "" };
  const cache = new Map();
  let zoom = "fit";
  pane.querySelector("[data-preview-scale]")?.addEventListener("change", (event) => {
    zoom = event.target.value;
    fit();
  });

  function setState(state, text) {
    stateNode.textContent = text;
    stateNode.dataset.state = state;
    canvas.setAttribute("aria-busy", String(state === "loading"));
  }

  /* Wysokości strony w sandboxie nie da się odczytać: szacujemy ją z długości tekstu i liczby bloków. */
  function estimatedHeight(width) {
    const holder = new DOMParser().parseFromString(current.html || "", "text/html");
    const text = holder.body.textContent.replace(/\s+/g, " ").length;
    const blocks = holder.querySelectorAll("p, li, h1, h2, h3, tr, img, hr, div").length;
    const perLine = Math.max(30, Math.min(width, 600) / 8.5);
    return Math.ceil(160 + (text / perLine) * 26 + blocks * 14);
  }

  function fit() {
    // Wymiary bez wewnętrznego marginesu sceny: wiadomość mieści się w panelu bez zbędnego przewijania.
    const box = getComputedStyle(stage);
    const available = stage.clientWidth - parseFloat(box.paddingLeft) - parseFloat(box.paddingRight);
    const innerHeight = stage.clientHeight - parseFloat(box.paddingTop) - parseFloat(box.paddingBottom);
    if (available <= 0) return;
    const width = WIDTHS[device] || Math.max(available, DESKTOP_MIN);
    // „Dopasuj” mieści wiadomość w panelu; stała skala pozwala ją powiększyć (scena przewija się w poziomie).
    const scale = zoom === "fit" ? Math.min(1, available / width) : Number(zoom) / 100;
    const height = Math.max(Math.floor(innerHeight / scale), estimatedHeight(width));
    [frame, incoming].filter(Boolean).forEach((node) => {
      node.style.width = `${width}px`;
      node.style.height = `${height}px`;
      node.style.transform = scale !== 1 ? `scale(${scale})` : "";
    });
    canvas.style.width = `${Math.floor(width * scale)}px`;
    canvas.style.height = `${Math.floor(height * scale)}px`;
  }

  function show(result) {
    current = result;
    subjectNode.textContent = result.subject;
    textOut.textContent = result.text;
    htmlOut.textContent = result.source_html;
    incoming?.remove();
    const next = frame.cloneNode(false);
    incoming = next;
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
          }
          resolve();
        },
        { once: true },
      );
      next.srcdoc = result.html;
      canvas.append(next);
      fit();
    });
  }

  async function refresh() {
    schedule.cancel();
    controller?.abort();
    controller = null;
    const wanted = fingerprintOf();
    const request = (generation += 1);
    if (wanted === shown && !incoming) {
      setState("current", "Podgląd aktualny");
      return;
    }
    let result = cache.get(wanted);
    if (!result) {
      const active = new AbortController();
      controller = active;
      setState("loading", "Aktualizowanie podglądu…");
      try {
        const response = await fetch(url, { method: "POST", body: buildForm(), signal: active.signal, headers: { Accept: "application/json" } });
        const payload = await response.json().catch(() => null);
        if (request !== generation) return;
        if (payload?.validation) onResult(payload.validation);
        if (!response.ok || !payload?.ok) {
          setState("stale", `${payload?.error || "Nie udało się odświeżyć podglądu."} Widać ostatnią poprawną wersję.`);
          return;
        }
        result = { html: payload.html, text: payload.text, subject: payload.subject, source_html: payload.source_html, validation: payload.validation };
        cache.set(wanted, result);
        if (cache.size > CACHE_LIMIT) cache.delete(cache.keys().next().value);
      } catch (error) {
        if (error.name !== "AbortError" && request === generation) setState("error", "Brak połączenia z serwerem. Widać poprzednią wersję.");
        return;
      } finally {
        if (controller === active) controller = null;
      }
    } else if (result.validation) {
      onResult(result.validation);
    }
    await show(result);
    if (request !== generation) return;
    shown = wanted;
    setState("current", "Podgląd aktualny");
  }

  const schedule = debounce(refresh, DELAY_MS);
  new ResizeObserver(fit).observe(stage);
  fit();

  return {
    update() {
      if (fingerprintOf() === shown && !controller && !incoming) {
        schedule.cancel();
        setState("current", "Podgląd aktualny");
        return;
      }
      setState("loading", "Aktualizowanie podglądu…");
      schedule();
    },
    now: refresh,
    setDevice(next) {
      device = next;
      fit();
    },
    get current() {
      return current;
    },
  };
}
