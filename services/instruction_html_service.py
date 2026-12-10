from __future__ import annotations

import html
import re
from collections.abc import Mapping
from html.parser import HTMLParser
from urllib.parse import urlsplit


ALLOWED_INSTRUCTION_TAGS = {"p", "br", "strong", "b", "em", "i", "ul", "ol", "li", "a"}
DROP_WITH_CONTENT_TAGS = {"script", "style", "iframe", "object", "embed", "svg", "math", "template"}
ALLOWED_LINK_SCHEMES = {"", "http", "https", "mailto", "tel"}
FORM_DESCRIPTION_TAGS = {"p", "div", "br", "strong", "b", "em", "i", "u", "ul", "ol", "li"}
FORM_STATIC_TEXT_TAGS = ALLOWED_INSTRUCTION_TAGS | {"h1", "h2", "h3", "h4", "h5", "h6", "u"}


def sanitize_instruction_html(
    value: object, *, limit: int = 50_000, link_schemes: frozenset[str] | None = None,
    allowed_tags: set[str] = ALLOWED_INSTRUCTION_TAGS,
) -> str:
    """Return a small, safe HTML fragment suitable for instructions and JSON APIs."""
    source = str(value or "").replace("\x00", "")[:limit]
    parser = _InstructionHTMLSanitizer(link_schemes or frozenset(ALLOWED_LINK_SCHEMES), allowed_tags=allowed_tags)
    parser.feed(source)
    parser.close()
    return parser.result().strip()


def sanitize_workflow_instruction_html(value: object) -> str:
    return sanitize_instruction_html(value, link_schemes=frozenset({"http", "https"}))


def sanitize_form_static_text_html(field: Mapping[str, object]) -> str:
    """Render saved information; older definitions stored it in the label."""
    content = field.get("content_html") or ""
    if not str(content).strip() and field.get("label") != "Tekst informacyjny":
        content = field.get("label") or ""
    return sanitize_instruction_html(
        content, link_schemes=frozenset({"http", "https", "mailto"}), allowed_tags=FORM_STATIC_TEXT_TAGS,
    )


def sanitize_form_description_html(value: object) -> str:
    """Normalize legacy plain text and retain only supported description formatting."""
    source = str(value or "").replace("\x00", "")[:50_000]
    html_tag = r"</?(?:p|div|br|strong|b|em|i|u|ul|ol|li|script|style|iframe|object|embed|svg|math|template)\b"
    if not re.search(html_tag, source, re.I):
        return "".join(f"<p>{html.escape(line)}</p>" for line in source.splitlines() if line.strip()) or (
            f"<p>{html.escape(source)}</p>" if source.strip() else ""
        )
    parser = _InstructionHTMLSanitizer(frozenset(), allowed_tags=FORM_DESCRIPTION_TAGS, allow_alignment=True)
    parser.feed(source)
    parser.close()
    return parser.result().strip()


class _InstructionHTMLSanitizer(HTMLParser):
    def __init__(
        self, link_schemes: frozenset[str], *, allowed_tags: set[str] = ALLOWED_INSTRUCTION_TAGS,
        allow_alignment: bool = False,
    ) -> None:
        super().__init__(convert_charrefs=True)
        self.link_schemes = link_schemes
        self.allowed_tags = allowed_tags
        self.allow_alignment = allow_alignment
        self.output: list[str] = []
        self.open_tags: list[tuple[str, str]] = []
        self.suppressed_tags: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if self.suppressed_tags:
            self.suppressed_tags.append(tag)
            return
        if tag in DROP_WITH_CONTENT_TAGS:
            self.suppressed_tags.append(tag)
            return
        if tag not in self.allowed_tags:
            return
        if tag == "br":
            self.output.append("<br>")
            return
        output_tag = "p" if tag == "div" else tag
        if tag == "a":
            self.output.append(self._safe_anchor(attrs))
        elif self.allow_alignment and output_tag == "p":
            values = {name.lower(): str(value or "") for name, value in attrs}
            style = values.get("style", "")
            match = re.search(r"(?:^|;)\s*text-align\s*:\s*(left|center|right|justify)\s*(?:;|$)", style, re.I)
            class_match = re.search(
                r"(?:^|\s)form-description-align-(left|center|right|justify)(?:\s|$)",
                values.get("class", ""),
            )
            alignment = match.group(1).lower() if match else (
                values.get("align", "").lower() or (class_match.group(1) if class_match else "")
            )
            css_class = f' class="form-description-align-{alignment}"' if alignment in {"left", "center", "right", "justify"} else ""
            self.output.append(f"<p{css_class}>")
        else:
            self.output.append(f"<{output_tag}>")
        self.open_tags.append((tag, output_tag))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag.lower() != "br":
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self.suppressed_tags:
            if tag in self.suppressed_tags:
                while self.suppressed_tags:
                    current = self.suppressed_tags.pop()
                    if current == tag:
                        break
            return
        if tag not in (original for original, _ in self.open_tags):
            return
        while self.open_tags:
            original, output_tag = self.open_tags.pop()
            self.output.append(f"</{output_tag}>")
            if original == tag:
                break

    def handle_data(self, data: str) -> None:
        if not self.suppressed_tags:
            self.output.append(html.escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        self.handle_data(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.handle_data(f"&#{name};")

    def result(self) -> str:
        while self.open_tags:
            self.output.append(f"</{self.open_tags.pop()[1]}>")
        return "".join(self.output)

    def _safe_anchor(self, attrs: list[tuple[str, str | None]]) -> str:
        values = {str(name).lower(): str(value or "") for name, value in attrs}
        href = "".join(character for character in values.get("href", "").strip() if ord(character) >= 32)
        try:
            scheme = urlsplit(href).scheme.lower()
        except ValueError:
            href = ""
            scheme = ""
        if scheme not in self.link_schemes:
            href = ""
        parts = ["<a"]
        if href:
            parts.append(f' href="{html.escape(href, quote=True)}"')
        if scheme in {"http", "https"} or values.get("target") == "_blank":
            parts.append(' target="_blank"')
        parts.append(' rel="noopener noreferrer">')
        return "".join(parts)
