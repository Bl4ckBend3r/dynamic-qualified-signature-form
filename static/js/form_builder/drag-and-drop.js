/*
 * Przeciąganie pól i komponentów z biblioteki.
 * Alternatywa klawiaturowa: Alt+↑/↓ na karcie pola oraz przyciski paska operacji.
 */
const EDGE = 64;

export function initializeDragAndDrop(canvas, { moveField, addField, addNestedField, moveNestedField, sectionOf }) {
  let payload = null;
  let marker = null;
  let scrollFrame = null;
  let scrollSpeed = 0;
  const scroller = canvas.closest("[data-canvas-scroll]");

  const clearMarker = () => {
    canvas.querySelectorAll(".is-drop-before, .is-drop-after, .is-drop-target").forEach((element) =>
      element.classList.remove("is-drop-before", "is-drop-after", "is-drop-target", "is-drop-horizontal"),
    );
    marker = null;
  };

  const stopScroll = () => {
    if (scrollFrame) window.cancelAnimationFrame(scrollFrame);
    scrollFrame = null;
    scrollSpeed = 0;
  };
  const autoScroll = (clientY) => {
    if (!scroller) return;
    const bounds = scroller.getBoundingClientRect();
    if (clientY < bounds.top + EDGE) scrollSpeed = -Math.ceil((bounds.top + EDGE - clientY) / 4);
    else if (clientY > bounds.bottom - EDGE) scrollSpeed = Math.ceil((clientY - (bounds.bottom - EDGE)) / 4);
    else scrollSpeed = 0;
    if (scrollSpeed && !scrollFrame) {
      const step = () => {
        if (!scrollSpeed) {
          scrollFrame = null;
          return;
        }
        scroller.scrollTop += scrollSpeed;
        scrollFrame = window.requestAnimationFrame(step);
      };
      scrollFrame = window.requestAnimationFrame(step);
    }
  };

  const placement = (item, event) => {
    const rect = item.getBoundingClientRect();
    const horizontal = Number(item.style.getPropertyValue("--field-span") || 12) < 12;
    const after = horizontal ? event.clientX > rect.left + rect.width / 2 : event.clientY > rect.top + rect.height / 2;
    item.classList.add(after ? "is-drop-after" : "is-drop-before");
    item.classList.toggle("is-drop-horizontal", horizontal);
    return after;
  };

  document.addEventListener("dragstart", (event) => {
    const paletteButton = event.target.closest?.("[data-add-field]");
    if (paletteButton) {
      payload = `new:${paletteButton.dataset.addField}`;
      return;
    }
    const item = event.target.closest?.("[data-field-key]");
    if (!item || !canvas.contains(item)) return;
    payload = item.dataset.parentGroupKey
      ? `nested:${item.dataset.parentGroupKey}:${item.dataset.fieldKey}`
      : `field:${item.dataset.fieldKey}`;
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", payload);
    item.classList.add("is-dragging");
  });

  document.addEventListener("dragend", () => {
    payload = null;
    stopScroll();
    canvas.querySelectorAll(".is-dragging").forEach((element) => element.classList.remove("is-dragging"));
    clearMarker();
  });

  canvas.addEventListener("dragover", (event) => {
    if (!payload) return;
    autoScroll(event.clientY);
    const groupItem = event.target.closest('[data-field-type="repeatable_group"][data-field-key]:not([data-nested-field])');
    const isNew = payload.startsWith("new:");
    const isNested = payload.startsWith("nested:");

    if (groupItem && ((isNew && payload !== "new:repeatable_group") || (isNested && payload.split(":")[1] === groupItem.dataset.fieldKey))) {
      event.preventDefault();
      event.stopPropagation();
      event.dataTransfer.dropEffect = isNew ? "copy" : "move";
      clearMarker();
      groupItem.classList.add("is-drop-target");
      const groupKey = groupItem.dataset.fieldKey;
      const nestedItem = event.target.closest('[data-nested-field="true"]');
      if (nestedItem && nestedItem.dataset.parentGroupKey === groupKey) {
        const after = placement(nestedItem, event);
        marker = { type: "nested", groupKey, index: Number(nestedItem.dataset.fieldIndex) + (after ? 1 : 0) };
      } else {
        marker = { type: "nested", groupKey, index: groupItem.querySelectorAll('[data-nested-field="true"]').length };
      }
      return;
    }
    if (isNested) return;

    event.preventDefault();
    event.dataTransfer.dropEffect = isNew ? "copy" : "move";
    clearMarker();
    let item = event.target.closest("[data-field-key]");
    if (item?.dataset.parentGroupKey) item = item.closest('[data-field-type="repeatable_group"]');
    if (item) {
      const after = placement(item, event);
      const index = Number(item.dataset.fieldIndex) + (after ? 1 : 0);
      marker = { type: "top", index, section: sectionOf(item.dataset.fieldKey) };
      return;
    }
    const section = event.target.closest(".fb-section");
    if (section) {
      section.classList.add("is-drop-target");
      const add = section.querySelector("[data-section-add]");
      marker = { type: "top", index: Number(add?.dataset.sectionAdd ?? 0), section: section.dataset.sectionName || "" };
      return;
    }
    marker = { type: "top", index: Number.MAX_SAFE_INTEGER, section: null };
  });

  canvas.addEventListener("dragleave", (event) => {
    if (!canvas.contains(event.relatedTarget)) stopScroll();
  });

  canvas.addEventListener("drop", (event) => {
    if (!payload || !marker) return;
    event.preventDefault();
    event.stopPropagation();
    const current = marker;
    const source = payload;
    clearMarker();
    stopScroll();
    if (current.type === "nested") {
      if (source.startsWith("new:")) addNestedField(current.groupKey, source.slice(4), current.index);
      else if (source.startsWith("nested:")) moveNestedField(current.groupKey, source.split(":")[2], current.index);
      return;
    }
    if (source.startsWith("new:")) addField(source.slice(4), { index: current.index, section: current.section });
    else if (source.startsWith("field:")) moveField(source.slice(6), { index: current.index, section: current.section });
  });
}
