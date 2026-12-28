"""Shared readers for tests that inspect stylesheets and rendered HTML."""
from __future__ import annotations

from pathlib import Path
import re

_IMPORT = re.compile(r'@import\s+url\(["\']?([^"\')]+)["\']?\)\s*;')


def read_css(path: str | Path) -> str:
    """Stylesheet with local ``@import`` rules inlined in cascade order."""
    path = Path(path)
    return _IMPORT.sub(lambda match: read_css(path.parent / match[1]), path.read_text(encoding="utf-8"))


def squash(source: str) -> str:
    """Source without line breaks, indentation and trailing commas added by formatters."""
    source = re.sub(r"\s+", " ", source)
    return re.sub(r",? ?([)\]}>])", r"\1", re.sub(r"([(\[]) ", r"\1", source))


def csrf_token(html: str) -> str:
    """Value of the first CSRF field, whatever whitespace separates its attributes."""
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert match, "Brak pola csrf_token z wartością"
    return match[1]
