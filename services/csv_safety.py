"""Neutralising spreadsheet formulas in exported CSV cells (CWE-1236)."""
from __future__ import annotations

from typing import Any

_IGNORED_PREFIX = "".join(chr(code) for code in range(33)) + "\u00a0\ufeff\u200b\u200c\u200d"
# Excel also evaluates the full-width variants.
_FORMULA_STARTS = ("=", "+", "-", "@", "\uff1d", "\uff0b", "\uff0d", "\uff20")


def csv_safe(value: Any) -> str:
    """Text safe to open in a spreadsheet, also after white space and zero-width characters."""
    text = "" if value is None else str(value)
    if text.lstrip(_IGNORED_PREFIX).startswith(_FORMULA_STARTS) or text.startswith(("\t", "\r", "\n")):
        return "'" + text
    return text
