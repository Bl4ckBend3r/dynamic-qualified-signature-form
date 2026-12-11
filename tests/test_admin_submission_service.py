from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy")

from services.admin_submission_service import (
    admin_status_label,
    build_filter_fields,
    build_submission_detail_sections,
    filter_submissions,
    sort_submissions,
    submission_value,
    submission_step_label,
)
from models import FormSubmission


def _detail_rows(detail):
    return {section["title"]: section["items"] for section in detail["sections"]}


def _stored_submission(**values):
    values.setdefault("data_json", {})
    submission = FormSubmission(
        submission_id="HISTORY-1", form_slug="history", form_name="Formularz",
        process_status="FORM_SUBMITTED", **values,
    )
    for column in FormSubmission.__table__.columns:
        if column.name.startswith("osw_") and column.name not in values:
            setattr(submission, column.name, False)
    return submission


def test_admin_status_label_uses_workflow_label_before_catalog():
    form = SimpleNamespace(
        definition_json={
            "fields": [],
            "workflow": {
                "statuses": [
                    {"id": "CUSTOM_REVIEW", "label": "Weryfikacja specjalna"},
                ]
            }
        }
    )

    assert admin_status_label("CUSTOM_REVIEW", form) == "Weryfikacja specjalna"


def test_admin_status_label_falls_back_for_unknown_status():
    assert admin_status_label("ODD_HISTORY_STATUS") == "Nieznany status: ODD_HISTORY_STATUS"


def test_submission_filter_and_sort_use_flat_and_json_values():
    first = SimpleNamespace(
        submission_id="A-1",
        email="anna@example.com",
        nazwisko="Kowalska",
        process_status="FORM_SUBMITTED",
        officer_decision="",
        data_json={"city": "Lublin"},
        created_at=None,
    )
    second = SimpleNamespace(
        submission_id="B-2",
        email="jan@example.com",
        nazwisko="Nowak",
        process_status="OFFICER_REJECTED",
        officer_decision="rejected",
        data_json={"city": "Warszawa"},
        created_at=None,
    )

    filtered = filter_submissions([first, second], {"field": "city", "operator": "contains", "value": "lublin"})

    assert filtered == [first]
    assert submission_value(first, "city") == "Lublin"
    assert sort_submissions([first, second], "nazwisko", "asc") == [first, second]


def test_submission_column_filters_combine_and_sort_whitelist_is_safe():
    first = SimpleNamespace(
        submission_id="ABC-123456",
        imiona="Anna Maria",
        nazwisko="Kowalska",
        email="anna@example.com",
        telefon="500600700",
        form_slug="grant",
        workflow_stage="OFFICER_REVIEW",
        workflow_step=None,
        process_status="FORM_SUBMITTED",
        officer_decision="",
        data_json={},
        created_at=None,
    )
    second = SimpleNamespace(
        submission_id="XYZ-999999",
        imiona="Jan",
        nazwisko="Nowak",
        email="jan@example.com",
        telefon="111222333",
        form_slug="training",
        workflow_stage="FINISHED",
        workflow_step=None,
        process_status="OFFICER_ACCEPTED",
        officer_decision="accepted",
        data_json={},
        created_at=None,
    )

    result = filter_submissions(
        [first, second],
        {"submission_id": "abc", "full_name": "kowal", "email": "anna", "telefon": "600", "workflow_stage": "review"},
    )

    assert result == [first]
    assert sort_submissions([second, first], "__unsafe_field", "asc") == [second, first]
    assert sort_submissions([second, first], "full_name", "asc") == [first, second]


def test_filter_fields_hide_internal_evaluation_metadata():
    fields = [SimpleNamespace(name="wiek", label="Wiek")]
    submissions = [SimpleNamespace(data_json={"custom": "value", "_qualification": {"passed": False}})]

    result = build_filter_fields(fields, submissions)

    assert ("custom", "custom") in result
    assert all(name != "_qualification" for name, _label in result)


def test_submission_detail_sections_use_labels_and_formatted_training_snapshot():
    form = SimpleNamespace(
        definition_json={
            "fields": [
                {"type": "text", "name": "imiona", "label": "Imiona"},
                {"type": "checkbox", "name": "osw_rodo", "label": "Zgoda RODO"},
            ],
            "documents": {
                "declaration": {
                    "enabled": True,
                    "fields": [
                        {"type": "training_selection", "name": "selected_trainings", "label": "Szkolenia"}
                    ],
                }
            },
        }
    )
    submission = SimpleNamespace(
        __table__=SimpleNamespace(
            columns=[
                SimpleNamespace(name="id"),
                SimpleNamespace(name="submission_id"),
                SimpleNamespace(name="form_name"),
                SimpleNamespace(name="created_at"),
                SimpleNamespace(name="imiona"),
                SimpleNamespace(name="email"),
                SimpleNamespace(name="osw_rodo"),
                SimpleNamespace(name="selected_trainings"),
                SimpleNamespace(name="data_json"),
            ]
        ),
        id=1,
        submission_id="ABC",
        form_name="Formularz",
        created_at=None,
        imiona="Anna",
        email="anna@example.com",
        osw_rodo=True,
        selected_trainings='[{"id":"python","name":"Python","price":"1200.00","currency":"PLN","code":"PY"}]',
        data_json={"custom": "true"},
    )

    detail = build_submission_detail_sections(form, submission)

    assert detail["sections"][0]["title"] == "Dane podstawowe"
    assert {"label": "Imiona", "value": "Anna"} in detail["sections"][0]["items"]
    assert detail["trainings"][0]["price_formatted"] == "1 200,00 zł"
    assert detail["technical_items"]


def test_detail_hides_unconfigured_default_statements_and_empty_sections():
    form = SimpleNamespace(definition_json={"fields": [{"name": "imiona", "type": "text"}]})
    submission = _stored_submission(imiona="Anna")

    detail = build_submission_detail_sections(form, submission)
    sections = _detail_rows(detail)

    assert "Deklaracje i oswiadczenia" not in sections
    assert "Historyczne odpowiedzi" not in sections
    assert "Dane kontaktowe" not in sections
    assert all("osw_" not in str(item) for items in sections.values() for item in items)


def test_detail_keeps_configured_false_and_explicit_historical_false():
    form = SimpleNamespace(definition_json={"fields": [
        {"name": "osw_rodo", "type": "checkbox", "label": "Zgoda RODO",
         "options": ["Tak"]},
    ]})
    submission = _stored_submission(osw_rodo=False, data_json={"retired_answer": False})

    sections = _detail_rows(build_submission_detail_sections(form, submission))

    assert {"label": "Zgoda RODO", "value": "Nie"} in sections["Deklaracje i oswiadczenia"]
    assert {"label": "retired_answer", "value": "Nie"} in sections["Historyczne odpowiedzi"]
    assert all("osw_kryteria" != item["label"] for items in sections.values() for item in items)


def test_detail_uses_historical_definition_and_keeps_saved_answers_separate():
    current = {"fields": [{"name": "osw_finansowanie", "type": "checkbox", "label": "Nowa zgoda"}]}
    historical = {"fields": [{"name": "osw_rodo", "type": "checkbox", "label": "Dawna zgoda"}]}
    form = SimpleNamespace(definition_json=current)
    submission = _stored_submission(osw_rodo=True, osw_kryteria=True,
                                    data_json={"removed_question": "Dawna odpowiedź"})

    sections = _detail_rows(build_submission_detail_sections(form, submission, historical))

    assert {"label": "Dawna zgoda", "value": "Tak"} in sections["Deklaracje i oswiadczenia"]
    assert {"label": "removed_question", "value": "Dawna odpowiedź"} in sections["Historyczne odpowiedzi"]
    assert {"label": "osw_kryteria", "value": "Tak"} in sections["Historyczne odpowiedzi"]
    assert "Nowa zgoda" not in str(sections)


def test_detail_includes_document_fields_and_masks_sensitive_values():
    definition = {"fields": [], "documents": [{"id": "declaration", "fields": [
        {"name": "deklaracja_18_lat", "type": "radio", "label": "Pełnoletni"},
        {"name": "diagnosis", "type": "text", "label": "Diagnoza",
         "data_classification": "sensitive"},
    ]}]}
    form = SimpleNamespace(definition_json=definition)
    submission = _stored_submission(deklaracja_18_lat="Nie", data_json={"diagnosis": "tajna"})

    visible = _detail_rows(build_submission_detail_sections(form, submission))
    masked = _detail_rows(build_submission_detail_sections(form, submission, include_sensitive=False))

    assert {"label": "Pełnoletni", "value": "Nie"} in visible["Deklaracje i oswiadczenia"]
    assert {"label": "Diagnoza", "value": "tajna"} in visible["Dodatkowe dane formularza"]
    assert "tajna" not in str(masked)
    assert "Dane ukryte" in str(masked)


def test_detail_separates_system_metadata_and_masks_unknown_history_for_readonly():
    form = SimpleNamespace(definition_json={"fields": []})
    submission = _stored_submission(
        email="private@example.org", deleted_at=None, data_json={
            "process_status": "FAKE_STATUS", "access_token": "secret-token",
            "selected_trainings": "secret-training", "old_note": "private history",
        },
    )

    visible = _detail_rows(build_submission_detail_sections(form, submission))
    masked = build_submission_detail_sections(form, submission, include_sensitive=False)

    assert {"label": "Status procesu", "value": "FORM_SUBMITTED"} in visible["Status zgloszenia"]
    assert visible["Historyczne odpowiedzi"] == [{"label": "old_note", "value": "private history"},
                                                     {"label": "email", "value": "private@example.org"}]
    assert "private history" not in str(masked)
    assert "private@example.org" not in str(masked)
    assert "secret-token" not in str(visible)
    assert "secret-training" not in str(visible)


def test_archived_submission_detail_keeps_version_fields_and_sensitive_alias_masked():
    form = SimpleNamespace(definition_json={"fields": []})
    archived_definition = {"fields": [
        {"name": "first_name", "type": "text", "label": "Imię"},
        {"name": "old_choice", "type": "text", "label": "Dawny wybór"},
    ]}
    submission = _stored_submission(
        imiona="Anna", deleted_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        data_json={"old_choice": "Tak"},
    )

    visible = _detail_rows(build_submission_detail_sections(form, submission, archived_definition))
    masked = build_submission_detail_sections(form, submission, archived_definition,
                                              include_sensitive=False)

    assert {"label": "Dawny wybór", "value": "Tak"} in visible["Dodatkowe dane formularza"]
    assert "Historyczne odpowiedzi" not in visible
    assert "Anna" not in str(masked)
    assert "Dane ukryte" in str(masked)
    assert "deleted_at" not in str(visible)

def test_submission_step_label_handles_auto_rejected_step_without_status_fallback():
    submission = SimpleNamespace(
        process_status="AUTO_REJECTED",
        workflow_step="auto_rejected",
        workflow_stage="auto_rejected",
        form_version=None,
    )

    assert submission_step_label(submission) == "Odrzucony automatycznie"
