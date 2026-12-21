/*
 * Stan układu: płaski słownik tekstowych wartości pól. Historia przechowuje niezmienne migawki,
 * a kolejne zmiany tego samego pola (ruch suwaka, pisanie) łączą się w jeden krok.
 */
const HISTORY_LIMIT = 100;
const GROUP_MS = 900;

export function createStore(initial) {
  let values = Object.freeze({ ...initial });
  let saved = values;
  let past = [];
  let future = [];
  let group = "";
  let groupTime = 0;
  const listeners = new Set();

  const differs = (a, b) => Object.keys(a).some((key) => a[key] !== b[key]);
  const emit = () => listeners.forEach((listener) => listener(values));
  const move = (from, to) => {
    if (!from.length) return;
    to.push(values);
    values = from.pop();
    group = "";
    emit();
  };

  return {
    get values() {
      return values;
    },
    get saved() {
      return saved;
    },
    get dirty() {
      return differs(values, saved);
    },
    get canUndo() {
      return past.length > 0;
    },
    get canRedo() {
      return future.length > 0;
    },
    subscribe(listener) {
      listeners.add(listener);
    },
    set(patch, groupName = "") {
      const next = { ...values, ...patch };
      if (!differs(next, values)) return false;
      const now = Date.now();
      const joined = groupName && groupName === group && now - groupTime < GROUP_MS;
      if (!joined) past = [...past.slice(1 - HISTORY_LIMIT), values];
      future = [];
      values = Object.freeze(next);
      group = groupName;
      groupTime = now;
      emit();
      return true;
    },
    closeGroup() {
      group = "";
    },
    undo: () => move(past, future),
    redo: () => move(future, past),
    markSaved(snapshot) {
      saved = snapshot;
      emit();
    },
  };
}
