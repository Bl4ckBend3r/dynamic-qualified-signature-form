"""Sandbox Jinja dla szablonów edytowanych przez administratorów, z limitem kosztownych operatorów.

``SandboxedEnvironment`` blokuje dostęp do atrybutów, ale nie ogranicza ``'a' * 10**9``
ani potęgowania dużych liczb — szablon mógłby wyczerpać pamięć/CPU workera (CWE-400).
"""
from __future__ import annotations

import operator
from typing import Any

from jinja2.exceptions import SecurityError
from jinja2.sandbox import SandboxedEnvironment

MAX_SEQUENCE_RESULT = 100_000
MAX_EXPONENT = 64
MAX_INT_BITS = 4096


def _sequence_length(value: Any) -> int | None:
    return len(value) if isinstance(value, (str, bytes, list, tuple)) else None


class LimitedSandboxedEnvironment(SandboxedEnvironment):
    intercepted_binops = frozenset({"*", "**"})

    def call_binop(self, context, operator_name: str, left: Any, right: Any) -> Any:
        if operator_name == "**":
            if isinstance(right, (int, float)) and abs(right) > MAX_EXPONENT:
                raise SecurityError("Wykładnik w szablonie jest zbyt duży.")
            return operator.pow(left, right)
        if operator_name == "*":
            for sequence, count in ((left, right), (right, left)):
                length = _sequence_length(sequence)
                if length is not None and isinstance(count, int) and length * max(count, 0) > MAX_SEQUENCE_RESULT:
                    raise SecurityError("Wynik operacji w szablonie jest zbyt duży.")
            if isinstance(left, int) and isinstance(right, int) and left.bit_length() + right.bit_length() > MAX_INT_BITS:
                raise SecurityError("Wynik operacji w szablonie jest zbyt duży.")
            return operator.mul(left, right)
        return super().call_binop(context, operator_name, left, right)
