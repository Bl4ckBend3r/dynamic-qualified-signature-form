/*
 * Stan edytora: pola, zaznaczenie, historia zmian i znacznik "brudnego" stanu.
 * Historia przechowuje referencje do niemutowalnych tablic pól (współdzielona struktura),
 * łączy kolejne zmiany tego samego tekstu w jedną operację i ma ograniczoną długość.
 */
export const HISTORY_LIMIT = 100;
const GROUP_WINDOW_MS = 1200;

export function createStore(initialFields, { now = () => Date.now() } = {}) {
  let fields = initialFields;
  let selectedKey = initialFields[0]?._key || null;
  let savedFields = initialFields;
  const undoStack = [];
  const redoStack = [];
  let lastGroup = null;
  const listeners = new Set();

  const emit = (change) => listeners.forEach((listener) => listener(change));

  const store = {
    get fields() {
      return fields;
    },
    get selectedKey() {
      return selectedKey;
    },
    get dirty() {
      return fields !== savedFields;
    },
    get canUndo() {
      return undoStack.length > 0;
    },
    get canRedo() {
      return redoStack.length > 0;
    },
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    /*
     * kind: "structure" (kolejność, dodanie, usunięcie) albo "field" (właściwości jednego pola).
     * group: klucz łączenia zmian (np. "label:<key>") – kolejne zmiany w oknie czasu
     * tworzą jeden wpis historii.
     */
    commit(nextFields, { kind = "structure", key = null, group = null, label = "", select } = {}) {
      if (nextFields === fields && select === undefined) return;
      const timestamp = now();
      const merge = group && lastGroup && lastGroup.group === group && timestamp - lastGroup.at < GROUP_WINDOW_MS;
      if (!merge && nextFields !== fields) {
        undoStack.push({ fields, selectedKey, label });
        if (undoStack.length > HISTORY_LIMIT) undoStack.shift();
      }
      if (nextFields !== fields) redoStack.length = 0;
      lastGroup = group ? { group, at: timestamp } : null;
      fields = nextFields;
      if (select !== undefined) selectedKey = select;
      emit({ kind, key, label, history: true });
    },
    select(key) {
      if (key === selectedKey) return;
      selectedKey = key;
      lastGroup = null;
      emit({ kind: "selection", key });
    },
    breakGroup() {
      lastGroup = null;
    },
    undo() {
      const entry = undoStack.pop();
      if (!entry) return null;
      redoStack.push({ fields, selectedKey, label: entry.label });
      fields = entry.fields;
      selectedKey = entry.selectedKey;
      lastGroup = null;
      emit({ kind: "structure", key: null, label: entry.label, history: true, undo: true });
      return entry.label;
    },
    redo() {
      const entry = redoStack.pop();
      if (!entry) return null;
      undoStack.push({ fields, selectedKey, label: entry.label });
      fields = entry.fields;
      selectedKey = entry.selectedKey;
      lastGroup = null;
      emit({ kind: "structure", key: null, label: entry.label, history: true, redo: true });
      return entry.label;
    },
    /* Zmiana spoza historii (np. identyfikatory nadane przez serwer po zapisie). */
    replaceSilently(nextFields, { markSaved = false } = {}) {
      const wasSaved = fields === savedFields;
      fields = nextFields;
      if (markSaved || wasSaved) savedFields = nextFields;
      emit({ kind: "structure", key: null, silent: true });
    },
    markSaved(snapshot) {
      savedFields = snapshot;
      emit({ kind: "saved" });
    },
    historySizes() {
      return { undo: undoStack.length, redo: redoStack.length };
    },
  };
  return store;
}
