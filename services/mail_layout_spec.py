"""Contract of the global mail layout stored in ``SystemMailSettings.layout_config``.

One table drives the stored keys, their limits, the form parser, the renderer and the editor.
Every key is optional: a missing key keeps the look the platform had before the key existed.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable, Mapping

FORM_PREFIX = "layout_"
EXPORT_FORMAT = "mail-layout"
EXPORT_VERSION = 1
PLATFORM_NAME_LIMIT = 255
HEX_COLOR_RE = re.compile(r"#[0-9a-fA-F]{6}")

COLORS: dict[str, str] = {
    "primary_color": "#1d2e5b",
    "accent_color": "#c8a35d",
    "body_background": "#f0f1f5",
    "card_background": "#ffffff",
    "light_panel_background": "#f7f3ec",
    "border_soft": "#e3dbcd",
    "details_text_color": "#ffffff",
    "button_text_color": "#ffffff",
}
# An empty value means "follow the rule of the renderer", e.g. headings use the primary colour.
OPTIONAL_COLORS: tuple[str, ...] = (
    "content_text_color", "heading_color", "link_color", "details_background", "button_background",
)
# key: (default, minimum, maximum)
NUMBERS: dict[str, tuple[int, int, int]] = {
    "logo_height_px": (64, 16, 200),
    "text_size_px": (16, 14, 20),
    "title_size_px": (30, 22, 40),
    "section_heading_size_px": (20, 16, 28),
    "line_height_percent": (140, 120, 180),
    "container_width_px": (600, 480, 720),
    "outer_margin_px": (24, 0, 64),
    "card_top_padding_px": (0, 0, 48),
    "content_padding_px": (24, 12, 40),
    "block_padding_px": (24, 12, 40),
    "section_gap_px": (16, 8, 40),
    "card_radius_px": (0, 0, 32),
    "block_radius_px": (20, 0, 32),
    "card_border_px": (0, 0, 4),
    "button_radius_px": (6, 0, 32),
    "button_padding_y_px": (12, 6, 20),
    "button_padding_x_px": (24, 12, 48),
}
# key: (default, allowed values)
CHOICES: dict[str, tuple[str, tuple[str, ...]]] = {
    "logo_position": ("none", ("none", "header", "before_content", "after_content")),
    "logo_alignment": ("center", ("left", "center", "right")),
    "font_family_id": ("arial", ("arial", "verdana", "tahoma", "trebuchet", "georgia", "times")),
    "action_style": ("link", ("link", "button")),
    "button_alignment": ("left", ("left", "center", "right")),
    "footer_separator": ("none", ("none", "line")),
}
# Fonts installed with the operating systems; nothing is downloaded by the mail client.
FONT_STACKS: dict[str, tuple[str, str]] = {
    "arial": ("Arial", "Arial, Helvetica, sans-serif"),
    "verdana": ("Verdana", "Verdana, Geneva, sans-serif"),
    "tahoma": ("Tahoma", "Tahoma, Verdana, sans-serif"),
    "trebuchet": ("Trebuchet MS", "'Trebuchet MS', Tahoma, sans-serif"),
    "georgia": ("Georgia", "Georgia, 'Times New Roman', serif"),
    "times": ("Times New Roman", "'Times New Roman', Times, serif"),
}

DEFAULT_LAYOUT: dict[str, Any] = {
    "platform_name": "Platforma formularzy",
    "footer_html": "",
    "logo_id": None,
    **COLORS,
    **{key: "" for key in OPTIONAL_COLORS},
    **{key: default for key, (default, _low, _high) in NUMBERS.items()},
    **{key: default for key, (default, _allowed) in CHOICES.items()},
}

# A palette sets every colour, so choosing one never mixes two schemes.
PALETTES: tuple[dict[str, Any], ...] = (
    {"id": "default", "name": "Domyślna", "colors": {}},
    {"id": "navy", "name": "Urzędowa granatowa", "colors": {
        "primary_color": "#12365f", "accent_color": "#f2c14e", "body_background": "#e6ecf3",
        "light_panel_background": "#f1f5fa", "border_soft": "#c9d6e4",
        "content_text_color": "#1b2a3d", "link_color": "#0b57a4"}},
    {"id": "green", "name": "Instytucjonalna zielona", "colors": {
        "primary_color": "#14532d", "accent_color": "#f4d35e", "body_background": "#e9f1eb",
        "light_panel_background": "#f3f8f4", "border_soft": "#c5dacb",
        "content_text_color": "#1f2d24", "link_color": "#0f6b3a"}},
    {"id": "neutral", "name": "Neutralna", "colors": {
        "primary_color": "#374151", "accent_color": "#fbbf24", "body_background": "#eceef1",
        "light_panel_background": "#f6f7f8", "border_soft": "#d5d9de",
        "content_text_color": "#27303b", "link_color": "#1d4ed8"}},
    {"id": "minimal", "name": "Minimalistyczna", "colors": {
        "primary_color": "#1f2933", "accent_color": "#7c4a03", "body_background": "#ffffff",
        "light_panel_background": "#ffffff", "border_soft": "#d9dee3", "link_color": "#0b57a4",
        "details_background": "#f3f4f6", "details_text_color": "#1f2933"}},
    {"id": "contrast", "name": "Wysokiego kontrastu", "colors": {
        "primary_color": "#000000", "accent_color": "#ffff00", "body_background": "#ffffff",
        "light_panel_background": "#ffffff", "border_soft": "#000000", "link_color": "#0000c8"}},
)


def palette_colors(palette: Mapping[str, Any]) -> dict[str, str]:
    return {**COLORS, **{key: "" for key in OPTIONAL_COLORS}, **palette["colors"]}


def is_color(value: Any) -> bool:
    return isinstance(value, str) and HEX_COLOR_RE.fullmatch(value) is not None


def bounded_number(key: str, value: Any) -> int:
    default, minimum, maximum = NUMBERS[key]
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        parsed = default
    return min(maximum, max(minimum, parsed))


def normalize_layout(layout: Mapping[str, Any] | None) -> dict[str, Any]:
    """Complete a stored layout; unusable values fall back to the default, unknown keys stay."""
    result = {**DEFAULT_LAYOUT, **(layout if isinstance(layout, Mapping) else {})}
    for key, default in COLORS.items():
        if not is_color(result[key]):
            result[key] = default
    for key in OPTIONAL_COLORS:
        if not is_color(result[key]):
            result[key] = ""
    for key in NUMBERS:
        result[key] = bounded_number(key, result[key])
    for key, (default, allowed) in CHOICES.items():
        if not isinstance(result[key], str) or result[key] not in allowed:
            result[key] = default
    return result


def parse_layout_form(form_data: Mapping[str, Any], *, logo_ids: Iterable[int]) -> tuple[dict[str, Any], dict[str, str]]:
    """Read only the submitted fields. Unlike the renderer, a wrong value is an error, never a silent default."""
    values: dict[str, Any] = {}
    errors: dict[str, str] = {}

    def submitted(key: str) -> str | None:
        raw = form_data.get(FORM_PREFIX + key)
        return None if raw is None else str(raw).strip()

    name = submitted("platform_name")
    if name is not None:
        if len(name) > PLATFORM_NAME_LIMIT:
            errors["platform_name"] = f"Nazwa platformy może mieć najwyżej {PLATFORM_NAME_LIMIT} znaków."
        else:
            values["platform_name"] = name
    for key in (*COLORS, *OPTIONAL_COLORS):
        raw = submitted(key)
        if raw is None:
            continue
        if is_color(raw) or (not raw and key in OPTIONAL_COLORS):
            values[key] = raw.lower()
        else:
            errors[key] = "Podaj kolor w zapisie HEX, np. #1d2e5b."
    for key, (_default, minimum, maximum) in NUMBERS.items():
        raw = submitted(key)
        if raw is None:
            continue
        if re.fullmatch(r"[0-9]{1,4}", raw) and minimum <= int(raw) <= maximum:
            values[key] = int(raw)
        else:
            errors[key] = f"Podaj liczbę całkowitą od {minimum} do {maximum}."
    for key, (_default, allowed) in CHOICES.items():
        raw = submitted(key)
        if raw is None:
            continue
        if raw in allowed:
            values[key] = raw
        else:
            errors[key] = "Wybierz jedną z dostępnych opcji."
    raw_logo = submitted("logo_id")
    if raw_logo is not None:
        if not raw_logo:
            values["logo_id"] = None
        elif re.fullmatch(r"[0-9]{1,12}", raw_logo) and int(raw_logo) in set(logo_ids):
            values["logo_id"] = int(raw_logo)
        else:
            errors["logo_id"] = "Wybierz aktywne logo."
    return values, errors


def layout_revision(stored: Mapping[str, Any] | None) -> str:
    """Short digest used to notice that somebody else saved the layout in the meantime."""
    payload = json.dumps(stored or {}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def editor_spec() -> dict[str, Any]:
    """The part of the contract the browser needs to validate and reset values."""
    return {
        "defaults": {key: value for key, value in DEFAULT_LAYOUT.items() if key != "footer_html"},
        "colors": list(COLORS),
        "optional_colors": list(OPTIONAL_COLORS),
        "numbers": {key: [minimum, maximum] for key, (_default, minimum, maximum) in NUMBERS.items()},
        "choices": {key: list(allowed) for key, (_default, allowed) in CHOICES.items()},
        "palettes": [{"id": item["id"], "name": item["name"], "colors": palette_colors(item)} for item in PALETTES],
        "name_limit": PLATFORM_NAME_LIMIT,
        "export": {"format": EXPORT_FORMAT, "version": EXPORT_VERSION},
    }
