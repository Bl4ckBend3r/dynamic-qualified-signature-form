/*
 * Zapis i aktywacja. Zapis jest wyłącznie ręczny: szkic trafia do tej samej definicji formularza,
 * z której korzystają inne osoby, więc automatyczny zapis tworzyłby konflikty bez świadomej decyzji.
 */
const TIMEOUT_MS = 60_000;

export function createSaver({ root, store, getDocument, buildForm, setStatus, onIssues, onSaved, onConflict }) {
  const formId = Number(root.dataset.formId);
  const { documentType } = root.dataset;
  let baseUpdatedAt = root.dataset.backendUpdatedAt || "";
  let running = null;

  async function request(action) {
    const snapshot = store.entries;
    const { entries, json } = getDocument();
    const data = buildForm(json);
    data.set("action", action);
    data.set("base_updated_at", baseUpdatedAt);
    setStatus(action === "activate" ? "Aktywowanie…" : "Zapisywanie…", "saving");
    let response;
    let payload;
    try {
      response = await fetch(root.dataset.saveUrl, { method: "POST", body: data, headers: { Accept: "application/json" }, signal: AbortSignal.timeout(TIMEOUT_MS) });
      payload = await response.json().catch(() => null);
    } catch (_error) {
      setStatus("Błąd zapisu — brak połączenia z serwerem. Zmiany pozostają w edytorze.", "error");
      return false;
    }
    if (response.status === 409 && payload?.conflict) {
      setStatus("Konflikt zmian", "conflict");
      onConflict(payload.updated_at || "", action);
      return false;
    }
    if (!response.ok || !payload?.ok) {
      if (payload) onIssues(payload, entries);
      // Przekierowanie na logowanie lub strona błędu nie zawiera odpowiedzi JSON.
      setStatus(payload?.errors?.[0]?.message || payload?.error || (payload ? "Błąd zapisu" : "Błąd zapisu — odśwież logowanie w nowej karcie i ponów zapis."), "error");
      return false;
    }
    baseUpdatedAt = payload.updated_at || baseUpdatedAt;
    const updatedAt = payload.updated_at || new Date().toISOString();
    store.markSaved(snapshot);
    onIssues(null);
    onSaved({ action, updatedAt, activation: payload.activation });
    window.opener?.postMessage(
      { type: documentType === "agreement" ? "agreement-builder-saved" : "document-builder-saved", formId, documentType, updatedAt, activated: action === "activate" },
      window.location.origin,
    );
    return true;
  }

  return {
    /* Drugi klik w trakcie zapisu czeka na ten sam wynik zamiast wysyłać konkurencyjne żądanie. */
    save(action) {
      if (!running)
        running = request(action).finally(() => {
          running = null;
        });
      return running;
    },
    get busy() {
      return Boolean(running);
    },
    acceptBase(updatedAt) {
      baseUpdatedAt = updatedAt;
    },
  };
}
