"""Validation of a platform message before it is saved, previewed or activated.

The checks use the Jinja parser and the production sandbox, not regular expressions alone.
``error`` blocks activation; ``warning`` is shown to the administrator and never blocks.
"""
from __future__ import annotations

import copy
from dataclasses import asdict, dataclass
from functools import lru_cache
import html as html_lib
import os
import re
from typing import Any, Iterable

from jinja2 import TemplateSyntaxError, meta, nodes
from jinja2.exceptions import TemplateError

from services.mail_template_service import _jinja_env, html_to_text, quiet_missing_variables, render_template_text
from services.system_mail_registry import (
    DEFAULT_TEMPLATE_FILES,
    DEFAULT_TEMPLATE_ROOT,
    MailVariable,
    SystemMailTemplateError,
    load_default_template,
    system_mail_variables,
)

MAX_SUBJECT = 500
MAX_BODY = 200_000
# Keys every message context provides besides the catalogue: action, details, documents and loop helpers.
CONTEXT_KEYS = frozenset({
    "mail_action_text", "mail_action_link_label", "mail_action_url", "mail_documents", "mail_details",
    "mail_message", "mail_message_lines", "survey_description_lines", "session_name_lines", "loop", "platform_name",
})
SAFE_SCHEMES = ("http://", "https://", "mailto:", "tel:")
UNSAFE_TAGS = ("script", "iframe", "object", "embed", "form", "input", "style", "link", "meta")
LOGO_SOURCE = re.compile(r"^(?:https?://[A-Za-z0-9.\-:\[\]]+)?/assets/logos/\d+/[\w.\-]+$")
# Function calls can loop for a very long time inside the sandbox (``range`` nested in ``range``).
ALLOWED_CALLS = frozenset()
FIELD_LABELS = {"subject": "Temat", "html_body": "Treść", "text_body": "Wersja tekstowa"}


@dataclass(frozen=True)
class Issue:
    level: str
    field: str
    code: str
    message: str
    line: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "field_label": FIELD_LABELS.get(self.field, self.field)}


def variable_kind(variable: MailVariable) -> str:
    name = variable.name
    if name.endswith(("_url", "_link")) or variable.category == "Linki":
        return "url"
    if name.endswith(("_table", "_html")) or (name.endswith("_list") and "text" not in name) or name == "available_trainings":
        return "html"
    if name.endswith("_count"):
        return "number"
    if name.endswith(("_at", "_date")) or "date" in name:
        return "date"
    return "text"


KIND_LABELS = {"url": "Adres internetowy", "html": "Fragment HTML", "number": "Liczba", "date": "Data", "text": "Tekst"}


def variable_catalog(mail_type_id: str) -> list[dict[str, Any]]:
    """Variables of one message for the editor, unique by name, in registry order."""
    seen: dict[str, dict[str, Any]] = {}
    for variable in system_mail_variables(mail_type_id):
        kind = variable_kind(variable)
        seen[variable.name] = {
            "name": variable.name,
            "label": variable.description.rstrip("."),
            "category": variable.category,
            "scope": variable.scope,
            "kind": kind,
            "kind_label": KIND_LABELS[kind],
            "example": variable.example,
            "optional": kind == "url" or "jeśli" in variable.description or "gdy" in variable.description,
        }
    return list(seen.values())


def _default_signature(mail_type_id: str) -> tuple[int, ...]:
    """Modification times of the default files: a changed file on disk invalidates the cache below."""
    directory = os.path.join(str(DEFAULT_TEMPLATE_ROOT), mail_type_id)
    signature = []
    for filename in DEFAULT_TEMPLATE_FILES:
        try:
            signature.append(os.stat(os.path.join(directory, filename)).st_mtime_ns)
        except OSError:
            signature.append(-1)
    return tuple(signature)


@lru_cache(maxsize=64)
def _default_cached(mail_type_id: str, _signature: tuple[int, ...]):
    return load_default_template(mail_type_id)


def cached_default(mail_type_id: str):
    """The default message read once per file change; a copy, so callers may modify it."""
    return copy.deepcopy(_default_cached(mail_type_id, _default_signature(mail_type_id)))


def standard_contexts(mail_type_id: str) -> list[dict[str, Any]]:
    """Synthetic render checks: complete data and data without optional values."""
    from services.mail_layout_preview_service import sample_mail_context  # the preview service builds on this module's neighbours

    try:
        default = cached_default(mail_type_id)
    except SystemMailTemplateError:
        return []
    return [sample_mail_context(mail_type_id, default, scenario=scenario) for scenario in ("standard", "minimal")]


@lru_cache(maxsize=256)
def _cached_summary(mail_type_id: str, _signature: tuple[int, ...], subject: str, html_body: str, text_body: str) -> dict[str, Any]:
    return summary(validate_template(mail_type_id, subject=subject, html_body=html_body, text_body=text_body,
                                     contexts=standard_contexts(mail_type_id)))


def cached_summary(mail_type_id: str, *, subject: str, html_body: str, text_body: str) -> dict[str, Any]:
    """Validation result for the list. Deterministic for the content and default files, so it is cached by them."""
    return copy.deepcopy(_cached_summary(mail_type_id, _default_signature(mail_type_id), subject, html_body, text_body))


@lru_cache(maxsize=64)
def _default_facts(mail_type_id: str, _signature: tuple[int, ...]) -> tuple[frozenset[str], tuple[str, ...]]:
    # The list validates every message on each visit; reading and parsing the default files once is enough.
    default = _default_cached(mail_type_id, _signature)
    catalog = variable_catalog(mail_type_id)
    allowed = frozenset({item["name"] for item in catalog} | set(default.context_defaults) | CONTEXT_KEYS)
    names = _variables(default.html_body) or set()
    kinds = {item["name"]: item["kind"] for item in catalog}
    return allowed, tuple(sorted(name for name in names if kinds.get(name) == "url"))


def allowed_variables(mail_type_id: str) -> set[str]:
    return set(_default_facts(mail_type_id, _default_signature(mail_type_id))[0])


def required_links(mail_type_id: str) -> list[str]:
    """Personal links of the default message: removing them leaves the recipient without the next step."""
    return list(_default_facts(mail_type_id, _default_signature(mail_type_id))[1])


def _parse(source: str):
    env = _jinja_env()
    last: TemplateSyntaxError | None = None
    for candidate in dict.fromkeys((source, html_lib.unescape(source))):
        try:
            return env.parse(candidate)
        except TemplateSyntaxError as exc:
            last = exc
    raise last  # type: ignore[misc]


def _variables(source: str) -> set[str] | None:
    try:
        return set(meta.find_undeclared_variables(_parse(source)))
    except TemplateSyntaxError:
        return None


def _syntax_message(exc: TemplateSyntaxError) -> str:
    text = str(exc.message or "")
    if "unexpected end of template" in text:
        return "Niedomknięty blok warunku lub pętli (brak {% endif %} albo {% endfor %})."
    if "Encountered unknown tag" in text:
        tag = re.search(r"unknown tag '([^']+)'", text)
        return f"Nieznany znacznik „{tag.group(1) if tag else ''}” lub zamknięcie bez otwarcia."
    if "expected token" in text or "unexpected" in text:
        return "Niepoprawny zapis zmiennej lub warunku (sprawdź nawiasy {{ }} i {% %})."
    return "Niepoprawna składnia szablonu."


def _check_template(field: str, source: str, allowed: set[str], issues: list[Issue]) -> set[str]:
    try:
        tree = _parse(source)
    except TemplateSyntaxError as exc:
        issues.append(Issue("error", field, "syntax", _syntax_message(exc), exc.lineno))
        return set()
    env = _jinja_env()
    for node in tree.find_all(nodes.Filter):
        if node.name not in env.filters:
            issues.append(Issue("error", field, "filter", f"Nieznany filtr „{node.name}”.", node.lineno))
    for node in tree.find_all(nodes.Test):
        if node.name not in env.tests:
            issues.append(Issue("error", field, "test", f"Nieznany warunek „{node.name}”.", node.lineno))
    for node in tree.find_all(nodes.Call):
        name = getattr(node.node, "name", "") or getattr(node.node, "attr", "")
        if name not in ALLOWED_CALLS:
            issues.append(Issue("error", field, "call", f"Wywołania funkcji („{name or 'funkcja'}”) są niedozwolone w treści wiadomości.", node.lineno))
    for node in tree.find_all((nodes.Import, nodes.FromImport, nodes.Include, nodes.Extends, nodes.Macro, nodes.CallBlock)):
        issues.append(Issue("error", field, "tag", "Dołączanie innych szablonów i makra są niedozwolone.", node.lineno))
    try:
        names = set(meta.find_undeclared_variables(tree))
    except TemplateSyntaxError:
        # Compilation also rejects unknown filters and tests, already reported above.
        return set()
    for name in sorted(names - allowed):
        issues.append(Issue("warning", field, "unknown_variable",
                            f"Zmienna „{name}” nie występuje w katalogu tej wiadomości. Jeśli nie jest polem formularza, będzie pusta."))
    return names


def _check_links(source: str, url_names: set[str], issues: list[Issue]) -> None:
    for match in re.finditer(r"(?is)<a\b[^>]*?\bhref\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", source):
        value = html_lib.unescape(match.group(1).strip("'\"")).strip()
        compact = re.sub(r"[\x00-\x20]", "", value).lower()
        line = source.count("\n", 0, match.start()) + 1
        variable = re.fullmatch(r"\{\{\s*([A-Za-z_]\w*)\s*\}\}", value)
        if variable:
            if variable.group(1) not in url_names:
                issues.append(Issue("warning", "html_body", "link_variable",
                                    f"Link używa zmiennej „{variable.group(1)}”, która nie jest adresem internetowym.", line))
            continue
        if not compact:
            issues.append(Issue("error", "html_body", "link_empty", "Link nie ma adresu.", line))
        elif compact.startswith("{{") or compact.startswith(("#", "/")):
            continue
        elif not compact.startswith(SAFE_SCHEMES):
            issues.append(Issue("error", "html_body", "link_scheme",
                                f"Niedozwolony adres „{value[:60]}”. Dozwolone: https://, http://, mailto:, tel:.", line))
    for match in re.finditer(r"(?is)<img\b[^>]*>", source):
        src = re.search(r"(?is)\bsrc\s*=\s*(\"[^\"]*\"|'[^']*')", match.group(0))
        line = source.count("\n", 0, match.start()) + 1
        if not src or not LOGO_SOURCE.match(html_lib.unescape(src.group(1).strip("'\"")).strip()):
            issues.append(Issue("error", "html_body", "image_source",
                                "Obraz może pochodzić tylko z biblioteki logo platformy.", line))
        elif not re.search(r"(?is)\balt\s*=\s*(\"[^\"]+\"|'[^']+')", match.group(0)):
            issues.append(Issue("warning", "html_body", "image_alt", "Obraz nie ma tekstu alternatywnego.", line))


def validate_template(mail_type_id: str, *, subject: str, html_body: str, text_body: str,
                      contexts: Iterable[dict[str, Any]] = ()) -> list[Issue]:
    """All problems of one system message version, errors first. ``contexts`` are synthetic render checks."""
    catalog = variable_catalog(mail_type_id)
    return check_content(
        subject=subject, html_body=html_body, text_body=text_body, allowed=allowed_variables(mail_type_id),
        url_names={item["name"] for item in catalog if item["kind"] == "url"} | {"mail_action_url"},
        required=required_links(mail_type_id), contexts=contexts,
    )


def check_content(*, subject: str, html_body: str, text_body: str, allowed: set[str], url_names: set[str],
                  required: Iterable[str] = (), contexts: Iterable[dict[str, Any]] = (),
                  text_required: bool = True, subject_level: str = "error") -> list[Issue]:
    """The checks shared by system messages and form templates; callers supply what the message may use.

    Form templates generate the text version from HTML when it is empty (``text_required=False``)
    and may be saved without a subject while they are not sent automatically (``subject_level``).
    """
    issues: list[Issue] = []
    if not subject.strip():
        issues.append(Issue(subject_level, "subject", "required", "Temat nie może być pusty."))
    if len(subject) > MAX_SUBJECT:
        issues.append(Issue("error", "subject", "length", f"Temat może mieć najwyżej {MAX_SUBJECT} znaków."))
    if "\r" in subject or "\n" in subject:
        issues.append(Issue("error", "subject", "newline", "Temat nie może zawierać podziału wiersza."))
    if not html_to_text(html_body).strip():
        issues.append(Issue("error", "html_body", "required", "Treść wiadomości jest pusta."))
    if text_required and not text_body.strip():
        issues.append(Issue("error", "text_body", "required", "Wersja tekstowa jest pusta. Użyj „Utwórz z treści”."))
    for field, value in (("html_body", html_body), ("text_body", text_body)):
        if len(value) > MAX_BODY:
            issues.append(Issue("error", field, "length", "Treść jest zbyt długa (najwyżej 200 000 znaków)."))

    used: set[str] = set()
    for field, value in (("subject", subject), ("html_body", html_body), ("text_body", text_body)):
        used |= _check_template(field, value, allowed, issues)
    syntax_ok = not any(item.code in {"syntax", "call", "tag", "filter", "test"} for item in issues)

    removed = sorted({match.lower() for match in re.findall(r"(?is)<\s*(" + "|".join(UNSAFE_TAGS) + r")\b", html_body)})
    if removed:
        issues.append(Issue("warning", "html_body", "unsafe_html",
                            "Przy zapisie zostaną usunięte niedozwolone elementy: " + ", ".join(removed) + "."))
    if re.search(r"(?is)<[^>]+\son\w+\s*=", html_body):
        issues.append(Issue("warning", "html_body", "unsafe_attribute", "Przy zapisie zostaną usunięte atrybuty zdarzeń (on…)."))
    _check_links(html_body, url_names, issues)

    for name in required:
        if name not in (_variables(html_body) or set()) and syntax_ok:
            issues.append(Issue("error", "html_body", "required_link",
                                f"Brakuje linku „{name}”, z którego odbiorca korzysta w tej wiadomości."))

    if syntax_ok:
        with quiet_missing_variables():
            _render_check(subject, html_body, text_body, contexts, issues)
    return sorted(issues, key=lambda item: (item.level != "error", list(FIELD_LABELS).index(item.field) if item.field in FIELD_LABELS else 9))


def _render_check(subject: str, html_body: str, text_body: str, contexts: Iterable[dict[str, Any]], issues: list[Issue]) -> None:
    for context in contexts:
        try:
            render_template_text(subject, context)
            render_template_text(html_body, context, escape_html=True)
            render_template_text(text_body, context)
        except (TemplateError, TypeError, ValueError, ArithmeticError):
            issues.append(Issue("error", "html_body", "render",
                                "Nie można wyrenderować wiadomości dla danych przykładowych (sprawdź warunki i typy wartości)."))
            break


def summary(issues: list[Issue]) -> dict[str, Any]:
    errors = sum(item.level == "error" for item in issues)
    return {"errors": errors, "warnings": len(issues) - errors, "ok": errors == 0,
            "issues": [item.as_dict() for item in issues]}
