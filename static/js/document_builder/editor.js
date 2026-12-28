/*
 * Obsługa pisania, klawiatury, schowka i przeciągania na stronie dokumentu.
 * Zwykłe znaki wpisuje przeglądarka (IME, sprawdzanie pisowni), a model jest aktualizowany natychmiast w zdarzeniu input.
 * Operacje zmieniające budowę dokumentu wykonują polecenia na modelu.
 */
import { blockIsLossy, holderKind, plainRun, readText, tokenRanges, writeRuns } from "./model.js";
import { indexOfKey, updateBlock } from "./operations.js";
import { caretRect, matchesRuns, readDom, readOffsets, writeOffsets } from "./text-dom.js";
import { blocksFromClipboard } from "./clipboard.js";
import { readBlocks, writeBlocks } from "./block-clipboard.js";

const NATIVE_MARKS = { formatBold: "bold", formatItalic: "italic", formatUnderline: "underline" };

export function createEditor({ container, store, view, commands, notify, allowedTypes, readonly }) {
  let composing = false;
  // Przeciąganie myszą przez kilka bloków: blok początkowy i informacja, czy zaznaczenie już go opuściło.
  let sweep = null;
  let plainPaste = false;

  const fieldOf = (node) => {
    const located = view.locate(node);
    return located?.element?.isContentEditable ? located : null;
  };

  function readSelection() {
    const located = fieldOf(window.getSelection()?.anchorNode);
    const offsets = located && readOffsets(located.element);
    return offsets ? { key: located.key, path: located.path, ...offsets } : null;
  }

  function focusSelection({ key, path, start, end = start }) {
    const element = view.field(key, path);
    if (!element?.isContentEditable) return;
    if (document.activeElement !== element) element.focus({ preventScroll: true });
    const current = readOffsets(element);
    if (current?.start !== start || current?.end !== end) writeOffsets(element, start, end);
    const rect = caretRect(element);
    const pane = container.closest("[data-builder-editor-pane]");
    if (!pane || !rect) return;
    const bounds = pane.getBoundingClientRect();
    const margin = 70;
    if (rect.top < bounds.top + margin) pane.scrollTop -= bounds.top + margin - rect.top;
    else if (rect.bottom > bounds.bottom - margin) pane.scrollTop += rect.bottom - bounds.bottom + margin;
  }

  /* Przenosi do modelu tekst wpisany przez przeglądarkę. */
  function syncField(element) {
    const located = view.locate(element);
    if (!located?.path) return;
    const single = holderKind(located.path) !== "rich";
    const runs = single ? readDom(element).map((run) => plainRun(run.text.replace(/\n/g, " "))) : readDom(element);
    const offsets = readOffsets(element);
    const canonical = matchesRuns(element, runs);
    if (canonical || composing) view.acknowledge(element, runs);
    const selection = offsets ? { key: located.key, path: located.path, ...offsets } : store.selection;
    store.commit(updateBlock(store.entries, located.key, (block) => writeRuns(block, located.path, runs)), {
      label: "Wpisywanie tekstu",
      selection,
      activeKey: located.key,
      group: `${located.key}:${located.path}`,
      origin: "typing",
    });
    if (canonical || composing) return;
    // Np. ręcznie dopisana zmienna: pole trzeba odtworzyć, ale karetka zostaje w tym samym miejscu tekstu.
    view.repaint(element, runs);
    if (offsets && document.activeElement === element) writeOffsets(element, offsets.start, offsets.end);
  }

  function neighbour(element, delta) {
    const fields = [...container.querySelectorAll("[data-builder-field][contenteditable=true]")];
    return fields[fields.indexOf(element) + delta] || null;
  }

  function moveTo(element, atEnd) {
    const located = element && view.locate(element);
    if (!located) return;
    const block = store.entries[indexOfKey(store.entries, located.key)].data;
    const offset = atEnd ? readText(block, located.path).length : 0;
    focusSelection({ key: located.key, path: located.path, start: offset });
  }

  function handleArrows(event, located) {
    if (event.shiftKey || event.altKey || event.ctrlKey || event.metaKey) return;
    const offsets = readOffsets(located.element);
    if (!offsets || offsets.start !== offsets.end) return;
    const length = readText(commands.entry(located.key).data, located.path).length;
    const bounds = located.element.getBoundingClientRect();
    const rect = caretRect(located.element);
    const line = Math.min(rect.height || 18, 40) * 0.8;
    const back = (event.key === "ArrowLeft" && offsets.start === 0) || (event.key === "ArrowUp" && (offsets.start === 0 || rect.top - bounds.top < line));
    const forward = (event.key === "ArrowRight" && offsets.start === length) || (event.key === "ArrowDown" && (offsets.start === length || bounds.bottom - rect.bottom < line));
    if (!back && !forward) return;
    const [root, row, column] = located.path.split(".");
    const vertical = root === "rows" && /Up|Down/.test(event.key) && view.field(located.key, `rows.${Number(row) + (back ? -1 : 1)}.${column}`);
    const next = vertical || neighbour(located.element, back ? -1 : 1);
    if (!next) return;
    event.preventDefault();
    moveTo(next, back);
  }

  /* ---------- Zaznaczanie wielu bloków ---------- */

  function selectBlocks(anchorKey, activeKey) {
    window.getSelection()?.removeAllRanges();
    const node = view.blockNode(activeKey);
    node?.focus({ preventScroll: true });
    store.selectRange(anchorKey, activeKey);
    node?.scrollIntoView({ block: "nearest" });
  }

  const selectAll = () => store.entries.length && selectBlocks(store.entries[0]._key, store.entries.at(-1)._key);

  function stepBlock(key, delta, extend) {
    const next = store.entries[indexOfKey(store.entries, key) + delta];
    if (!next) return;
    if (extend) selectBlocks(store.anchorKey ?? key, next._key);
    else selectBlocks(next._key, next._key);
  }

  container.addEventListener("pointermove", (event) => {
    if (!sweep || !(event.buttons & 1)) return;
    const over = view.locate(event.target)?.key;
    if (!over || (!sweep.active && over === sweep.key) || (sweep.active && over === store.activeKey)) return;
    sweep.active = true;
    container.classList.add("is-sweeping");
    selectBlocks(sweep.key, over);
  });
  document.addEventListener("pointerup", () => {
    if (sweep?.active) window.getSelection()?.removeAllRanges();
    sweep = null;
    container.classList.remove("is-sweeping");
  });

  container.addEventListener("focusin", (event) => {
    const located = view.locate(event.target);
    if (store.anchorKey !== null && located && !located.element && located.key === store.activeKey) return;
    if (located) store.select(readSelection() || (located.key === store.selection?.key ? store.selection : null), located.key);
  });

  container.addEventListener("pointerdown", (event) => {
    const located = view.locate(event.target);
    if (!located || event.target.closest("button, input, select, summary, [data-builder-drag-block]")) return;
    if (event.shiftKey && store.activeKey !== null && located.key !== (store.anchorKey ?? store.activeKey)) {
      event.preventDefault();
      selectBlocks(store.anchorKey ?? store.activeKey, located.key);
      return;
    }
    if (event.button === 0 && event.pointerType === "mouse" && !event.shiftKey) sweep = { key: located.key, active: false };
    if (!located.element) {
      store.select(null, located.key);
      return;
    }
    // Kliknięcie zmiennej zaznacza ją całą, dzięki czemu można ją usunąć albo zastąpić inną.
    const token = event.target.closest("[data-builder-token]");
    if (!token || !located.element.isContentEditable) return;
    event.preventDefault();
    const range = document.createRange();
    range.selectNode(token);
    located.element.focus({ preventScroll: true });
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
  });

  // Anulowanie pointerdown nie zatrzymuje domyślnego zaznaczania, które zaczyna się w mousedown.
  container.addEventListener("mousedown", (event) => {
    if (event.shiftKey && store.anchorKey !== null && view.locate(event.target)) event.preventDefault();
  });

  document.addEventListener("selectionchange", () => {
    if (composing || sweep?.active) return;
    const selection = readSelection();
    // Po Escape lub wklejeniu bloków fokus jest na bloku, a karetka zostaje w starym polu. Spóźnione zdarzenie
    // z tego pola nie może zmienić wskazanych bloków: kolejne polecenie dotyczyłoby innego miejsca.
    if (!selection || view.field(selection.key, selection.path) !== document.activeElement) return;
    const previous = store.selection;
    if (previous && ["key", "path", "start", "end"].every((name) => previous[name] === selection[name])) return;
    commands.clearPendingMarks();
    store.select(selection);
  });

  container.addEventListener("compositionstart", () => {
    composing = true;
  });
  container.addEventListener("compositionend", (event) => {
    composing = false;
    if (fieldOf(event.target)) syncField(event.target);
  });

  container.addEventListener("input", (event) => {
    if (event.target.matches("[data-builder-field]")) syncField(event.target);
  });

  container.addEventListener("beforeinput", (event) => {
    const located = fieldOf(event.target);
    if (!located) return;
    const { inputType } = event;
    if (NATIVE_MARKS[inputType]) {
      event.preventDefault();
      commands.toggleMark(NATIVE_MARKS[inputType]);
      return;
    }
    if (inputType === "historyUndo" || inputType === "historyRedo") {
      event.preventDefault();
      if (inputType === "historyUndo") store.undo();
      else store.redo();
      return;
    }
    if (/^(format|insertFromDrop|deleteByDrag|insertOrderedList|insertUnorderedList|insertHorizontalRule|insertLink)/.test(inputType)) {
      event.preventDefault();
      return;
    }
    if (composing || event.isComposing) return;
    if (inputType === "insertParagraph") {
      event.preventDefault();
      commands.splitBlock();
    } else if (inputType === "insertLineBreak") {
      event.preventDefault();
      if (holderKind(located.path) === "rich") commands.insertText("\n", { label: "Nowy wiersz tekstu" });
    } else if (inputType === "insertText" && commands.pendingMarks && event.data) {
      event.preventDefault();
      commands.insertText(event.data, { group: `${located.key}:${located.path}` });
    } else if (/^delete/.test(inputType)) deleteToken(event, located, inputType);
  });

  /* Zmienna jest usuwana w całości, także gdy przeglądarka usunęłaby tylko jej część. */
  function deleteToken(event, located, inputType) {
    const offsets = readOffsets(located.element);
    if (!offsets || offsets.start !== offsets.end) return;
    const block = commands.entry(located.key).data;
    const backward = /Backward$/.test(inputType);
    const token = tokenRanges(readText(block, located.path)).find((range) => (backward ? range.end : range.start) === offsets.start);
    if (!token) return;
    event.preventDefault();
    store.select({ key: located.key, path: located.path, start: token.start, end: token.end });
    writeOffsets(located.element, token.start, token.end);
    commands.insertText("", { label: "Usunięcie zmiennej" });
  }

  container.addEventListener("keydown", (event) => {
    if (composing || event.isComposing) return;
    const article = view.locate(event.target);
    if (!article) return;
    if (event.altKey && event.shiftKey && (event.key === "ArrowUp" || event.key === "ArrowDown")) {
      event.preventDefault();
      commands.moveBy(event.key === "ArrowUp" ? -1 : 1, article.key);
      if (!article.element) view.blockNode(article.key)?.focus();
      return;
    }
    const located = fieldOf(event.target);
    if (!located) {
      if (event.target !== view.blockNode(article.key)) return;
      if ((event.key === "ArrowUp" || event.key === "ArrowDown") && !event.ctrlKey && !event.metaKey && !event.altKey) {
        event.preventDefault();
        stepBlock(article.key, event.key === "ArrowUp" ? -1 : 1, event.shiftKey);
        return;
      }
      if (event.key.toLowerCase() === "a" && (event.ctrlKey || event.metaKey)) {
        event.preventDefault();
        selectAll();
        return;
      }
      if (event.key === "Escape" && store.anchorKey !== null) {
        event.preventDefault();
        event.stopPropagation();
        store.select(null, article.key);
        return;
      }
      if (event.key === "Enter") {
        event.preventDefault();
        moveTo(event.target.querySelector("[data-builder-field][contenteditable=true]"), false);
      } else if (event.key === "Delete" || event.key === "Backspace") {
        event.preventDefault();
        commands.remove(article.key);
        view.blockNode(store.activeKey)?.focus();
      }
      return;
    }
    if (event.key.toLowerCase() === "a" && (event.ctrlKey || event.metaKey) && !event.shiftKey) {
      // Pierwsze Ctrl+A zaznacza pole, drugie cały dokument.
      const offsets = readOffsets(located.element);
      if (offsets?.start !== 0 || offsets.end !== readText(commands.entry(located.key).data, located.path).length) return;
      event.preventDefault();
      selectAll();
    } else if (event.key === "Tab" && !event.ctrlKey && !event.altKey) {
      if (located.path.startsWith("items.")) {
        event.preventDefault();
        commands.changeLevel(event.shiftKey ? -1 : 1);
      } else if (located.path.startsWith("rows.")) {
        event.preventDefault();
        commands.nextCell(event.shiftKey ? -1 : 1);
      }
    } else if (event.key === "Escape") {
      // Wyjście z pola: z poziomu bloku Tab działa zwyczajnie, więc klawiatura nie zostaje uwięziona.
      event.preventDefault();
      event.stopPropagation();
      view.blockNode(located.key)?.focus({ preventScroll: true });
    } else if (event.key === "Backspace" && !event.ctrlKey && !event.metaKey) {
      const offsets = readOffsets(located.element);
      if (offsets?.start === 0 && offsets.end === 0 && commands.mergeBackward()) event.preventDefault();
    } else if (event.key === "Delete" && !event.ctrlKey && !event.metaKey) {
      if (commands.mergeForward()) event.preventDefault();
    } else if (event.key.startsWith("Arrow")) handleArrows(event, located);
    else if (event.key.toLowerCase() === "v" && event.shiftKey && (event.ctrlKey || event.metaKey)) {
      plainPaste = true;
      window.setTimeout(() => {
        plainPaste = false;
      }, 500);
    }
  });

  /* Bez zaznaczonego tekstu kopiowane są całe bloki: zaznaczone albo ten, na którym jest fokus. */
  function copyBlocks(event) {
    if (!commands.isMulti() && (store.activeKey === null || window.getSelection()?.isCollapsed === false || document.activeElement !== view.blockNode(store.activeKey))) return false;
    event.preventDefault();
    const blocks = commands.selectedBlocks();
    writeBlocks(event.clipboardData, blocks);
    return blocks.length;
  }
  // Bez zaznaczonego tekstu przeglądarka może wysłać zdarzenie schowka do <body>, dlatego nasłuch jest na dokumencie.
  const ownsClipboard = (event) => container.contains(event.target) || container.contains(document.activeElement);
  document.addEventListener("copy", (event) => {
    const count = ownsClipboard(event) && copyBlocks(event);
    if (count) notify(`Skopiowano bloki: ${count}. Możesz je wkleić także w innym dokumencie.`);
  });
  document.addEventListener("cut", (event) => {
    if (readonly || !ownsClipboard(event) || !copyBlocks(event)) return;
    commands.remove();
    view.blockNode(store.activeKey)?.focus({ preventScroll: true });
  });

  document.addEventListener("paste", (event) => {
    if (readonly || !ownsClipboard(event)) return;
    const copied = plainPaste ? null : readBlocks(event.clipboardData, allowedTypes);
    const inField = fieldOf(event.target) || fieldOf(document.activeElement);
    if (!inField && document.activeElement?.matches("input, select, textarea")) return;
    event.preventDefault();
    if (copied) {
      if (commands.pasteBlocks(copied.blocks)) view.blockNode(store.activeKey)?.focus({ preventScroll: true });
      if (copied.skipped) notify(`Pominięto bloki niedostępne w tym rodzaju dokumentu: ${copied.skipped}.`, "error");
      return;
    }
    const html = plainPaste ? "" : event.clipboardData.getData("text/html");
    plainPaste = false;
    const { blocks, notes, failed } = blocksFromClipboard({ html, text: event.clipboardData.getData("text/plain") });
    if (blocks.length && inField) commands.insertBlocks(blocks);
    else if (blocks.length && commands.pasteBlocks(blocks)) view.blockNode(store.activeKey)?.focus({ preventScroll: true });
    if (notes.length) notify(notes.join(" "), failed ? "error" : "info");
  });

  /* ---------- Przeciąganie ---------- */

  let dropTarget = null;
  const clearDrop = () => {
    dropTarget?.classList.remove("is-drop-before", "is-drop-after");
    dropTarget = null;
  };
  const dragKind = (event) => ["text/agreement-variable", "text/agreement-block"].find((type) => event.dataTransfer?.types.includes(type));

  container.addEventListener("dragstart", (event) => {
    if (event.target.nodeType !== Node.ELEMENT_NODE || !event.target.closest("[data-builder-drag-block]")) {
      // Przeciąganie zaznaczonego tekstu między polami wstawiałoby niekontrolowany HTML.
      event.preventDefault();
      return;
    }
    const article = event.target.closest("[data-builder-block]");
    event.dataTransfer.setData("text/agreement-block", article.dataset.key);
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setDragImage(article, 20, 20);
  });
  container.addEventListener("dragover", (event) => {
    event.preventDefault();
    clearDrop();
    if (dragKind(event) !== "text/agreement-block") return;
    const article = event.target.closest("[data-builder-block]");
    if (!article) return;
    const bounds = article.getBoundingClientRect();
    dropTarget = article;
    article.classList.add(event.clientY < bounds.top + bounds.height / 2 ? "is-drop-before" : "is-drop-after");
  });
  container.addEventListener("dragleave", clearDrop);
  container.addEventListener("drop", (event) => {
    event.preventDefault();
    const kind = dragKind(event);
    const article = event.target.closest?.("[data-builder-block]");
    const after = dropTarget?.classList.contains("is-drop-after");
    clearDrop();
    if (kind === "text/agreement-block" && article) {
      const key = event.dataTransfer.getData(kind);
      if (commands.entry(key)) commands.moveTo(key, indexOfKey(store.entries, article.dataset.key) + (after ? 1 : 0));
      return;
    }
    const located = fieldOf(event.target);
    const text = kind ? "" : event.dataTransfer.getData("text/plain");
    if (kind !== "text/agreement-variable" && !text) return;
    if (located && !blockIsLossy(commands.entry(located.key).data)) {
      const point = document.caretPositionFromPoint?.(event.clientX, event.clientY);
      const range = document.createRange();
      if (point && located.element.contains(point.offsetNode)) range.setStart(point.offsetNode, point.offset);
      else range.selectNodeContents(located.element);
      range.collapse(Boolean(point));
      located.element.focus({ preventScroll: true });
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      store.select(readSelection());
    } else if (article) store.select(null, article.dataset.key);
    if (kind) container.dispatchEvent(new CustomEvent("builder-insert-variable", { bubbles: true, detail: event.dataTransfer.getData(kind) }));
    else commands.insertBlocks(blocksFromClipboard({ text }).blocks);
  });

  return { readSelection, focusSelection, selectBlocks };
}
