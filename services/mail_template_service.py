from __future__ import annotations

import html
import logging
import mimetypes
import re
import zipfile
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from html.parser import HTMLParser
from io import BytesIO
from pathlib import PurePosixPath
from typing import Any

from jinja2 import ChainableUndefined, TemplateError
from jinja2.sandbox import SandboxedEnvironment

from form_loader import evaluate_scoped_condition
from services.mail_layout_spec import FONT_STACKS, normalize_layout
from services.status_catalog import get_status_label
from services.form_option_service import option_label_for_value
from services.workflow_service import workflow_status_label


logger = logging.getLogger(__name__)


MAIL_LAYOUT = {
    "container_width": "600px",
    "body_background": "#f0f1f5",
    "card_background": "#ffffff",
    "font_family": "Arial, Helvetica, sans-serif",
    "text_color": "#1d2e5b",
    "line_height": "1.4",
    "section_padding": "24px",
    "content_padding": "24px",
    "primary_color": "#1d2e5b",
    "background_color": "#f0f1f5",
    "light_panel_background": "#f7f3ec",
    "accent_color": "#c8a35d",
    "accent_color_variant": "#c7a35d",
    "text_muted": "#9096a7",
    "border_soft": "#e3dbcd",
    "panel_shadow_or_secondary": "#606b88",
    "secondary_blue": "#5c6989",
    "secondary_blue_dark": "#303e65",
    "logo_position": "none",
    "logo_alignment": "center",
    "logo_height_px": 64,
}

ALLOWED_ZIP_EXTENSIONS = {".html", ".txt", ".json", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"}
ALLOWED_ASSET_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"}
ZIP_MAX_ENTRIES = 50
ZIP_MAX_FILE_BYTES = 5 * 1024 * 1024
ZIP_MAX_TOTAL_BYTES = 20 * 1024 * 1024
ALLOWED_CONTENT_TAGS = {
    "p",
    "br",
    "strong",
    "b",
    "em",
    "i",
    "u",
    "h1",
    "h2",
    "h3",
    "h4",
    "ol",
    "ul",
    "li",
    "table",
    "thead",
    "tbody",
    "tr",
    "td",
    "th",
    "a",
    "span",
    "div",
    "s",
    "hr",
    "blockquote",
    "img",
}
ALLOWED_CONTENT_ATTRS = {"title", "colspan", "rowspan"}
ALLOWED_LINK_ATTRS = {"href", "target", "title"}
ALLOWED_IMAGE_ATTRS = {"src", "alt", "width", "height", "title"}
SAFE_LINK_SCHEMES = ("http:", "https:", "mailto:", "tel:")
# Images only from the platform logo library: no tracking pixels and no private storage addresses.
LOGO_IMAGE_SOURCE = re.compile(r"^(?:https?://[A-Za-z0-9.\-:\[\]]+)?/assets/logos/\d+/[\w.\-]+$")
ALLOWED_STYLE_PROPERTIES = {
    "background",
    "background-color",
    "border",
    "border-bottom",
    "border-collapse",
    "border-left",
    "border-radius",
    "border-right",
    "border-top",
    "color",
    "display",
    "font-family",
    "font-size",
    "font-style",
    "font-weight",
    "height",
    "line-height",
    "margin",
    "margin-bottom",
    "margin-left",
    "margin-right",
    "margin-top",
    "max-height",
    "max-width",
    "padding",
    "padding-bottom",
    "padding-left",
    "padding-right",
    "padding-top",
    "text-align",
    "text-decoration",
    "text-indent",
    "vertical-align",
    "width",
}
STATUS_LABELS = {
    "FORM_SUBMITTED": "Wniosek zlozony",
    "WAITING_FOR_OFFICER_DECISION": "Oczekuje na decyzje",
    "CORRECTION_REQUIRED": "Do poprawy",
    "ACCEPTED": "Zaakceptowano",
    "REJECTED": "Odrzucono",
}


@dataclass
class ImportedMailTemplate:
    title: str
    intro_html: str
    body_html: str
    body_text: str
    instruction_html: str
    instruction_text: str
    footer_note: str
    assets: list[dict[str, Any]]


class MailImportError(ValueError):
    pass


class _TextExtractor(HTMLParser):
    def __init__(self, *, preserve_links=False) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0
        self._preserve_links = preserve_links
        self._links = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if self._preserve_links and tag.lower() == 'a' and not self._skip_depth:
            href = str(dict(attrs).get('href') or '')
            self._links.append(href if href.startswith(('http://', 'https://', 'mailto:', '/')) else '')
        if tag.lower() in {"style", "script"}:
            self._skip_depth += 1
        if tag.lower() in {"br", "p", "div", "tr", "h1", "h2", "h3", "li"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self._preserve_links and tag.lower() == 'a' and not self._skip_depth and self._links:
            href = self._links.pop()
            if href:
                self.parts.append(f' ({href})')
        if tag.lower() in {"style", "script"} and self._skip_depth:
            self._skip_depth -= 1
        if tag.lower() in {"p", "div", "tr", "h1", "h2", "h3", "li"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)

    def text(self) -> str:
        text = " ".join(part.replace("\xa0", " ") for part in self.parts)
        text = re.sub(r"[ \t\r\f\v]+", " ", text)
        text = re.sub(r"\n\s+", "\n", text)
        text = re.sub(r"\s+\n", "\n", text)
        return text.strip()


class _ContentSanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._blocked_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag in {"script", "iframe", "object", "embed", "form", "input"}:
            self._blocked_depth += 1
            return
        if self._blocked_depth or tag not in ALLOWED_CONTENT_TAGS:
            return
        attrs_html = self._attrs_html(tag, attrs)
        if tag == "img" and ' src="' not in attrs_html:
            return
        self.parts.append(f"<{tag}{attrs_html}>")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "iframe", "object", "embed", "form", "input"}:
            if self._blocked_depth:
                self._blocked_depth -= 1
            return
        if self._blocked_depth or tag not in ALLOWED_CONTENT_TAGS or tag in {"br", "hr", "img"}:
            return
        self.parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if not self._blocked_depth:
            # Quotes need no escaping in text; keeping them leaves Jinja conditions readable.
            self.parts.append(html.escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        if not self._blocked_depth:
            self.parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if not self._blocked_depth:
            self.parts.append(f"&#{name};")

    def html(self) -> str:
        return "".join(self.parts).strip()

    def _attrs_html(self, tag: str, attrs) -> str:
        allowed = ALLOWED_LINK_ATTRS if tag == "a" else ALLOWED_IMAGE_ATTRS if tag == "img" else ALLOWED_CONTENT_ATTRS
        rendered = []
        for raw_name, raw_value in attrs:
            name = (raw_name or "").lower()
            if name.startswith("on"):
                continue
            value = str(raw_value or "")
            if name == "style":
                style = sanitize_style_attribute(value)
                if style:
                    rendered.append(f' style="{html.escape(style, quote=True)}"')
                continue
            if tag == "table" and (name == "role" and value == "presentation"
                                   or name == "width" and re.fullmatch(r"\d{1,3}%?", value.strip())):
                # Tabele układu (odstęp, sekcja treści): Outlook potrzebuje atrybutu width, czytniki ekranu — role.
                rendered.append(f' {name}="{html.escape(value.strip(), quote=True)}"')
                continue
            if name not in allowed:
                continue
            if tag == "a" and name == "href" and not _safe_link(value):
                continue
            if tag == "img" and name == "src" and not LOGO_IMAGE_SOURCE.match(value.strip()):
                continue
            rendered.append(f' {name}="{html.escape(value, quote=True)}"')
        return "".join(rendered)


def _safe_link(value: str) -> bool:
    """Web, mail and phone addresses, page anchors, relative paths and template variables."""
    compact = re.sub(r"[\x00-\x20]", "", html.unescape(value)).lower()
    if not compact or compact.startswith(("{{", "#", "/")) and not compact.startswith("//"):
        return True
    scheme = re.match(r"^[a-z][a-z0-9+.\-]*:", compact)
    return scheme is None or compact.startswith(SAFE_LINK_SCHEMES)


class _InlineStyleApplier(HTMLParser):
    def __init__(self, rules: list[tuple[str, str]]) -> None:
        super().__init__(convert_charrefs=False)
        self.rules = rules
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        self.parts.append(self._start_tag(tag, attrs, closed=False))

    def handle_startendtag(self, tag: str, attrs) -> None:
        self.parts.append(self._start_tag(tag, attrs, closed=True))

    def handle_endtag(self, tag: str) -> None:
        self.parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_entityref(self, name: str) -> None:
        self.parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.parts.append(f"&#{name};")

    def handle_comment(self, data: str) -> None:
        self.parts.append(f"<!--{data}-->")

    def html(self) -> str:
        return "".join(self.parts)

    def _start_tag(self, tag: str, attrs, *, closed: bool) -> str:
        attrs_list = [(name or "", "" if value is None else str(value)) for name, value in attrs]
        style = self._merged_style(tag, attrs_list)
        rendered_attrs = []
        style_written = False
        for name, value in attrs_list:
            if name.lower() == "style":
                if style:
                    rendered_attrs.append(f' style="{html.escape(style, quote=True)}"')
                style_written = True
                continue
            rendered_attrs.append(f' {name}="{html.escape(value, quote=True)}"')
        if style and not style_written:
            rendered_attrs.append(f' style="{html.escape(style, quote=True)}"')
        suffix = " /" if closed else ""
        return f"<{tag}{''.join(rendered_attrs)}{suffix}>"

    def _merged_style(self, tag: str, attrs: list[tuple[str, str]]) -> str:
        matched = []
        for selector, style in self.rules:
            if selector_matches(tag, attrs, selector):
                matched.append(style)
        existing = next((value for name, value in attrs if name.lower() == "style"), "")
        if existing:
            matched.append(existing)
        return merge_style_attributes(matched)


def html_to_text(raw_html: str, *, preserve_links=False) -> str:
    parser = _TextExtractor(preserve_links=preserve_links)
    parser.feed(raw_html or "")
    return parser.text()


def extract_body_html(raw_html: str) -> str:
    match = re.search(r"(?is)<body\b[^>]*>(.*?)</body>", raw_html or "")
    if match:
        return match.group(1).strip()
    cleaned = re.sub(r"(?is)<!doctype[^>]*>", "", raw_html or "")
    cleaned = re.sub(r"(?is)<head\b[^>]*>.*?</head>", "", cleaned)
    cleaned = re.sub(r"(?is)</?(?:html)\b[^>]*>", "", cleaned)
    return cleaned.strip()


def sanitize_content_html(raw_html: str) -> str:
    cleaned = extract_body_html(inline_embedded_styles(raw_html))
    cleaned = re.sub(r"(?is)<(style|script|iframe|object|embed|link|meta)\b.*?</\1>", "", cleaned)
    cleaned = re.sub(r"(?is)<(style|script|iframe|object|embed|link|meta)\b[^>]*>", "", cleaned)
    sanitizer = _ContentSanitizer()
    sanitizer.feed(cleaned)
    return sanitizer.html()


def inline_embedded_styles(raw_html: str) -> str:
    rules = extract_embedded_style_rules(raw_html)
    if not rules:
        return raw_html or ""
    parser = _InlineStyleApplier(rules)
    parser.feed(raw_html or "")
    return parser.html()


def extract_embedded_style_rules(raw_html: str) -> list[tuple[str, str]]:
    rules: list[tuple[str, str]] = []
    for style_block in re.findall(r"(?is)<style\b[^>]*>(.*?)</style>", raw_html or ""):
        without_comments = re.sub(r"(?s)/\*.*?\*/", "", style_block)
        without_media = re.sub(r"(?is)@[a-z-]+\b[^{]*\{.*?\}", "", without_comments)
        for selectors, declarations in re.findall(r"(?s)([^{}]+)\{([^{}]+)\}", without_media):
            style = sanitize_style_attribute(declarations)
            if not style:
                continue
            for selector in selectors.split(","):
                selector = selector.strip()
                if is_supported_simple_selector(selector):
                    rules.append((selector, style))
    return rules


def is_supported_simple_selector(selector: str) -> bool:
    if not selector:
        return False
    if any(token in selector for token in (" ", ">", "+", "~", "[", ":", "*")):
        return False
    if selector.startswith((".", "#")):
        return bool(re.match(r"^[.#][A-Za-z_][\w-]*$", selector))
    return selector.lower() in ALLOWED_CONTENT_TAGS


def selector_matches(tag: str, attrs: list[tuple[str, str]], selector: str) -> bool:
    tag = tag.lower()
    attrs_by_name = {name.lower(): value for name, value in attrs}
    if selector.startswith("."):
        classes = attrs_by_name.get("class", "").split()
        return selector[1:] in classes
    if selector.startswith("#"):
        return attrs_by_name.get("id", "") == selector[1:]
    return selector.lower() == tag


def merge_style_attributes(styles: list[str]) -> str:
    declarations: dict[str, str] = {}
    for style in styles:
        for declaration in sanitize_style_attribute(style).split(";"):
            if not declaration or ":" not in declaration:
                continue
            name, value = declaration.split(":", 1)
            declarations[name.strip().lower()] = value.strip()
    return ";".join(f"{name}:{value}" for name, value in declarations.items())


def sanitize_style_attribute(raw_style: str) -> str:
    declarations = []
    for declaration in str(raw_style or "").split(";"):
        if ":" not in declaration:
            continue
        raw_name, raw_value = declaration.split(":", 1)
        name = raw_name.strip().lower()
        value = re.sub(r"\s+", " ", raw_value.strip())
        if name not in ALLOWED_STYLE_PROPERTIES or not value:
            continue
        if not is_safe_style_value(value):
            continue
        declarations.append(f"{name}:{value}")
    return ";".join(declarations)


def is_safe_style_value(value: str) -> bool:
    lowered = value.lower()
    blocked = ("url(", "expression", "javascript:", "vbscript:", "@import", "behavior", "<", ">")
    if any(token in lowered for token in blocked):
        return False
    return not any(ord(char) < 32 and char not in "\t\n\r" for char in value)


def build_instruction_html(instruction_text: str) -> str:
    steps = parse_instruction_steps(instruction_text)
    if not steps:
        return ""
    rows = []
    for index, step in enumerate(steps, start=1):
        rows.append(
            '<tr>'
            f'<td style="width:24px;padding:0 8px 10px 0;color:{MAIL_LAYOUT["primary_color"]};font-size:16px;line-height:1.4;vertical-align:top;">{index}.</td>'
            f'<td style="padding:0 0 10px 0;color:{MAIL_LAYOUT["primary_color"]};font-size:16px;line-height:1.4;vertical-align:top;">{html.escape(step)}</td>'
            '</tr>'
        )
    return '<table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="border-collapse:collapse;">' + "".join(rows) + "</table>"


def parse_instruction_steps(text: str) -> list[str]:
    lines = [line.strip() for line in str(text or "").splitlines()]
    steps = []
    after_header = False
    for line in lines:
        if not line:
            continue
        normalized = line.rstrip(":").strip().lower()
        if normalized == "instrukcja":
            after_header = True
            continue
        if not after_header and not re.match(r"^\d+[\.\)]\s+", line):
            continue
        line = re.sub(r"^\d+[\.\)]\s*", "", line).strip()
        if line and line.lower() not in {"pozdrawiamy"}:
            steps.append(line)
    return steps


def parse_mail_content(raw_html: str, raw_text: str = "") -> ImportedMailTemplate:
    content_html = sanitize_content_html(raw_html)
    text = raw_text.strip() or html_to_text(content_html)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    title = extract_title(content_html) or (lines[0] if lines else "Wiadomosc")
    instruction_index = next((index for index, line in enumerate(lines) if line.rstrip(":").lower() == "instrukcja"), -1)
    footer_note = ""
    intro_lines: list[str] = []
    instruction_lines: list[str] = []

    if instruction_index >= 0:
        intro_lines = lines[1:instruction_index]
        instruction_lines = lines[instruction_index:]
    else:
        intro_lines = lines[1:]

    if instruction_lines and instruction_lines[-1].lower() in {"pozdrawiamy"}:
        footer_note = instruction_lines.pop()
    elif lines and lines[-1].lower() in {"pozdrawiamy"}:
        footer_note = lines[-1]
        intro_lines = intro_lines[:-1]

    instruction_text = "\n".join(instruction_lines)
    intro_text = "\n".join(intro_lines).strip()
    instruction_html = extract_instruction_html(content_html) or build_instruction_html(instruction_text)
    body_html = remove_instruction_from_html(content_html) if instruction_html else content_html
    body_html = body_html or paragraphs_to_html(intro_text)
    return ImportedMailTemplate(
        title=title,
        intro_html=paragraphs_to_html(intro_text),
        body_html=body_html,
        body_text=text,
        instruction_html=instruction_html,
        instruction_text=instruction_text,
        footer_note=footer_note,
        assets=[],
    )


def import_mail_template_zip(content: bytes) -> ImportedMailTemplate:
    try:
        archive = zipfile.ZipFile(BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise MailImportError("Niepoprawny plik ZIP.") from exc

    with archive:
        entries = [entry for entry in archive.infolist() if not entry.is_dir()]
        if len(archive.infolist()) > ZIP_MAX_ENTRIES:
            raise MailImportError(f"ZIP zawiera zbyt wiele plików (najwyżej {ZIP_MAX_ENTRIES}).")
        # Declared sizes bound what zipfile will decompress, so they stop decompression bombs early.
        if any(entry.file_size > ZIP_MAX_FILE_BYTES for entry in entries) or sum(entry.file_size for entry in entries) > ZIP_MAX_TOTAL_BYTES:
            raise MailImportError("Pliki w ZIP są po rozpakowaniu zbyt duże.")
        for entry in entries:
            validate_zip_entry(entry.filename)
        names = [entry.filename.replace("\\", "/") for entry in entries]
        html_name = "email.html" if "email.html" in names else next((name for name in names if PurePosixPath(name).suffix.lower() == ".html"), "")
        if not html_name:
            raise MailImportError("ZIP musi zawierac co najmniej jeden plik HTML.")
        txt_name = "email.txt" if "email.txt" in names else next((name for name in names if PurePosixPath(name).suffix.lower() == ".txt"), "")
        raw_html = archive.read(html_name).decode("utf-8-sig", errors="ignore")
        raw_text = archive.read(txt_name).decode("utf-8-sig", errors="ignore") if txt_name else ""
        parsed = parse_mail_content(raw_html, raw_text)
        parsed.assets = []
        for entry in entries:
            normalized = entry.filename.replace("\\", "/")
            suffix = PurePosixPath(normalized).suffix.lower()
            if suffix not in ALLOWED_ASSET_EXTENSIONS:
                continue
            parsed.assets.append(
                {
                    "filename": PurePosixPath(normalized).name,
                    "storage_path": normalized,
                    "mime_type": mimetypes.guess_type(normalized)[0] or "application/octet-stream",
                    "content": archive.read(entry),
                }
            )
        return parsed


def validate_zip_entry(filename: str) -> None:
    normalized = filename.replace("\\", "/")
    path = PurePosixPath(normalized)
    if path.is_absolute() or ".." in path.parts or re.match(r"^[A-Za-z]:", normalized):
        raise MailImportError("ZIP zawiera niedozwolona sciezke pliku.")
    if path.suffix.lower() not in ALLOWED_ZIP_EXTENSIONS:
        raise MailImportError("ZIP zawiera niedozwolony typ pliku.")


def paragraphs_to_html(text: str) -> str:
    paragraphs = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    return "".join(f"<p>{html.escape(paragraph)}</p>" for paragraph in paragraphs)


def extract_title(content_html: str) -> str:
    for tag in ["h1", "h2"]:
        match = re.search(rf"(?is)<{tag}\b[^>]*>(.*?)</{tag}>", content_html or "")
        if match:
            return html_to_text(match.group(1)).strip()
    return ""


def extract_instruction_html(content_html: str) -> str:
    match = re.search(r"(?is)<h[1-4]\b[^>]*>\s*Instrukcja\s*</h[1-4]>\s*(<ol\b.*?</ol>)", content_html or "")
    if match:
        return sanitize_content_html(match.group(1))
    match = re.search(r"(?is)<ol\b.*?</ol>", content_html or "")
    if match:
        return sanitize_content_html(match.group(0))
    return ""


def remove_instruction_from_html(content_html: str) -> str:
    cleaned = re.sub(r"(?is)<h[1-4]\b[^>]*>\s*Instrukcja\s*</h[1-4]>\s*<ol\b.*?</ol>", "", content_html or "")
    return cleaned.strip()


def generate_text_from_html(content_html: str) -> str:
    return html_to_text(content_html)


SPECIAL_LINK_VARIABLES = frozenset({
    'status_url', 'public_status_url', 'participant_action_url', 'podpisz_url',
    'pobierz_url', 'document_url', 'correction_url', 'signed_agreement_download_link',
    'draft_resume_url',
})


class _MailUndefined(ChainableUndefined):
    """Keep the existing empty-value policy, including nested optional values."""

    def __getattr__(self, name):
        if name.startswith('__'):
            raise AttributeError(name)
        return type(self)(name=f'{self._undefined_name}.{name}')

    def __getitem__(self, key):
        return type(self)(name=f'{self._undefined_name}.{key}')

    def __str__(self):
        if _QUIET_UNDEFINED.get():
            return ''
        name = str(self._undefined_name or 'unknown')
        # A dynamic index can contain personal data: log only variable identifiers.
        name = name if re.fullmatch(r'[A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)*', name) else 'unknown'
        label = 'missing_special_link' if name in SPECIAL_LINK_VARIABLES else 'missing_template_variable'
        logger.warning('%s=%s', label, name)
        return ''


# Validation and editor previews render with synthetic or deliberately missing values;
# only real dispatch should report missing variables in the application log.
_QUIET_UNDEFINED: ContextVar[bool] = ContextVar('mail_quiet_undefined', default=False)


@contextmanager
def quiet_missing_variables():
    token = _QUIET_UNDEFINED.set(True)
    try:
        yield
    finally:
        _QUIET_UNDEFINED.reset(token)


def _jinja_env(*, escape_html: bool = False) -> SandboxedEnvironment:
    from services.template_sandbox import LimitedSandboxedEnvironment

    return LimitedSandboxedEnvironment(
        autoescape=escape_html,
        undefined=_MailUndefined,
        finalize=lambda value: "" if value is None else value,
    )


def render_template_text(raw_text: str, context: dict[str, Any], *, escape_html: bool = False) -> str:
    raw_text = raw_text or ""
    env = _jinja_env(escape_html=escape_html)
    context = {key: (_MailUndefined(name=key) if key in SPECIAL_LINK_VARIABLES and not value else value)
               for key, value in context.items()}
    candidates = [raw_text]
    unescaped_text = html.unescape(raw_text)
    if unescaped_text != raw_text:
        candidates.append(unescaped_text)
    last_error: TemplateError | None = None
    for candidate in candidates:
        try:
            return env.from_string(candidate).render(**context)
        except TemplateError as exc:
            last_error = exc
    logger.warning("mail_template_render_failed error=%s", type(last_error).__name__)
    raise TemplateError('Nie można wyrenderować szablonu wiadomości.') from None


def build_status_label(value: str) -> str:
    return STATUS_LABELS.get(str(value or ""), str(value or ""))


def build_mail_context(form, submission, files: list | None = None, extra: dict | None = None,
                       *, participant: dict | None = None) -> dict[str, Any]:
    context: dict[str, Any] = {}
    if submission:
        if participant is None:
            context.update(submission.data_json or {})
            version = getattr(submission, "form_version", None)
            definition = (version.definition_json if version is not None
                          and version.form_id == getattr(form, "id", None)
                          else getattr(form, "definition_json", None)) or {}
            fields = [field for field in definition.get("fields") or [] if isinstance(field, dict)]
            if version is None:
                defined_names = {str(field.get("name") or "") for field in fields}
                fields.extend({"name": item.name, "type": item.type, "options": item.options}
                    for item in getattr(form, "fields", []) or [] if item.active and item.name not in defined_names)
            field_names = {str(field.get("name") or "") for field in fields}
            for field in fields:
                name = str(field.get("name") or "")
                if not name or f"{name}_text" in field_names:
                    continue
                if field.get("visible_if") and not evaluate_scoped_condition(
                        field["visible_if"], root_data=submission.data_json or {},
                        current_data=submission.data_json or {}):
                    continue
                if field.get("type") != "repeatable_group":
                    value = context.get(name)
                    if isinstance(value, (list, tuple, set)):
                        context.setdefault(f"{name}_text", ", ".join(
                            option_label_for_value(field.get("options"), item)
                            for item in value if item is not None and str(item).strip()))
                    elif field.get("type") == "checkbox" and isinstance(value, bool):
                        context.setdefault(f"{name}_text", "Tak" if value else "Nie")
                    continue
                records = context.get(name)
                if not isinstance(records, list):
                    continue
                lines = []
                for index, record in enumerate(records, 1):
                    values = record.get("values", record) if isinstance(record, dict) else {}
                    if not isinstance(values, dict):
                        continue
                    parts = []
                    for child in field.get("fields") or []:
                        if not isinstance(child, dict) or child.get("name") not in values:
                            continue
                        if str(child.get("data_classification") or child.get("sensitivity") or "normal") != "normal":
                            continue
                        if child.get("visible_if") and not evaluate_scoped_condition(
                                child["visible_if"], root_data=submission.data_json or {}, current_data=values):
                            continue
                        value = values[child["name"]]
                        if value in (None, ""):
                            continue
                        if isinstance(value, (list, tuple, set)):
                            display = ", ".join(option_label_for_value(child.get("options"), item)
                                for item in value if item is not None and str(item).strip())
                        elif isinstance(value, bool):
                            display = "Tak" if value else "Nie"
                        else:
                            display = option_label_for_value(child.get("options"), value) if child.get("options") else str(value)
                        if display:
                            parts.append(f"{child.get('label') or child['name']}: {display}")
                    if parts:
                        lines.append(f"{index}. " + ", ".join(parts))
                context[f"{name}_text"] = "\n".join(lines)
            dynamic_contact = {'imiona', 'imie', 'nazwisko', 'email', 'phone', 'telefon'}
            for column in submission.__table__.columns:
                value = getattr(submission, column.name)
                if column.name not in dynamic_contact or value not in (None, '') or column.name not in context:
                    context[column.name] = value
            context["submission"] = dict(context)
            context["data_json"] = dict(submission.data_json or {})
        else:
            from services.mail_recipient_service import PARTICIPANT_FIELDS
            person = {key: str(participant.get(key) or '') for key in PARTICIPANT_FIELDS}
            person.update({key: str(participant[key] or '') for key in ('decision', 'decision_label', 'decision_reason') if key in participant})
            context.update({key: getattr(submission, key, '') for key in (
                'submission_id', 'created_at', 'updated_at', 'process_status', 'workflow_step', 'workflow_stage')})
            context.update(participant=person, participant_name=person['full_name'],
                           imiona=person['first_name'], imie=person['first_name'], nazwisko=person['last_name'],
                           email=person['email'], phone=person['phone'])
    context["form_name"] = getattr(form, "name", "") if form else context.get("form_name", "")
    context["form_title"] = context["form_name"]
    context["form_slug"] = getattr(form, "slug", "") if form else context.get("form_slug", "")
    context["decision"] = context.get("officer_decision", "")
    if not context.get("imie") and context.get("imiona"):
        context["imie"] = context["imiona"]
    context["status_label"] = build_status_label(str(context.get("process_status") or ""))
    process_status_label = get_status_label(str(context.get("process_status") or ""))
    context["process_status_label"] = (
        "Status procesu niedostępny"
        if process_status_label.startswith("Nieznany status:")
        else process_status_label
    )
    context["status_label"] = context["process_status_label"]
    context['public_submission_id'] = context.get('submission_id', '')
    context['submitted_at'] = context.get('created_at', '')
    context['submission_date'] = context['submitted_at']
    context['current_status'] = context['status_label']
    current_stage = str(context.get("workflow_stage") or context.get("workflow_step") or "")
    context["current_stage"] = current_stage
    context["current_stage_label"] = (
        workflow_status_label(current_stage, (getattr(getattr(submission, 'form_version', None), 'definition_json', None)
                                              or getattr(form, "definition_json", {}) or {}))
        if current_stage
        else ""
    )
    context.setdefault("podpisz_url", "")
    context.setdefault("pobierz_url", "")
    context.setdefault("document_url", "")
    context.setdefault("agreement", {})
    context.setdefault("signed_filename", "")
    context.setdefault("urls", {})
    context["files"] = files or []
    context.update(extra or {})
    return context


def _mail_document_names(context: dict[str, Any]) -> list[str]:
    explicit = context.get("mail_documents")
    return [str(item) for item in explicit if item is not None and str(item).strip()] if isinstance(explicit, (list, tuple)) else []


def _with_link_color(content: str, color: str) -> str:
    """Colour links that have no colour of their own; mail clients need it inline."""
    if not color or not content:
        return content
    applier = _InlineStyleApplier([("a", f"color:{color};")])
    applier.feed(content)
    applier.close()
    return applier.html()


def _action_button(look: dict[str, Any], url: str, label: str, background: str) -> str:
    # A coloured cell stays visible in clients that ignore padding or rounded corners on links.
    padding = f'{look["button_padding_y_px"]}px {look["button_padding_x_px"]}px'
    radius = f'border-radius:{look["button_radius_px"]}px;'
    return (
        f'<table role="presentation" align="{look["button_alignment"]}" cellpadding="0" cellspacing="0" class="platform-button" '
        'style="border-collapse:separate;"><tr>'
        f'<td align="center" bgcolor="{background}" style="background:{background};{radius}mso-padding-alt:{padding};">'
        f'<a href="{url}" style="display:inline-block;padding:{padding};{radius}color:{look["button_text_color"]};'
        f'font-size:{look["text_size_px"]}px;font-weight:700;text-decoration:none;">{label}</a></td></tr></table>'
    )


def render_platform_mail_html(
    template,
    context: dict[str, Any],
    footer_html: str = "",
    layout: dict[str, Any] | None = None,
) -> str:
    mail_layout = {**MAIL_LAYOUT, **(layout or {})}
    look = normalize_layout(layout)
    side, gap, block = look["content_padding_px"], look["section_gap_px"], look["block_padding_px"]
    text_size, heading_size = look["text_size_px"], look["section_heading_size_px"]
    line_height = f'{look["line_height_percent"] / 100:g}'
    content_color = look["content_text_color"] or mail_layout["primary_color"]
    title_color = look["heading_color"] or mail_layout["primary_color"]
    heading_style = f'color:{look["heading_color"]};' if look["heading_color"] else ""
    details_background = look["details_background"] or mail_layout["primary_color"]
    details_color = look["details_text_color"]
    border_color = look["border_soft"]
    # Text outside the coloured blocks inherits from <body>; only a changed size is repeated inline.
    inherited_size = "" if text_size == 16 else f"font-size:{text_size}px;"
    block_radius = look["block_radius_px"]
    block_collapse = "collapse" if block_radius == 20 else "separate"
    title = render_template_text(getattr(template, "content_title", "") or getattr(template, "name", "") or "Wiadomosc", context)
    body_html = ""
    for source in (
        getattr(template, "content_html", ""), getattr(template, "body_html", ""),
        getattr(template, "html_body", ""), getattr(template, "content_intro", ""),
    ):
        candidate = sanitize_content_html(render_template_text(source or "", context, escape_html=True))
        if html_to_text(candidate).strip():
            body_html = candidate
            break
    raw_instruction_html = getattr(template, "instruction_html", "") or ""
    raw_instruction_text = getattr(template, "instruction_text", "") or ""
    formatted_instruction = build_instruction_html(raw_instruction_text)
    if not formatted_instruction and raw_instruction_text.strip().rstrip(":").lower() != "instrukcja":
        formatted_instruction = html.escape(raw_instruction_text).replace("\n", "<br>")
    instruction_html = sanitize_content_html(render_template_text(
        raw_instruction_html, context, escape_html=True))
    if not html_to_text(instruction_html).strip():
        instruction_html = sanitize_content_html(render_template_text(
            formatted_instruction, context, escape_html=True))
    instruction_heading = (
        "" if re.match(r"(?is)^\s*<h[1-4]\b[^>]*>\s*Instrukcja\s*</h[1-4]>", instruction_html)
        else '<h2 class="platform-instruction-title" style="margin:0 0 8px;font-size:'
             f'{heading_size}px;line-height:1.3;{heading_style}">Instrukcja</h2>'
    )
    instruction_section = (
        f'<tr class="platform-instruction"><td style="padding:0 {side}px {gap}px;">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="border-collapse:collapse;background:{mail_layout["light_panel_background"]};'
        f'border-left:3px solid {mail_layout["accent_color"]};">'
        f'<tr><td style="padding:{block - 8}px {block - 4}px;color:{content_color};'
        f'font-size:{text_size}px;line-height:{(look["line_height_percent"] + 10) / 100:g};word-break:break-word;">'
        f'{instruction_heading}'
        f'{_with_link_color(instruction_html, look["link_color"])}</td></tr></table></td></tr>'
        if html_to_text(instruction_html).strip()
        else ""
    )
    footer_note = sanitize_content_html(render_template_text(
        getattr(template, "footer_note", "") or "", context, escape_html=True))
    footer_note_section = (
        f'<tr class="platform-footer-note"><td style="padding:0 {side}px {gap}px;">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:{block_collapse};background:{details_background};border-radius:{block_radius}px;">'
        f'<tr><td style="padding:{block}px;color:{details_color};font-size:{text_size}px;line-height:{line_height};">{_with_link_color(footer_note, details_color if look["link_color"] else "")}</td></tr></table>'
        '</td></tr>'
        if html_to_text(footer_note).strip()
        else ""
    )
    layout_footer = sanitize_content_html(render_template_text(
        str(mail_layout.get("footer_html") or ""), context, escape_html=True))
    footer_html = "\n".join(part for part in [layout_footer, footer_html] if part)
    platform_name = html.escape(str(mail_layout.get("platform_name") or ""))
    platform_name_section = (
        f'<tr><td class="platform-name" '
        f'style="padding:0 {side}px 12px;text-align:center;'
        f'color:{title_color};font-size:{text_size}px;font-weight:700;">'
        f'{platform_name}</td></tr>'
        if platform_name
        else ""
    )
    logo_position = str(mail_layout.get("logo_position") or "none")
    if logo_position not in {"none", "header", "before_content", "after_content"}:
        logo_position = "none"
    logo_alignment = str(mail_layout.get("logo_alignment") or "center")
    if logo_alignment not in {"left", "center", "right"}:
        logo_alignment = "center"
    try:
        logo_height = min(200, max(16, int(mail_layout.get("logo_height_px") or 64)))
    except (TypeError, ValueError):
        logo_height = 64
    raw_logo_url = str(mail_layout.get("logo_url") or "").strip()
    safe_logo_url = raw_logo_url if raw_logo_url.lower().startswith(("cid:", "https://", "http://")) else ""
    logo_url = html.escape(safe_logo_url, quote=True)
    logo_margin = {
        "left": "0 auto 0 0",
        "center": "0 auto",
        "right": "0 0 0 auto",
    }[logo_alignment]
    logo_block = (
        f'<div class="platform-logo platform-logo-{logo_position}" data-logo-position="{logo_position}" '
        f'align="{logo_alignment}" style="text-align:{logo_alignment};">'
        f'<img src="{logo_url}" alt="" height="{logo_height}" '
        f'style="height:{logo_height}px;width:auto;max-width:100%;object-fit:contain;object-position:{logo_alignment} center;display:block;border:0;margin:{logo_margin};">'
        "</div>"
        if logo_position != "none" and logo_url
        else ""
    )

    def logo_row(position: str) -> str:
        if logo_position != position or not logo_block:
            return ""
        return f'<tr><td style="padding:0 {side}px {gap}px;">{logo_block}</td></tr>'

    header_logo_section = logo_row("header")
    before_content_logo_section = logo_row("before_content")
    after_content_logo_section = logo_row("after_content")
    
    # The platform layout never owns the mail-footer logo. A footer logo is
    # rendered exclusively by MailDispatchService.build_footer().
    footer_parts = [footer_html]
    footer_content = "\n".join(part for part in footer_parts if part)
    footer_separator = (
        f'<tr class="platform-footer-separator"><td style="padding:0 {side}px {gap}px;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
        f'<td height="1" style="height:1px;border-top:1px solid {border_color};font-size:0;line-height:0;">&nbsp;</td>'
        '</tr></table></td></tr>'
        if look["footer_separator"] == "line" else ""
    )
    footer_section = footer_separator + (
        f'<tr><td class="platform-layout-footer" style="padding:0 {side}px {gap}px;{inherited_size}">'
        f'{_with_link_color(footer_content, look["link_color"])}</td></tr>'
        if footer_content
        else ""
    )
    info_rows = context.get("mail_details") or [
        ("Numer zgłoszenia", context.get("submission_id", "")),
        ("Formularz", context.get("form_name", "")),
        ("Data", context.get("submitted_at", "")),
    ]
    info_rows = [(str(label), str(value)) for label, value in info_rows if label not in (None, "") and value not in (None, "")]
    info_html = "".join(
        f'<tr><td style="padding:4px 0;color:{details_color};font-size:{text_size}px;line-height:{line_height};word-break:break-word;">'
        f'<strong>{html.escape(label)}:</strong> '
        f'<strong style="color:{mail_layout["accent_color"]};">{html.escape(value)}</strong>'
        f'</td></tr>'
        for label, value in info_rows
    )
    info_section = (
        f'<tr class="platform-mail-details"><td style="padding:0 {side}px {gap}px;">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:{block_collapse};background:{details_background};border-radius:{block_radius}px;"><tr><td style="padding:{block}px;">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;">{info_html}</table>'
        f'</td></tr></table></td></tr>'
        if info_html and getattr(template, "include_submission_details", True) is not False else ""
    )
    body_section = (
        f'<tr class="platform-mail-body"><td style="padding:0 {side}px {gap}px;">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:{block_collapse};background:{mail_layout["light_panel_background"]};border:1px solid {border_color};border-radius:{block_radius}px;"><tr><td style="padding:{block}px;color:{content_color};font-size:{text_size}px;line-height:{line_height};">{_with_link_color(body_html, look["link_color"])}</td></tr></table>'
        f'</td></tr>'
        if html_to_text(body_html).strip() else ""
    )
    documents = _mail_document_names(context)
    documents_section = (
        f'<tr class="platform-documents"><td style="padding:0 {side}px {gap}px;{inherited_size}">'
        f'<h2 style="margin:0 0 12px;font-size:{heading_size}px;{heading_style}">Dokumenty</h2>'
        '<ul style="margin:0;padding-left:20px;">'
        + "".join(f'<li style="padding:0 0 6px;">{html.escape(item)}</li>' for item in documents)
        + '</ul></td></tr>'
        if documents else ""
    )
    action_text = str(context.get("mail_action_text") or "").strip()
    action_url = str(context.get("mail_action_url") or "").strip()
    safe_action_url = action_url if action_url.lower().startswith(("https://", "http://")) else ""
    action_label = html.escape(str(context.get("mail_action_link_label") or "Przejdź do zgłoszenia"))
    action_href = html.escape(safe_action_url, quote=True)
    if not safe_action_url:
        action_link = ""
    elif look["action_style"] == "button":
        action_link = _action_button(look, action_href, action_label, look["button_background"] or mail_layout["primary_color"])
    else:
        action_link = _with_link_color(f'<a href="{action_href}">{action_label}</a>', look["link_color"])
    action_section = (
        f'<tr class="platform-action"><td style="padding:0 {side}px {gap + 4}px;{inherited_size}">'
        f'<h2 style="margin:0 0 8px;font-size:{heading_size}px;{heading_style}">Dalsze działanie</h2>'
        f'<p style="margin:0 0 8px;">{html.escape(action_text)}</p>{action_link}</td></tr>'
        if action_text or safe_action_url else ""
    )
    width = look["container_width_px"]
    card_style = f'width:100%;max-width:{width}px;'
    if look["card_radius_px"] or look["card_border_px"]:
        card_style += f'border-collapse:separate;border-radius:{look["card_radius_px"]}px;'
        if look["card_border_px"]:
            card_style += f'border:{look["card_border_px"]}px solid {border_color};'
    else:
        card_style += "border-collapse:collapse;"
    card_style += f'background:{mail_layout["card_background"]};'
    font_family = mail_layout["font_family"]
    if look["font_family_id"] != "arial":
        font_family = FONT_STACKS[look["font_family_id"]][1]
        card_style += f"font-family:{font_family};"
    text_color = look["content_text_color"] or mail_layout["text_color"]
    if look["content_text_color"]:
        card_style += f"color:{text_color};"
    # Outlook for Windows ignores max-width, so a chosen width needs a table only Outlook can see.
    outlook_open = outlook_close = ""
    if width != 600:
        outlook_open = (f'<!--[if mso]><table role="presentation" align="center" width="{width}" cellpadding="0" '
                        'cellspacing="0"><tr><td><![endif]-->\n')
        outlook_close = "\n<!--[if mso]></td></tr></table><![endif]-->"
    card_top = (
        f'<tr><td height="{look["card_top_padding_px"]}" style="height:{look["card_top_padding_px"]}px;'
        'font-size:0;line-height:0;">&nbsp;</td></tr>\n' if look["card_top_padding_px"] else ""
    )
    mobile_rules = ""
    if look["title_size_px"] > 30:
        mobile_rules += "\n  .platform-title h1 { font-size:30px !important; }"
    if logo_block:
        # A wide logo narrowed to the screen keeps its proportions also without object-fit support.
        mobile_rules += f"\n  .platform-logo img {{ height:auto !important; max-height:{logo_height}px !important; }}"
    return f"""<!doctype html>
<html lang="pl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
@media(max-width:550px) {{
  .platform-title {{ font-size:29.4px !important; }}{mobile_rules}
}}
</style>
</head>
<body style="margin:0;padding:0;background:{mail_layout["body_background"]};font-family:{font_family};color:{text_color};line-height:{line_height};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;background:{mail_layout["body_background"]};">
<tr><td align="center" style="padding:{look["outer_margin_px"]}px 0;">
{outlook_open}<table role="presentation" width="100%" cellpadding="0" cellspacing="0" class="platform-mail-card" style="{card_style}">
{card_top}    {header_logo_section}
    {platform_name_section}
<tr><td class="platform-title" style="padding:0 {side}px {gap}px;text-align:center;"><h1 style="margin:0;color:{title_color};font-size:{look["title_size_px"]}px;font-weight:700;line-height:1.3;">{html.escape(title)}</h1></td></tr>
    {before_content_logo_section}
    {info_section}
    {body_section}
    {after_content_logo_section}
    {instruction_section}
    {documents_section}
    {action_section}
    {footer_note_section}
    {footer_section}
</table>{outlook_close}
</td></tr>
</table>
</body>
</html>"""


def render_platform_mail_text(template, context: dict[str, Any], *, footer_text: str = "") -> str:
    title = html_to_text(render_template_text(
        getattr(template, "content_title", "") or getattr(template, "name", "") or "Wiadomosc", context))
    body = ""
    for source in (
        getattr(template, "body_text", ""), getattr(template, "text_body", ""),
        getattr(template, "content_text", ""), getattr(template, "content_intro", ""),
        getattr(template, "content_html", ""), getattr(template, "body_html", ""),
        getattr(template, "html_body", ""),
    ):
        candidate = html_to_text(render_template_text(source or "", context), preserve_links=True)
        if candidate.strip():
            body = candidate
            break
    instruction = ""
    for source in (getattr(template, "instruction_text", ""), getattr(template, "instruction_html", "")):
        candidate = html_to_text(render_template_text(source or "", context), preserve_links=True)
        if candidate.strip():
            instruction = candidate
            break
    instruction_text = (
        instruction if instruction.splitlines()[0].strip().rstrip(":").casefold() == "instrukcja"
        else f"Instrukcja:\n{instruction}"
    ) if instruction else ""
    footer = html_to_text(render_template_text(
        getattr(template, "footer_note", "") or "", context), preserve_links=True)
    details = context.get("mail_details") or [
        ("Numer zgłoszenia", context.get("submission_id", "")),
        ("Formularz", context.get("form_name", "")),
        ("Data", context.get("submitted_at", "")),
    ]
    details_text = "Dane zgłoszenia:\n" + "\n".join(
        f"{html_to_text(str(label))}: {html_to_text(str(value), preserve_links=True)}"
        for label, value in details if label not in (None, "") and value not in (None, "")
    ) if getattr(template, "include_submission_details", True) is not False and any(
        label not in (None, "") and value not in (None, "") for label, value in details
    ) else ""
    documents = _mail_document_names(context)
    documents_text = "Dokumenty:\n" + "\n".join(
        f"- {html_to_text(str(item))}" for item in documents if str(item).strip()) if documents else ""
    action_text = html_to_text(str(context.get("mail_action_text") or "")).strip()
    action_url = str(context.get("mail_action_url") or "").strip()
    action_url = action_url if action_url.lower().startswith(("https://", "http://")) else ""
    action = "\n".join(part for part in (action_text, action_url) if part)
    parts = [title, body, details_text, instruction_text, documents_text,
             f"Dalsze działanie:\n{action}" if action else "", footer,
             f"--------------------------------\n{footer_text}" if footer_text.strip() else ""]
    return "\n\n".join(part.strip() for part in parts if part and part.strip())
