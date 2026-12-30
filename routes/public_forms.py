from __future__ import annotations

import logging
import hmac
import secrets
import hashlib
import json
from contextlib import nullcontext
from threading import Lock
from uuid import uuid4
from pathlib import Path

from flask import Blueprint, abort, current_app, flash, jsonify, make_response, redirect, render_template, request, send_file, session, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from database import create_session_factory
from form_loader import FIELD_STAGE_INITIAL, form_definition_for_stage, normalize_form_definition, values_for_rerender
from models import ContactPage, Form, FormDraft, FormField, FormRegulationVersion, FormSubmission, FormVersion, Logo, ServiceDocument
from services.form_draft_service import FormDraftError
from services.compliance_service import ComplianceError
from services.process_service import ProcessStatus
from services.contact_page_service import ensure_contact_defaults, normalized_phones
from services.site_appearance_service import current_look
from services.site_document_service import SERVICE_DOCUMENT_TYPES
from services.nextcloud_storage import NextcloudStorageError
from services.form_config_service import parse_form_logo_width

from services.form_access_service import verify_share_token
from services.access_token_service import participant_link_token
from routes.participant_access import require_participant_submission_access

logger = logging.getLogger(__name__)

bp = Blueprint("public_forms", __name__)
PUBLIC_CSRF_SESSION_KEY = "public_form_csrf_token"
FORM_VERSION_TOKEN_SALT = "public-form-version"
FORM_REVIEW_TOKEN_SALT = "public-form-review"
_CSV_CONFIRM_LOCK = Lock()


def _draft_client_allowed(db, scope: str) -> bool:
    """Limit operacji draftu per adres IP (ochrona przed masowym tworzeniem i wysyłką)."""
    from services.admin_login_rate_limit_service import LoginRateLimitPolicy

    return get_services().admin_login_rate_limit_service.consume_request(
        db, client_address=str(request.remote_addr or "unknown"), scope=f"{scope}:ip",
        policy=LoginRateLimitPolicy(short_attempts=5, short_window_seconds=60, long_attempts=30, long_window_seconds=3600),
    )


def _draft_email_allowed(db, scope: str, email: str) -> bool:
    """Limit maili draftu per adresat (ochrona ofiary przed mail bombingiem)."""
    from services.admin_login_rate_limit_service import LoginRateLimitPolicy

    return get_services().admin_login_rate_limit_service.consume_request(
        db, client_address="draft-recipient", scope=f"{scope}:{str(email or '').strip().casefold()}",
        policy=LoginRateLimitPolicy(short_attempts=3, short_window_seconds=600, long_attempts=10, long_window_seconds=86400),
    )


@bp.get("/sprawdz-status")
def public_status_page():
    return render_template("public_status.html")


def public_csrf_token() -> str:
    token = str(session.get(PUBLIC_CSRF_SESSION_KEY) or "")
    if not token:
        token = secrets.token_urlsafe(32)
        session[PUBLIC_CSRF_SESSION_KEY] = token
    return token


@bp.app_context_processor
def public_form_csrf_context() -> dict:
    return {"public_csrf_token": public_csrf_token}


def _public_csrf_enabled() -> bool:
    # Existing test/local configurations use this standard switch. Public CSRF
    # remains enabled by default when no explicit switch is present.
    if current_app.config.get("WTF_CSRF_ENABLED") is False:
        return False
    return bool(current_app.config.get("PUBLIC_CSRF_ENABLED", True))


def _provided_public_csrf_token(request_data) -> str:
    value = request.headers.get("X-CSRF-Token", "")
    if not value and hasattr(request_data, "get"):
        value = request_data.get("csrf_token", "")
    return str(value or "")


def _valid_public_csrf(request_data) -> tuple[bool, bool]:
    provided = _provided_public_csrf_token(request_data)
    missing = not bool(provided)
    if not _public_csrf_enabled():
        return True, missing
    expected = str(session.get(PUBLIC_CSRF_SESSION_KEY) or "")
    return bool(expected and provided and hmac.compare_digest(expected, provided)), missing


def get_services():
    return current_app.extensions["services"]


def db_session_factory():
    database_url = current_app.config.get("DATABASE_URL")
    if not database_url:
        return None
    return create_session_factory(database_url)


def _form_version_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.secret_key, salt=FORM_VERSION_TOKEN_SALT)


def _form_version_token(slug: str, version_id: int) -> str:
    return _form_version_serializer().dumps({"slug": slug, "version_id": version_id})


def _version_id_from_token(slug: str, token: str) -> int | None:
    try:
        payload = _form_version_serializer().loads(
            str(token or ""),
            max_age=int(current_app.config.get("FORM_VERSION_TOKEN_MAX_AGE", 86400)),
        )
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or str(payload.get("slug") or "") != slug:
        return None
    try:
        return int(payload.get("version_id"))
    except (TypeError, ValueError):
        return None


def _review_fingerprint(values: dict, attachments: list) -> str:
    payload = {
        "values": values,
        "attachments": sorted(
            (item.field_key, item.original_filename, item.checksum_sha256)
            for item in attachments
        ),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()


def _review_token(slug: str, version_id: int | None, validation: dict) -> str:
    return URLSafeTimedSerializer(current_app.secret_key, salt=FORM_REVIEW_TOKEN_SALT).dumps({
        "slug": slug,
        "version_id": version_id,
        "submission_id": str(uuid4()),
        "fingerprint": _review_fingerprint(validation["values"], validation["attachments"]),
    })


def _verified_review_token(slug: str, version_id: int | None, validation: dict, token: str) -> dict | None:
    try:
        payload = URLSafeTimedSerializer(current_app.secret_key, salt=FORM_REVIEW_TOKEN_SALT).loads(
            token, max_age=int(current_app.config.get("FORM_REVIEW_TOKEN_MAX_AGE", 900)),
        )
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("slug") != slug or payload.get("version_id") != version_id:
        return None
    if not payload.get("submission_id") or not hmac.compare_digest(
        str(payload.get("fingerprint") or ""), _review_fingerprint(validation["values"], validation["attachments"]),
    ):
        return None
    return payload


def _review_summary(form_config: dict, values: dict, attachments: list) -> list[dict]:
    filenames = {}
    for item in attachments:
        filenames.setdefault(item.field_key, []).append(item.original_filename)
    summary = []
    for field in form_config.get("fields") or []:
        name = str(field.get("name") or "")
        if not name or field.get("type") in {"section", "static_text"}:
            continue
        value = filenames.get(name) if field.get("type") in {"file", "attachment"} else values.get(name)
        if value in (None, "", [], False):
            continue
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False)
        summary.append({"label": str(field.get("label") or name), "value": str(value)})
    return summary


def _rewind_uploaded_files() -> None:
    for _name, upload in request.files.items(multi=True):
        upload.stream.seek(0)


def _review_json_requested() -> bool:
    return "application/json" in str(request.headers.get("Accept") or "")


def _review_result_response(result: dict):
    if _review_json_requested():
        response = jsonify({
            "ok": True,
            "result_url": url_for(
                "documents.show_result", slug=result["form_slug"],
                submission_id=result["submission_id"], token=result.get("access_token") or "",
            ),
        })
    else:
        response = make_response(render_template("result.html", result=result))
    response.headers["Cache-Control"] = "no-store, private"
    return response


def _already_confirmed_response(slug: str, existing: dict):
    if not _review_json_requested():
        abort(409, description="To zgłoszenie zostało już wysłane.")
    response = jsonify({
        "ok": True,
        "result_url": url_for(
            "documents.show_result", slug=slug,
            # The signed review token proves the requester; SEC-021 issues a hashed link token.
            submission_id=existing["submission_id"], token=participant_link_token(existing, purpose="submission"),
        ),
    })
    response.headers["Cache-Control"] = "no-store, private"
    return response


@bp.get("/")
def index():
    return _render_forms_index(show_all=False)


@bp.get("/formularze")
def forms_list():
    """Full list, a separate page in every look but the classic one, whose start page already shows it."""
    if current_look()["appearance"] == "classic":
        return redirect(url_for("public_forms.index"))
    return _render_forms_index(show_all=True)


def _render_forms_index(*, show_all: bool):
    services = get_services()
    if current_app.config.get("DATABASE_URL"):
        forms = list_public_db_forms()
        return render_template("index.html", forms=forms, show_all=show_all)

    try:
        services.storage.ensure_base_structure()
        services.storage.ensure_outputs_for_all_forms()
        forms = services.form_config_service.list_forms(services.storage)
        return render_template("index.html", forms=forms, show_all=show_all)
    except NextcloudStorageError as exc:
        logger.exception("Błąd Nextcloud: %s", exc)
        return "Usługa jest chwilowo niedostępna. Spróbuj ponownie później.", 500


@bp.get("/form/<slug>")
def form_page(slug: str):
    services = get_services()
    if current_app.config.get("DATABASE_URL"):
        share_access_token = str(
            request.args.get("access") or ""
        ).strip()

        form_meta, form_config, form_version = (
            get_public_db_form_versioned(
                slug,
                access_token=share_access_token,
            )
        )

        if not form_meta or not form_config:
            abort(404)

        form_action = url_for(
            "public_forms.submit",
            slug=slug,
            **(
                {"access": share_access_token}
                if share_access_token
                else {}
            ),
        )

        return render_template(
            "form_page.html",
            slug=slug,
            form_meta=form_meta,
            form_definition=form_definition_for_stage(
                form_config,
                FIELD_STAGE_INITIAL,
            ),
            errors={},
            values={},
            form_version_id=(
                form_version.id
                if form_version
                else None
            ),
            form_version_token=(
                _form_version_token(
                    slug,
                    form_version.id,
                )
                if form_version
                else ""
            ),
            draft_enabled=False,
            form_action=form_action,
            share_access_token=share_access_token,
        )

    form_meta = services.form_config_service.get_form_meta(services.storage, slug)
    if not form_meta:
        abort(404)

    form_config = services.form_config_service.get_form_config(services.storage, slug)
    if not form_config:
        abort(404)

    return render_template(
        "form_page.html",
        slug=slug,
        form_meta=form_meta,
        form_definition=form_definition_for_stage(form_config, FIELD_STAGE_INITIAL),
        errors={},
        values={},
        draft_enabled=False,
    )


@bp.post("/form/<slug>/draft")
def create_form_draft(slug: str):
    session_factory = db_session_factory()
    if not session_factory:
        abort(404)
    request_data = request.form
    csrf_valid, _csrf_missing = _valid_public_csrf(request_data)
    if not csrf_valid:
        abort(400, description="Sesja formularza wygasła. Odśwież stronę i spróbuj ponownie.")
    version_token = str(request_data.get("form_version_token") or "")
    share_access_token = str(
        request.args.get("access") or ""
    ).strip()
    form_meta, form_config, version = get_public_db_form_versioned(
        slug,
        version_token=version_token,
        require_version_token=True,
        access_token=share_access_token,
    )
    if not form_meta or not form_config or not version:
        abort(409, description="Wersja formularza nie jest dostępna. Otwórz formularz ponownie.")
    initial_config = form_definition_for_stage(form_config, FIELD_STAGE_INITIAL)
    with session_factory() as db:
        form = db.execute(select(Form).where(Form.slug == slug)).scalar_one()
        if not _draft_client_allowed(db, "draft_create"):
            db.commit()
            message = "Zbyt wiele prób zapisu wersji roboczej. Spróbuj ponownie za chwilę."
            return render_template(
                "form_page.html", slug=slug, form_meta=form_meta, form_definition=initial_config,
                errors={}, values=values_for_rerender(initial_config, request_data), form_version_id=version.id,
                form_version_token=version_token, form_error=message, draft_enabled=True,
            ), 429
        try:
            created = get_services().form_draft_service.create(
                db, form=form, form_version=version, form_config=initial_config, request_data=request_data
            )
        except FormDraftError as exc:
            return render_template(
                "form_page.html", slug=slug, form_meta=form_meta, form_definition=initial_config,
                errors={"email": str(exc)}, values=values_for_rerender(initial_config, request_data), form_version_id=version.id,
                form_version_token=version_token, form_error=str(exc), draft_enabled=True,
            ), 400
        draft_public_id = created.draft.public_id
        raw_token = created.raw_token
        send_mail = _draft_email_allowed(db, "draft_mail", created.draft.email)
        db.commit()
    resume_url = url_for("public_forms.resume_form_draft", slug=slug, token=raw_token, _external=True)
    if send_mail:
        try:
            get_services().mail_dispatch_service.dispatch_form_draft_resume(draft_public_id, resume_url)
        except Exception as exc:
            current_app.logger.exception("form_draft_mail_failed slug=%s error=%s", slug, exc.__class__.__name__)
    else:
        current_app.logger.warning("form_draft_mail_rate_limited slug=%s", slug)
    return redirect(url_for("public_forms.resume_form_draft", slug=slug, token=raw_token, saved="1"))


@bp.get("/form/<slug>/draft/<token>")
def resume_form_draft(slug: str, token: str):
    resolved = _resolve_form_draft(slug, token)
    if not resolved:
        abort(404)
    form_meta, form_config, draft = resolved
    response = make_response(render_template(
        "form_page.html", slug=slug, form_meta=form_meta, form_definition=form_config,
        errors={}, values=dict(draft.data_json or {}), draft_enabled=True, draft_mode=True,
        draft_token=token,
        form_action=url_for("public_forms.submit_form_draft", slug=slug, token=token),
        autosave_url=url_for("public_forms.autosave_form_draft", slug=slug, token=token),
        draft_message=(
            f"Wczytano wersję roboczą zapisaną {draft.updated_at.strftime('%Y-%m-%d %H:%M')}."
            if request.args.get("saved") != "1"
            else "Wersja robocza została zapisana. Link do powrotu wysłaliśmy e-mailem."
        ),
    ))
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@bp.post("/form/<slug>/draft/<token>/autosave")
def autosave_form_draft(slug: str, token: str):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "Nieprawidłowe dane."}), 400
    csrf_valid, _csrf_missing = _valid_public_csrf(payload)
    if not csrf_valid:
        return jsonify({"ok": False, "error": "Sesja wygasła."}), 400
    session_factory = db_session_factory()
    if not session_factory:
        abort(404)
    with session_factory() as db:
        form = db.execute(select(Form).where(Form.slug == slug, Form.is_active.is_(True), Form.is_public.is_(True))).scalar_one_or_none()
        if not form:
            abort(404)
        draft = get_services().form_draft_service.get_by_token(db, form_id=form.id, raw_token=token)
        if not draft:
            abort(404)
        form_config = _definition_for_draft(db, form, draft)
        try:
            get_services().form_draft_service.autosave(db, draft=draft, form_config=form_config, request_data=payload)
        except FormDraftError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        db.commit()
        saved_at = draft.last_autosave_at.isoformat()
    return jsonify({"ok": True, "saved_at": saved_at})


@bp.post("/form/<slug>/draft/<token>/submit")
def submit_form_draft(slug: str, token: str):
    resolved = _resolve_form_draft(slug, token)
    if not resolved:
        abort(404)
    form_meta, form_config, draft = resolved
    request_data = request.form
    csrf_valid, _csrf_missing = _valid_public_csrf(request_data)
    if not csrf_valid:
        abort(400, description="Sesja formularza wygasła. Odśwież stronę i spróbuj ponownie.")
    review_token = str(request_data.get("review_token") or "")
    if review_token:
        validation = get_services().submission_service.validate_form(form_config, request_data)
        if not validation["errors"] and not _verified_review_token(slug, draft.form_version_id, validation, review_token):
            if _review_json_requested():
                return jsonify({"ok": False, "error": "Dane zmieniły się od podglądu albo podgląd wygasł. Sprawdź dane ponownie."}), 409
            abort(409, description="Dane zmieniły się od podglądu albo podgląd wygasł. Sprawdź dane ponownie.")
        _rewind_uploaded_files()
    session_factory = db_session_factory()
    with session_factory() as db:
        claimed = get_services().form_draft_service.claim_for_submit(db, draft_id=draft.id, raw_token=token)
    if not claimed:
        abort(409, description="Ta wersja robocza jest już wysyłana albo została wysłana.")
    existing_submission = get_services().submission_repository.get_by_id(claimed.submission_public_id)
    if existing_submission:
        with session_factory() as db:
            get_services().form_draft_service.complete(
                db, draft_id=draft.id, submission_internal_id=int(existing_submission["id"])
            )
        abort(409, description="Ta wersja robocza została już wysłana.")
    try:
        result = get_services().submission_service.submit_form(
            slug, form_config, request_data, form_version_id=draft.form_version_id,
            submission_id=claimed.submission_public_id,
        )
        if not result["ok"]:
            with session_factory() as db:
                get_services().form_draft_service.release_submit_claim(db, draft.id)
            if _review_json_requested():
                return jsonify({"ok": False, "errors": result["errors"], "error": "Popraw wskazane pola."}), 400
            return render_template(
                "form_page.html", slug=slug, form_meta=form_meta, form_definition=form_config,
                errors=result["errors"], values=values_for_rerender(
                    form_config, request_data, saved_values=dict(draft.data_json or {}),
                    validated_values=result["values"],
                ), draft_enabled=True, draft_mode=True,
                draft_token=token, form_action=url_for("public_forms.submit_form_draft", slug=slug, token=token),
                autosave_url=url_for("public_forms.autosave_form_draft", slug=slug, token=token),
                form_error="Sprawdź pola oznaczone poniżej i popraw wskazane błędy.",
            ), 400
        submission_internal_id = int(result["submission"]["id"])
        with session_factory() as db:
            get_services().form_draft_service.complete(
                db, draft_id=draft.id, submission_internal_id=submission_internal_id
            )
        return _review_result_response(result["result"])
    except Exception:
        with session_factory() as db:
            get_services().form_draft_service.release_submit_claim(db, draft.id)
        raise


@bp.post("/form/<slug>/draft/resend")
def resend_form_draft(slug: str):
    neutral = "Jeżeli istnieje aktywna wersja robocza dla tego adresu, wysłaliśmy link."
    request_data = request.form
    csrf_valid, _csrf_missing = _valid_public_csrf(request_data)
    if not csrf_valid:
        abort(400)
    session_factory = db_session_factory()
    if not session_factory:
        abort(404)
    rotated = None
    with session_factory() as db:
        form = db.execute(select(Form).where(Form.slug == slug, Form.is_active.is_(True), Form.is_public.is_(True))).scalar_one_or_none()
        if not form:
            abort(404)
        draft_email = str(request_data.get("draft_email") or "")
        # Po przekroczeniu limitu ta sama neutralna odpowiedź, bez rotacji tokenu ofiary.
        if _draft_client_allowed(db, "draft_resend") and _draft_email_allowed(db, "draft_mail", draft_email):
            rotated = get_services().form_draft_service.rotate_for_email(db, form_id=form.id, email=draft_email)
        else:
            current_app.logger.warning("form_draft_resend_rate_limited slug=%s", slug)
        db.commit()
    if rotated:
        resume_url = url_for("public_forms.resume_form_draft", slug=slug, token=rotated.raw_token, _external=True)
        try:
            get_services().mail_dispatch_service.dispatch_form_draft_resume(rotated.draft.public_id, resume_url)
        except Exception as exc:
            current_app.logger.exception("form_draft_resend_failed slug=%s error=%s", slug, exc.__class__.__name__)
    flash(neutral, "success")
    return redirect(url_for("public_forms.form_page", slug=slug))


def _resolve_form_draft(slug: str, token: str):
    session_factory = db_session_factory()
    if not session_factory:
        return None
    with session_factory() as db:
        form = db.execute(select(Form).where(Form.slug == slug, Form.is_active.is_(True), Form.is_public.is_(True))).scalar_one_or_none()
        if not form:
            return None
        draft = get_services().form_draft_service.get_by_token(db, form_id=form.id, raw_token=token)
        if not draft:
            return None
        definition = _definition_for_draft(db, form, draft)
        meta = form_to_public_meta(form)
        db.expunge(draft)
        return meta, form_definition_for_stage(definition, FIELD_STAGE_INITIAL), draft


def _definition_for_draft(db, form: Form, draft: FormDraft) -> dict:
    if draft.form_version_id:
        version = db.get(FormVersion, draft.form_version_id)
        if not version or version.form_id != form.id or version.status not in {"published", "archived"}:
            raise FormDraftError("Brak wersji formularza przypisanej do wersji roboczej.")
        return dict(version.definition_json or {})
    if get_services().form_version_service.has_versions(db, form.id):
        raise FormDraftError("Nie można ustalić wersji formularza przypisanej do zapisu.")
    fields = db.execute(
        select(FormField).where(FormField.form_id == form.id, FormField.active.is_(True)).order_by(FormField.sort_order, FormField.id)
    ).scalars().all()
    return form_to_definition(form, fields)



def _review_response(slug: str, form_config: dict, *, version_id: int | None):
    if not _valid_public_csrf(request.form)[0]:
        return jsonify({"ok": False, "error": "Sesja formularza wygasła. Odśwież stronę."}), 400
    validation = get_services().submission_service.validate_form(form_config, request.form)
    if validation["errors"]:
        return jsonify({"ok": False, "errors": validation["errors"], "error": "Popraw wskazane pola."}), 400
    response = jsonify({
        "ok": True,
        "summary": _review_summary(form_config, validation["values"], validation["attachments"]),
        "review_token": _review_token(slug, version_id, validation),
    })
    response.headers["Cache-Control"] = "no-store, private"
    return response


@bp.post("/form/<slug>/review")
def review_submission(slug: str):
    services = get_services()
    if current_app.config.get("DATABASE_URL"):
        _meta, config, version = get_public_db_form_versioned(
            slug, version_token=str(request.form.get("form_version_token") or ""),
            require_version_token=True, access_token=str(request.args.get("access") or "").strip(),
        )
        if not config or not version:
            abort(409, description="Wersja formularza wygasła. Otwórz formularz ponownie.")
    else:
        config = services.form_config_service.get_form_config(services.storage, slug)
        version = None
        if not config:
            abort(404)
    return _review_response(slug, form_definition_for_stage(config, FIELD_STAGE_INITIAL), version_id=version.id if version else None)


@bp.post("/form/<slug>/draft/<token>/review")
def review_form_draft(slug: str, token: str):
    resolved = _resolve_form_draft(slug, token)
    if not resolved:
        abort(404)
    _meta, config, draft = resolved
    return _review_response(slug, config, version_id=draft.form_version_id)


@bp.post("/submit/<slug>/confirm")
def confirm_submission(slug: str):
    services = get_services()
    share_access_token = str(request.args.get("access") or "").strip()
    version_token = str(request.form.get("form_version_token") or "")
    if current_app.config.get("DATABASE_URL"):
        meta, config, version = get_public_db_form_versioned(
            slug, version_token=version_token, require_version_token=True,
            access_token=share_access_token,
        )
        if not meta or not config or not version:
            abort(409, description="Wersja formularza wygasła. Otwórz formularz ponownie.")
    else:
        meta = services.form_config_service.get_form_meta(services.storage, slug)
        config = services.form_config_service.get_form_config(services.storage, slug)
        version = None
        if not meta or not config:
            abort(404)
    if not _valid_public_csrf(request.form)[0]:
        if _review_json_requested():
            return jsonify({"ok": False, "error": "Sesja formularza wygasła. Odśwież stronę."}), 400
        abort(400, description="Sesja formularza wygasła. Odśwież stronę.")
    initial_config = form_definition_for_stage(config, FIELD_STAGE_INITIAL)
    validation = services.submission_service.validate_form(initial_config, request.form)
    review = _verified_review_token(slug, version.id if version else None, validation, str(request.form.get("review_token") or ""))
    if not review and not validation["errors"]:
        if _review_json_requested():
            return jsonify({"ok": False, "error": "Dane zmieniły się od podglądu albo podgląd wygasł. Sprawdź dane ponownie."}), 409
        abort(409, description="Dane zmieniły się od podglądu albo podgląd wygasł. Sprawdź dane ponownie.")
    if validation["errors"]:
        if _review_json_requested():
            return jsonify({"ok": False, "errors": validation["errors"], "error": "Popraw wskazane pola."}), 400
        return render_template(
            "form_page.html", slug=slug, form_meta=meta, form_definition=initial_config,
            errors=validation["errors"], values=values_for_rerender(initial_config, request.form, validated_values=validation["values"]),
            form_version_id=version.id if version else None, form_version_token=version_token,
            form_action=url_for("public_forms.submit", slug=slug, **({"access": share_access_token} if share_access_token else {})),
            share_access_token=share_access_token,
            form_error="Sprawdź pola oznaczone poniżej i popraw wskazane błędy.",
        ), 400
    with (nullcontext() if current_app.config.get("DATABASE_URL") else _CSV_CONFIRM_LOCK):
        existing = services.submission_repository.get_by_id(review["submission_id"])
        if existing:
            return _already_confirmed_response(slug, existing)
        _rewind_uploaded_files()
        try:
            result = services.submission_service.submit_form(
                slug,
                initial_config,
                request.form,
                form_version_id=version.id if version else None,
                submission_id=review["submission_id"],
            )
        except IntegrityError:
            existing = services.submission_repository.get_by_id(
                review["submission_id"]
            )
            if existing:
                return _already_confirmed_response(slug, existing)
            raise
        except Exception as exc:
            logger.exception(
                "public_confirm_failed slug=%s submission_id=%s error=%s",
                slug,
                review.get("submission_id"),
                exc,
            )
            raise
    if not result["ok"]:
        if _review_json_requested():
            return jsonify({"ok": False, "errors": result["errors"], "error": "Dane wymagają ponownego sprawdzenia."}), 400
        abort(409, description="Dane wymagają ponownego sprawdzenia.")
    return _review_result_response(result["result"])


@bp.post("/submit/<slug>")
def submit(slug: str):
    services = get_services()
    share_access_token = str(
        request.args.get("access") or ""
    ).strip()

    form_action = url_for(
        "public_forms.submit",
        slug=slug,
        **(
            {"access": share_access_token}
            if share_access_token
            else {}
        ),
    )
    request_data = request.get_json(silent=True) if request.is_json else request.form
    form_version = None
    form_version_token = str((request_data or {}).get("form_version_token") or "")
    if current_app.config.get("DATABASE_URL"):
        form_meta, form_config, form_version = get_public_db_form_versioned(
            slug,
            version_token=form_version_token,
            require_version_token=True,
            access_token=share_access_token,
        )
        if not form_meta or not form_config:
            abort(409, description="Wersja formularza wygasła albo nie jest już dostępna. Otwórz formularz ponownie.")
    else:
        form_meta = services.form_config_service.get_form_meta(services.storage, slug)
        if not form_meta:
            abort(404)

        form_config = services.form_config_service.get_form_config(services.storage, slug)
        if not form_config:
            abort(404)

    csrf_valid, csrf_missing = _valid_public_csrf(request_data or {})
    if not csrf_valid:
        logger.warning(
            "public_form_rejected slug=%s reason=csrf_invalid invalid_fields=%s csrf_missing=%s",
            slug,
            "csrf_token",
            csrf_missing,
        )
        return render_template(
            "form_page.html",
            slug=slug,
            form_meta=form_meta,
            form_definition=form_definition_for_stage(form_config, FIELD_STAGE_INITIAL),
            errors={},
            values=values_for_rerender(form_definition_for_stage(form_config, FIELD_STAGE_INITIAL), request_data or {}),
            form_version_id=form_version.id if form_version else None,
            form_version_token=form_version_token,
            form_error="Sesja formularza wygasła lub brakuje tokenu bezpieczeństwa. Odśwież stronę i spróbuj ponownie.",
            form_action=form_action,
            share_access_token=share_access_token,
        ), 400

    try:
        initial_form_config = form_definition_for_stage(form_config, FIELD_STAGE_INITIAL)
        submission_result = services.submission_service.submit_form(
            slug,
            initial_form_config,
            request_data or {},
            form_version_id=form_version.id if form_version else None,
        )
        if not submission_result["ok"]:
            invalid_fields = sorted(str(name) for name in submission_result["errors"])
            logger.warning(
                "public_form_rejected slug=%s reason=validation invalid_fields=%s csrf_missing=%s",
                slug,
                ",".join(invalid_fields) or "-",
                csrf_missing,
            )
            flash("Formularz zawiera błędy. Popraw wskazane pola.", "error")
            
            return render_template(
                "form_page.html",
                slug=slug,
                form_meta=form_meta,
                form_definition=initial_form_config,
                errors=submission_result["errors"],
                values=values_for_rerender(initial_form_config, request_data or {}, validated_values=submission_result["values"]),
                form_version_id=form_version.id if form_version else None,
                form_version_token=form_version_token,
                form_error="Sprawdź pola oznaczone poniżej i popraw wskazane błędy.",
                form_action=form_action,
                share_access_token=share_access_token,
            ), 400

        return render_template("result.html", result=submission_result["result"], form_action=form_action, share_access_token=share_access_token,)

    except ComplianceError as exc:
        logger.warning("public_form_rejected slug=%s reason=compliance", slug)
        flash(str(exc), "error")
        return render_template(
            "form_page.html",
            slug=slug,
            form_meta=form_meta,
            form_definition=form_definition_for_stage(form_config, FIELD_STAGE_INITIAL),
            errors={"compliance": str(exc)},
            values=values_for_rerender(form_definition_for_stage(form_config, FIELD_STAGE_INITIAL), request_data or request.form),
            form_version_id=form_version.id if form_version else None,
            form_version_token=form_version_token,
            form_error=str(exc),
            form_action=form_action,
            share_access_token=share_access_token,
        ), 400
    except Exception as exc:
        logger.exception("Błąd przetwarzania formularza: %s", exc)
        flash("Wystąpił błąd podczas przetwarzania formularza.", "error")
        return render_template(
            "form_page.html",
            slug=slug,
            form_meta=form_meta,
            form_definition=form_definition_for_stage(form_config, FIELD_STAGE_INITIAL),
            errors={},
            values=values_for_rerender(form_definition_for_stage(form_config, FIELD_STAGE_INITIAL), request_data or request.form),
            form_version_id=form_version.id if form_version else None,
            form_version_token=form_version_token,
        ), 500


@bp.route("/form/<slug>/correction/<submission_id>", methods=["GET", "POST"])
def correct_submission(slug: str, submission_id: str):
    """Allow a participant to refill only a submission explicitly returned by an administrator."""
    session_factory = db_session_factory()
    if not session_factory:
        abort(404)
    services = get_services()
    with session_factory() as db:
        form = db.execute(
            select(Form).where(
                Form.slug == slug,
                Form.is_active.is_(True),
                Form.is_public.is_(True),
            )
        ).scalar_one_or_none()
        submission = db.execute(
            select(FormSubmission).where(FormSubmission.submission_id == submission_id)
        ).scalar_one_or_none()
        if not form or not submission or submission.form_slug != slug:
            abort(404)
        access = require_participant_submission_access(
            submission_id,
            slug=slug,
            allow_incomplete=True,
            submission={
                "submission_id": submission.submission_id,
                "form_slug": submission.form_slug,
                "access_token": submission.access_token,
            },
        )
        token = access.credential
        if submission.process_status != ProcessStatus.RETURNED_FOR_CORRECTION.value:
            abort(404)
        version = services.form_version_service.resolve_for_submission(db, submission)
        if version:
            form_meta, form_config = version_to_public_form(db, form, version)
        else:
            if services.form_version_service.has_versions(db, form.id):
                abort(404)
            fields = db.execute(
                select(FormField)
                .where(FormField.form_id == form.id, FormField.active.is_(True))
                .order_by(FormField.sort_order, FormField.id)
            ).scalars().all()
            form_meta = form_to_public_meta(form)
            form_config = form_to_definition(form, fields)
        stored_values = {
            key: value
            for key, value in dict(submission.data_json or {}).items()
            if not str(key).startswith("_")
        }
        correction_message = submission.correction_message

    initial_form_config = form_definition_for_stage(form_config, FIELD_STAGE_INITIAL)
    form_action = url_for(
        "public_forms.correct_submission",
        slug=slug,
        submission_id=submission_id,
        token=token,
    )
    if request.method == "GET":
        return render_template(
            "form_page.html",
            slug=slug,
            form_meta=form_meta,
            form_definition=initial_form_config,
            errors={},
            values=stored_values,
            form_action=form_action,
            correction_mode=True,
            correction_message=correction_message,
            access_token=token,
        )

    request_data = request.get_json(silent=True) if request.is_json else request.form
    csrf_valid, _csrf_missing = _valid_public_csrf(request_data or {})
    if not csrf_valid:
        abort(400, description="Sesja formularza wygasła. Odśwież stronę i spróbuj ponownie.")
    result = services.submission_service.submit_correction_form(
        slug,
        initial_form_config,
        request_data or {},
        submission_id=submission_id,
        access_token=token,
    )
    if not result["ok"]:
        flash("Formularz zawiera błędy. Popraw wskazane pola.", "error")
        return render_template(
            "form_page.html",
            slug=slug,
            form_meta=form_meta,
            form_definition=initial_form_config,
            errors=result["errors"],
            values=values_for_rerender(
                initial_form_config, request_data or {}, saved_values=stored_values,
                validated_values=result["values"],
            ),
            form_action=form_action,
            correction_mode=True,
            correction_message=correction_message,
            access_token=token,
        ), 400
    return render_template("result.html", result=result["result"])


@bp.route("/form/<slug>/update/<submission_id>", methods=["GET", "POST"])
def complete_version_upgrade(slug: str, submission_id: str):
    """Collect only due fields after an active submission moves to a new version."""
    session_factory = db_session_factory()
    if not session_factory:
        abort(404)
    services = get_services()
    access = require_participant_submission_access(
        submission_id, slug=slug, allow_incomplete=True,
    )
    token = access.credential
    with session_factory() as db:
        form = db.execute(select(Form).where(Form.slug == slug, Form.is_active.is_(True))).scalar_one_or_none()
        submission = db.execute(select(FormSubmission).where(
            FormSubmission.submission_id == submission_id,
            FormSubmission.form_slug == slug,
        ).with_for_update()).scalar_one_or_none()
        if not form or not submission or not services.form_version_service.is_active_submission(submission):
            abort(404)

        service = services.form_version_service
        latest = service.resolve_published(db, form.id)
        if latest and submission.form_version_id != latest.id:
            if request.method == "POST":
                abort(409, description="Formularz zaktualizowano podczas zapisu. Otwórz uzupełnienie ponownie.")
            upgraded = service.upgrade_submission(db, submission, latest)
            db.commit()
            if not upgraded:
                abort(409, description="Etap zgłoszenia wymaga uzgodnienia przez administratora.")
            return redirect(request.url)

        historical = service.resolve_for_submission(
            db,
            submission,
        )

        if historical is None:
            abort(404)

        marker = (
            (submission.data_json or {})
            .get("_form_version_upgrade") or {}
        )

        target_id = marker.get("new_version_id")

        version = (
            db.get(FormVersion, target_id)
            if marker.get("data_only") is True and target_id
            else historical
        )

        if version is None or version.form_id != historical.form_id:
            version = service.resolve_published(
                db,
                historical.form_id,
            )

        if version is None:
            abort(404)

        definition = version.definition_json or {}

        form_meta, _ = version_to_public_form(db, form, version)
        service = services.form_version_service

        validation_definition = (
            service.completion_form_definition(
                submission,
                definition,
            )
        )

        saved_values = service.submission_values(
            submission,
            validation_definition,
        )

        state = service.refresh_submission_completion(
            db,
            submission,
        )
        current_upgrade_step = next((item for item in (definition.get("workflow") or {}).get("steps") or []
            if item.get("id") == submission.workflow_step), {})
        workflow_action_required = bool(
            (marker.get("workflow_reconciliation") or {}).get("required_step") == submission.workflow_step
            and current_upgrade_step.get("stage_type") == "user_action"
            and current_upgrade_step.get("action", "none") in {"none", "form_submit"}
        )
        for consent_key in state["errors"]:
            if any(field.get("name") == consent_key and field.get("type") == "checkbox"
                   for field in validation_definition.get("fields") or []):
                saved_values[consent_key] = False

        edit_definition = (
            service.missing_fields_form_definition(
                submission,
                definition,
                state["errors"].keys(),
            )
        )

        action = url_for(
            "public_forms.complete_version_upgrade",
            slug=slug,
            submission_id=submission_id,
            token=token,
        )

        message = (
            "Formularz został zaktualizowany. "
            "Przed kontynuowaniem uzupełnij wymagane dane."
        )

        if request.method == "GET":
            state = service.refresh_submission_completion(db, submission)
            from services.submission_decision_service import ConditionalApproval
            if ConditionalApproval.active(submission):
                _, state, _ = ConditionalApproval.inspect(db, submission)
                edit_definition = service.completion_form_definition(submission, definition)
                saved_values = service.submission_values(submission, edit_definition)

                db.commit()

                if not state["complete"] or workflow_action_required:
                    if not state["errors"] and not workflow_action_required:
                        if state["invalid_training_ids"]:
                            return redirect(url_for(
                                "documents.training_selection", submission_id=submission_id, token=token,
                            ))
                        return redirect(url_for(
                            "documents.documents_to_sign", submission_id=submission_id, token=token,
                        ))
                    return render_template(
                        "form_page.html",
                        slug=slug,
                        form_meta=form_meta,
                        form_definition=edit_definition,
                        errors=state["errors"],
                        values=saved_values,
                        form_action=action,
                        correction_mode=True,
                        correction_message=message,
                        access_token=token,
                        version_upgrade_mode=True,
                        invalid_training_ids=state["invalid_training_ids"],
                        missing_documents=state["missing_documents"],
                        document_correction_url=url_for(
                            "documents.documents_to_sign", submission_id=submission_id, token=token,
                        ),
                    )

                # Resume workflow only after the required data is complete.
                historical_definition = (
                    historical.definition_json or {}
                )

                fresh_submission = (
                    services.submission_repository.get_by_id(
                        submission_id
                    )
                )

                if fresh_submission:
                    try:
                        services.workflow_service.run_automatic_steps(
                            fresh_submission,
                            historical_definition,
                        )
                    except Exception:
                        current_app.logger.exception(
                            "Nie udało się wznowić workflow po "
                            "uzupełnieniu danych zgłoszenia %s",
                            submission_id,
                        )
                        flash(
                            "Dane zostały zapisane. "
                            "Dalszy etap wymaga sprawdzenia przez administratora.",
                            "warning",
                        )

                return redirect(
                    url_for(
                        "documents.documents_to_sign",
                        submission_id=submission_id,
                        token=token,
                    )
                )

            if not state["errors"] and not workflow_action_required:
                db.commit()
                if state["invalid_training_ids"]:
                    return redirect(url_for(
                        "documents.training_selection", submission_id=submission_id, token=token,
                    ))
                return redirect(url_for(
                    "documents.documents_to_sign", submission_id=submission_id, token=token,
                ))

            return render_template(
                "form_page.html", slug=slug, form_meta=form_meta, form_definition=edit_definition,
                errors=state["errors"], values=saved_values, form_action=action,
                correction_mode=True, correction_message=message, access_token=token,
                version_upgrade_mode=True, invalid_training_ids=state["invalid_training_ids"],
                missing_documents=state["missing_documents"],
                document_correction_url=url_for("documents.documents_to_sign", submission_id=submission_id, token=token),
            )

        csrf_valid, _ = _valid_public_csrf(request.form)
        if not csrf_valid:
            abort(400, description="Sesja formularza wygasła. Odśwież stronę i spróbuj ponownie.")
        from services.audit_log_service import pending_audit_state
        if pending_audit_state(submission):
            abort(409, description="Poprzednia operacja oczekuje na audyt.")
        from services.submission_decision_service import ConditionalApproval
        from form_loader import extract_submission_data, prune_inactive_values
        from services.form_submission_mapper import FORM_FIELD_MAP, FORM_SUBMISSION_COLUMNS, convert_value_for_column
        from models import SubmissionWorkflowEvent

        if ConditionalApproval.active(submission):
            edit_definition = service.completion_form_definition(submission, definition)
            saved_values = service.submission_values(submission, edit_definition)
        submitted = extract_submission_data(edit_definition, request.form)
        # SEC-019: visibility is computed here; inactive answers are stored cleared.
        values = prune_inactive_values(edit_definition, {**saved_values, **submitted})
        submitted = {key: values[key] for key in submitted}
        if (state["complete"] and not workflow_action_required and not ConditionalApproval.active(submission)
                and all(saved_values.get(name) == value for name, value in submitted.items())
                and not any(upload.filename for upload in request.files.values())):
            return redirect(url_for(
                "documents.documents_to_sign", submission_id=submission_id, token=token,
            ))
        attachments, attachment_errors = services.submission_attachment_service.validate_uploads(
            edit_definition, values, request.files, submission_id=submission_id,
        )
        pending_files = {item.field_key for item in attachments}

        validation_state = service.refresh_submission_completion(
            db,
            submission,
            values=values,
            pending_files=pending_files,
            offered_consent_keys={key for key in submitted if key in request.form
                                  and str(submitted[key]).lower() in {"tak", "true", "1", "on"}},
        )

        errors = dict(validation_state["errors"])
        errors.update(attachment_errors)

        if errors:
            error_definition = (
                service.missing_fields_form_definition(
                    submission,
                    definition,
                    errors.keys(),
                )
            )

            return render_template(
                "form_page.html",
                slug=slug,
                form_meta=form_meta,
                form_definition=error_definition,
                errors=errors,
                values=values,
                form_action=action,
                correction_mode=True,
                correction_message=message,
                access_token=token,
                version_upgrade_mode=True,
                invalid_training_ids=validation_state["invalid_training_ids"],
                missing_documents=validation_state["missing_documents"],
                document_correction_url=url_for("documents.documents_to_sign", submission_id=submission_id, token=token),
            ), 400

        if attachments:
            # The attachment service owns its DB transaction. Release this row lock
            # before it opens another session (SQLite otherwise deadlocks here).
            db.commit()
            services.submission_attachment_service.persist(
                form_slug=slug, submission_id=submission_id, attachments=attachments,
                workflow_step=submission.workflow_step, source="participant",
            )
            submission = db.execute(select(FormSubmission).where(
                FormSubmission.id == submission.id).with_for_update()
                .execution_options(populate_existing=True)).scalar_one()
            if submission.form_version_id != version.id:
                abort(409, description="Formularz zaktualizowano podczas zapisu. Otwórz uzupełnienie ponownie.")
        data = dict(submission.data_json or {})
        data.update(submitted)
        submission.data_json = data
        from services.compliance_service import ComplianceService
        ComplianceService.record_reacceptances(
            db, submission, version,
            {key for key in submitted if key in request.form
             and str(submitted[key]).lower() in {"tak", "true", "1", "on"}},
            due_fields=edit_definition.get("fields") or [],
        )
        field_types = {field.get("name"): field.get("type") for field in edit_definition["fields"]}
        for name, value in submitted.items():
            column = FORM_FIELD_MAP.get(name, name)
            if column in FORM_SUBMISSION_COLUMNS and column not in {"id", "data_json"} and hasattr(submission, column):
                setattr(submission, column, convert_value_for_column(column, value, field_type=field_types.get(name)))
        state = service.refresh_submission_completion(db, submission)
        db.add(SubmissionWorkflowEvent(
            submission_id=submission.id, public_submission_id=submission.submission_id,
            form_slug=slug, previous_status=submission.process_status,
            new_status=submission.process_status, previous_step=submission.workflow_step,
            new_step=submission.workflow_step, actor_role="participant",
            source="form_version_data_completed", reason="Uzupełniono dane po aktualizacji formularza.",
            side_effects={"field_names": sorted(submitted), "remaining_fields": sorted(state["errors"])},
        ))
        condition_audit = None
        if state["complete"] and ConditionalApproval.active(submission):
            closed = ConditionalApproval.check(db, submission, settle=True)
            condition_audit = services.audit_log_service.stage_pending(
                submission, event_type="CONDITIONAL_APPROVAL_RESOLVED", submission_id=submission_id,
                form_slug=slug, actor="participant", metadata={"condition": closed},
                required_permission="can_make_decision", operation_key=closed["operation_id"],
                continuation={"kind": "workflow_transition", "previous_step": submission.workflow_step,
                              "new_step": submission.workflow_step, "requested_side_effects": []},
            )
        db.commit()
        if state["complete"] and hasattr(services.submission_service, "evaluate_saved_stage"):
            services.submission_service.evaluate_saved_stage(
                submission_id, definition, workflow_step=submission.workflow_step or "")
        if state["complete"] and not condition_audit and hasattr(services, "workflow_service"):
            current = services.submission_repository.get_by_id(submission_id) or {}
            steps = (definition.get("workflow") or {}).get("steps") or []
            step = next((item for item in steps if item.get("id") == current.get("workflow_step")), {})
            if current and current.get("process_status") != "AUTO_REJECTED":
                try:
                    if (step.get("stage_type") == "user_action" and step.get("type") == "form_submit"
                            or workflow_action_required):
                        services.workflow_service.advance_after_action(current, definition, actor="participant")
                    else:
                        services.workflow_service.run_automatic_steps(current, definition)
                except Exception:
                    current_app.logger.exception("Nie udało się wznowić workflow po uzupełnieniu danych %s", submission_id)
                    flash("Dane zapisano. Dalszy etap wymaga sprawdzenia przez administratora.", "warning")
        if condition_audit:
            try:
                services.audit_log_service.write_pending(condition_audit)
                services.audit_log_service.mark_audit_complete(submission, condition_audit["operation_id"])
                db.commit()
                services.workflow_service.resume_audited_transition(
                    services.submission_repository.get_by_id(submission_id), definition,
                    {**condition_audit["continuation"], "_audit_operation_id": condition_audit["operation_id"]},
                )
            except Exception as exc:
                db.rollback()
                current_app.logger.error("conditional_approval_audit_pending error_type=%s", type(exc).__name__)
        if not state["complete"]:
            if state["errors"]:
                return redirect(action)
            if state["invalid_training_ids"]:
                return redirect(url_for("documents.training_selection", submission_id=submission_id, token=token))
            return redirect(url_for("documents.documents_to_sign", submission_id=submission_id, token=token))
        if hasattr(services, "document_service"):
            from services.form_version_service import schedule_version_sync
            schedule_version_sync(current_app._get_current_object(), version.form_id, version.id,
                                  sync_submissions=False)
        return redirect(url_for("documents.documents_to_sign", submission_id=submission_id, token=token))


@bp.get("/kontakt")
def contact_page():
    session_factory = db_session_factory()
    page = None
    if session_factory:
        with session_factory() as db:
            page = db.execute(select(ContactPage).order_by(ContactPage.id)).scalar_one_or_none()
            if page:
                ensure_contact_defaults(page)
                page.phones = normalized_phones(page.phones)
    return render_template("contact.html", page=page)


@bp.get("/dokumenty/<document_type>")
def service_document_page(document_type: str):
    if document_type not in SERVICE_DOCUMENT_TYPES:
        abort(404)
    session_factory = db_session_factory()
    if not session_factory:
        abort(404)
    with session_factory() as db:
        document = db.execute(select(ServiceDocument).where(ServiceDocument.document_type == document_type)).scalar_one_or_none()
        if not document:
            return render_template("service_document.html", document=None, title=SERVICE_DOCUMENT_TYPES[document_type]), 404
        return render_template("service_document.html", document=document, title=document.title)


@bp.get("/dokumenty/<document_type>/plik")
def service_document_file(document_type: str):
    if document_type not in SERVICE_DOCUMENT_TYPES:
        abort(404)
    session_factory = db_session_factory()
    if not session_factory:
        abort(404)
    with session_factory() as db:
        document = db.execute(select(ServiceDocument).where(ServiceDocument.document_type == document_type)).scalar_one_or_none()
        if not document or not document.storage_path:
            abort(404)
        path = Path(document.storage_path)
        if not path.exists():
            abort(404)
        return send_file(path, mimetype=document.mime_type or None, download_name=document.original_filename)


def _regulation_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.secret_key, salt="public-form-regulation")


def _regulation_scope(form: Form, version_id: int | None) -> list:
    # Part of the share-link hash: a new share link also ends the links to the regulation.
    return [form.id, version_id or 0, str(form.share_token_hash or "")[:16]]


def regulation_url(form: Form, version_id: int | None = None) -> str:
    """Address shown on the form page. A confidential file gets a signed address that expires."""
    signed = (
        {"key": _regulation_serializer().dumps(_regulation_scope(form, version_id))}
        if form.regulation_is_confidential else {}
    )
    if version_id:
        return url_for(
            "public_forms.form_regulation_version_file", slug=form.slug, regulation_version_id=version_id, **signed)
    return url_for("public_forms.form_regulation_file", slug=form.slug, **signed)


def _may_open_regulation(form: Form, version_id: int | None = None) -> bool:
    """Being unlisted is not confidentiality; only the form's own switch closes the file (SEC-015)."""
    if not form.regulation_is_confidential:
        return True
    try:
        scope = _regulation_serializer().loads(
            request.args.get("key", ""), max_age=int(current_app.config.get("FORM_VERSION_TOKEN_MAX_AGE", 86400)))
    except BadSignature:
        scope = None
    if scope == _regulation_scope(form, version_id):
        return True
    services = get_services()
    submission = services.submission_repository.get_by_id(request.args.get("submission_id", "")[:64])
    return bool(
        submission
        and submission.get("form_slug") == form.slug
        and services.access_token_service.verify_required_token(submission, request.args.get("token", ""))
    )


def _send_regulation(form: Form, path: Path, regulation):
    response = send_file(path, mimetype=regulation.mime_type or None, download_name=regulation.original_filename)
    if form.regulation_is_confidential:
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Robots-Tag"] = "noindex"
    return response


@bp.get("/form/<slug>/regulamin")
def form_regulation_file(slug: str):
    session_factory = db_session_factory()
    if not session_factory:
        abort(404)
    with session_factory() as db:
        form = db.execute(
            select(Form).where(
                Form.slug == slug,
                Form.is_active.is_(True),
                Form.is_public.is_(True),
            )
        ).scalar_one_or_none()
        if not form or not _may_open_regulation(form):
            abort(404)
        version_service = get_services().form_version_service
        if version_service.has_versions(db, form.id) and not version_service.resolve_published(db, form.id):
            abort(404)
        regulation = form.regulation
        if not regulation:
            abort(404)
        path = Path(regulation.storage_path)
        if not path.exists():
            abort(404)
        return _send_regulation(form, path, regulation)


@bp.get("/form/<slug>/regulamin/version/<int:regulation_version_id>")
def form_regulation_version_file(slug: str, regulation_version_id: int):
    session_factory = db_session_factory()
    if not session_factory:
        abort(404)
    with session_factory() as db:
        regulation_version = db.get(FormRegulationVersion, regulation_version_id)
        if (
            not regulation_version
            or regulation_version.form.slug != slug
            or not regulation_version.form.is_active
            or not regulation_version.form.is_public
            or not _may_open_regulation(regulation_version.form, regulation_version_id)
        ):
            abort(404)
        path = Path(regulation_version.storage_path)
        if not path.is_file():
            abort(404)
        return _send_regulation(regulation_version.form, path, regulation_version)


@bp.get("/assets/logos/<int:logo_id>/<path:filename>")
def logo_asset(logo_id: int, filename: str):
    session_factory = db_session_factory()
    if not session_factory:
        abort(404)
    with session_factory() as db:
        logo = db.get(Logo, logo_id)
        if not logo or not logo.active or Path(logo.filename).name != Path(filename).name:
            abort(404)
        logo_path = Path(logo.storage_path)
        if not logo_path.exists():
            abort(404)
        response = send_file(logo_path, mimetype=logo.mime_type or None)
        response.headers["X-Content-Type-Options"] = "nosniff"
        if logo.mime_type == "image/svg+xml":
            response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:"
        return response


def list_public_db_forms() -> list[dict]:
    session_factory = db_session_factory()
    if not session_factory:
        return []
    with session_factory() as db:
        forms = db.execute(
            select(Form)
            .where(Form.is_active.is_(True), Form.is_public.is_(True), Form.is_listed.is_(True))
            .order_by(Form.sort_order, Form.name)
        ).scalars().all()
        result = []
        version_service = get_services().form_version_service
        for form in forms:
            if version_service.has_versions(db, form.id):
                version = version_service.resolve_published(db, form.id)
                if not version:
                    continue
                meta, _definition = version_to_public_form(db, form, version)
                result.append(meta)
            else:
                result.append(form_to_public_meta(form))
        return result




def get_public_db_form(
    slug: str,
    access_token: str = "",
) -> tuple[dict | None, dict | None]:
    form_meta, form_config, _version = get_public_db_form_versioned(
        slug,
        access_token=access_token,
    )
    return form_meta, form_config


def get_public_db_form_versioned(
    slug: str,
    *,
    version_token: str = "",
    require_version_token: bool = False,
    access_token: str = "",
) -> tuple[dict | None, dict | None, FormVersion | None]:

    session_factory = db_session_factory()

    if not session_factory:
        return None, None, None

    with session_factory() as db:
        form = db.execute(
            select(Form).where(
                Form.slug == slug,
                Form.is_active.is_(True),
                Form.is_public.is_(True),
            )
        ).scalar_one_or_none()

        if not form:
            return None, None, None

        # Formularz typu "Tylko przez link"
        if not form.is_listed:
            if not verify_share_token(
                form.share_token_hash,
                access_token,
            ):
                return None, None, None

        version_service = get_services().form_version_service

        if version_service.has_versions(db, form.id):

            if version_token:
                version_id = _version_id_from_token(
                    slug,
                    version_token,
                )

                version = (
                    version_service.resolve_rendered_version(
                        db,
                        form,
                        version_id,
                    )
                    if version_id
                    else None
                )

            elif require_version_token:
                version = None

            else:
                version = version_service.resolve_published(
                    db,
                    form.id,
                )

            if not version:
                return None, None, None

            meta, definition = version_to_public_form(
                db,
                form,
                version,
            )

            return meta, definition, version

        fields = db.execute(
            select(FormField)
            .where(
                FormField.form_id == form.id,
                FormField.active.is_(True),
            )
            .order_by(
                FormField.sort_order,
                FormField.id,
            )
        ).scalars().all()

        return (
            form_to_public_meta(form),
            form_to_definition(form, fields),
            None,
        )

def version_to_public_form(db, form: Form, version: FormVersion) -> tuple[dict, dict]:
    definition = dict(version.definition_json or {})
    metadata = definition.get("_form_metadata") if isinstance(definition.get("_form_metadata"), dict) else {}
    logo_id = metadata.get("logo_id", form.logo_id)
    logo = db.get(Logo, logo_id) if logo_id else None
    project_logo_id = metadata.get("project_logo_id")
    project_logo = db.get(Logo, project_logo_id) if project_logo_id else None
    definition["logo_url"] = logo_url(logo)
    definition["project_logo_url"] = logo_url(project_logo)
    definition["regulation_url"] = (
        regulation_url(form, version.regulation_version_id)
        if version.regulation_version_id
        else ""
    )
    definition["logo_alignment"] = normalize_logo_alignment(
        str(metadata.get("logo_alignment") or definition.get("logo_alignment") or "left")
    )
    try:
        definition["logo_width_px"] = parse_form_logo_width(
            metadata.get("logo_width_px", definition.get("logo_width_px")))
    except ValueError:
        definition["logo_width_px"] = None
    normalized = normalize_form_definition(definition)
    return form_to_public_meta(form, definition=normalized, logo=logo), normalized


def form_to_public_meta(form: Form, *, definition: dict | None = None, logo: Logo | None = None) -> dict:
    definition = definition or {}
    logo_alignment = normalize_logo_alignment(str(definition.get("logo_alignment") or form.logo_alignment))
    return {
        "id": form.id,
        "slug": form.slug,
        "title": definition.get("title") or form.title or form.name,
        "description": definition.get("description", form.description),
        "label_text": definition.get("label_text", form.label_text),
        "label_variant": definition.get("label_variant", form.label_variant),
        "label_color": definition.get("label_color", form.label_color),
        "label_background": definition.get("label_background", form.label_background),
        "logo_url": logo_url(logo if definition else form.logo),
        "project_logo_url": definition.get("project_logo_url") if definition else logo_url(form.project_logo),
        "logo_alignment": logo_alignment,
        "regulation_url": regulation_url(form) if form.regulation else "",
    }


def form_to_definition(form: Form, fields: list[FormField]) -> dict:
    definition = dict(form.definition_json or {})
    logo_alignment = normalize_logo_alignment(form.logo_alignment)
    original_fields = {
        field.get("name"): dict(field)
        for field in definition.get("fields", [])
        if isinstance(field, dict) and field.get("name")
    }
    definition["title"] = form.title or form.name
    definition["description"] = form.description
    definition["fields"] = form_fields_to_definition(fields, original_fields)
    definition["logo_url"] = logo_url(form.logo)
    definition["project_logo_url"] = logo_url(form.project_logo)
    definition["label_text"] = form.label_text
    definition["label_color"] = form.label_color
    definition["label_background"] = form.label_background
    definition["regulation_url"] = regulation_url(form) if form.regulation else ""
    definition["logo_alignment"] = logo_alignment
    try:
        definition["logo_width_px"] = parse_form_logo_width(definition.get("logo_width_px"))
    except ValueError:
        definition["logo_width_px"] = None
    return normalize_form_definition(definition)


def form_fields_to_definition(fields: list[FormField], original_fields: dict[str, dict]) -> list[dict]:
    rendered_fields = []
    current_section = None
    for field in fields:
        if field.section and field.section != current_section:
            rendered_fields.append({"type": "section", "label": field.section})
            current_section = field.section
        field_config = dict(original_fields.get(field.name, {}))
        field_config.update(
            {
                "name": field.name,
                "label": field.label or field.name,
                "type": field.type or "text",
                "required": bool(field.required),
                "options": normalize_field_options(field.type, field.options),
                "default": field.default_value,
                "stage": field.stage or FIELD_STAGE_INITIAL,
                "availability": list(field.availability_json or field_config.get("availability") or []),
            }
        )
        rendered_fields.append(field_config)
    return rendered_fields


def normalize_field_options(field_type: str, options) -> list:
    if not isinstance(options, list):
        return []
    if field_type == "checkbox":
        from services.form_option_service import option_label, option_value

        normalized = []
        for option in options:
            value = option_value(option)
            label = option_label(option)
            if value:
                normalized.append({"value": value, "label": label})
        return normalized
    normalized = []
    for option in options:
        if isinstance(option, dict):
            value = str(option.get("value") or option.get("label") or "").strip()
        else:
            value = str(option or "").strip()
        if value:
            normalized.append(value)
    return normalized


def logo_url(logo: Logo | None) -> str:
    if not logo or not logo.active:
        return ""
    return url_for("public_forms.logo_asset", logo_id=logo.id, filename=Path(logo.filename).name)


def normalize_logo_alignment(value: str | None) -> str:
    return value if value in {"left", "center", "right"} else "left"
