/*
 * Tryb podglądu i podgląd urządzeń.
 * Podgląd korzysta z publicznego szablonu formularza (form_page.html) renderowanego przez serwer
 * dla bieżącego, niezapisanego stanu edytora (transakcja wycofywana). Ramka ma sandbox bez
 * "allow-forms" i "allow-same-origin", a szablon w trybie podglądu nie ma adresów wysyłki,
 * więc podgląd nie tworzy zgłoszeń, nie wysyła wiadomości i nie uruchamia workflow.
 */
export const DEVICES = {
  desktop: { label: "Komputer", width: null },
  tablet: { label: "Tablet", width: 820 },
  phone: { label: "Telefon", width: 390 },
};

export function createPreview(root, { editor, csrfToken, serialize, announce, onModeChange }) {
  const frameHolder = root.querySelector("[data-preview-holder]");
  const frame = root.querySelector("[data-preview-frame]");
  const status = root.querySelector("[data-preview-status]");
  let mode = "edit";
  let device = "desktop";
  let stale = true;
  let request = 0;

  const setDevice = (next) => {
    device = DEVICES[next] ? next : "desktop";
    root.dataset.device = device;
    root.querySelectorAll("[data-device]").forEach((button) => button.setAttribute("aria-pressed", String(button.dataset.device === device)));
    announce?.(`Podgląd urządzenia: ${DEVICES[device].label}.`);
  };

  const load = async () => {
    if (!editor.preview_url || !frame) return;
    const current = (request += 1);
    stale = false;
    status.hidden = false;
    status.textContent = "Ładowanie podglądu…";
    const body = new URLSearchParams();
    body.set("csrf_token", csrfToken());
    body.set("builder_state", JSON.stringify(serialize()));
    if (editor.version_id) body.set("form_version_id", String(editor.version_id));
    try {
      const response = await window.fetch(editor.preview_url, {
        method: "POST",
        body,
        credentials: "same-origin",
        headers: { Accept: "text/html", "X-Form-Builder": "1" },
      });
      if (current !== request) return;
      const type = response.headers.get("content-type") || "";
      if (!response.ok || !type.includes("text/html")) {
        const payload = type.includes("application/json") ? await response.json() : null;
        status.textContent = payload?.errors?.[0] || payload?.message || "Nie udało się przygotować podglądu.";
        stale = true;
        return;
      }
      // A srcdoc frame is bound by this page's CSP, so the preview's own scripts need this page's nonce.
      const theirs = /'nonce-([^']+)'/.exec(response.headers.get("Content-Security-Policy") || "")?.[1];
      const ours = document.querySelector("script[nonce]")?.nonce;
      const html = await response.text();
      frame.srcdoc = theirs && ours ? html.replaceAll(`nonce="${theirs}"`, `nonce="${ours}"`) : html;
      // Serwer pokazuje ostatnio zapisaną wersję, gdy bieżących zmian nie da się zastosować (komunikat w nagłówku).
      const fallback = response.headers.get("X-Builder-Preview-Fallback");
      status.hidden = !fallback;
      if (fallback) status.textContent = `Podgląd pokazuje ostatnio zapisaną wersję. Bieżących zmian nie można zastosować: ${decodeURIComponent(fallback)}`;
    } catch (_error) {
      if (current !== request) return;
      status.textContent = "Brak połączenia – podgląd niedostępny.";
      stale = true;
    }
  };

  const setMode = (next) => {
    mode = next === "preview" ? "preview" : "edit";
    root.classList.toggle("is-preview", mode === "preview");
    root.querySelectorAll("[data-builder-mode]").forEach((button) => {
      const active = button.dataset.builderMode === mode;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", String(active));
    });
    if (frameHolder) frameHolder.hidden = mode !== "preview";
    if (mode === "preview" && stale) load();
    onModeChange?.(mode);
    announce?.(mode === "preview" ? "Tryb podglądu. Formularz działa jak publiczny, bez wysyłania zgłoszeń." : "Tryb edycji.");
  };

  root.querySelectorAll("[data-device]").forEach((button) => button.addEventListener("click", () => setDevice(button.dataset.device)));
  root.querySelectorAll("[data-builder-mode]").forEach((button) => button.addEventListener("click", () => setMode(button.dataset.builderMode)));
  root.querySelector("[data-preview-refresh]")?.addEventListener("click", load);

  setDevice("desktop");
  return {
    get mode() {
      return mode;
    },
    invalidate() {
      stale = true;
      window.clearTimeout(this.timer);
      if (mode === "preview") this.timer = window.setTimeout(load, 700);
    },
    setMode,
    setDevice,
  };
}
