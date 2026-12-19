/*
 * Jedno źródło prawdy dla treści dokumentu i historii zmian.
 *
 * Bloki są niezmienne, więc krok historii przechowuje tylko tablicę referencji: cofnięcie odtwarza
 * dokładnie poprzednie obiekty, a pamięć rośnie o zmienione bloki, nie o kopie całego dokumentu.
 */
import { serializeDocument } from "./model.js";

export const HISTORY_LIMIT = 200;
const GROUP_WINDOW_MS = 1000;

export function createStore({ meta, entries }) {
  // anchorKey: drugi koniec zaznaczenia wielu bloków; null oznacza jeden aktywny blok.
  let state = { entries, selection: null, activeKey: null, anchorKey: null };
  let savedEntries = entries;
  let savedJson = serializeDocument(meta, entries);
  let json = savedJson;
  let group = null;
  const undoStack = [];
  const redoStack = [];
  const listeners = new Set();
  const emit = (change) => listeners.forEach((listener) => listener(change));
  const snapshot = (label) => ({ ...state, label });

  const replace = (next) => {
    const changed = next.entries !== state.entries;
    state = next;
    if (changed) json = serializeDocument(meta, state.entries);
  };

  function travel(from, to, kind) {
    const step = from.pop();
    if (!step) return null;
    to.push(snapshot(step.label));
    const { label, ...next } = step;
    group = null;
    replace(next);
    emit({ kind: "document", history: kind, label });
    return label;
  }

  return {
    get entries() {
      return state.entries;
    },
    get selection() {
      return state.selection;
    },
    get activeKey() {
      return state.activeKey;
    },
    get anchorKey() {
      return state.anchorKey;
    },
    /* Klucze zaznaczonych bloków w kolejności dokumentu. */
    get selectedKeys() {
      const { entries: all, activeKey, anchorKey } = state;
      if (anchorKey === null || anchorKey === activeKey) return activeKey === null ? [] : [activeKey];
      const [from, to] = [anchorKey, activeKey].map((key) => all.findIndex((entry) => entry._key === key));
      if (from < 0 || to < 0) return to < 0 ? [] : [activeKey];
      return all.slice(Math.min(from, to), Math.max(from, to) + 1).map((entry) => entry._key);
    },
    get json() {
      return json;
    },
    get dirty() {
      return state.entries !== savedEntries && json !== savedJson;
    },
    get canUndo() {
      return undoStack.length > 0;
    },
    get canRedo() {
      return redoStack.length > 0;
    },
    meta,
    subscribe(listener) {
      listeners.add(listener);
    },
    serialize: (blocks) => serializeDocument(meta, blocks),
    /* group łączy kolejne znaki w jeden krok cofania. */
    commit(nextEntries, { label, selection = null, activeKey = state.activeKey, anchorKey = null, group: nextGroup = null, origin = "command" }) {
      if (nextEntries === state.entries) return false;
      const now = Date.now();
      const continues = nextGroup !== null && group?.name === nextGroup && now - group.time < GROUP_WINDOW_MS;
      if (!continues) {
        undoStack.push(snapshot(label));
        if (undoStack.length > HISTORY_LIMIT) undoStack.shift();
      }
      redoStack.length = 0;
      group = nextGroup === null ? null : { name: nextGroup, time: now };
      replace({ entries: nextEntries, selection, activeKey, anchorKey });
      emit({ kind: "document", origin, label });
      return true;
    },
    select(selection, activeKey = selection?.key ?? state.activeKey) {
      const moved = activeKey !== state.activeKey || state.anchorKey !== null;
      // Przeniesienie karetki kończy grupę: kolejne pisanie to osobny krok cofania.
      if (selection && state.selection && (selection.path !== state.selection.path || selection.start !== state.selection.start)) group = null;
      state = { ...state, selection, activeKey, anchorKey: null };
      emit({ kind: "selection", moved });
    },
    selectRange(anchorKey, activeKey) {
      group = null;
      state = { ...state, selection: null, activeKey, anchorKey: anchorKey === activeKey ? null : anchorKey };
      emit({ kind: "selection", moved: true });
    },
    undo: () => travel(undoStack, redoStack, "undo"),
    redo: () => travel(redoStack, undoStack, "redo"),
    /* Zmiany wprowadzone w trakcie zapisu pozostają niezapisane. */
    markSaved(entriesSent) {
      savedEntries = entriesSent;
      savedJson = serializeDocument(meta, entriesSent);
      group = null;
      emit({ kind: "saved" });
    },
    historySizes: () => ({ undo: undoStack.length, redo: redoStack.length }),
  };
}
