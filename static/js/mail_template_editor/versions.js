/*
 * Wersja robocza, aktywacja i historia. Zapis wersji roboczej nie zmienia wysyłanej wiadomości;
 * zmienia ją dopiero aktywacja, po potwierdzeniu. Konflikt z inną osobą nigdy nie nadpisuje jej pracy bez decyzji.
 */
import { el as h, postForm as post } from "./util.js";

export function createVersions({ root, state, store, form, setStatus, notify, onValidation, applyContent }) {
  const urls = state.urls;
  const banner = root.querySelector("[data-conflict]");
  const label = root.querySelector("[data-version-label]");
  const discardDraftButton = root.querySelector("[data-discard-draft]");
  let draft = state.draft;
  let activeNumber = state.active_number;

  const base = () => String(draft?.revision || 0);
  const describe = () => {
    label.textContent = draft ? `Wersja robocza ${draft.number}` : activeNumber ? `Aktywna wersja ${activeNumber}` : "Treść bez wersji roboczej";
    discardDraftButton.hidden = !draft;
  };

  function body(extra = {}) {
    const data = new FormData();
    data.set("csrf_token", form.elements.csrf_token.value);
    Object.entries(store.values).forEach(([key, value]) => data.set(key, value));
    data.set("base_revision", base());
    Object.entries(extra).forEach(([key, value]) => data.set(key, value));
    return data;
  }

  function conflict(payload) {
    banner.hidden = false;
    banner.dataset.draft = JSON.stringify(payload.draft || null);
    setStatus("conflict", "Konflikt wersji");
    banner.querySelector("button")?.focus();
  }

  async function saveDraft({ overwrite = false, source = "editor" } = {}) {
    setStatus("saving", "Zapisywanie…");
    try {
      const { status, payload } = await post(urls.draft, body({ overwrite: overwrite ? "1" : "", source }));
      if (status === 409) return conflict(payload), false;
      if (!payload.ok) {
        setStatus("error", "Błąd zapisu");
        notify(payload.error || "Nie udało się zapisać wersji roboczej.");
        return false;
      }
      draft = { id: payload.draft.id, number: payload.draft.number, revision: payload.draft.revision };
      banner.hidden = true;
      store.markSaved(store.values);
      describe();
      setStatus("done", "Zapisano");
      onValidation(payload.validation);
      notify(`Zapisano wersję roboczą ${draft.number}. Wysyłana wiadomość się nie zmieniła.`);
      return true;
    } catch (_error) {
      setStatus("error", "Błąd zapisu");
      notify("Brak połączenia z serwerem. Zmiany są nadal w edytorze.");
      return false;
    }
  }

  async function activate(note) {
    setStatus("saving", "Aktywowanie…");
    const { status, payload } = await post(urls.activate, body({ note }));
    if (status === 409) return conflict(payload), false;
    if (!payload.ok) {
      setStatus("error", "Błąd aktywacji");
      if (payload.validation) onValidation(payload.validation, true);
      notify(payload.error || "Nie udało się aktywować wersji.");
      return false;
    }
    activeNumber = payload.version.number;
    draft = null;
    describe();
    setStatus("done", "Aktywowano");
    notify(`Aktywowano wersję ${activeNumber}. Od teraz ta treść jest wysyłana.`);
    historyLoaded = false;
    if (!historyPanel.hidden) loadHistory();
    return true;
  }

  banner.querySelector("[data-conflict-overwrite]").addEventListener("click", () => saveDraft({ overwrite: true }));
  banner.querySelector("[data-conflict-reload]").addEventListener("click", () => {
    const theirs = JSON.parse(banner.dataset.draft || "null");
    banner.hidden = true;
    if (theirs) {
      draft = { id: theirs.id, number: theirs.number, revision: theirs.revision };
      applyContent({ subject: theirs.subject, html_body: theirs.html_body, text_body: theirs.text_body }, { saved: true });
    } else {
      draft = null;
    }
    describe();
    notify("Wczytano wersję zapisaną przez inną osobę. Poprzedni stan możesz przywrócić przyciskiem Cofnij.");
  });

  discardDraftButton.addEventListener("click", async () => {
    if (!window.confirm("Usunąć wersję roboczą? Wysyłana wiadomość się nie zmieni.")) return;
    const { status, payload } = await post(urls.discard, body());
    if (status === 409) return conflict(payload);
    if (!payload.ok) return notify(payload.error || "Nie udało się usunąć wersji roboczej.");
    draft = null;
    applyContent(payload.content, { saved: true });
    describe();
    setStatus("saved", "Brak niezapisanych zmian");
    notify("Usunięto wersję roboczą. W edytorze jest treść wysyłana obecnie.");
  });

  // Historia: wczytywana dopiero po rozwinięciu sekcji.
  const historyPanel = root.querySelector("[data-history-panel]");
  const historyList = historyPanel.querySelector("[data-history]");
  const compare = historyPanel.querySelector("[data-compare]");
  let historyLoaded = false;
  let selected = null;

  function renderDiff(target, parts) {
    target.replaceChildren(
      ...parts.map(([kind, text]) =>
        kind === "same" ? document.createTextNode(text) : h(kind === "added" ? "ins" : "del", { title: kind === "added" ? "Dodano" : "Usunięto" }, text),
      ),
    );
  }

  async function showVersion(id) {
    const response = await fetch(`${urls.versions}/${id}`, { headers: { Accept: "application/json" } });
    const payload = await response.json().catch(() => null);
    if (!payload?.ok) return notify("Nie udało się wczytać wersji.");
    selected = payload.version;
    compare.hidden = false;
    compare.querySelector("[data-compare-title]").textContent = `Wersja ${selected.number} w porównaniu z treścią wysyłaną obecnie`;
    ["subject", "html_body", "text_body"].forEach((key) => renderDiff(compare.querySelector(`[data-diff="${key}"]`), payload.diff[key]));
    compare.querySelector("[data-compare-frame]").srcdoc = payload.preview_html;
  }

  async function loadHistory() {
    historyLoaded = true;
    historyList.replaceChildren(h("li", {}, "Wczytywanie…"));
    const response = await fetch(urls.versions, { headers: { Accept: "application/json" } });
    const payload = await response.json().catch(() => null);
    if (!payload?.ok) {
      historyList.replaceChildren(h("li", {}, "Nie udało się wczytać historii."));
      historyLoaded = false;
      return;
    }
    const items = payload.versions.map((version) =>
      h(
        "li",
        { "data-status": version.status },
        h("strong", {}, `Wersja ${version.number}`),
        ` · ${version.status_label} · ${version.source_label}`,
        h("span", { class: "mte-muted" }, ` ${new Date(version.activated_at || version.created_at).toLocaleString("pl-PL")}${version.author ? ` · ${version.author}` : ""}`),
        version.note ? h("span", { class: "mte-muted" }, ` · ${version.note}`) : "",
        h("button", { type: "button", class: "mle-button", on: { click: () => showVersion(version.id) }, "aria-label": `Pokaż wersję ${version.number}` }, "Pokaż i porównaj"),
      ),
    );
    if (payload.current) items.unshift(h("li", { "data-status": "active" }, h("strong", {}, payload.current.label), " · wysyłana obecnie"));
    historyList.replaceChildren(...(items.length ? items : [h("li", {}, "Brak zapisanych wersji.")]));
  }

  historyPanel.addEventListener("mte:show", () => {
    if (!historyLoaded) loadHistory();
  });
  compare.querySelector("[data-restore-version]").addEventListener("click", async () => {
    if (!selected) return;
    applyContent({ subject: selected.subject, html_body: selected.html_body, text_body: selected.text_body });
    if (await saveDraft({ source: "restore" })) notify(`Przywrócono wersję ${selected.number} jako wersję roboczą. Nie została aktywowana.`);
  });

  describe();
  return {
    saveDraft,
    activate,
    get draft() {
      return draft;
    },
    reloadHistory: () => !historyPanel.hidden && loadHistory(),
  };
}
