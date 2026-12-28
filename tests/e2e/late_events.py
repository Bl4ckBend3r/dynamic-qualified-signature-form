"""Deterministic replay of a busy browser: ``selectionchange`` is queued and may come late."""
from contextlib import contextmanager

_HOLD = """() => {
    window.__held = 0;
    window.__hold = (event) => { if (event.isTrusted) { event.stopImmediatePropagation(); window.__held += 1; } };
    window.addEventListener("selectionchange", window.__hold, true);
}"""
_RELEASE = """() => new Promise((resolve) => requestAnimationFrame(() => setTimeout(() => {
    window.removeEventListener("selectionchange", window.__hold, true);
    if (window.__held) document.dispatchEvent(new Event("selectionchange"));
    resolve(window.__held);
})))"""


@contextmanager
def late_selectionchange(page):
    """Deliver the ``selectionchange`` events of the block only after it, as one event."""
    page.evaluate(_HOLD)
    yield
    assert page.evaluate(_RELEASE), "the browser queued no selectionchange, so nothing was tested"
