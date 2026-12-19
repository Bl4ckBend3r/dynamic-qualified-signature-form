/*
 * Dokładny podgląd z serwera: ten sam renderer Jinja i CSS, z których powstaje PDF.
 * Jednocześnie działa najwyżej jedno żądanie; nowsza zmiana przerywa poprzednie, a spóźniona odpowiedź jest pomijana.
 */
import { debounce } from "./dom.js";

const DELAY_MS = 550;

export function createPreview({ root, getDocument, buildForm, onIssues, onStatus, onRendered }) {
  let frame = root.querySelector("[data-agreement-builder-preview]");
  let incoming = null;
  const viewport = root.querySelector("[data-builder-preview-viewport]");
  const canvas = root.querySelector("[data-builder-preview-canvas]");
  const stateNode = root.querySelector("[data-agreement-builder-preview-state]");
  const htmlNode = root.querySelector("[data-agreement-builder-html]");
  const dataSelect = root.querySelector("[data-builder-preview-data]");
  const trainingSelect = root.querySelector("[data-builder-preview-training]");
  let controller = null;
  let generation = 0;
  let shown = null;
  let blocked = null;
  let visible = true;
  let stale = true;
  let resetScroll = true;

  const fingerprint = () => JSON.stringify([getDocument().json, dataSelect?.value || "", trainingSelect?.value || ""]);

  function setState(state, detail = "") {
    stateNode.dataset.previewState = state;
    stateNode.hidden = state === "success";
    // Ostatni poprawny podgląd zostaje na ekranie także podczas odświeżania i po błędzie.
    canvas.hidden = !frame.srcdoc || state === "waiting";
    if (state === "loading") stateNode.textContent = frame.srcdoc ? "Aktualizowanie podglądu…" : "Generowanie podglądu…";
    else if (state === "waiting") stateNode.textContent = detail;
    else if (state === "error") {
      const kept = frame.srcdoc ? "\n\nWidoczna jest ostatnia poprawna wersja." : "";
      stateNode.textContent = `Nie udało się wygenerować podglądu.${detail ? `\n\n${detail}` : ""}${kept}`;
    }
    onStatus(state);
  }

  function errorMessage(payload) {
    const missing = (payload?.missing_variables || []).filter(Boolean);
    const message = String(payload?.error || "").trim();
    if (!missing.length) return message;
    return `${message ? `${message}\n\n` : ""}Brakujące zmienne:\n${missing.map((name) => `• {{ ${name} }}`).join("\n")}`;
  }

  /*
   * Nowa wersja ładuje się w osobnej, niewidocznej ramce i zastępuje poprzednią dopiero po wczytaniu.
   * Dzięki temu podgląd nie miga, a przewinięcie i poprzednia treść zostają na miejscu do samej zamiany.
   */
  function show(html, request) {
    incoming?.remove();
    const next = frame.cloneNode(false);
    incoming = next;
    next.removeAttribute("data-agreement-builder-preview");
    next.setAttribute("aria-hidden", "true");
    next.classList.add("is-incoming");
    next.style.height = "";
    canvas.hidden = false;
    return new Promise((resolve) => {
      next.addEventListener("load", () => {
        if (incoming !== next || request !== generation || !next.contentDocument?.documentElement) {
          next.remove();
          resolve();
          return;
        }
        const { documentElement } = next.contentDocument;
        documentElement.classList.add("agreement-preview-document");
        next.style.height = `${Math.max(documentElement.scrollHeight, 1123)}px`;
        const scroll = resetScroll ? { left: 0, top: 0 } : { left: viewport.scrollLeft, top: viewport.scrollTop };
        resetScroll = false;
        frame.remove();
        next.classList.remove("is-incoming");
        next.removeAttribute("aria-hidden");
        next.setAttribute("data-agreement-builder-preview", "");
        frame = next;
        incoming = null;
        onRendered();
        viewport.scrollTo(scroll.left, scroll.top);
        // Stan zmienia się w tej samej chwili co treść, nie w kolejnym zadaniu.
        setState("success");
        resolve();
      }, { once: true });
      next.srcdoc = html;
      frame.parentNode.append(next);
    });
  }

  async function refresh({ force = false } = {}) {
    schedule.cancel();
    if (!force && !visible) {
      stale = true;
      onStatus("stale");
      return;
    }
    const current = fingerprint();
    if (!force && blocked?.current === current) {
      controller?.abort();
      controller = null;
      generation += 1;
      setState("error", blocked.detail);
      return;
    }
    if (!force && shown === current) {
      controller?.abort();
      controller = null;
      generation += 1;
      setState("success");
      return;
    }
    controller?.abort();
    controller = null;
    const request = (generation += 1);
    stale = false;
    if (trainingSelect && dataSelect?.value && !trainingSelect.value) {
      setState("waiting", "Wybierz konkretne szkolenie.");
      return;
    }
    const { entries, json } = getDocument();
    if (!entries.length) {
      setState("waiting", "Dokument nie zawiera jeszcze treści.");
      return;
    }
    const active = new AbortController();
    controller = active;
    setState("loading");
    try {
      const response = await fetch(root.dataset.previewUrl, { method: "POST", body: buildForm(json), signal: active.signal, headers: { Accept: "application/json" } });
      const payload = await response.json().catch(() => ({}));
      if (request !== generation) return;
      if (!response.ok || !payload.ok) {
        // Błąd w treści powtórzyłby się dla tej samej wersji, więc nie ma sensu ponawiać żądania.
        if (response.status === 422) blocked = { current, detail: errorMessage(payload) };
        onIssues(payload, entries);
        setState("error", errorMessage(payload));
        return;
      }
      await show(payload.html, request);
      if (request !== generation) return;
      blocked = null;
      shown = current;
      onIssues(null);
      if (htmlNode) htmlNode.value = payload.html;
      setState("success");
    } catch (error) {
      if (error.name === "AbortError" || request !== generation) return;
      setState("error", "Sprawdź połączenie i spróbuj ponownie.");
    } finally {
      if (controller === active) controller = null;
    }
  }

  const schedule = debounce(() => refresh(), DELAY_MS);

  return {
    schedule() {
      stale = true;
      onStatus(visible ? "waiting" : "stale");
      if (visible) schedule();
    },
    refresh,
    resetScroll() {
      resetScroll = true;
    },
    setVisible(next) {
      const opened = next && !visible;
      visible = next;
      if (!next) schedule.cancel();
      else if (opened && stale) schedule();
    },
  };
}
