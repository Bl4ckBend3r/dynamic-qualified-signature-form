from __future__ import annotations

import csv
from collections import Counter
from copy import deepcopy
from datetime import date, datetime
from io import BytesIO, StringIO
import json
import re
from zoneinfo import ZoneInfo

from flask import abort, current_app, flash, g, jsonify, redirect, render_template, request, send_file, url_for
from sqlalchemy import select

from models import (
    FormSubmission,
    MailTemplate,
    SubmissionTraining,
    TrainingAttendanceRecord,
    TrainingAttendanceSession,
    TrainingParticipantActionHistory,
    TrainingSurvey,
    TrainingSurveyQuestion,
)
from services.csv_safety import csv_safe as _csv_safe
from services.submission_training_service import ACTIVE_STATUSES, lock_form_seats, reject_limit_below_occupied
from services.admin_form_service import parse_training_catalog
from services.training_catalog_service import TrainingCatalogService
from services.training_availability_service import TrainingAvailabilityService
from services.training_management_service import TrainingManagementError

from . import bp, db_session_factory, ensure_form_access, has_permission
from .auth import login_required, validate_csrf
from .forms import (
    _audit_training_catalog_actions,
    _used_training_ids_for_form,
)


_PARTICIPANT_CSV_HEADERS = (
    "Lp.", "ID zgłoszenia", "Imię i nazwisko", "Adres e-mail", "Numer telefonu",
    "Nazwa szkolenia", "ID szkolenia", "Termin szkolenia", "Status uczestnictwa",
    "Data wyboru szkolenia", "Status umowy", "Status obecności",
    "Czy wysłano ankietę", "Status ankiety",
)


def _participant_filters(*, include_pii: bool, source=None, prefix: str = "") -> dict[str, str]:
    source = request.args if source is None else source
    return {
        "status": source.get(prefix + "status", ""),
        "agreement": source.get(prefix + "agreement", ""),
        "attendance": source.get(prefix + "attendance", ""),
        "survey_sent": source.get(prefix + "survey_sent", ""),
        "query": source.get(prefix + "query", "") if include_pii else "",
    }


def _csv_date(value) -> str:
    if isinstance(value, (date, datetime)):
        return value.strftime("%d.%m.%Y")
    if not value:
        return ""
    try:
        return date.fromisoformat(str(value)[:10]).strftime("%d.%m.%Y")
    except ValueError:
        return ""


def _training_dates_csv(dates) -> str:
    result = []
    for item in dates if isinstance(dates, list) else []:
        if not isinstance(item, dict):
            continue
        start = _csv_date(item.get("start_date") or item.get("date"))
        end = _csv_date(item.get("end_date"))
        if start:
            result.append(f"{start}–{end}" if end and end != start else start)
    return ", ".join(result)


def _participant_csv_download(participants: list[dict], training_id: str):
    output = StringIO(newline="")
    writer = csv.writer(output, delimiter=";")
    writer.writerow(_PARTICIPANT_CSV_HEADERS)
    attendance_labels = {"present": "Obecny", "absent": "Nieobecny", "excused": "Usprawiedliwiony", "pending": "Oczekuje"}
    survey_labels = {"answered": "Wypełniona", "sent": "Wysłana", "not_sent": "Niewysłana"}
    for position, participant in enumerate(participants, start=1):
        values = (
            position, participant["submission_id"], participant["name"], participant["email"],
            participant["phone"], participant["training_name"], participant["training_id"],
            _training_dates_csv(participant["training_dates"]), participant["status_label"],
            _csv_date(participant["selected_at"]),
            participant["agreement_stage_label"],
            attendance_labels.get(participant["attendance"], participant["attendance"]),
            "Tak" if participant["survey_sent"] else "Nie",
            survey_labels.get(participant["survey_status"], participant["survey_status"]),
        )
        writer.writerow([_csv_safe(value) for value in values])
    payload = output.getvalue().encode("utf-8-sig")
    safe_id = re.sub(r"[^A-Za-z0-9_-]+", "_", training_id).strip("_") or "szkolenie"
    filename = f"uczestnicy_szkolenia_{safe_id}_{datetime.now(ZoneInfo('Europe/Warsaw')):%Y%m%d}.csv"
    response = send_file(BytesIO(payload), mimetype="text/csv; charset=utf-8",
                         as_attachment=True, download_name=filename)
    response.headers["Cache-Control"] = "private, no-store, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _csv_download(rows, fields: list[str], filename: str):
    output = StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        serialized = {}
        for key in fields:
            value = row.get(key, "")
            if isinstance(value, (list, dict)):
                value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            elif hasattr(value, "isoformat"):
                value = value.isoformat()
            serialized[key] = _csv_safe(value)
        writer.writerow(serialized)
    payload = ("\ufeff" + output.getvalue()).encode("utf-8")
    return send_file(BytesIO(payload), mimetype="text/csv; charset=utf-8", as_attachment=True, download_name=filename)


def _training_service():
    return current_app.extensions["services"].training_management_service


def _record_catalog_history(db, form, actions):
    def state(item):
        if item is None:
            return "deleted"
        if item.get("archived"):
            return "archived"
        return "active" if TrainingCatalogService._is_active(item) else "inactive"

    for action in actions:
        db.add(TrainingParticipantActionHistory(
            form_id=form.id,
            training_id=action["training_id"],
            action=f"catalog_{action['action']}",
            previous_value=state(action.get("old_value")),
            new_value=state(action.get("new_value")),
            reason=action.get("reason") or "",
            metadata_json={"was_used": bool(action.get("was_used"))},
            actor_user_id=action.get("actor_id"),
        ))



def _refresh_participant_training_documents(db, form, submission):
    services = current_app.extensions["services"]
    definition = services.form_version_service.public_definition_for_submission(db, form, submission)
    if definition is None:
        return
    field = services.submission_training_service.selection_field(form, definition)
    if field is not None:
        services.document_service.document_workflow.training_selection_changed(
            db, submission, definition, field
        )


def _save_training_catalog_with_draft(db, form, updated_definition, actions=()):
    """Persist a catalog change in the editor mirror and editable version."""
    from models import FormVersion

    reject_limit_below_occupied(
        db, form.slug, form.definition_json, updated_definition,
        # Restoring an off-catalog training brings back the limit that already applied to it.
        skip_ids={action["training_id"] for action in actions if action.get("action") == "restored"},
    )
    version_service = current_app.extensions["services"].form_version_service
    draft = version_service.editable_draft(db, form.id)

    if draft is None:
        form.definition_json = updated_definition
    else:
        draft = db.execute(
            select(FormVersion)
            .where(FormVersion.id == draft.id)
            .with_for_update()
        ).scalar_one()

        draft_definition = deepcopy(draft.definition_json or {})
        draft_field = TrainingCatalogService.get_training_field(draft_definition)
        updated_field = TrainingCatalogService.get_training_field(updated_definition)

        if updated_field is None:
            raise ValueError("Brak operacyjnego katalogu szkoleń.")
        if draft_field is not None:
            draft_field["catalog"] = deepcopy(updated_field.get("catalog") or [])
            draft_field["enabled"] = updated_field.get(
                "enabled", draft_field.get("enabled", True)
            )
            TrainingCatalogService._replace_training_field(
                draft_definition, draft_field
            )

            version_service.update_definition(draft, draft_definition)
        form.definition_json = updated_definition

    retired_ids = {action["training_id"] for action in actions
                   if action.get("action") in {"deleted", "archived"}}
    if retired_ids:
        for submission in _training_service().retire_catalog_participations(
            db, form, retired_ids, actor_id=g.admin_user.id
        ):
            _refresh_participant_training_documents(db, form, submission)


def _require_permission(db, form, permission: str) -> None:
    if not has_permission(db, permission, form=form):
        abort(403)


def _session_for_form(db, form, training_id: str, session_id: int) -> TrainingAttendanceSession:
    session = db.get(TrainingAttendanceSession, session_id)
    if session is None or session.form_id != form.id or session.training_id != training_id:
        abort(404)
    return session


def _survey_for_form(db, form, training_id: str, survey_id: int) -> TrainingSurvey:
    survey = db.get(TrainingSurvey, survey_id)
    if survey is None or survey.form_id != form.id or survey.training_id != training_id:
        abort(404)
    return survey


def _test_questions_from_request(survey_type: str) -> list[dict]:
    questions = []
    texts = request.form.getlist("question_text")
    types = request.form.getlist("question_type")
    options_list = request.form.getlist("question_options")
    correct_list = request.form.getlist("question_correct_answers")
    points_list = request.form.getlist("question_points")
    keys_list = request.form.getlist("question_comparison_key")
    for index, text in enumerate(texts):
        question_type = types[index] if index < len(types) else "text"
        options = options_list[index] if index < len(options_list) else ""
        correct = correct_list[index] if index < len(correct_list) else ""
        points = points_list[index] if index < len(points_list) else "1"
        key = keys_list[index] if index < len(keys_list) else ""
        questions.append({
            "text": text, "type": question_type,
            "options": [item.strip() for item in str(options).splitlines() if item.strip()],
            "correct_answers": [item.strip() for item in str(correct).splitlines() if item.strip()],
            "points": points, "comparison_key": key, "required": True,
            "is_scored": survey_type in {"pre_test", "post_test"} and question_type in {"single_choice", "multiple_choice", "true_false"},
        })
    return questions


@bp.get("/forms/<int:form_id>/training-management")
@login_required
def training_management(form_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        all_trainings = _training_service().list_trainings(db, form)
        show_archived = request.args.get("archived") == "1"
        trainings = [item for item in all_trainings
                     if (item.get("status") == "archived") == show_archived]
        current_count = sum(item.get("status") != "archived" for item in all_trainings)
        archived_count = len(all_trainings) - current_count
        version_service = current_app.extensions["services"].form_version_service
        catalog_locked = (
            version_service.has_versions(db, form.id)
            and version_service.editable_draft(db, form.id) is None
        )
        training_field = TrainingCatalogService.get_training_field(form)
        return render_template(
            "admin/trainings/index.html",
            form=form,
            trainings=trainings,
            training_field=training_field,
            selection_groups=TrainingCatalogService.selection_groups(training_field),
            can_edit_catalog=(
                has_permission(db, "can_edit_form", form=form)
                and (
                    not catalog_locked
                    or g.admin_user.role == "super_admin"
                )
            ),
            can_export_participants=(
                has_permission(db, "can_export_data", form=form)
                and has_permission(db, "can_view_sensitive_data", form=form)
            ),
            is_super_admin=g.admin_user.role == "super_admin",
            catalog_locked=catalog_locked,
            show_archived=show_archived,
            current_count=current_count,
            archived_count=archived_count,
            open_training_id=str(request.args.get("open") or "").strip(),
            open_create=request.args.get("create") == "1",
        )


@bp.post("/forms/<int:form_id>/training-management/catalog")
@login_required
def training_catalog_create_inline(form_id: int):
    validate_csrf()
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_edit_form")
        lock_form_seats(db, form.slug)
        current_definition = deepcopy(form.definition_json or {})
        current_field = TrainingCatalogService.get_training_field(current_definition)
        if current_field is None:
            abort(409, description="Najpierw udostępnij etap wyboru szkoleń w konfiguracji formularza.")
        try:
            parsed = parse_training_catalog(request.form)
            if len(parsed) != 1:
                raise ValueError("Formularz musi zawierać dokładnie jedno szkolenie.")
            training_id = str(parsed[0].get("id") or "").strip()
            current_catalog = list(current_field.get("catalog") or [])
            if any(
                isinstance(item, dict)
                and str(item.get("id") or "").strip() == training_id
                for item in current_catalog
            ):
                raise ValueError("Techniczny identyfikator szkolenia jest już używany.")
            updated_field = deepcopy(current_field)
            updated_field["catalog"] = [*current_catalog, parsed[0]]
            if parsed[0].get("active", True):
                updated_field["enabled"] = True
            updated_definition = deepcopy(current_definition)
            TrainingCatalogService._replace_training_field(updated_definition, updated_field)
            updated_definition, actions = TrainingCatalogService().reconcile_definition(
                current_definition,
                updated_definition,
                used_training_ids=_used_training_ids_for_form(db, form.slug),
                actor_id=g.admin_user.id,
            )
            errors = TrainingCatalogService().validate_field(
                TrainingCatalogService.get_training_field(updated_definition)
            )
            if errors:
                raise ValueError(" ".join(errors))
            _save_training_catalog_with_draft(db, form, updated_definition, actions)
            _record_catalog_history(db, form, actions)
            db.commit()
            _audit_training_catalog_actions(form.slug, actions)
            flash("Dodano szkolenie.", "success")
            return redirect(url_for(
                "admin.training_management",
                form_id=form.id,
                open=training_id,
                _anchor=f"training-{training_id}",
            ))
        except ValueError as exc:
            db.rollback()
            flash(str(exc) or "Niepoprawne dane szkolenia.", "error")
    return redirect(url_for("admin.training_management", form_id=form_id, create=1))


@bp.post("/forms/<int:form_id>/training-management/<training_id>/catalog")
@login_required
def training_catalog_update_inline(form_id: int, training_id: str):
    validate_csrf()
    redirect_target = url_for(
        "admin.training_management",
        form_id=form_id,
        open=training_id,
        _anchor=f"training-{training_id}",
    )
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_edit_form")
        lock_form_seats(db, form.slug)
        current_definition = deepcopy(form.definition_json or {})
        current_field = TrainingCatalogService.get_training_field(current_definition)
        current_catalog = list((current_field or {}).get("catalog") or [])
        current_item = next(
            (
                item
                for item in current_catalog
                if isinstance(item, dict)
                and str(item.get("id") or "").strip() == training_id
            ),
            None,
        )
        if current_item is None:
            abort(404)
        if current_item.get("archived") and g.admin_user.role != "super_admin":
            abort(409, description="Archiwalne szkolenie jest tylko do odczytu.")
        try:
            parsed = parse_training_catalog(request.form)
            if len(parsed) != 1 or str(parsed[0].get("id") or "") != training_id:
                abort(400, description="Nieprawidłowy identyfikator szkolenia.")
            if request.form.get("catalog_action") == "restore":
                parsed[0]["active"] = True
            updated_field = deepcopy(current_field or {})
            if not current_item.get("active", True) and parsed[0].get("active"):
                updated_field["enabled"] = True
            updated_field["catalog"] = [
                parsed[0]
                if isinstance(item, dict)
                and str(item.get("id") or "").strip() == training_id
                else item
                for item in current_catalog
            ]
            updated_definition = deepcopy(current_definition)
            TrainingCatalogService._replace_training_field(
                updated_definition,
                updated_field,
            )
            reason = str(request.form.get("training_item_change_reason") or "").strip()
            updated_definition, actions = TrainingCatalogService().reconcile_definition(
                current_definition,
                updated_definition,
                used_training_ids=_used_training_ids_for_form(db, form.slug),
                removal_reasons={training_id: reason} if reason else {},
                actor_id=g.admin_user.id,
            )
            errors = TrainingCatalogService().validate_field(
                TrainingCatalogService.get_training_field(updated_definition)
            )
            if errors:
                raise ValueError(" ".join(errors))
            _save_training_catalog_with_draft(db, form, updated_definition, actions)
            _record_catalog_history(db, form, actions)
            occupied = TrainingAvailabilityService(
                current_app.extensions["services"].submission_repository
            ).occupied_counts(form_slug=form.slug).get(training_id, 0)
            db.commit()
            _audit_training_catalog_actions(form.slug, actions)
            flash("Zapisano szczegóły szkolenia.", "success")
            capacity = parsed[0].get("capacity")
            if capacity is not None and int(capacity) < int(occupied):
                flash(
                    "Limit miejsc jest niższy od liczby istniejących rezerwacji. "
                    "Istniejący uczestnicy pozostali bez zmian, a nowe zapisy są zablokowane.",
                    "warning",
                )
        except TrainingManagementError as exc:
            db.rollback()
            flash(str(exc), "error")
        except ValueError as exc:
            db.rollback()
            flash(str(exc) or "Niepoprawne dane szkolenia.", "error")
    return redirect(redirect_target)


@bp.post("/forms/<int:form_id>/training-management/<training_id>/delete")
@login_required
def training_catalog_delete_inline(form_id: int, training_id: str):
    validate_csrf()
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_edit_form")
        lock_form_seats(db, form.slug)
        current_definition = deepcopy(form.definition_json or {})
        current_field = TrainingCatalogService.get_training_field(current_definition)
        current_catalog = list((current_field or {}).get("catalog") or [])
        current_item = next((item for item in current_catalog
            if isinstance(item, dict) and str(item.get("id") or "").strip() == training_id), None)
        if current_item is None:
            abort(404)
        if current_item.get("archived"):
            abort(409, description="Archiwalne szkolenie jest tylko do odczytu.")
        try:
            updated_field = deepcopy(current_field)
            updated_field["catalog"] = [item for item in current_catalog
                if not (isinstance(item, dict) and str(item.get("id") or "").strip() == training_id)]
            updated_definition = deepcopy(current_definition)
            TrainingCatalogService._replace_training_field(updated_definition, updated_field)
            reason = str(request.form.get("training_item_change_reason") or "").strip()
            catalog_service = TrainingCatalogService()
            updated_definition, actions = catalog_service.reconcile_definition(
                current_definition, updated_definition,
                used_training_ids=_used_training_ids_for_form(db, form.slug),
                removal_reasons={training_id: reason} if reason else {},
                actor_id=g.admin_user.id,
                force_delete_ids=(
                    {training_id}
                    if g.admin_user.role == "super_admin"
                    else set()
                ),
            )
            action = next((item for item in actions if item.get("training_id") == training_id
                           and item.get("action") in {"deleted", "archived"}), None)
            if action is None:
                raise ValueError("Nie udało się ustalić wyniku usunięcia szkolenia.")
            errors = catalog_service.validate_field(catalog_service.get_training_field(updated_definition))
            if errors:
                raise ValueError(" ".join(errors))
            _save_training_catalog_with_draft(db, form, updated_definition, actions)
            _record_catalog_history(db, form, actions)
            db.commit()
            _audit_training_catalog_actions(form.slug, actions)
            flash(("Szkolenie było używane w zgłoszeniach i zostało zarchiwizowane."
                   if action["action"] == "archived" else "Szkolenie zostało usunięte."), "success")
        except (TrainingManagementError, ValueError) as exc:
            db.rollback()
            flash(str(exc) or "Nie udało się usunąć szkolenia.", "error")
    return redirect(url_for("admin.training_management", form_id=form_id))


@bp.post("/forms/<int:form_id>/training-management/delete-all")
@login_required
def training_catalog_delete_all(form_id: int):
    validate_csrf()
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_edit_form")
        lock_form_seats(db, form.slug)
        current_definition = deepcopy(form.definition_json or {})
        field = TrainingCatalogService.get_training_field(current_definition)
        if field is None:
            abort(404)
        updated_field = deepcopy(field)
        updated_field["catalog"] = []
        updated_definition = deepcopy(current_definition)
        TrainingCatalogService._replace_training_field(updated_definition, updated_field)
        try:
            service = TrainingCatalogService()
            updated_definition, actions = service.reconcile_definition(
                current_definition, updated_definition,
                used_training_ids=_used_training_ids_for_form(db, form.slug),
                actor_id=g.admin_user.id,
            )
            errors = service.validate_field(service.get_training_field(updated_definition))
            if errors:
                raise ValueError(" ".join(errors))
            _save_training_catalog_with_draft(db, form, updated_definition, actions)
            _record_catalog_history(db, form, actions)
            db.commit()
            _audit_training_catalog_actions(form.slug, actions)
            flash("Usunięto szkolenia z aktualnej oferty.", "success")
        except (TrainingManagementError, ValueError) as exc:
            db.rollback()
            flash(str(exc) or "Nie udało się usunąć szkoleń.", "error")
    return redirect(url_for("admin.training_management", form_id=form_id))


@bp.post("/forms/<int:form_id>/training-management/<training_id>/restore")
@login_required
def training_catalog_restore(form_id: int, training_id: str):
    validate_csrf()
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_edit_form")
        lock_form_seats(db, form.slug)
        try:
            historical = _training_service().require_training(
                db, form, training_id
            )

            if (
                not historical["in_catalog"]
                and g.admin_user.role != "super_admin"
            ):
                abort(403)

            updated_definition, actions = TrainingCatalogService().restore_archived_training(
                deepcopy(form.definition_json or {}),
                training_id,
                actor_id=g.admin_user.id,
                historical_training=(
                    historical if not historical["in_catalog"] else None
                ),
            )
            _save_training_catalog_with_draft(db, form, updated_definition, actions)
            _record_catalog_history(db, form, actions)
            db.commit()
            _audit_training_catalog_actions(form.slug, actions)
            flash("Przywrócono szkolenie do aktualnej oferty.", "success")
        except (TrainingManagementError, ValueError) as exc:
            db.rollback()
            flash(str(exc) or "Nie udało się przywrócić szkolenia.", "error")
    return redirect(url_for("admin.training_management", form_id=form_id))


@bp.get("/forms/<int:form_id>/training-management/<training_id>/participants.csv")
@login_required
def training_participants_export(form_id: int, training_id: str):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        _require_permission(db, form, "can_export_data")
        _require_permission(db, form, "can_view_sensitive_data")
        try:
            participants = _training_service().participants(
                db, form, training_id, include_pii=True,
                filters={} if request.args.get("scope") == "all" else _participant_filters(include_pii=True),
            )
        except TrainingManagementError:
            abort(404)
        return _participant_csv_download(participants, training_id)


@bp.get("/forms/<int:form_id>/training-management/<training_id>")
@login_required
def training_management_detail(form_id: int, training_id: str):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        can_view_pii = has_permission(db, "can_view_sensitive_data", form=form)
        try:
            training = _training_service().require_training(db, form, training_id)
            participants = _training_service().participants(
                db, form, training_id, include_pii=can_view_pii,
                filters=_participant_filters(include_pii=can_view_pii),
            )
        except TrainingManagementError:
            abort(404)
        sessions = db.execute(select(TrainingAttendanceSession).where(TrainingAttendanceSession.form_id == form.id, TrainingAttendanceSession.training_id == training_id).order_by(TrainingAttendanceSession.session_date.desc(), TrainingAttendanceSession.id.desc())).scalars().all()
        attendance_records = {
            (record.session_id, record.submission_training_id): record
            for record in db.execute(
                select(TrainingAttendanceRecord).where(
                    TrainingAttendanceRecord.session_id.in_([item.id for item in sessions] or [-1])
                )
            ).scalars().all()
        }
        attendance_counts = {
            item.id: Counter(
                attendance_records[(item.id, participant["id"])].status
                for participant in participants
                if (item.id, participant["id"]) in attendance_records
            ) for item in sessions
        }
        surveys = db.execute(select(TrainingSurvey).where(TrainingSurvey.form_id == form.id, TrainingSurvey.training_id == training_id).order_by(TrainingSurvey.id.desc())).scalars().all()
        knowledge_tests = {}
        for item in surveys:
            if item.survey_type in {"pre_test", "post_test"}:
                knowledge_tests.setdefault(item.survey_type, item)
        satisfaction_surveys = [item for item in surveys if item.survey_type == "survey"]
        test_kpis = {kind: _training_service().survey_results(db, item) for kind, item in knowledge_tests.items()}
        comparison = _training_service().comparison(db, form, training_id, include_pii=False)
        history = db.execute(
            select(TrainingParticipantActionHistory)
            .where(TrainingParticipantActionHistory.form_id == form.id, TrainingParticipantActionHistory.training_id == training_id)
            .order_by(TrainingParticipantActionHistory.created_at.desc()).limit(100)
        ).scalars().all()
        templates = db.execute(select(MailTemplate).where(MailTemplate.form_id == form.id, MailTemplate.is_active.is_(True)).order_by(MailTemplate.name)).scalars().all()
        permissions = {key: has_permission(db, key, form=form) for key in ("can_view_sensitive_data", "can_send_email", "can_manage_documents", "can_export_data")}
        return render_template("admin/trainings/detail.html", form=form, training=training, participants=participants, sessions=sessions, attendance_records=attendance_records, attendance_counts=attendance_counts, surveys=satisfaction_surveys, knowledge_tests=knowledge_tests, test_kpis=test_kpis, comparison=comparison, history=history, templates=templates, permissions=permissions)


@bp.post("/forms/<int:form_id>/training-management/<training_id>/participants/<int:participant_id>/remove")
@login_required
def training_participant_remove(form_id: int, training_id: str, participant_id: int):
    validate_csrf()
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        _require_permission(db, form, "can_manage_documents")
        try:
            removed = _training_service().remove_participation(
                db, form, training_id, participant_id,
                actor_id=g.admin_user.id, reason=request.form.get("reason", ""),
            )
            if removed:
                participant = db.get(SubmissionTraining, participant_id)
                _refresh_participant_training_documents(
                    db, form, db.get(FormSubmission, participant.submission_id)
                )
            db.commit()
            flash(
                "Uczestnik został usunięty ze szkolenia. Zgłoszenie, dokumenty i historia zostały zachowane."
                if removed else "Uczestnik został już wcześniej usunięty ze szkolenia.",
                "success" if removed else "info",
            )
        except ValueError as exc:
            db.rollback()
            flash(str(exc), "error")
    return redirect(url_for("admin.training_management_detail", form_id=form_id, training_id=training_id))


@bp.post("/forms/<int:form_id>/training-management/<training_id>/participants/<int:participant_id>/cancel")
@login_required
def training_participant_cancel(form_id: int, training_id: str, participant_id: int):
    validate_csrf()
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        _require_permission(db, form, "can_manage_documents")
        try:
            participant = _training_service().cancel_participation(
                db, form, training_id, participant_id,
                actor_id=g.admin_user.id, reason=request.form.get("reason", ""),
            )
            _refresh_participant_training_documents(
                db, form, db.get(FormSubmission, participant.submission_id)
            )
            db.commit()
            flash("Uczestnictwo i powiązane umowy zostały unieważnione bez usuwania historii.", "success")
        except ValueError as exc:
            db.rollback()
            flash(str(exc), "error")
    return redirect(url_for("admin.training_management_detail", form_id=form_id, training_id=training_id))


@bp.post("/forms/<int:form_id>/training-management/<training_id>/messages")
@login_required
def training_message_send(form_id: int, training_id: str):
    validate_csrf()
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        _require_permission(db, form, "can_send_email")
        _require_permission(db, form, "can_view_sensitive_data")
        service = _training_service()
        try:
            service.require_training(db, form, training_id)
        except TrainingManagementError:
            abort(404)
        selected_ids = {int(value) for value in request.form.getlist("participant_id") if str(value).isdigit()}
        query = select(SubmissionTraining, FormSubmission).join(FormSubmission, FormSubmission.id == SubmissionTraining.submission_id).where(FormSubmission.form_slug == form.slug, SubmissionTraining.training_id == training_id)
        if request.form.get("all_active") == "1":
            query = query.where(SubmissionTraining.status.in_(ACTIVE_STATUSES))
        elif selected_ids:
            query = query.where(SubmissionTraining.id.in_(selected_ids))
        else:
            flash("Wybierz co najmniej jednego odbiorcę.", "error")
            return redirect(url_for("admin.training_management_detail", form_id=form_id, training_id=training_id))
        template_id = int(request.form.get("template_id")) if str(request.form.get("template_id", "")).isdigit() else None
        template = db.get(MailTemplate, template_id) if template_id else None
        if template is not None and (template.form_id != form.id or not template.is_active):
            abort(404)
        subject = str(request.form.get("subject") or "").strip()
        body = str(request.form.get("body") or "").strip()
        dispatch = current_app.extensions["services"].mail_dispatch_service
        sent = 0
        for _participant, submission in db.execute(query).all():
            if template:
                result = dispatch.dispatch_to_submission(db=db, form=form, submission=submission, template=template, to_email=submission.email, subject_template=subject, event_type="training_bulk_message", sent_by_id=g.admin_user.id, extra_context={"training_name": service.require_training(db, form, training_id)["name"]})
            else:
                result = dispatch.dispatch_formatted_notice(
                    db=db, form=form, submission=submission, event_type="training_bulk_message",
                    recipient=submission.email, subject=subject, title=subject,
                    message=("Ta wiadomość dotyczy szkolenia wybranego w zgłoszeniu.\n" + body),
                    sent_by_id=g.admin_user.id)
            sent += result.status == "sent"
        db.commit()
        flash(f"Przetworzono indywidualne wysyłki. Wysłano: {sent}.", "success")
    return redirect(url_for("admin.training_management_detail", form_id=form_id, training_id=training_id))


@bp.post("/forms/<int:form_id>/training-management/<training_id>/attendance")
@login_required
def training_attendance_create(form_id: int, training_id: str):
    validate_csrf()
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        _require_permission(db, form, "can_manage_documents")
        try:
            session_date = date.fromisoformat(str(request.form.get("session_date") or ""))
            _training_service().create_attendance_session(db, form, training_id, name=request.form.get("name", ""), session_date=session_date, start_time=request.form.get("start_time", ""), end_time=request.form.get("end_time", ""), actor_id=g.admin_user.id)
            db.commit()
            flash("Utworzono roboczą sesję obecności.", "success")
        except (ValueError, TrainingManagementError) as exc:
            db.rollback()
            flash(str(exc) or "Nieprawidłowa data sesji.", "error")
    return redirect(url_for("admin.training_management_detail", form_id=form_id, training_id=training_id))


@bp.post("/forms/<int:form_id>/training-management/<training_id>/attendance/<int:session_id>/status")
@login_required
def training_attendance_status(form_id: int, training_id: str, session_id: int):
    validate_csrf()
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        _require_permission(db, form, "can_manage_documents")
        session = _session_for_form(db, form, training_id, session_id)
        try:
            _training_service().set_attendance_session_status(db, session, request.form.get("status", ""), actor_id=g.admin_user.id)
            db.commit()
        except TrainingManagementError as exc:
            flash(str(exc), "error")
    return redirect(url_for("admin.training_management_detail", form_id=form_id, training_id=training_id))


@bp.post("/forms/<int:form_id>/training-management/<training_id>/attendance/<int:session_id>/delete")
@login_required
def training_attendance_delete(form_id: int, training_id: str, session_id: int):
    validate_csrf()
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        _require_permission(db, form, "can_manage_documents")
        try:
            _training_service().delete_attendance_session(
                db, form, training_id, session_id, actor_id=g.admin_user.id,
            )
        except TrainingManagementError:
            abort(404)
        db.commit()
    flash("Usunięto sesję obecności.", "success")
    return redirect(url_for("admin.training_management_detail", form_id=form_id, training_id=training_id) + "#attendance")


@bp.post("/forms/<int:form_id>/training-management/<training_id>/attendance/<int:session_id>/send")
@login_required
def training_attendance_send(form_id: int, training_id: str, session_id: int):
    validate_csrf()
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        _require_permission(db, form, "can_send_email")
        session = _session_for_form(db, form, training_id, session_id)
        if session.status != "active":
            flash("Linki można wysłać tylko dla aktywnej sesji.", "error")
            return redirect(url_for("admin.training_management_detail", form_id=form_id, training_id=training_id))
        dispatch = current_app.extensions["services"].mail_dispatch_service
        for record, submission, token in _training_service().attendance_links(db, session):
            link = url_for("training_public.attendance", token=token, _external=True)
            result = dispatch.dispatch_formatted_notice(
                db=db, form=form, submission=submission, event_type="training_attendance_invitation",
                recipient=submission.email,
                template_context={"session_name": str(session.name),
                                  "session_name_lines": str(session.name).split("\n")},
                action_url=link, sent_by_id=g.admin_user.id)
            if result.log is not None:
                result.log.html_body = "[Indywidualny link obecności zredagowany]"
                result.log.text_body = "[Indywidualny link obecności zredagowany]"
            db.add(TrainingParticipantActionHistory(form_id=form.id, training_id=training_id, submission_training_id=record.submission_training_id, action="attendance_link_sent", new_value=str(session.id), actor_user_id=g.admin_user.id))
        db.commit()
        flash("Utworzono indywidualne linki i zapisano osobne wyniki wysyłki.", "success")
    return redirect(url_for("admin.training_management_detail", form_id=form_id, training_id=training_id))


@bp.post("/forms/<int:form_id>/training-management/<training_id>/attendance/<int:session_id>/participants/<int:participant_id>")
@login_required
def training_attendance_update(form_id: int, training_id: str, session_id: int, participant_id: int):
    validate_csrf()
    wants_json = request.headers.get("Accept", "").startswith("application/json")
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        _require_permission(db, form, "can_manage_documents")
        _session_for_form(db, form, training_id, session_id)
        try:
            record = _training_service().update_attendance(db, form, session_id, participant_id, request.form.get("status", ""), actor_id=g.admin_user.id)
            db.commit()
        except TrainingManagementError as exc:
            if wants_json:
                return jsonify(ok=False, error=str(exc)), 400
            flash(str(exc), "error")
        else:
            if wants_json:
                return jsonify(ok=True, status=record.status, participant_ids=[participant_id])
    return redirect(url_for("admin.training_management_detail", form_id=form_id, training_id=training_id))


@bp.post("/forms/<int:form_id>/training-management/<training_id>/attendance/<int:session_id>/bulk")
@login_required
def training_attendance_bulk(form_id: int, training_id: str, session_id: int):
    validate_csrf()
    wants_json = request.headers.get("Accept", "").startswith("application/json")
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        _require_permission(db, form, "can_manage_documents")
        _session_for_form(db, form, training_id, session_id)
        filters = _participant_filters(
            include_pii=has_permission(db, "can_view_sensitive_data", form=form),
            source=request.form, prefix="filter_",
        )
        try:
            participant_ids = request.form.getlist("participant_ids")
            status = request.form.get("status", "")
            count = _training_service().update_attendance_bulk(
                db, form, session_id, participant_ids,
                status, filters=filters,
                include_pii=has_permission(db, "can_view_sensitive_data", form=form),
                actor_id=g.admin_user.id,
            )
        except TrainingManagementError as exc:
            if wants_json:
                return jsonify(ok=False, error=str(exc)), 400
            abort(400, description=str(exc))
        db.commit()
        if wants_json:
            return jsonify(ok=True, status=status, participant_ids=[int(value) for value in participant_ids], changed=count)
        flash(f"Zaktualizowano obecność {count} uczestników.", "success")
    return redirect(url_for(
        "admin.training_management_detail", form_id=form_id, training_id=training_id,
        **{key: value for key, value in filters.items() if value},
    ) + "#attendance")


@bp.get("/forms/<int:form_id>/training-management/<training_id>/attendance/<int:session_id>.csv")
@login_required
def training_attendance_export(form_id: int, training_id: str, session_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        _require_permission(db, form, "can_export_data")
        session = _session_for_form(db, form, training_id, session_id)
        include_pii = has_permission(db, "can_view_sensitive_data", form=form)
        rows = db.execute(select(TrainingAttendanceRecord, FormSubmission).join(SubmissionTraining, SubmissionTraining.id == TrainingAttendanceRecord.submission_training_id).join(FormSubmission, FormSubmission.id == SubmissionTraining.submission_id).where(TrainingAttendanceRecord.session_id == session.id).order_by(FormSubmission.nazwisko, FormSubmission.imiona)).all()
        output = StringIO(newline="")
        fields = ["lp"] + (["uczestnik"] if include_pii else []) + ["submission_id"] + (["email"] if include_pii else []) + ["status", "confirmed_at", "method"]
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        for index, (record, submission) in enumerate(rows, 1):
            row = {"lp": index, "submission_id": submission.submission_id, "status": record.status, "confirmed_at": record.confirmed_at.isoformat() if record.confirmed_at else "", "method": record.confirmation_method}
            if include_pii:
                row["uczestnik"] = f"{submission.imiona} {submission.nazwisko}"
                row["email"] = submission.email
            writer.writerow({key: _csv_safe(value) for key, value in row.items()})
        payload = ("\ufeff" + output.getvalue()).encode("utf-8")
        return send_file(BytesIO(payload), mimetype="text/csv; charset=utf-8", as_attachment=True, download_name=f"obecnosc_{form.slug}_{training_id}_{session.id}.csv")


@bp.post("/forms/<int:form_id>/training-management/<training_id>/surveys")
@login_required
def training_survey_create(form_id: int, training_id: str):
    validate_csrf()
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        _require_permission(db, form, "can_manage_documents")
        survey_type = str(request.form.get("survey_type") or "survey")
        questions = _test_questions_from_request(survey_type)
        try:
            _training_service().create_survey(
                db, form, training_id, name=request.form.get("name", ""),
                description=request.form.get("description", ""),
                anonymous=request.form.get("anonymous") == "on", questions=questions,
                survey_type=survey_type,
                attempt_policy=str(request.form.get("attempt_policy") or "single_attempt"),
                post_requires_attendance=request.form.get("post_requires_attendance") == "on",
                actor_id=g.admin_user.id,
            )
            db.commit()
            flash("Utworzono roboczy test." if survey_type != "survey" else "Utworzono ankietę roboczą.", "success")
        except TrainingManagementError as exc:
            db.rollback()
            flash(str(exc), "error")
    return redirect(url_for("admin.training_management_detail", form_id=form_id, training_id=training_id))


@bp.get("/forms/<int:form_id>/training-management/<training_id>/tests/<survey_type>/new")
@login_required
def training_test_create_view(form_id: int, training_id: str, survey_type: str):
    if survey_type not in {"pre_test", "post_test"}:
        abort(404)
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        _require_permission(db, form, "can_manage_documents")
        training = _training_service().require_training(db, form, training_id)
        return render_template("admin/trainings/test_builder.html", form=form, training=training, survey_type=survey_type)


@bp.route("/forms/<int:form_id>/training-management/<training_id>/tests/<int:survey_id>/edit", methods=["GET", "POST"])
@login_required
def training_test_edit(form_id: int, training_id: str, survey_id: int):
    if request.method == "POST":
        validate_csrf()
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        _require_permission(db, form, "can_manage_documents")
        training = _training_service().require_training(db, form, training_id)
        survey = _survey_for_form(db, form, training_id, survey_id)
        if survey.survey_type not in {"pre_test", "post_test"}:
            abort(404)
        if request.method == "POST":
            try:
                _training_service().update_test(db, form, survey, name=request.form.get("name", ""), description=request.form.get("description", ""), attempt_policy=str(request.form.get("attempt_policy") or "single_attempt"), post_requires_attendance=request.form.get("post_requires_attendance") == "on", questions=_test_questions_from_request(survey.survey_type), actor_id=g.admin_user.id)
                db.commit()
                flash("Zapisano test.", "success")
                return redirect(url_for("admin.training_management_detail", form_id=form.id, training_id=training_id) + "#knowledge-tests")
            except TrainingManagementError as exc:
                db.rollback()
                flash(str(exc), "error")
        questions = db.execute(select(TrainingSurveyQuestion).where(TrainingSurveyQuestion.survey_id == survey.id).order_by(TrainingSurveyQuestion.sort_order)).scalars().all()
        return render_template("admin/trainings/test_builder.html", form=form, training=training, survey_type=survey.survey_type, survey=survey, questions=questions)


@bp.get("/forms/<int:form_id>/training-management/<training_id>/tests/<int:survey_id>/preview")
@login_required
def training_test_preview(form_id: int, training_id: str, survey_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        training = _training_service().require_training(db, form, training_id)
        survey = _survey_for_form(db, form, training_id, survey_id)
        if survey.survey_type not in {"pre_test", "post_test"}:
            abort(404)
        questions = db.execute(select(TrainingSurveyQuestion).where(TrainingSurveyQuestion.survey_id == survey.id).order_by(TrainingSurveyQuestion.sort_order)).scalars().all()
        return render_template("admin/trainings/test_preview.html", form=form, training=training, survey=survey, questions=questions)


@bp.post("/forms/<int:form_id>/training-management/<training_id>/surveys/<int:survey_id>/status")
@login_required
def training_survey_status(form_id: int, training_id: str, survey_id: int):
    validate_csrf()
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        _require_permission(db, form, "can_manage_documents")
        survey = _survey_for_form(db, form, training_id, survey_id)
        try:
            _training_service().set_survey_status(db, form, survey, request.form.get("status", ""), actor_id=g.admin_user.id)
            db.commit()
        except TrainingManagementError as exc:
            db.rollback()
            flash(str(exc), "error")
    return redirect(url_for("admin.training_management_detail", form_id=form_id, training_id=training_id))


@bp.post("/forms/<int:form_id>/training-management/<training_id>/surveys/<int:survey_id>/send")
@login_required
def training_survey_send(form_id: int, training_id: str, survey_id: int):
    validate_csrf()
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        _require_permission(db, form, "can_send_email")
        survey = _survey_for_form(db, form, training_id, survey_id)
        if survey.status != "active":
            flash("Zaproszenia można wysłać tylko dla aktywnej ankiety.", "error")
            return redirect(url_for("admin.training_management_detail", form_id=form_id, training_id=training_id))
        dispatch = current_app.extensions["services"].mail_dispatch_service
        for invitation, submission, token in _training_service().survey_links(db, form, survey):
            link = url_for("training_public.survey", token=token, _external=True)
            result = dispatch.dispatch_formatted_notice(
                db=db, form=form, submission=submission, event_type="training_survey_invitation",
                recipient=submission.email,
                template_context={"survey_name": survey.name,
                                  "survey_description": str(survey.description),
                                  "survey_description_lines": str(survey.description).split("\n")},
                action_url=link, sent_by_id=g.admin_user.id)
            if result.log is not None:
                result.log.html_body = "[Indywidualny link ankiety zredagowany]"
                result.log.text_body = "[Indywidualny link ankiety zredagowany]"
            db.add(TrainingParticipantActionHistory(form_id=form.id, training_id=training_id, submission_training_id=invitation.submission_training_id, action="survey_invitation_sent", new_value=str(survey.id), actor_user_id=g.admin_user.id))
        db.commit()
        flash("Wysłano indywidualne zaproszenia do ankiety.", "success")
    return redirect(url_for("admin.training_management_detail", form_id=form_id, training_id=training_id))


@bp.get("/forms/<int:form_id>/training-management/<training_id>/surveys/<int:survey_id>/results")
@login_required
def training_survey_results(form_id: int, training_id: str, survey_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        survey = _survey_for_form(db, form, training_id, survey_id)
        results = _training_service().survey_results(db, survey)
        include_pii = has_permission(db, "can_view_sensitive_data", form=form)
        if survey.survey_type in {"pre_test", "post_test"}:
            results["attempts"] = _training_service().test_attempt_rows(db, survey, include_pii=include_pii)
        return render_template("admin/trainings/survey_results.html", form=form, survey=survey, results=results, include_pii=include_pii, can_export=has_permission(db, "can_export_data", form=form))


@bp.get("/forms/<int:form_id>/training-management/<training_id>/tests/<int:survey_id>/results.csv")
@login_required
def training_test_results_export(form_id: int, training_id: str, survey_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        _require_permission(db, form, "can_export_data")
        survey = _survey_for_form(db, form, training_id, survey_id)
        if survey.survey_type not in {"pre_test", "post_test"}:
            abort(404)
        include_pii = has_permission(db, "can_view_sensitive_data", form=form)
        training = _training_service().require_training(db, form, training_id)
        rows = []
        for row in _training_service().test_attempt_rows(db, survey, include_pii=include_pii):
            rows.append({"training_id": training_id, "training_name": training["name"], **row})
        fields = ["training_id", "training_name", "test_id", "test_type", "test_title", "participant_id", "submission_id", "submission_training_id"]
        if include_pii:
            fields += ["participant_name", "participant_email"]
        fields += ["attempt_number", "status", "started_at", "completed_at", "score_points", "max_points", "score_percent"]
        kind = "pre" if survey.survey_type == "pre_test" else "post"
        return _csv_download(rows, fields, f"training-{training_id}-{kind}-test-results-{date.today().isoformat()}.csv")


@bp.get("/forms/<int:form_id>/training-management/<training_id>/tests/<int:survey_id>/answers.csv")
@login_required
def training_test_answers_export(form_id: int, training_id: str, survey_id: int):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        _require_permission(db, form, "can_export_data")
        survey = _survey_for_form(db, form, training_id, survey_id)
        if survey.survey_type not in {"pre_test", "post_test"}:
            abort(404)
        include_pii = has_permission(db, "can_view_sensitive_data", form=form)
        training = _training_service().require_training(db, form, training_id)
        rows = [{"training_id": training_id, "training_name": training["name"], **row} for row in _training_service().detailed_answer_rows(db, survey, include_pii=include_pii)]
        fields = ["training_id", "training_name", "test_type", "test_id", "participant_id", "submission_id", "submission_training_id"]
        if include_pii:
            fields += ["participant_name", "participant_email"]
        fields += ["attempt_number", "question_id", "question_key", "question_text", "question_type", "answer", "is_correct", "points_awarded", "points_max", "completed_at"]
        return _csv_download(rows, fields, f"training-{training_id}-{survey.survey_type.replace('_test','')}-test-answers-{date.today().isoformat()}.csv")


@bp.get("/forms/<int:form_id>/training-management/<training_id>/tests/comparison")
@login_required
def training_tests_comparison(form_id: int, training_id: str):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        include_pii = has_permission(db, "can_view_sensitive_data", form=form)
        training = _training_service().require_training(db, form, training_id)
        comparison = _training_service().comparison(db, form, training_id, include_pii=include_pii)
        return render_template("admin/trainings/test_comparison.html", form=form, training=training, comparison=comparison, include_pii=include_pii, can_export=has_permission(db, "can_export_data", form=form))


@bp.get("/forms/<int:form_id>/training-management/<training_id>/tests/comparison.csv")
@login_required
def training_tests_comparison_export(form_id: int, training_id: str):
    with db_session_factory()() as db:
        form = ensure_form_access(db, form_id, permission="can_view_submissions")
        _require_permission(db, form, "can_export_data")
        include_pii = has_permission(db, "can_view_sensitive_data", form=form)
        training = _training_service().require_training(db, form, training_id)
        comparison = _training_service().comparison(db, form, training_id, include_pii=include_pii)
        rows = []
        for item in comparison["rows"]:
            pre, post = item["pre"], item["post"]
            row = {
                "training_id": training_id, "training_name": training["name"],
                "participant_id": item["participant_id"], "submission_id": item["submission_id"],
                "submission_training_id": item["submission_training_id"],
                "pre_completed_at": pre["completed_at"] if pre else "", "pre_score_points": pre["score_points"] if pre else "",
                "pre_max_points": pre["max_points"] if pre else "", "pre_score_percent": pre["score_percent"] if pre else "",
                "post_completed_at": post["completed_at"] if post else "", "post_score_points": post["score_points"] if post else "",
                "post_max_points": post["max_points"] if post else "", "post_score_percent": post["score_percent"] if post else "",
                "change_percentage_points": item["change_percentage_points"] if item["change_percentage_points"] is not None else "",
            }
            if include_pii:
                row.update(participant_name=item.get("participant_name", ""), participant_email=item.get("participant_email", ""))
            rows.append(row)
        fields = ["training_id", "training_name", "participant_id", "submission_id", "submission_training_id"]
        if include_pii:
            fields += ["participant_name", "participant_email"]
        fields += ["pre_completed_at", "pre_score_points", "pre_max_points", "pre_score_percent", "post_completed_at", "post_score_points", "post_max_points", "post_score_percent", "change_percentage_points"]
        return _csv_download(rows, fields, f"training-{training_id}-pre-post-comparison-{date.today().isoformat()}.csv")
