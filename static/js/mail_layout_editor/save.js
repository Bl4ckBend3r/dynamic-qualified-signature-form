/* Ręczny zapis globalnego układu z wykrywaniem zmian innej osoby. */
const TIMEOUT_MS = 30_000;

export function createSaver({ form, store, buildForm, setStatus, onErrors, onConflict }) {
  let revision = form.elements.base_revision.value;
  let running = null;

  async function request(overwrite) {
    const snapshot = store.values;
    const body = buildForm();
    body.set("base_revision", revision);
    if (overwrite) body.set("overwrite", "1");
    setStatus("saving");
    let response;
    let payload;
    try {
      response = await fetch(window.location.pathname, {
        method: "POST",
        body,
        headers: { Accept: "application/json" },
        signal: AbortSignal.timeout(TIMEOUT_MS),
      });
      payload = await response.json().catch(() => null);
    } catch (_error) {
      setStatus("error", "Błąd zapisu: brak połączenia z serwerem. Zmiany zostają w edytorze.");
      return;
    }
    if (response.status === 409 && payload?.conflict) {
      setStatus("conflict");
      onConflict();
      return;
    }
    if (!response.ok || !payload?.ok) {
      // Przekierowanie na logowanie lub strona błędu nie zawiera odpowiedzi JSON.
      setStatus("error", payload?.error ? `Błąd zapisu: ${payload.error}` : "Błąd zapisu: zaloguj się ponownie w nowej karcie i spróbuj jeszcze raz.");
      if (payload?.errors) onErrors(payload.errors);
      return;
    }
    revision = payload.revision;
    store.markSaved(snapshot);
    // Zmiany wprowadzone w trakcie zapisywania nadal czekają na zapis.
    setStatus(store.dirty ? "dirty" : "done");
  }

  return {
    get busy() {
      return Boolean(running);
    },
    /* Drugi klik w trakcie zapisu czeka na ten sam wynik. */
    save({ overwrite = false } = {}) {
      running ||= request(overwrite).finally(() => {
        running = null;
      });
      return running;
    },
  };
}
