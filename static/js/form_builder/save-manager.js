/*
 * Zapis edytora.
 * - autozapis z opóźnieniem (tylko wersje robocze; formularz bez wersjonowania zapisuje się ręcznie,
 *   bo zapis zmienia od razu formularz publiczny),
 * - jeden zapis naraz; zmiany wprowadzone w trakcie są zapisywane kolejnym żądaniem,
 * - ochrona przed nadpisaniem cudzych zmian (rewizja + HTTP 409),
 * - stan edytora nie jest utrwalany w localStorage (dane formularza mogą być wrażliwe).
 */
import { serializeForSave } from "./serialization.js";

export const SAVE_STATES = {
  saved: "Wszystkie zmiany zapisane",
  dirty: "Niezapisane zmiany",
  saving: "Zapisywanie…",
  error: "Błąd zapisu",
  conflict: "Konflikt wersji",
  readonly: "Tylko do odczytu",
  invalid: "Popraw błędy, aby zapisać",
};

export function createSaveManager({
  store,
  editor,
  csrfToken,
  getBlockingIssues,
  onChange,
  fetchImpl = (...args) => window.fetch(...args),
  debounceMs = 2500,
}) {
  let revision = editor.revision || "";
  let state = "saved";
  let message = "";
  let lastSavedAt = null;
  let timer = null;
  let inFlight = null;
  let again = false;
  let serverErrors = [];
  const idsByName = new Map(
    store.fields.filter((field) => field.id !== null && field.id !== undefined).map((field) => [field.name, field.id]),
  );

  const set = (nextState, nextMessage = "") => {
    state = nextState;
    message = nextMessage;
    onChange?.({ state, message, lastSavedAt, serverErrors });
  };

  const locked = () => state === "conflict" || state === "readonly";

  const applyServerIds = (serverFields, sentFields) => {
    (serverFields || []).forEach((field) => {
      if (field?.name && field.id !== null && field.id !== undefined) idsByName.set(field.name, field.id);
    });
    const current = store.fields;
    let changed = false;
    const patched = current.map((field) => {
      if ((field.id === null || field.id === undefined) && idsByName.has(field.name)) {
        changed = true;
        return { ...field, id: idsByName.get(field.name) };
      }
      return field;
    });
    const unchangedSinceSend = current === sentFields;
    if (changed) store.replaceSilently(patched, { markSaved: unchangedSinceSend });
    else if (unchangedSinceSend) store.markSaved(current);
  };

  const perform = async ({ force = false } = {}) => {
    const blocking = getBlockingIssues();
    if (blocking.length) {
      set("invalid", blocking[0].message);
      return false;
    }
    const sentFields = store.fields;
    const body = new URLSearchParams();
    body.set("csrf_token", csrfToken());
    body.set("action", "builder_save");
    body.set("builder_state", JSON.stringify(serializeForSave(sentFields, idsByName)));
    body.set("base_revision", revision);
    if (editor.version_id) body.set("form_version_id", String(editor.version_id));
    set("saving");
    let response;
    let payload = null;
    try {
      response = await fetchImpl(editor.save_url, {
        method: "POST",
        body,
        credentials: "same-origin",
        headers: { Accept: "application/json", "X-Form-Builder": "1" },
      });
      const type = response.headers.get("content-type") || "";
      payload = type.includes("application/json") ? await response.json() : null;
    } catch (_error) {
      set("error", "Brak połączenia z serwerem. Zmiany pozostają w edytorze – ponów zapis.");
      return false;
    }
    if (!payload) {
      set("error", "Sesja mogła wygasnąć. Zaloguj się w nowej karcie i ponów zapis – zmiany pozostają w edytorze.");
      return false;
    }
    if (response.ok && payload.status === "saved") {
      revision = payload.revision || revision;
      lastSavedAt = new Date();
      serverErrors = [];
      applyServerIds(payload.fields, sentFields);
      set(store.dirty ? "dirty" : "saved");
      return true;
    }
    if (payload.status === "conflict") {
      if (force) revision = payload.revision || revision;
      set("conflict", payload.message || SAVE_STATES.conflict);
      editor.conflictRevision = payload.revision || "";
      return false;
    }
    if (payload.status === "readonly") {
      set("readonly", payload.message || SAVE_STATES.readonly);
      return false;
    }
    serverErrors = payload.errors || [];
    set("error", serverErrors[0] || "Serwer odrzucił zapis.");
    return false;
  };

  const save = async (options = {}) => {
    window.clearTimeout(timer);
    if (locked() && !options.force) return false;
    if (inFlight) {
      again = true;
      return inFlight;
    }
    inFlight = perform(options);
    const result = await inFlight;
    inFlight = null;
    if (again) {
      again = false;
      if (store.dirty && !locked()) return save();
    }
    return result;
  };

  const schedule = () => {
    if (locked()) return;
    if (!store.dirty) {
      if (!inFlight) set("saved");
      return;
    }
    if (state !== "saving") set(state === "error" || state === "invalid" ? state : "dirty", message);
    if (!editor.autosave) return;
    window.clearTimeout(timer);
    timer = window.setTimeout(() => save(), debounceMs);
  };

  window.addEventListener("beforeunload", (event) => {
    if (store.dirty || inFlight) {
      event.preventDefault();
      event.returnValue = "";
    }
  });

  return {
    schedule,
    save,
    /* Świadome nadpisanie po konflikcie: przyjmujemy rewizję serwera i zapisujemy własny stan. */
    overwrite() {
      revision = editor.conflictRevision || revision;
      set("dirty");
      return save({ force: true });
    },
    get state() {
      return state;
    },
    get message() {
      return message;
    },
    get lastSavedAt() {
      return lastSavedAt;
    },
    get revision() {
      return revision;
    },
    idsByName,
    serialize: () => serializeForSave(store.fields, idsByName),
  };
}
