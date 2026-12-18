"""Form import: file checks, analysis, review of detected fields and atomic creation.

Routes only translate HTTP to these calls.  Parsing lives in
``services.form_import_parsers`` and temporary state in
``services.form_import_store``.
"""
from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from form_loader import EMAIL_REGEX, SUPPORTED_FIELD_TYPES
from models import AccessRole, Form, FormPermission
from services.admin_form_service import normalize_admin_form_definition, sync_form_fields, validate_admin_form_config
from services.form_import_parsers import (
    RESERVED_FIELD_NAMES,
    SUPPORTED_SUFFIXES,
    ImportFormatError,
    ParsedImport,
    ascii_fold,
    definition_from_parsed,
    field_requires_input_by_default,
    parse_import,
)
from services.form_version_service import FORM_VERSION_DRAFT
from services.instruction_html_service import sanitize_form_description_html
from services.logo_service import can_select_logo
from services.mail_settings_service import MAIL_MODES
from services.process_instruction_service import normalize_instruction_config

ROLE_SUPER_ADMIN = "super_admin"
WIZARD_FIELD_TYPES = (
    "text", "textarea", "email", "tel", "number", "date", "time", "pesel",
    "select", "radio", "checkbox", "section",
)
CHOICE_FIELD_TYPES = frozenset({"select", "radio", "checkbox"})
NON_INPUT_TYPES = frozenset({"section", "static_text"})
FIELD_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,79}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,99}$")
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
SMTP_HOST_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}$|^\[[0-9A-Fa-f:.]+\]$")
LOGO_ALIGNMENTS = ("left", "center", "right")
DEFAULT_LABEL_COLOR = "#7a5c22"
DEFAULT_LABEL_BACKGROUND = "#f7f3ec"
LEGACY_LABEL_COLOR = "#b38d45"
KEEP_ON_TYPE_CHANGE = (
    "name", "label", "required", "placeholder", "help_text", "width", "stage", "visible_if",
    "required_if", "data_classification", "readonly", "availability", "documents",
)
SETTINGS_SUBMITTED_FLAG = "import_settings_submitted"


def mail_form_data(form_data: Mapping[str, Any]) -> dict[str, Any]:
    """Translate the wizard's mail choices to the fields MailSettingsService reads.

    The SMTP password is only kept for the custom SMTP mode.
    """
    data = {key: form_data.get(key) for key in form_data.keys()}
    security = str(form_data.get("form_smtp_security") or "").strip()
    if security in {"starttls", "ssl", "none"}:
        data["form_smtp_use_tls"] = "on" if security == "starttls" else ""
        data["form_smtp_use_ssl"] = "on" if security == "ssl" else ""
    if str(form_data.get("mail_mode") or "system") != "custom":
        data.pop("form_smtp_password", None)
    return data


class FormImportError(ValueError):
    def __init__(self, message: str, *, status: int = 400, step: str = "file") -> None:
        super().__init__(message)
        self.status = status
        self.step = step


@dataclass(frozen=True)
class CreatedForm:
    form_id: int
    version_id: int
    slug: str


def format_size(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB".replace(".", ",").replace(",0 MB", " MB")
    if size >= 1024:
        return f"{round(size / 1024)} KB"
    return f"{size} B"


def normalize_form_slug(value: str) -> str:
    """Transliterate Polish letters and keep the slug characters used by existing forms."""
    slug = re.sub(r"[^a-z0-9_-]+", "_", ascii_fold(str(value or "")).strip().lower()).strip("_-")
    return slug[:100]


def contrast_ratio(foreground: str, background: str) -> float:
    def luminance(color: str) -> float:
        channels = [int(color[index:index + 2], 16) / 255 for index in (1, 3, 5)]
        linear = [value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4 for value in channels]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    lighter, darker = sorted((luminance(foreground), luminance(background)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


class FormImportService:
    def __init__(
        self,
        *,
        form_config_service,
        mail_settings_service,
        form_version_service,
        permission_service,
        audit_log_service=None,
        max_bytes: int = 5 * 1024 * 1024,
    ) -> None:
        self.form_config_service = form_config_service
        self.mail_settings_service = mail_settings_service
        self.form_version_service = form_version_service
        self.permission_service = permission_service
        self.audit_log_service = audit_log_service
        self.max_bytes = int(max_bytes)

    # File checks ---------------------------------------------------------------
    def limits(self) -> dict[str, Any]:
        return {
            "max_bytes": self.max_bytes,
            "max_size_label": format_size(self.max_bytes),
            "extensions": [".json", ".html", ".docx"],
        }

    def check_upload(self, filename: str, content: bytes) -> str:
        clean_name = Path(str(filename or "").replace("\\", "/")).name
        suffix = Path(clean_name).suffix.lower()
        if not clean_name:
            raise FormImportError("Wybierz plik formularza.")
        if suffix not in SUPPORTED_SUFFIXES:
            raise FormImportError("Nieobsługiwany format pliku. Dozwolone formaty to JSON, HTML i DOCX.")
        if not content:
            raise FormImportError("Wybrany plik jest pusty.")
        if len(content) > self.max_bytes:
            raise FormImportError(
                f"Plik jest za duży. Maksymalny rozmiar to {format_size(self.max_bytes)}.", status=413
            )
        return clean_name

    # Analysis ------------------------------------------------------------------
    def analyze(self, content: bytes, filename: str) -> dict[str, Any]:
        clean_name = self.check_upload(filename, content)
        try:
            parsed = parse_import(content, clean_name)
        except ImportFormatError as exc:
            raise FormImportError(str(exc), status=422) from None
        if parsed.errors:
            raise FormImportError(" ".join(parsed.errors[:5]), status=422)
        if parsed.source_format != "json" and not any(
            row.field.get("type") not in NON_INPUT_TYPES for row in parsed.rows
        ):
            raise FormImportError(
                "Nie wykryto pól formularza w pliku. Sprawdź instrukcję przygotowania pliku albo użyj pliku przykładowego.",
                status=422,
            )
        rows = [
            {"key": f"r{index}", **row.as_dict()}
            for index, row in enumerate(parsed.rows, start=1)
        ]
        payload = {
            "format": parsed.source_format,
            "file": {
                "name": clean_name,
                "extension": Path(clean_name).suffix.lower().lstrip(".").upper(),
                "size": len(content),
                "size_label": format_size(len(content)),
            },
            "title": parsed.title,
            "base_definition": parsed.base_definition,
            "rows": rows,
            "warnings": list(parsed.warnings),
            "meta": self._suggested_meta(parsed),
            "nested_document_fields": self._nested_document_field_count(parsed.base_definition),
        }
        return payload

    @staticmethod
    def _nested_document_field_count(base: Mapping[str, Any]) -> int:
        documents = base.get("documents")
        items = documents.values() if isinstance(documents, dict) else documents if isinstance(documents, list) else []
        return sum(len(item.get("fields") or []) for item in items if isinstance(item, dict))

    @staticmethod
    def _suggested_meta(parsed: ParsedImport) -> dict[str, str]:
        base = parsed.base_definition
        title = str(base.get("title") or parsed.title or "").strip()[:255]
        name = str(base.get("name") or title).strip()[:255]
        return {
            "name": name,
            "title": title,
            "slug": normalize_form_slug(str(base.get("slug") or title or Path(parsed.title).stem)),
            "description": str(base.get("description") or ""),
            "label_text": str(base.get("label_text") or base.get("project_label") or "").strip()[:255],
        }

    def client_view(self, payload: Mapping[str, Any], token: str) -> dict[str, Any]:
        definition, row_errors, errors = self.assemble(payload, None)
        rows = []
        for row in payload["rows"]:
            field = row["field"]
            field_type = str(field.get("type") or "")
            rows.append({
                "key": row["key"],
                "name": str(field.get("name") or ""),
                "label": str(field.get("label") or ""),
                "type": field_type,
                "required": bool(field.get("required", field_requires_input_by_default(field))) and field_type not in NON_INPUT_TYPES,
                "options": [
                    {"value": str(option.get("value", "")), "label": str(option.get("label", option.get("value", "")))}
                    if isinstance(option, dict) else {"value": str(option), "label": str(option)}
                    for option in (field.get("options") or [])[:100]
                ],
                "confidence": row["confidence"],
                "notes": row["notes"],
                "errors": row_errors.get(row["key"], []),
                "extra_properties": sorted(
                    key for key in field
                    if key not in {"name", "label", "type", "required", "options"}
                )[:30],
            })
        return {
            "token": token,
            "format": payload["format"],
            "file": payload["file"],
            "meta": payload["meta"],
            "rows": rows,
            "warnings": payload["warnings"],
            "errors": errors,
            "nested_document_fields": payload.get("nested_document_fields", 0),
            "verified_source": payload["format"] == "json",
            "field_types": list(WIZARD_FIELD_TYPES),
        }

    # Review ----------------------------------------------------------------------
    def assemble(
        self, payload: Mapping[str, Any], reviewed: list[Mapping[str, Any]] | None
    ) -> tuple[dict | None, dict[str, list[str]], list[str]]:
        """Merge reviewed rows into the analysed definition and validate the result.

        ``reviewed=None`` validates the analysis as detected.  Returns the
        normalized definition (``None`` when invalid), per-row errors keyed by
        row id and form-level errors.
        """
        rows_by_key = {row["key"]: row for row in payload["rows"]}
        if reviewed is None:
            reviewed = [
                {
                    "id": row["key"], "key": row["key"],
                    "name": row["field"].get("name"), "label": row["field"].get("label"),
                    "type": row["field"].get("type"),
                    "required": row["field"].get("required", field_requires_input_by_default(row["field"])),
                }
                for row in payload["rows"]
            ]
        if not isinstance(reviewed, list):
            return None, {}, ["Nieprawidłowa lista pól."]

        row_errors: dict[str, list[str]] = {}
        fields: list[dict] = []
        names: dict[str, str] = {}
        used_keys: set[str] = set()
        for position, item in enumerate(reviewed, start=1):
            if not isinstance(item, Mapping):
                return None, {}, ["Nieprawidłowa lista pól."]
            row_id = str(item.get("id") or item.get("key") or f"new{position}")[:40]
            key = str(item.get("key") or "")
            problems = row_errors.setdefault(row_id, [])
            base_row = rows_by_key.get(key) if key else None
            if key and (base_row is None or key in used_keys):
                problems.append("Nieznany lub powtórzony wiersz analizy.")
                continue
            used_keys.add(key)
            field = self._reviewed_field(base_row["field"] if base_row else None, item, problems)
            if field is None:
                continue
            name = str(field.get("name") or "")
            if field.get("type") not in NON_INPUT_TYPES and name:
                if name in names:
                    problems.append(f"Nazwa techniczna „{name}” powtarza się.")
                    row_errors.setdefault(names[name], []).append(f"Nazwa techniczna „{name}” powtarza się.")
                else:
                    names[name] = row_id
            fields.append(field)
        row_errors = {key: list(dict.fromkeys(value)) for key, value in row_errors.items() if value}

        errors: list[str] = []
        if payload["format"] != "json" and not any(field.get("type") not in NON_INPUT_TYPES for field in fields):
            errors.append("Formularz musi zawierać co najmniej jedno pole do wypełnienia. Dodaj pole lub wgraj inny plik.")
        if row_errors or errors:
            return None, row_errors, errors
        definition, definition_errors = self.validate_definition(payload["base_definition"], fields)
        return definition, row_errors, definition_errors

    def _reviewed_field(self, base: Mapping[str, Any] | None, item: Mapping[str, Any], problems: list[str]) -> dict | None:
        field = deepcopy(dict(base)) if base else {}
        original_type = str(field.get("type") or "")
        field_type = str(item.get("type") or "").strip()
        allowed_types = set(WIZARD_FIELD_TYPES) | ({original_type} if original_type in SUPPORTED_FIELD_TYPES else set())
        if not field_type:
            problems.append("Wybierz typ pola.")
            return None
        if field_type not in allowed_types:
            problems.append(f"Typ pola „{field_type}” nie jest obsługiwany.")
            return None
        label = re.sub(r"\s+", " ", str(item.get("label") or "")).strip()
        label_optional = field_type == "static_text" or (base is not None and not str(base.get("label") or "").strip())
        if not label and not label_optional:
            problems.append("Podaj etykietę.")
        if len(label) > 300:
            problems.append("Etykieta może mieć najwyżej 300 znaków.")
        if field_type != original_type and base is not None:
            field = {key: value for key, value in field.items() if key in KEEP_ON_TYPE_CHANGE}
            if original_type in CHOICE_FIELD_TYPES and field_type in CHOICE_FIELD_TYPES:
                field["options"] = deepcopy(base.get("options") or [])
        field["type"] = field_type
        if label or not label_optional:
            field["label"] = label
        if field_type in NON_INPUT_TYPES:
            if base is None:
                field["required"] = False
            return field if not problems else None
        name = str(item.get("name") or "").strip()
        original_name = str((base or {}).get("name") or "")
        if not name:
            problems.append("Podaj nazwę techniczną.")
        elif name != original_name and not FIELD_NAME_RE.fullmatch(name):
            problems.append(
                "Nazwa techniczna musi zaczynać się od litery i może zawierać tylko litery bez polskich znaków, "
                "cyfry i podkreślenia (do 80 znaków)."
            )
        elif name in RESERVED_FIELD_NAMES:
            problems.append(f"Nazwa „{name}” jest zarezerwowana przez system.")
        field["name"] = name
        required = bool(item.get("required"))
        original_required = (base or {}).get("required", field_requires_input_by_default(base or {}))
        if base is None or "required" in base or required != bool(original_required):
            field["required"] = required
        if field_type in CHOICE_FIELD_TYPES and not isinstance(field.get("options"), list):
            field["options"] = []
        if field_type not in CHOICE_FIELD_TYPES:
            field.pop("options", None)
            field.pop("consent", None)
        return field if not problems else None

    def validate_definition(self, base: Mapping[str, Any], fields: list[dict]) -> tuple[dict | None, list[str]]:
        definition = deepcopy(dict(base))
        definition["fields"] = deepcopy(fields)
        definition.setdefault("title", "Formularz")
        try:
            if not isinstance(definition.get("workflow"), dict):
                definition = self.form_config_service.build_new_draft_workflow(definition)
            definition = normalize_admin_form_definition(definition)
            errors = validate_admin_form_config(definition)
        except (ValueError, TypeError, KeyError) as exc:
            return None, [str(exc) or "Definicja formularza jest niepoprawna."]
        if errors:
            return None, errors
        return definition, []

    def legacy_definition(self, content: bytes, filename: str) -> dict:
        """One-step import used by the original form POST: raw definition or ValueError."""
        clean_name = self.check_upload(filename, content)
        parsed = parse_import(content, clean_name)
        return definition_from_parsed(parsed)

    # Settings ------------------------------------------------------------------
    def slug_status(self, db, raw_slug: str) -> dict[str, Any]:
        slug = normalize_form_slug(raw_slug)
        if not slug:
            return {"slug": "", "available": False, "message": "Podaj adres formularza (slug)."}
        if not SLUG_RE.fullmatch(slug):
            return {"slug": slug, "available": False, "message": "Adres może zawierać małe litery, cyfry, podkreślenia i myślniki."}
        taken = db.execute(select(Form.id).where(Form.slug == slug)).first() is not None
        return {
            "slug": slug,
            "available": not taken,
            "message": "Formularz o takim adresie już istnieje. Wybierz inny." if taken else "Adres jest dostępny.",
        }

    def validate_settings(self, db, actor, form_data: Mapping[str, Any]) -> dict[str, list[dict[str, str]]]:
        errors: dict[str, list[dict[str, str]]] = {"basic": [], "mail": [], "appearance": []}

        def add(step: str, field: str, message: str) -> None:
            errors[step].append({"field": field, "message": message})

        def text(name: str) -> str:
            return str(form_data.get(name) or "").strip()

        for field, label in (("name", "nazwę administracyjną"), ("title", "tytuł publiczny")):
            value = text(field)
            if not value:
                add("basic", field, f"Podaj {label}.")
            elif len(value) > 255:
                add("basic", field, "Tekst może mieć najwyżej 255 znaków.")
        slug = self.slug_status(db, text("slug"))
        if not slug["available"]:
            add("basic", "slug", slug["message"])
        if len(text("label_text")) > 255:
            add("basic", "label_text", "Etykieta projektu może mieć najwyżej 255 znaków.")
        if len(text("description")) > 20_000:
            add("basic", "description", "Opis może mieć najwyżej 20 000 znaków.")
        sort_order = text("sort_order") or "0"
        if not re.fullmatch(r"-?\d{1,6}", sort_order):
            add("basic", "sort_order", "Kolejność musi być liczbą całkowitą od -999999 do 999999.")

        mode = text("mail_mode") or "system"
        if mode not in MAIL_MODES:
            add("mail", "mail_mode", "Wybierz tryb wysyłki wiadomości.")
        elif mode == "custom":
            self._validate_smtp(mail_form_data(form_data), add)

        logo_id = text("logo_id")
        if logo_id:
            if not logo_id.isdigit() or not can_select_logo(db, actor, int(logo_id)):
                add("appearance", "logo_id", "Wybrane logo jest niedostępne.")
        if text("logo_alignment") and text("logo_alignment") not in LOGO_ALIGNMENTS:
            add("appearance", "logo_alignment", "Wybierz wyrównanie logo.")
        for field, label in (("label_color", "tekstu"), ("label_background", "tła")):
            value = text(field)
            if value and not HEX_COLOR_RE.fullmatch(value):
                add("appearance", field, f"Kolor {label} musi mieć format #RRGGBB.")
        return {step: items for step, items in errors.items() if items}

    @staticmethod
    def _validate_smtp(form_data: Mapping[str, Any], add) -> None:
        def text(name: str) -> str:
            return str(form_data.get(name) or "").strip()

        host = text("form_smtp_host")
        if not host:
            add("mail", "form_smtp_host", "Podaj adres serwera SMTP.")
        elif not SMTP_HOST_RE.fullmatch(host):
            add("mail", "form_smtp_host", "Adres serwera SMTP jest nieprawidłowy.")
        port = text("form_smtp_port")
        if not port.isdigit() or not 1 <= int(port) <= 65535:
            add("mail", "form_smtp_port", "Port musi być liczbą od 1 do 65535.")
        timeout = text("form_smtp_timeout") or "10"
        if not timeout.isdigit() or not 1 <= int(timeout) <= 120:
            add("mail", "form_smtp_timeout", "Limit czasu musi być liczbą sekund od 1 do 120.")
        mail_from = text("form_smtp_mail_from")
        if not mail_from:
            add("mail", "form_smtp_mail_from", "Podaj adres nadawcy.")
        elif not EMAIL_REGEX.fullmatch(mail_from):
            add("mail", "form_smtp_mail_from", "Adres nadawcy jest nieprawidłowy.")
        reply_to = text("form_smtp_reply_to")
        if reply_to and not EMAIL_REGEX.fullmatch(reply_to):
            add("mail", "form_smtp_reply_to", "Adres do odpowiedzi jest nieprawidłowy.")
        for field in ("form_smtp_sender_name", "form_smtp_mail_from", "form_smtp_reply_to", "form_smtp_user", "form_smtp_host"):
            if re.search(r"[\r\n]", str(form_data.get(field) or "")):
                add("mail", field, "Pole nie może zawierać znaków nowej linii.")
        if len(text("form_smtp_sender_name")) > 255:
            add("mail", "form_smtp_sender_name", "Nazwa nadawcy może mieć najwyżej 255 znaków.")
        if form_data.get("form_smtp_use_tls") == "on" and form_data.get("form_smtp_use_ssl") == "on":
            add("mail", "form_smtp_use_ssl", "Wybierz STARTTLS albo SSL/TLS, nie oba naraz.")
        if text("form_smtp_user") and not str(form_data.get("form_smtp_password") or ""):
            add("mail", "form_smtp_password", "Podaj hasło użytkownika SMTP.")

    def settings_warnings(self, form_data: Mapping[str, Any]) -> list[str]:
        color = str(form_data.get("label_color") or DEFAULT_LABEL_COLOR)
        background = str(form_data.get("label_background") or DEFAULT_LABEL_BACKGROUND)
        if HEX_COLOR_RE.fullmatch(color) and HEX_COLOR_RE.fullmatch(background):
            ratio = contrast_ratio(color, background)
            if ratio < 4.5:
                return [f"Kontrast etykiety projektu wynosi {ratio:.1f}:1. Dla czytelnego tekstu potrzeba co najmniej 4,5:1."]
        return []

    # Creation ------------------------------------------------------------------
    def create_form(
        self,
        db,
        *,
        actor,
        definition: dict,
        form_data: Mapping[str, Any],
        slug: str,
        source_format: str = "",
    ) -> CreatedForm:
        """Create the form, its fields, draft version and owner permissions in one transaction."""
        definition = deepcopy(definition)
        wizard = form_data.get(SETTINGS_SUBMITTED_FLAG) == "1"

        def flag(name: str) -> bool:
            # The one-step form treats a missing checkbox as "on" (historical default).
            return form_data.get(name) == "on" if wizard else form_data.get(name, "on") == "on"

        name = str(form_data.get("name") or "").strip() or definition.get("name") or definition.get("title") or slug
        title = str(form_data.get("title") or "").strip() or definition.get("title") or name
        description = sanitize_form_description_html(
            str(form_data.get("description") or "").strip() or definition.get("description")
        )
        definition["description"] = description
        user_instruction = str(definition.pop("user_instruction", "") or "").strip() or None
        instruction_config = normalize_instruction_config(
            definition.pop("user_instruction_config", None), legacy_description=user_instruction,
        )
        logo_value = str(form_data.get("logo_id") or "").strip()
        logo_id = int(logo_value) if logo_value.isdigit() else None
        if logo_id and not can_select_logo(db, actor, logo_id):
            raise FormImportError("Wybrane logo jest niedostępne.", status=403, step="appearance")
        alignment = str(form_data.get("logo_alignment") or "left").strip()
        sort_value = str(form_data.get("sort_order") or "0").strip()
        form = Form(
            slug=slug,
            name=str(name)[:255],
            title=str(title)[:255],
            description=description,
            user_instruction=instruction_config["description"] or None,
            user_instruction_config=instruction_config,
            definition_json=definition,
            created_by_id=actor.id,
            is_active=flag("is_active"),
            is_public=flag("is_public"),
            label_text=(
                str(form_data.get("label_text") or "").strip()
                or str(definition.get("label_text") or definition.get("project_label") or "").strip()
            )[:255],
            label_color=(
                str(form_data.get("label_color") or "").strip()
                or str(definition.get("label_color") or "").strip()
                or LEGACY_LABEL_COLOR
            ),
            label_background=(
                str(form_data.get("label_background") or "").strip()
                or str(definition.get("label_background") or "").strip()
                or DEFAULT_LABEL_BACKGROUND
            ),
            sort_order=int(sort_value) if re.fullmatch(r"-?\d{1,6}", sort_value) else 0,
            logo_id=logo_id,
            logo_alignment=alignment if alignment in LOGO_ALIGNMENTS else "left",
        )
        self.mail_settings_service.update_form(form, mail_form_data(form_data))
        try:
            db.add(form)
            db.flush()
            sync_form_fields(db, form, definition)
            version = self.form_version_service.create_initial_version(
                db, form, actor_id=actor.id, status=FORM_VERSION_DRAFT,
            )
            db.add(FormPermission(user_id=actor.id, form_id=form.id, can_manage=True))
            if actor.role != ROLE_SUPER_ADMIN:
                administrator_role = db.execute(select(AccessRole).where(
                    AccessRole.key == "form_administrator", AccessRole.scope == "form", AccessRole.is_active.is_(True)
                )).scalar_one_or_none()
                if not administrator_role:
                    raise RuntimeError("Brak systemowej roli administratora formularza. Uruchom migracje bazy.")
                self.permission_service.replace_form_roles(
                    db, target=actor, form=form, role_ids=[administrator_role.id], actor=actor,
                )
            db.commit()
        except IntegrityError:
            db.rollback()
            raise FormImportError("Formularz o takim adresie już istnieje. Wybierz inny.", status=409, step="basic") from None
        except Exception:
            db.rollback()
            raise
        created = CreatedForm(form_id=form.id, version_id=version.id, slug=slug)
        self._audit(created, actor, source_format, definition)
        return created

    def _audit(self, created: CreatedForm, actor, source_format: str, definition: Mapping[str, Any]) -> None:
        if self.audit_log_service is None:
            return
        try:
            self.audit_log_service.log_event(
                "FORM_IMPORTED", f"form:{created.slug}", created.slug,
                new_value={"form_id": created.form_id, "form_version_id": created.version_id},
                actor=str(getattr(actor, "email", "") or "admin"),
                metadata={
                    "source_format": source_format or "unknown",
                    "field_count": len([item for item in definition.get("fields") or [] if isinstance(item, dict)]),
                },
            )
        except Exception:  # The form already exists; audit storage problems must not undo it.
            import logging

            logging.getLogger(__name__).warning("form_import_audit_failed form_id=%s", created.form_id)

