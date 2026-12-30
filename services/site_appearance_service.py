"""Look of the public pages, chosen by an administrator."""
from __future__ import annotations

import re

from flask import current_app, g
from sqlalchemy.orm import Session

from database import create_session_factory
from models import SiteSetting

APPEARANCES = {"classic": "Oryginalny", "colorful": "Kolorowy", "bold": "Wyrazisty", "line": "Linia", "folders": "Teczki",
               "capsules": "Kapsuły", "glow": "Poświata"}
# Ready-made colours of the "bold" look: top of the page and buttons.
BOLD_PRESETS = {
    "Koral": ("#ff7252", "#2a0f0a"),
    "Granat": ("#1d3fbb", "#ffd64d"),
    "Las": ("#0b6b45", "#ffd64d"),
    "Śliwka": ("#5b2a86", "#ff8fb1"),
    "Słońce": ("#ffc933", "#17181a"),
    "Błękit": ("#8fc7ff", "#12305c"),
    "Mięta": ("#7fe0b8", "#0d3b2e"),
    "Grafit": ("#23262b", "#ff7252"),
}
LINE_PRESETS = {
    "Niebieska": "#2f55ff",
    "Fioletowa": "#7a3ff2",
    "Malinowa": "#e0246f",
    "Koralowa": "#f4511e",
    "Zielona": "#0b8457",
    "Grafitowa": "#3a3f4b",
}
# Colours of the tiles, defined in public_colorful.css; folders, capsules and glow adjust them in their own files.
PALETTES = {"vivid": "Żywa", "pastel": "Pastelowa", "cool": "Chłodna", "warm": "Ciepła"}
CHOICES = {
    "appearance": APPEARANCES,
    "palette": PALETTES,
    "font": {"auto": "Dobrana do wyglądu", "inter": "Inter", "onest": "Onest", "system": "Systemowa", "serif": "Szeryfowa"},
    "corners": {"round": "Okrągłe", "soft": "Lekko zaokrąglone", "square": "Proste"},
    "drawings": {"show": "Pokaż", "hide": "Ukryj"},
    "default_theme": {"auto": "Jak w urządzeniu", "light": "Jasny", "dark": "Ciemny"},
}
TEXT_LIMITS = {"home_title": 80, "home_text": 200}
COLORS = dict(zip(("main_color", "button_color"), BOLD_PRESETS["Koral"])) | {"line_color": LINE_PRESETS["Niebieska"]}
DEFAULT_LOOK = {field: next(iter(options)) for field, options in CHOICES.items()} | COLORS | dict.fromkeys(TEXT_LIMITS, "")
_KEYS = {field: f"public_{field}" for field in DEFAULT_LOOK} | {field: f"bold_{field}" for field in ("main_color", "button_color")}
_HEX = re.compile(r"#[0-9a-f]{6}")
_WHITE, _INK, _BLACK, _DARK_PAGE = "#ffffff", "#17181a", "#000000", "#161415"


def _clean(field: str, value: str) -> str:
    """Normalised value of one field; ValueError carries the message for the administrator."""
    if field in CHOICES:
        if value not in CHOICES[field]:
            raise ValueError("Wybierz jedną z dostępnych opcji wyglądu.")
        return value
    if field in COLORS:
        value = value.strip().lower()
        if not _HEX.fullmatch(value):
            raise ValueError("Podaj kolory w zapisie #rrggbb.")
        return value
    value = " ".join(value.split())
    if len(value) > TEXT_LIMITS[field]:
        raise ValueError(f"Tekst na stronie głównej może mieć najwyżej {TEXT_LIMITS[field]} znaków.")
    return value


def _valid(values, base: dict[str, str]) -> dict[str, str]:
    """``base`` with every correct value applied; the wrong ones are left out."""
    look = dict(base)
    for field in look:
        if field in values:
            try:
                look[field] = _clean(field, values[field])
            except ValueError:
                pass
    return look


def get_look(db: Session) -> dict[str, str]:
    stored = {row.key: row.value for row in db.query(SiteSetting).filter(SiteSetting.key.in_(_KEYS.values()))}
    return _valid({field: stored[key] for field, key in _KEYS.items() if key in stored}, DEFAULT_LOOK)


def save_look(db: Session, values) -> None:
    """Fields missing from ``values`` keep what is stored."""
    cleaned = {field: _clean(field, values[field]) for field in DEFAULT_LOOK if field in values}
    for field, value in cleaned.items():
        db.merge(SiteSetting(key=_KEYS[field], value=value))


def _mix(color: str, other: str, share: float) -> str:
    pairs = ((int(color[i:i + 2], 16), int(other[i:i + 2], 16)) for i in (1, 3, 5))
    return "#" + "".join(f"{round(a + (b - a) * share):02x}" for a, b in pairs)


def contrast(first: str, second: str) -> float:
    """WCAG contrast ratio."""
    def luminance(color: str) -> float:
        parts = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        red, green, blue = (v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in parts)
        return 0.2126 * red + 0.7152 * green + 0.0722 * blue

    low, high = sorted((luminance(first), luminance(second)))
    return (high + 0.05) / (low + 0.05)


def _text_on(color: str) -> str:
    best = max((_INK, _WHITE), key=lambda text: contrast(text, color))
    return best if contrast(best, color) >= 4.5 else _BLACK


def _until(color: str, against: str, ratio: float, toward: str) -> str:
    """The chosen colour, moved toward black or white only as far as the contrast needs."""
    return next(mixed for step in range(51)
                if contrast(mixed := _mix(color, toward, step / 50), against) >= ratio)


def _variables(themes: dict[str, dict[str, str]]) -> str:
    return "; ".join(f"--{theme}-{name}: {value}" for theme, values in themes.items() for name, value in values.items())


def bold_style(main: str, button: str) -> str:
    """CSS variables of both themes; every text stays readable whatever colours were chosen."""
    dark_button = button if contrast(button, _DARK_PAGE) >= 3 else main
    themes = {
        "light": (main, _mix(_WHITE, main, 0.12), _until(button, _WHITE, 1.3, _BLACK)),
        "dark": (_until(main, _WHITE, 9, _BLACK), _mix(_DARK_PAGE, main, 0.12), _until(dark_button, _DARK_PAGE, 3, _WHITE)),
    }
    variables = {}
    for theme, (top, soft, control) in themes.items():
        text, control_text = _text_on(top), _text_on(control)
        variables[theme] = {
            "top": top,
            "top-text": text,
            "top-inverse": _INK if text == _WHITE else _WHITE,
            "logo": "brightness(0) invert(1)" if text == _WHITE else "brightness(0)",
            "soft": soft,
            "button": control,
            "button-text": control_text,
            "button-hover": _hover(control, control_text),
        }
    return _variables(variables)


def _hover(control: str, text: str) -> str:
    return _mix(control, _BLACK if text == _WHITE else _WHITE, 0.2)


def line_style(color: str) -> str:
    """CSS variables of the "line" look; page, text and buttons all come from the one chosen colour."""
    light_page, dark_page = _mix(_WHITE, color, 0.02), _mix("#0b0c12", color, 0.08)
    themes = {
        "light": (light_page, _mix(light_page, color, 0.1), _until(_mix(color, _BLACK, 0.6), light_page, 13, _BLACK),
                  _until(color, light_page, 3, _BLACK)),
        "dark": (dark_page, _mix(dark_page, color, 0.14), _mix(_WHITE, color, 0.08), _until(color, dark_page, 4.5, _WHITE)),
    }
    variables = {}
    for theme, (page, soft, ink, line) in themes.items():
        on_line = _text_on(line)
        variables[theme] = {"page": page, "soft": soft, "ink": ink, "muted": _mix(ink, page, 0.25), "line": line,
                            "on-line": on_line, "line-hover": _hover(line, on_line)}
    return _variables(variables)


def look_style(look: dict[str, str]) -> str:
    """Colours chosen by the administrator, for the style attribute of <html>."""
    if look["appearance"] == "bold":
        return bold_style(look["main_color"], look["button_color"])
    return line_style(look["line_color"]) if look["appearance"] == "line" else ""


def current_look() -> dict[str, str]:
    """Look of this response; public pages must open even when the settings cannot be read."""
    database_url = current_app.config.get("DATABASE_URL")
    if not database_url:
        return dict(DEFAULT_LOOK)
    try:
        with create_session_factory(database_url)() as db:
            look = get_look(db)
    except Exception:
        current_app.logger.exception("Nie udało się pobrać wyglądu strony.")
        return dict(DEFAULT_LOOK)
    preview = g.get("look_preview")
    return _valid(preview, look) if preview else look
