"""Parsers that turn an uploaded JSON, HTML or DOCX file into reviewable field rows.

The parsers never execute content from the uploaded file.  HTML is read with the
standard library tokenizer (scripts and styles are ignored) and DOCX is read as
WordprocessingML from a size-checked ZIP archive.  Every detected field carries a
confidence level, so automatic guesses are never presented as verified data.
"""
from __future__ import annotations

import json
import re
import unicodedata
import zipfile
from dataclasses import dataclass, field as dataclass_field
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

CONFIDENCE_HIGH = "high"
CONFIDENCE_MEDIUM = "medium"
CONFIDENCE_LOW = "low"

DOCX_MAX_ARCHIVE_ENTRIES = 2_000
DOCX_MAX_UNCOMPRESSED_BYTES = 60 * 1024 * 1024
DOCX_MAX_DOCUMENT_XML_BYTES = 20 * 1024 * 1024
MAX_DETECTED_FIELDS = 500

RESERVED_FIELD_NAMES = frozenset({
    "submission_id", "form_slug", "process_status", "current_stage", "csrf_token",
})

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z][A-Za-z0-9_]*)\s*\}\}")
_FILLER_RE = re.compile(r"[_.…]{3,}")
_FILLER_ONLY_RE = re.compile(r"^[\s_.…\-–—]*$")
_CHECKBOX_PREFIX_RE = re.compile(r"^\s*(?:[☐□☒☑■▢❑❏◻]|\[\s*[xX✓]?\s*\]|\(\s*\))\s*(.+)$")
_LABEL_LINE_RE = re.compile(r"^(.{2,120}?)\s*(?::\s*(?:[_.…]{3,}[\s_.…]*)?$|\s+[_.…]{3,}[\s_.…]*$)")
_INLINE_LABEL_RE = re.compile(r"([^:_.…]{2,80}?)\s*:?\s*[_.…]{3,}")
_CONSENT_PREFIXES = (
    "oswiadczam", "wyrazam zgode", "zapoznalem", "zapoznalam", "zapoznalem(-am)", "akceptuje",
    "potwierdzam", "zobowiazuje", "przyjmuje do wiadomosci",
)
_SIGNATURE_RE = re.compile(r"podpis|pieczec|pieczatk|parafa|miejscowosc,?\s*(?:i\s*)?data|^data\s*(?:i|,)\s*miejscowosc")
_CHECKBOX_GLYPH_RE = re.compile(r"[☐□☒☑■▢❑❏◻]|\[\s*[xX✓]?\s*\]")
_DOCX_CHECKBOX_SYMBOLS = {"F0A8", "F06F", "F070", "F071", "F0FE", "F0FD", "2610", "2611", "2612", "25A1"}
_YES_NO = {"tak", "nie"}

HTML_INPUT_TYPES = {
    "text": "text", "email": "email", "tel": "tel", "number": "number", "date": "date",
    "time": "time", "file": "file", "radio": "radio", "checkbox": "checkbox",
}
HTML_DOWNGRADED_TYPES = {"search": "text", "url": "text"}
HTML_SKIPPED_TYPES = {"submit", "button", "reset", "image", "hidden"}


@dataclass
class ImportRow:
    """One reviewable entry: a form field or a section heading."""

    field: dict[str, Any]
    confidence: str = CONFIDENCE_HIGH
    notes: list[str] = dataclass_field(default_factory=list)
    errors: list[str] = dataclass_field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"field": self.field, "confidence": self.confidence, "notes": list(self.notes), "errors": list(self.errors)}


@dataclass
class ParsedImport:
    source_format: str
    title: str
    rows: list[ImportRow]
    base_definition: dict[str, Any] = dataclass_field(default_factory=dict)
    warnings: list[str] = dataclass_field(default_factory=list)
    errors: list[str] = dataclass_field(default_factory=list)
    skipped_informational: int = 0
    skipped_signature: int = 0

    @property
    def row_errors(self) -> list[str]:
        return [message for row in self.rows for message in row.errors]


class ImportFormatError(ValueError):
    """The file cannot be read at all (wrong format, corrupted, unsafe)."""


def ascii_fold(value: str) -> str:
    text = str(value or "").replace("ł", "l").replace("Ł", "L")
    return "".join(char for char in unicodedata.normalize("NFKD", text) if not unicodedata.combining(char))


def field_name_from_label(label: str, *, max_words: int | None = None) -> str:
    words = re.sub(r"[^a-z0-9]+", " ", ascii_fold(label).casefold()).split()
    if max_words:
        words = words[:max_words]
    name = "_".join(words)[:60].strip("_")
    if name and name[0].isdigit():
        name = f"pole_{name}"
    return name


def humanize_field_name(name: str) -> str:
    return str(name or "").replace("_", " ").strip().capitalize()


def infer_field_type(label: str, name: str = "", default: str = "text") -> str:
    text = f" {ascii_fold(label).casefold()} {ascii_fold(name).casefold().replace('_', ' ')} "
    if "pesel" in text:
        return "pesel"
    if re.search(r"\b(e-?mail|adres e-?mail|poczta elektroniczna)\b", text):
        return "email"
    if re.search(r"\b(telefon\w*|tel|nr tel|komork\w*)\b", text):
        return "tel"
    if re.search(r"^\s*data\b|\bdata urodzenia\b|\bdate\b", text) and "podpis" not in text:
        return "date"
    if re.search(r"\b(uwagi|opis|uzasadnienie|komentarz)\b", text):
        return "textarea"
    return default


def _is_signature_label(label: str) -> bool:
    return bool(_SIGNATURE_RE.search(ascii_fold(label).casefold().strip()))


def checkbox_items(text: str) -> list[str]:
    """Split a line such as "☐ Tak ☐ Nie" into option labels; empty when not a checkbox line."""
    if not _CHECKBOX_PREFIX_RE.match(str(text or "")):
        return []
    return [label for label in (_clean_label(part) for part in _CHECKBOX_GLYPH_RE.split(text)) if label]


def _is_consent_text(text: str) -> bool:
    folded = ascii_fold(text).casefold().strip()
    return folded.startswith(_CONSENT_PREFIXES)


def field_requires_input_by_default(field: dict) -> bool:
    """Imported input fields are required unless marked hidden, system or technical."""
    return str(field.get("type") or "") not in {"section", "static_text"} and not any(
        field.get(flag) for flag in ("hidden", "system", "technical")
    )


def _clean_label(value: str) -> str:
    text = _FILLER_RE.sub(" ", str(value or ""))
    return re.sub(r"\s+", " ", text).strip(" :-–—\t*")


class _RowBuilder:
    """Collects rows and keeps technical names unique with an explanation."""

    def __init__(self) -> None:
        self.rows: list[ImportRow] = []
        self.names: set[str] = set()

    def add_invalid(self, field: dict[str, Any], error: str, *, notes: list[str] | None = None) -> ImportRow:
        """Keep a problematic control visible for review instead of dropping it."""
        row = ImportRow(field, CONFIDENCE_LOW, list(notes or []), [error])
        self.rows.append(row)
        return row

    def add_section(self, label: str, *, confidence: str, note: str = "") -> None:
        clean = _clean_label(label)[:200]
        if not clean:
            return
        row = ImportRow({"type": "section", "label": clean}, confidence)
        if note:
            row.notes.append(note)
        self.rows.append(row)

    def add_field(
        self,
        label: str,
        *,
        name: str = "",
        field_type: str = "",
        confidence: str = CONFIDENCE_MEDIUM,
        options: list[dict] | None = None,
        notes: list[str] | None = None,
        consent: bool = False,
    ) -> ImportRow | None:
        clean_label = _clean_label(label)[:300]
        base_name = name or field_name_from_label(clean_label, max_words=6 if consent else None)
        if not base_name:
            return None
        if len(self.rows) >= MAX_DETECTED_FIELDS:
            raise ImportFormatError(f"Dokument zawiera ponad {MAX_DETECTED_FIELDS} pól. Podziel go na mniejsze formularze.")
        row_notes = list(notes or [])
        unique_name = base_name
        suffix = 2
        while unique_name in self.names:
            unique_name = f"{base_name}_{suffix}"
            suffix += 1
        if unique_name != base_name:
            row_notes.append(f"Nazwę techniczną uzupełniono numerem, bo „{base_name}” już występuje.")
            confidence = CONFIDENCE_LOW
        self.names.add(unique_name)
        resolved_type = field_type or infer_field_type(clean_label, unique_name)
        field: dict[str, Any] = {
            "type": resolved_type,
            "name": unique_name,
            "label": clean_label or humanize_field_name(unique_name),
            "required": True,
        }
        if options is not None:
            field["options"] = options
        if consent:
            field["consent"] = True
        row = ImportRow(field, confidence, row_notes)
        self.rows.append(row)
        return row


# --------------------------------------------------------------------------- JSON

def parse_json_import(content: bytes, filename: str) -> ParsedImport:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ImportFormatError("Plik JSON musi być zapisany w kodowaniu UTF-8.") from exc
    try:
        definition = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ImportFormatError(
            f"Niepoprawna składnia JSON (wiersz {exc.lineno}, kolumna {exc.colno}): {exc.msg}."
        ) from exc
    if not isinstance(definition, dict):
        raise ImportFormatError("Plik JSON musi zawierać obiekt z polami „title” i „fields”.")
    fields = definition.get("fields")
    parsed = ParsedImport("json", str(definition.get("title") or Path(filename).stem), [])
    if fields is None:
        parsed.errors.append("Brak listy „fields” w definicji formularza.")
        fields = []
    if not isinstance(fields, list):
        parsed.errors.append("Pole „fields” musi być listą.")
        fields = []
    if "title" not in definition:
        parsed.warnings.append("Plik nie zawiera „title”. Tytuł utworzono z nazwy pliku.")
    seen: set[str] = set()
    for index, raw_field in enumerate(fields, start=1):
        if not isinstance(raw_field, dict):
            parsed.errors.append(f"Pole nr {index} musi być obiektem.")
            continue
        row = ImportRow(dict(raw_field), CONFIDENCE_HIGH)
        name = str(raw_field.get("name") or "").strip()
        if name:
            if name in seen:
                row.errors.append(f"Nazwa techniczna „{name}” powtarza się. Każde pole musi mieć unikalną nazwę.")
            seen.add(name)
        parsed.rows.append(row)
    parsed.base_definition = {key: value for key, value in definition.items() if key != "fields"}
    parsed.base_definition.setdefault("title", parsed.title)
    return parsed


# --------------------------------------------------------------------------- HTML

class _FormHtmlTokenizer(HTMLParser):
    """Collect controls, labels, headings and options without executing anything."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.events: list[dict] = []
        self.labels_for: dict[str, str] = {}
        self.title = ""
        self._ignored_depth = 0
        self._label_stack: list[dict] = []
        self._text_target: list[list[str]] = []
        self._heading: dict | None = None
        self._legend: dict | None = None
        self._fieldset_legends: list[str] = []
        self._select: dict | None = None
        self._option: dict | None = None
        self._textarea: dict | None = None
        self._title_parts: list[str] | None = None
        self.control_index = 0

    def handle_starttag(self, tag: str, attrs_list) -> None:
        tag = tag.lower()
        attrs = {key.lower(): (value or "") for key, value in attrs_list}
        if tag in {"script", "style", "template", "noscript"}:
            self._ignored_depth += 1
            return
        if self._ignored_depth:
            return
        if tag == "title":
            self._title_parts = []
        elif tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self._heading = {"level": int(tag[1]), "parts": []}
        elif tag == "label":
            self._label_stack.append({"for": attrs.get("for", ""), "parts": [], "controls": []})
        elif tag == "fieldset":
            self._fieldset_legends.append("")
        elif tag == "legend":
            self._legend = {"parts": []}
        elif tag in {"input", "select", "textarea"}:
            self.control_index += 1
            event = {
                "kind": "control", "tag": tag, "attrs": attrs, "index": self.control_index,
                "label": "", "legend": self._fieldset_legends[-1] if self._fieldset_legends else "",
                "options": [],
            }
            self.events.append(event)
            if self._label_stack:
                self._label_stack[-1]["controls"].append(event)
            if tag == "select":
                self._select = event
            elif tag == "textarea":
                self._textarea = event
        elif tag == "option" and self._select is not None:
            self._option = {"value": attrs.get("value"), "parts": [], "disabled": "disabled" in attrs}

    def handle_startendtag(self, tag: str, attrs_list) -> None:
        self.handle_starttag(tag, attrs_list)
        if tag.lower() in {"label", "legend", "option", "select", "textarea", "title"} or tag.lower().startswith("h"):
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style", "template", "noscript"}:
            self._ignored_depth = max(0, self._ignored_depth - 1)
            return
        if self._ignored_depth:
            return
        if tag == "title" and self._title_parts is not None:
            self.title = self.title or _clean_label(" ".join(self._title_parts))
            self._title_parts = None
        elif tag in {"h1", "h2", "h3", "h4", "h5", "h6"} and self._heading is not None:
            text = _clean_label(" ".join(self._heading["parts"]))
            if text:
                self.events.append({"kind": "heading", "level": self._heading["level"], "text": text})
            self._heading = None
        elif tag == "label" and self._label_stack:
            label = self._label_stack.pop()
            text = _clean_label(" ".join(label["parts"]))
            if label["for"]:
                self.labels_for.setdefault(label["for"], text)
            for control in label["controls"]:
                control["label"] = control["label"] or text
            if self._label_stack:
                self._label_stack[-1]["parts"].extend(label["parts"])
        elif tag == "legend" and self._legend is not None:
            text = _clean_label(" ".join(self._legend["parts"]))
            if self._fieldset_legends:
                self._fieldset_legends[-1] = text
            if text:
                self.events.append({"kind": "legend", "text": text})
            self._legend = None
        elif tag == "fieldset" and self._fieldset_legends:
            self._fieldset_legends.pop()
        elif tag == "option" and self._option is not None and self._select is not None:
            text = _clean_label(" ".join(self._option["parts"]))
            value = self._option["value"] if self._option["value"] is not None else text
            if not self._option["disabled"] and (value or text):
                self._select["options"].append({"value": value, "label": text or value})
            self._option = None
        elif tag == "select":
            self._select = None
        elif tag == "textarea":
            self._textarea = None

    def handle_data(self, data: str) -> None:
        if self._ignored_depth or not data.strip():
            return
        if self._title_parts is not None:
            self._title_parts.append(data)
        if self._heading is not None:
            self._heading["parts"].append(data)
        if self._legend is not None:
            self._legend["parts"].append(data)
            return
        if self._option is not None:
            self._option["parts"].append(data)
            return
        if self._textarea is not None:
            return
        if self._label_stack:
            self._label_stack[-1]["parts"].append(data)


def parse_html_import(content: bytes | str, filename: str) -> ParsedImport:
    if isinstance(content, bytes):
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = content.decode("cp1250", errors="replace")
    else:
        text = content
    if "<" not in text:
        raise ImportFormatError("Plik nie wygląda na dokument HTML.")
    tokenizer = _FormHtmlTokenizer()
    tokenizer.feed(text)
    tokenizer.close()

    parsed = ParsedImport("html", "", [])
    builder = _RowBuilder()
    groups: dict[str, ImportRow] = {}
    first_heading_used_as_title = False
    dropped_validation: set[str] = set()
    for event in tokenizer.events:
        if event["kind"] == "heading":
            if event["level"] == 1 and not parsed.title and not first_heading_used_as_title:
                parsed.title = event["text"]
                first_heading_used_as_title = True
            else:
                builder.add_section(event["text"], confidence=CONFIDENCE_HIGH)
            continue
        if event["kind"] == "legend":
            continue
        _add_html_control(event, tokenizer, builder, groups, parsed, dropped_validation)
    if dropped_validation:
        parsed.warnings.append(
            "Pominięto atrybuty walidacyjne HTML ("
            + ", ".join(sorted(dropped_validation))
            + "), bo formularz publiczny ich nie obsługuje. Sprawdź wymagania pól w edytorze."
        )
    parsed.rows = builder.rows
    parsed.title = parsed.title or tokenizer.title or Path(filename).stem
    parsed.base_definition = {"title": parsed.title}
    return parsed


def _add_html_control(event, tokenizer, builder: _RowBuilder, groups, parsed: ParsedImport, dropped_validation: set) -> None:
    attrs = event["attrs"]
    tag = event["tag"]
    html_type = (attrs.get("type") or "text").strip().lower() if tag == "input" else tag
    if html_type in HTML_SKIPPED_TYPES:
        return
    raw_name = attrs.get("name", "").strip()
    name = raw_name[:-2] if raw_name.endswith("[]") else raw_name
    if not name:
        builder.add_invalid(
            {"type": HTML_INPUT_TYPES.get(html_type, html_type if html_type in {"select", "textarea"} else "text"),
             "name": "", "label": label_for_event(event, tokenizer) or f"Kontrolka nr {event['index']}", "required": True},
            f"Kontrolka HTML nr {event['index']} nie ma atrybutu 'name'.",
        )
        return
    if name.startswith("_") or name == "csrf_token":
        return
    label = label_for_event(event, tokenizer)
    for attribute in ("pattern", "minlength", "maxlength", "min", "max", "step"):
        if attrs.get(attribute):
            dropped_validation.add(attribute)

    if html_type in {"radio", "checkbox"}:
        option_label = label or humanize_field_name(attrs.get("value") or name)
        option = {"value": attrs.get("value") or "Tak", "label": option_label}
        existing = groups.get(name)
        if existing is not None:
            if existing.field.get("type") != html_type:
                builder.add_invalid(
                    {"type": html_type, "name": name, "label": label or humanize_field_name(name), "required": True},
                    f"Duplikat pola HTML o nazwie '{name}'.",
                )
                return
            existing.field.setdefault("options", []).append(option)
            if existing.field.pop("consent", None) and not event["legend"]:
                existing.field["label"] = humanize_field_name(name)
                existing.confidence = CONFIDENCE_MEDIUM
                existing.notes.append("Grupa nie ma elementu legend. Etykietę grupy utworzono z nazwy technicznej.")
            return
        single_consent = html_type == "checkbox" and not event["legend"]
        if event["legend"]:
            group_label, confidence = event["legend"], CONFIDENCE_HIGH
        elif single_consent and label:
            group_label, confidence = label, CONFIDENCE_HIGH
        else:
            group_label, confidence = humanize_field_name(name), CONFIDENCE_MEDIUM
        row = builder.add_field(group_label, name=name, field_type=html_type, options=[option], confidence=confidence)
        if row is None:
            return
        if single_consent:
            row.field["consent"] = True
        elif not event["legend"]:
            row.notes.append("Grupa nie ma elementu legend. Etykietę grupy utworzono z nazwy technicznej.")
        _mark_name_change(row, raw_name, name)
        groups[name] = row
        return

    if name in builder.names:
        builder.add_invalid(
            {"type": HTML_INPUT_TYPES.get(html_type, "text"), "name": name, "label": label or humanize_field_name(name), "required": True},
            f"Duplikat pola HTML o nazwie '{name}'.",
        )
        return
    if html_type in HTML_DOWNGRADED_TYPES:
        field_type = HTML_DOWNGRADED_TYPES[html_type]
        note = f"Typ HTML „{html_type}” zamieniono na pole tekstowe."
    elif html_type in HTML_INPUT_TYPES or html_type in {"select", "textarea"}:
        field_type = HTML_INPUT_TYPES.get(html_type, html_type)
        note = ""
    else:
        builder.names.add(name)
        builder.add_invalid(
            {"type": "", "name": name, "label": label or humanize_field_name(name), "required": True},
            f"Pole '{name}' ma nieobsługiwany typ HTML '{html_type}'.",
            notes=["Wybierz typ pola obsługiwany przez formularz albo usuń ten wiersz."],
        )
        return
    row = builder.add_field(
        label or humanize_field_name(name), name=name, field_type=field_type,
        confidence=CONFIDENCE_HIGH if label else CONFIDENCE_MEDIUM,
        options=event["options"] if field_type == "select" else None,
    )
    if row is None:
        return
    if not label:
        row.notes.append("Etykietę utworzono z nazwy technicznej, bo kontrolka nie ma powiązanego elementu label.")
    if note:
        row.notes.append(note)
    if field_type == "select" and not event["options"]:
        row.notes.append("Lista wyboru nie ma opcji. Uzupełnij je w edytorze pól.")
    if attrs.get("placeholder"):
        row.field["placeholder"] = attrs["placeholder"][:200]
    if field_type in {"text", "email", "tel", "number", "date", "time"} and attrs.get("value"):
        row.field["default"] = attrs["value"][:500]
    _mark_name_change(row, raw_name, name)


def label_for_event(event: dict, tokenizer: "_FormHtmlTokenizer") -> str:
    attrs = event["attrs"]
    return (
        event["label"]
        or tokenizer.labels_for.get(attrs.get("id", ""), "")
        or _clean_label(attrs.get("aria-label", ""))
    )


def _mark_name_change(row: ImportRow, raw_name: str, name: str) -> None:
    if raw_name != name:
        row.notes.append(f"Usunięto „[]” z nazwy technicznej „{raw_name}”.")


# --------------------------------------------------------------------------- DOCX

def read_docx_document_xml(content: bytes) -> bytes:
    if not content.startswith(b"PK"):
        raise ImportFormatError("Plik nie jest dokumentem DOCX (brak struktury archiwum Office Open XML).")
    try:
        with zipfile.ZipFile(BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > DOCX_MAX_ARCHIVE_ENTRIES:
                raise ImportFormatError("Dokument DOCX zawiera zbyt wiele elementów.")
            if sum(entry.file_size for entry in entries) > DOCX_MAX_UNCOMPRESSED_BYTES:
                raise ImportFormatError("Dokument DOCX po rozpakowaniu jest zbyt duży.")
            names = {entry.filename.lower() for entry in entries}
            if any(name.endswith("vbaproject.bin") for name in names):
                raise ImportFormatError("Dokument zawiera makra. Zapisz go jako zwykły plik DOCX bez makr.")
            info = archive.getinfo("word/document.xml")
            if info.file_size > DOCX_MAX_DOCUMENT_XML_BYTES:
                raise ImportFormatError("Treść dokumentu DOCX jest zbyt duża.")
            return archive.read(info)
    except (zipfile.BadZipFile, KeyError) as exc:
        raise ImportFormatError("Plik DOCX jest uszkodzony albo nie zawiera dokumentu Word.") from exc


def _docx_paragraph(paragraph) -> dict:
    parts: list[str] = []
    bold_runs = 0
    text_runs = 0
    checkbox = False
    text_input = False
    for node in paragraph.iter():
        tag = node.tag
        if tag == f"{_W}t":
            parts.append(node.text or "")
        elif tag in {f"{_W}tab"}:
            parts.append("\t")
        elif tag in {f"{_W}br", f"{_W}cr"}:
            parts.append("\n")
        elif tag == f"{_W}sym":
            checkbox = checkbox or str(node.get(f"{_W}char", "")).upper() in _DOCX_CHECKBOX_SYMBOLS
        elif tag.endswith("}checkbox") or tag == f"{_W}checkBox":
            checkbox = True
        elif tag == f"{_W}textInput":
            text_input = True
        elif tag == f"{_W}r":
            run_text = "".join(item.text or "" for item in node.iter(f"{_W}t")).strip()
            if run_text:
                text_runs += 1
                bold = node.find(f"{_W}rPr/{_W}b")
                if bold is not None and bold.get(f"{_W}val", "true") not in {"0", "false"}:
                    bold_runs += 1
    style = paragraph.find(f"{_W}pPr/{_W}pStyle")
    style_name = ascii_fold(style.get(f"{_W}val", "") if style is not None else "").casefold()
    heading_level = 0
    if style_name in {"title", "tytul"}:
        heading_level = 1
    else:
        match = re.match(r"^(?:heading|naglowek|nagwek)(\d)", style_name)
        if match:
            heading_level = int(match.group(1)) + 1
    text = re.sub(r"[ \t]+", " ", "".join(parts)).strip()
    if checkbox and text and not _CHECKBOX_PREFIX_RE.match(text):
        text = f"☐ {text}"
    if text_input and not _FILLER_RE.search(text):
        text = f"{text} ______".strip()
    return {
        "kind": "p", "text": text, "heading": heading_level,
        "bold": bool(text_runs) and bold_runs == text_runs,
    }


def _docx_blocks(body) -> list[dict]:
    blocks: list[dict] = []
    for child in body:
        if child.tag == f"{_W}p":
            blocks.append(_docx_paragraph(child))
        elif child.tag == f"{_W}tbl":
            for row in child.findall(f"{_W}tr"):
                cells = []
                for cell in row.findall(f"{_W}tc"):
                    merge = cell.find(f"{_W}tcPr/{_W}vMerge")
                    continued = merge is not None and merge.get(f"{_W}val", "continue") == "continue"
                    paragraphs = [_docx_paragraph(item) for item in cell.iter(f"{_W}p")]
                    cells.append({
                        "continued": continued,
                        "paragraphs": [item for item in paragraphs if item["text"]],
                        "text": " ".join(item["text"] for item in paragraphs if item["text"]).strip(),
                    })
                blocks.append({"kind": "row", "cells": cells})
        elif child.tag == f"{_W}sdt":
            content = child.find(f"{_W}sdtContent")
            if content is not None:
                blocks.extend(_docx_blocks(content))
    return blocks


class _DocxClassifier:
    def __init__(self, parsed: ParsedImport) -> None:
        self.parsed = parsed
        self.builder = _RowBuilder()

    # Paragraph-level helpers -------------------------------------------------
    def _is_filler(self, text: str) -> bool:
        return bool(text) and bool(_FILLER_ONLY_RE.match(text)) and bool(_FILLER_RE.search(text))

    def _placeholder_fields(self, text: str) -> bool:
        matches = list(_PLACEHOLDER_RE.finditer(text))
        if not matches:
            return False
        cursor = 0
        for match in matches:
            prefix = _clean_label(text[cursor:match.start()])
            cursor = match.end()
            name = match.group(1)
            if name in self.builder.names:
                continue
            label = prefix if 1 < len(prefix) <= 120 and not _is_consent_text(prefix) else humanize_field_name(name)
            self.builder.add_field(label, name=name, field_type=infer_field_type(label, name), confidence=CONFIDENCE_HIGH)
        return True

    def _label_fields(self, text: str, *, following_fillers: int = 0, confidence: str = CONFIDENCE_MEDIUM) -> bool:
        if len(_FILLER_RE.findall(text)) >= 2:
            labels = [_clean_label(match.group(1)) for match in _INLINE_LABEL_RE.finditer(text)]
            labels = [label for label in labels if label]
            if len(labels) >= 2:
                for label in labels:
                    self._add_labelled(label, confidence=confidence)
                return True
        match = _LABEL_LINE_RE.match(text)
        if not match:
            return False
        label = _clean_label(match.group(1))
        if not label or len(label) > 120:
            return False
        field_type = "textarea" if following_fillers >= 2 else ""
        self._add_labelled(label, field_type=field_type, confidence=confidence)
        return True

    def _add_labelled(self, label: str, *, field_type: str = "", confidence: str = CONFIDENCE_MEDIUM) -> None:
        if _is_signature_label(label):
            self.parsed.skipped_signature += 1
            return
        self.builder.add_field(label, field_type=field_type or infer_field_type(label), confidence=confidence)

    def _checkbox_group(self, items: list[str], question: str, *, inline: bool = False) -> None:
        folded = [ascii_fold(item).casefold().strip(" .") for item in items]
        if len(items) == 1 and (not question or _is_consent_text(items[0]) or len(items[0]) > 40):
            self.builder.add_field(
                items[0], field_type="checkbox", consent=True,
                options=[{"value": "Tak", "label": items[0]}],
                confidence=CONFIDENCE_MEDIUM,
                notes=["Wykryto oświadczenie lub zgodę z polem wyboru."],
            )
            return
        options = [{"value": item, "label": item} for item in items]
        single_choice = set(folded) <= _YES_NO or (question.endswith("?") and len(items) <= 6) or (inline and len(items) <= 4)
        field_type = "radio" if single_choice else "checkbox"
        label = question or "Wybór"
        row = self.builder.add_field(
            label, field_type=field_type, options=options,
            confidence=CONFIDENCE_MEDIUM if question else CONFIDENCE_LOW,
        )
        if row is None:
            return
        if not question:
            row.notes.append("Nie znaleziono pytania nad listą opcji. Uzupełnij etykietę.")
        if single_choice and not set(folded) <= _YES_NO:
            row.notes.append("Przyjęto jedną odpowiedź do wyboru. Zmień typ na „checkbox”, jeśli można zaznaczyć kilka.")
        elif not single_choice:
            row.notes.append("Przyjęto wiele odpowiedzi do wyboru. Zmień typ na „radio”, jeśli można zaznaczyć tylko jedną.")

    # Main loop ---------------------------------------------------------------
    def classify(self, blocks: list[dict]) -> None:
        index = 0
        pending_question = ""
        pending_question_row: int | None = None
        while index < len(blocks):
            block = blocks[index]
            if block["kind"] == "row":
                self._table_row(block, blocks[index + 1] if index + 1 < len(blocks) else None)
                if block.get("consumed_next"):
                    index += 1
                index += 1
                pending_question = ""
                continue
            text = block["text"]
            if not text:
                index += 1
                continue
            if checkbox_items(text):
                inline = len(checkbox_items(text)) > 1
                items: list[str] = []
                while index < len(blocks) and blocks[index]["kind"] == "p":
                    line_items = checkbox_items(blocks[index]["text"])
                    if not line_items:
                        break
                    items.extend(line_items)
                    index += 1
                if pending_question_row is not None and pending_question:
                    # The question was provisionally treated as a section heading.
                    del self.builder.rows[pending_question_row]
                self._checkbox_group(items, pending_question, inline=inline and len(items) == len(checkbox_items(text)))
                pending_question, pending_question_row = "", None
                continue
            if pending_question and pending_question_row is None:
                self.parsed.skipped_informational += 1
            pending_question, pending_question_row = "", None
            if block["heading"] == 1 and not self.parsed.title:
                self.parsed.title = _clean_label(text)
                index += 1
                continue
            if block["heading"]:
                self.builder.add_section(text, confidence=CONFIDENCE_HIGH)
                index += 1
                continue
            if self._is_filler(text):
                index += 1
                continue
            if self._placeholder_fields(text):
                index += 1
                continue
            fillers = 0
            while index + 1 + fillers < len(blocks) and blocks[index + 1 + fillers]["kind"] == "p" and self._is_filler(blocks[index + 1 + fillers]["text"]):
                fillers += 1
            if self._label_fields(text, following_fillers=fillers):
                index += 1 + fillers
                continue
            if fillers and len(text) <= 120 and not text.endswith("."):
                self._add_labelled(_clean_label(text), field_type="textarea" if fillers >= 2 else "")
                index += 1 + fillers
                continue
            clean = _clean_label(text)
            if (block["bold"] and len(clean) <= 80 and not clean.endswith(".")) or (clean.endswith("?") and len(clean) <= 200):
                pending_question = clean
                if not clean.endswith("?"):
                    pending_question_row = len(self.builder.rows)
                    self.builder.add_section(clean, confidence=CONFIDENCE_LOW, note="Pogrubiony tekst potraktowano jako nagłówek sekcji.")
                index += 1
                continue
            self.parsed.skipped_informational += 1
            index += 1

    def _table_row(self, block: dict, next_block: dict | None) -> None:
        cells = block["cells"]
        values = [cell for cell in cells if not cell["continued"]]
        filled = [cell for cell in values if cell["text"]]
        if not filled:
            return
        if (
            len(values) >= 2 and len(filled) == len(values)
            and next_block is not None and next_block["kind"] == "row"
            and len(next_block["cells"]) == len(cells)
            and all(not cell["text"] or self._is_filler(cell["text"]) for cell in next_block["cells"])
            and all(len(cell["text"]) <= 60 and not _PLACEHOLDER_RE.search(cell["text"]) for cell in filled)
        ):
            for cell in filled:
                self._add_labelled(_clean_label(cell["text"]), confidence=CONFIDENCE_MEDIUM)
            block["consumed_next"] = True
            return
        if len(filled) == 1 and len(values) == 1:
            text = filled[0]["text"]
            if _PLACEHOLDER_RE.search(text) or _CHECKBOX_PREFIX_RE.match(text) or _FILLER_RE.search(text):
                self.classify([dict(item, kind="p") for item in filled[0]["paragraphs"]])
            elif len(text) <= 80 and not text.endswith("."):
                self.builder.add_section(text, confidence=CONFIDENCE_MEDIUM, note="Komórkę tabeli na całą szerokość potraktowano jako nagłówek sekcji.")
            else:
                self.parsed.skipped_informational += 1
            return
        position = 0
        while position < len(values):
            cell = values[position]
            text = cell["text"]
            following = values[position + 1] if position + 1 < len(values) else None
            if not text:
                position += 1
                continue
            following_is_input = following is not None and (not following["text"] or self._is_filler(following["text"]))
            if _CHECKBOX_PREFIX_RE.match(text) or _PLACEHOLDER_RE.search(text) or _FILLER_RE.search(text):
                self.classify([dict(item, kind="p") for item in cell["paragraphs"]])
                position += 1
                continue
            if following is not None and following["paragraphs"] and all(
                checkbox_items(item["text"]) for item in following["paragraphs"]
            ):
                items = [label for item in following["paragraphs"] for label in checkbox_items(item["text"])]
                self._checkbox_group(items, _clean_label(text), inline=len(following["paragraphs"]) == 1)
                position += 2
                continue
            if following is not None and following["text"] and _PLACEHOLDER_RE.fullmatch(following["text"].strip()):
                name = _PLACEHOLDER_RE.fullmatch(following["text"].strip()).group(1)
                if name not in self.builder.names:
                    label = _clean_label(text)
                    self.builder.add_field(label, name=name, field_type=infer_field_type(label, name), confidence=CONFIDENCE_HIGH)
                position += 2
                continue
            if following_is_input and len(text) <= 120:
                self._add_labelled(_clean_label(text), confidence=CONFIDENCE_MEDIUM)
                position += 2
                continue
            if (
                following is not None and len(text) <= 80 and not text.endswith(".")
                and (_FILLER_RE.search(following["text"]) or _PLACEHOLDER_RE.search(following["text"]))
            ):
                self.builder.add_section(text, confidence=CONFIDENCE_MEDIUM, note="Etykietę grupy pól z tabeli potraktowano jako nagłówek sekcji.")
            elif len(text) > 120:
                self.parsed.skipped_informational += 1
            position += 1


def parse_docx_import(content: bytes, filename: str) -> ParsedImport:
    xml = read_docx_document_xml(content)
    if b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:  # Word never writes a DTD; refuses entity expansion.
        raise ImportFormatError("Treść dokumentu DOCX jest uszkodzona.")
    try:
        root = ElementTree.fromstring(xml)  # nosec B314
    except ElementTree.ParseError as exc:
        raise ImportFormatError("Treść dokumentu DOCX jest uszkodzona.") from exc
    body = root.find(f"{_W}body")
    parsed = ParsedImport("docx", "", [])
    classifier = _DocxClassifier(parsed)
    classifier.classify(_docx_blocks(body if body is not None else root))
    parsed.rows = classifier.builder.rows
    parsed.title = parsed.title or Path(filename).stem
    parsed.base_definition = {"title": parsed.title}
    if parsed.skipped_informational:
        parsed.warnings.append(
            f"Pominięto {parsed.skipped_informational} fragmentów treści informacyjnej (akapity, instrukcje). "
            "Nie są polami formularza."
        )
    if parsed.skipped_signature:
        parsed.warnings.append(f"Pominięto {parsed.skipped_signature} miejsc przeznaczonych na podpis lub datę podpisu.")
    return parsed


PARSERS = {".json": parse_json_import, ".html": parse_html_import, ".htm": parse_html_import, ".docx": parse_docx_import}
SUPPORTED_SUFFIXES = frozenset(PARSERS)


def parse_import(content: bytes, filename: str) -> ParsedImport:
    suffix = Path(filename).suffix.lower()
    parser = PARSERS.get(suffix)
    if parser is None:
        raise ImportFormatError("Dozwolone formaty to JSON, HTML i DOCX.")
    return parser(content, filename)


def definition_from_parsed(parsed: ParsedImport) -> dict:
    """Raw definition with the historical error messages of the one-step import."""
    messages = list(parsed.errors) + parsed.row_errors
    has_inputs = any(row.field.get("type") not in {"section", "static_text"} for row in parsed.rows)
    if parsed.source_format == "html":
        if messages:
            raise ValueError("Nie można zaimportować HTML: " + " ".join(messages))
        if not has_inputs:
            raise ValueError(
                "Nie wykryto pól formularza w HTML. Dodaj kontrolki input, select lub textarea z atrybutem 'name'."
            )
    elif parsed.source_format == "docx":
        if not has_inputs:
            raise ValueError(
                "Nie wykryto pól w DOCX. Oznacz pola jako {{ nazwa_pola }} albo użyj etykiety "
                "z dwukropkiem i miejscem do wpisania, np. „Imię: ______”."
            )
    elif messages:
        raise ValueError("; ".join(messages))
    definition = dict(parsed.base_definition)
    definition["fields"] = [dict(row.field) for row in parsed.rows]
    definition.setdefault("title", parsed.title)
    return definition
