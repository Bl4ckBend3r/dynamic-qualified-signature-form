from __future__ import annotations

from copy import deepcopy
from io import BytesIO
import importlib
import json
import re
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter

from alembic.migration import MigrationContext
from alembic.operations import Operations
from flask import Blueprint, Flask
from werkzeug.datastructures import FileStorage
from sqlalchemy import Column, Integer, JSON, MetaData, String, Table, Text, create_engine, func, inspect, select
from sqlalchemy.orm import sessionmaker

from app import register_template_filters
from models import Base, Form, FormField, FormSubmission, FormVersion, MailFooter, SubmissionDecision, SubmissionFile, SubmissionTraining, SubmissionWorkflowEvent
from routes import documents as document_routes
from routes import public_forms
from routes.participant_access import resolve_participant_submission_access
from services.form_config_service import FormConfigService
from services.form_version_service import (
    FORM_VERSION_ARCHIVED,
    FORM_VERSION_DRAFT,
    FORM_VERSION_PUBLISHED,
    FormVersionError,
    FormVersionService,
    FormVersionValidationError,
)
from services.training_catalog_service import TrainingCatalogService
from test_admin_panel import admin_app


def _valid_pdf_bytes() -> bytes:
    output = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.write(output)
    return output.getvalue()


def test_legacy_signature_allowlist_change_does_not_require_new_document_signature():
    old = {"id": "declaration", "kind": "generated_pdf",
           "template_html": "<p>Document</p>", "allowed_signatures": ["mszafir"]}
    current = {**old, "allowed_signatures": ["profil_zaufany"]}

    assert not FormVersionService._document_signing_config_changed(old, current)


def _definition(field_name: str = "email", title: str = "Formularz") -> dict:
    return {
        "title": title,
        "fields": [
            {
                "name": field_name,
                "label": field_name.title(),
                "type": "email" if field_name == "email" else "text",
                "required": True,
            }
        ],
        "workflow": {"initial_step": "submission", "steps": [{"id": "submission"}]},
    }


def _database(tmp_path):
    database_url = f"sqlite:///{tmp_path / 'versions.db'}"
    engine = create_engine(database_url)
    Base.metadata.create_all(engine)
    return database_url, sessionmaker(bind=engine, expire_on_commit=False)


def _form_with_field(db, *, slug="versioned") -> Form:
    form = Form(
        slug=slug,
        name="Formularz",
        title="Formularz",
        description="",
        definition_json=_definition(),
        is_active=True,
        is_public=True,
    )
    db.add(form)
    db.flush()
    db.add(
        FormField(
            form_id=form.id,
            name="email",
            label="Email",
            type="email",
            required=True,
            options=[],
            default_value="",
            section="",
            stage="initial_submission",
            sort_order=1,
            active=True,
        )
    )
    db.flush()
    return form


def _seed_active_versioned_submission(db, service, *, status="SUBMITTED"):
    form = _form_with_field(db)
    first = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
    submission = FormSubmission(
        submission_id=f"submission-{status.lower()}", form_slug=form.slug,
        form_version_id=first.id, data_json={"email": "user@example.org", "legacy_note": "zachowaj"},
        email="user@example.org", process_status=status, workflow_step="submission",
    )
    db.add(submission)
    db.flush()
    return form, first, submission


def test_system_mail_setting_is_frozen_per_form_version(tmp_path):
    _, factory = _database(tmp_path)
    service = FormVersionService()
    with factory() as db:
        form = _form_with_field(db)
        form.definition_json = {**form.definition_json, "system_mail_disabled": True}
        published = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        draft = service.clone_to_draft(db, form, published, actor_id=None)
        assert draft.definition_json["system_mail_disabled"] is True
        updated = deepcopy(draft.definition_json)
        updated["system_mail_disabled"] = False
        service.update_definition(draft, updated)
        service.publish(db, form, draft, actor_id=None, synchronize_submissions=False)
        assert published.definition_json["system_mail_disabled"] is True
        assert draft.definition_json["system_mail_disabled"] is False


def test_form_logo_width_is_frozen_per_version(tmp_path):
    _, factory = _database(tmp_path)
    service = FormVersionService()
    with factory() as db:
        form = _form_with_field(db, slug="logo-width-versions")
        form.definition_json = {**form.definition_json, "logo_width_px": 480}
        published = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        assert published.definition_json["_form_metadata"]["logo_width_px"] == 480
        draft = service.clone_to_draft(db, form, published, actor_id=None)
        updated = deepcopy(draft.definition_json)
        updated["logo_width_px"] = 960
        service.update_definition(draft, updated)
        service.publish(db, form, draft, actor_id=None, synchronize_submissions=False)
        assert published.definition_json["logo_width_px"] == 480
        assert draft.definition_json["logo_width_px"] == 960
        assert draft.definition_json["_form_metadata"]["logo_width_px"] == 960


def test_form_description_survives_version_snapshot_and_json_export(tmp_path):
    _url, Session = _database(tmp_path)
    description = '<p class="form-description-align-center"><strong>Opis</strong></p><ol><li>Etap</li></ol>'
    with Session.begin() as db:
        form = _form_with_field(db, slug="rich-description")
        form.description = description
        version = FormVersionService().create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        assert version.definition_json["description"] == description
        exported = json.loads(json.dumps(version.definition_json))
        assert FormConfigService().normalize_form_config(exported)["description"] == description


def test_conditional_checkbox_rule_survives_clone_and_publish(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form = _form_with_field(db, slug="conditional-version")
        original = deepcopy(form.definition_json)
        original["fields"].append({"name": "choice", "type": "checkbox", "multiple": True,
                                   "options": [{"value": "inne", "label": "Inne"}], "required": False})
        original["fields"].append({"name": "detail", "type": "text", "required": False})
        form.definition_json = original
        db.add_all([
            FormField(form_id=form.id, name="choice", label="Choice", type="checkbox", required=False,
                      options=[{"value": "inne", "label": "Inne"}], sort_order=2, active=True),
            FormField(form_id=form.id, name="detail", label="Detail", type="text", required=False,
                      options=[], sort_order=3, active=True),
        ])
        db.flush()
        published = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        old_snapshot = deepcopy(published.definition_json)
        draft = service.clone_to_draft(db, form, published, actor_id=None)
        edited = deepcopy(draft.definition_json)
        detail = next(field for field in edited["fields"] if field.get("name") == "detail")
        detail["visible_if"] = {"field": "choice", "operator": "contains", "value": "inne"}
        detail["required_if"] = {"field": "choice", "operator": "contains_all", "value": ["inne"]}
        draft.definition_json = edited
        service.publish(db, form, draft, actor_id=None, synchronize_submissions=False)
        assert published.definition_json == old_snapshot
        assert next(field for field in draft.definition_json["fields"] if field.get("name") == "detail")["visible_if"] == detail["visible_if"]


@pytest.mark.parametrize("was_used", [False, True])
def test_removed_training_stays_out_after_editor_mirror_and_publication(tmp_path, was_used):
    from routes.admin.training_management import _save_training_catalog_with_draft

    _url, Session = _database(tmp_path)
    service = FormVersionService()
    catalog = [{"id": "training-old", "name": "Stare", "price": "100",
                "capacity": 10, "active": True}]
    app = Flask(__name__)
    app.extensions["services"] = SimpleNamespace(form_version_service=service)
    with app.app_context(), Session.begin() as db:
        form = _form_with_field(db, slug="catalog-publish")
        definition = deepcopy(form.definition_json)
        definition["documents"] = [{"id": "declaration", "kind": "generated_pdf",
            "template_html": "<p>Deklaracja</p>", "fields": [{
            "type": "training_selection", "name": "selected_trainings",
            "enabled": True, "currency": "PLN", "max_total_amount": "5000",
            "catalog": catalog,
        }]}]
        form.definition_json = definition
        published = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        old_published = deepcopy(published.definition_json)
        draft = service.clone_to_draft(db, form, published, actor_id=None)
        updated, actions = TrainingCatalogService().reconcile_definition(
            definition, {**deepcopy(definition), "documents": [{"id": "declaration",
                "kind": "generated_pdf", "template_html": "<p>Deklaracja</p>", "fields": [{
                **TrainingCatalogService.get_training_field(definition), "catalog": [],
            }]}]}, used_training_ids={"training-old"} if was_used else set(),
        )
        assert actions[0]["action"] == ("archived" if was_used else "deleted")
        _save_training_catalog_with_draft(db, form, updated)
        db.flush()
        assert TrainingCatalogService.get_trainings_for_field(
            TrainingCatalogService.get_training_field(draft.definition_json)) == []
        service.materialize_editor_mirror(db, form, draft)
        assert TrainingCatalogService.get_trainings_for_field(
            TrainingCatalogService.get_training_field(form)) == []
        from services.admin_form_service import validate_admin_form_config
        assert validate_admin_form_config(draft.definition_json) == []
        service.publish(db, form, draft, actor_id=None, synchronize_submissions=False)
        assert TrainingCatalogService.get_trainings_for_field(
            TrainingCatalogService.get_training_field(draft.definition_json)) == []
        assert TrainingCatalogService.get_trainings_for_field(
            TrainingCatalogService.get_training_field(form)) == []
        assert len(TrainingCatalogService.get_training_field(form)["catalog"]) == int(was_used)
        assert published.definition_json == old_published


def test_publishing_freezes_mail_footer_per_form_version(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form = _form_with_field(db)
        footer = MailFooter(form_id=form.id, name="Stopka", html_body="Stara stopka",
                            is_default=True, is_active=True)
        db.add(footer)
        db.flush()
        first = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        first_id = first.id
        draft = service.clone_to_draft(db, form, first, actor_id=None)
        footer.html_body = "Nowa stopka"
        service.publish(db, form, draft, actor_id=None)
        draft_id = draft.id
    with Session() as db:
        assert db.get(FormVersion, first_id).definition_json["mail_footer"]["html_body"] == "Stara stopka"
        assert db.get(FormVersion, draft_id).definition_json["mail_footer"]["html_body"] == "Nowa stopka"


def test_conditional_stage_visibility_survives_draft_and_publication(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form = _form_with_field(db)
        form.user_instruction_config = {"stages": [{"key": "submission", "label": "Wniosek",
                                                    "status_codes": ["SUBMITTED"], "show_only_when_current": False}]}
        first = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        first_id = first.id
        draft = service.clone_to_draft(db, form, first, actor_id=None)
        changed = deepcopy(draft.definition_json)
        changed["workflow"]["steps"][0]["show_only_when_current"] = True
        changed["user_instruction_config"]["stages"][0]["show_only_when_current"] = True
        service.update_definition(draft, changed)
        assert draft.definition_json["user_instruction_config"]["stages"][0]["show_only_when_current"] is True
        service.publish(db, form, draft, actor_id=None)
        draft_id = draft.id
    with Session() as db:
        old = db.get(FormVersion, first_id).definition_json
        published = db.get(FormVersion, draft_id).definition_json
        assert old["user_instruction_config"]["stages"][0]["show_only_when_current"] is False
        assert published["user_instruction_config"]["stages"][0]["show_only_when_current"] is True
        assert published["workflow"]["steps"][0]["show_only_when_current"] is True


def test_explicit_migration_flags_new_required_data_without_changing_historical_snapshot(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form, old, submission = _seed_active_versioned_submission(db, service)
        draft = service.clone_to_draft(db, form, old, actor_id=None)
        changed = deepcopy(draft.definition_json)
        changed["fields"].append({"name": "city", "label": "Miasto", "type": "text", "required": True})
        service.update_definition(draft, changed)
        service.publish(db, form, draft, actor_id=None)
        assert submission.form_version_id == old.id
        assert service.resolve_for_submission(db, submission).id == old.id
        assert service.submission_data_errors(submission, old.definition_json) == {}
        assert service.upgrade_submission(db, submission, draft)
        submission_id, old_id, new_id = submission.id, old.id, draft.id
    with Session() as db:
        migrated = db.get(FormSubmission, submission_id)
        assert migrated.form_version_id == new_id
        assert migrated.data_json["email"] == "user@example.org"
        assert migrated.data_json["legacy_note"] == "zachowaj"
        assert migrated.data_json["_form_version_upgrade"]["missing_fields"] == ["city"]
        assert migrated.data_json["_original_form_version_id"] == old_id
        assert [field["name"] for field in db.get(FormVersion, old_id).definition_json["fields"]] == ["email"]
        event = db.execute(select(SubmissionWorkflowEvent).where(SubmissionWorkflowEvent.submission_id == submission_id)).scalar_one()
        assert event.source == "form_version_upgrade"
        assert event.side_effects["old_version_id"] == old_id
        assert event.side_effects["new_version_id"] == new_id
        assert "user@example.org" not in str(event.side_effects)
        assert "city" in service.refresh_submission_completion(db, migrated)["errors"]
        with pytest.raises(FormVersionError):
            service.require_submission_data_complete(db, migrated)
        data = dict(migrated.data_json)
        data["city"] = "Zielona Góra"
        migrated.data_json = data
        assert service.refresh_submission_completion(db, migrated)["complete"]


def test_upgrade_completion_form_contains_missing_field_and_its_condition_only():
    service = FormVersionService()
    definition = _definition()
    definition["fields"].extend([
        {"name": "region", "label": "Region", "type": "text"},
        {"name": "city", "label": "Miasto", "type": "text", "required": True,
         "visible_if": {"field": "region", "equals": "Południe"}},
    ])
    submission = FormSubmission(workflow_step="submission", data_json={"email": "user@example.org"})

    fields = service.missing_fields_form_definition(submission, definition, ["city"])["fields"]

    assert [field["name"] for field in fields] == ["region", "city"]


def test_upgrade_training_completeness_uses_current_catalog_and_active_rows(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    versioned = _definition()
    versioned["documents"] = [{"id": "declaration", "fields": [{
        "type": "training_selection", "name": "selected_trainings", "enabled": True,
        "catalog": [{"id": "old", "name": "Stare", "price": "100", "active": True}],
    }]}]
    with Session.begin() as db:
        form = _form_with_field(db)
        form.definition_json = deepcopy(versioned)
        version = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        current = deepcopy(versioned)
        current["documents"][0]["fields"][0]["catalog"].append(
            {"id": "new", "name": "Nowe", "price": "100", "active": True})
        form.definition_json = current
        submission = FormSubmission(
            submission_id="current-catalog", form_slug=form.slug, form_version_id=version.id,
            process_status="TRAINING_SELECTION_OPEN", workflow_step="submission",
            data_json={"email": "user@example.org", "_form_version_upgrade": {
                "old_version_id": version.id, "new_version_id": version.id,
                "missing_fields": [], "invalid_training_ids": ["new"], "missing_documents": [],
            }},
        )
        db.add(submission)
        db.flush()
        for key, status, locked in (("new", "selected", False), ("old", "cancelled", False),
                                    ("removed", "removed", False), ("signed", "agreement_signed_by_office", True)):
            db.add(SubmissionTraining(
                submission_id=submission.id, training_id=key, training_name_snapshot=key,
                training_price_snapshot="100", status=status, is_locked=locked))
        db.flush()

        assert service.refresh_submission_completion(db, submission)["invalid_training_ids"] == []
        assert submission.data_json["_form_version_upgrade"]["invalid_training_ids"] == []
        form.definition_json = deepcopy(versioned)
        assert service.refresh_submission_completion(db, submission)["invalid_training_ids"] == ["new"]


@pytest.mark.parametrize("current_step", ["paper", "review"])
def test_new_required_document_reconciles_current_or_completed_step(tmp_path, current_step):
    # Given: a versioned submission with an existing document step. The new
    # version adds a required, unsigned participant attachment to that step.
    _url, Session = _database(tmp_path)
    workflow = {"flow_mode": "explicit", "schema_version": 2, "initial_step": "paper", "steps": [
        {"id": "paper", "stage_type": "document", "type": "document", "document_lifecycle": "composite",
         "document_id": "declaration", "status": "DECLARATION_WAITING_FOR_SIGNATURE", "next": "review"},
        {"id": "review", "stage_type": "decision", "type": "manual_decision", "status": "WAITING_FOR_OFFICER_DECISION"}]}
    old_definition = {"title": "Test", "fields": [], "workflow": workflow,
        "documents": [{"id": "declaration", "label": "Deklaracja", "kind": "uploaded_file",
            "required": True, "signature_required": True}]}
    new_definition = deepcopy(old_definition)
    new_definition["documents"].append({"id": "employment_certificate", "label": "Zaświadczenie",
        "kind": "uploaded_file", "required": True, "signature_required": False, "workflow_step": "paper"})
    service = FormVersionService()
    with Session.begin() as db:
        form = Form(slug="new-doc-version", name="Test", title="Test", definition_json=old_definition)
        db.add(form)
        db.flush()
        old = FormVersion(form_id=form.id, version_major=1, version_minor=0, version_label="1.0",
            status=FORM_VERSION_ARCHIVED, definition_json=old_definition)
        new = FormVersion(form_id=form.id, version_major=1, version_minor=1, version_label="1.1",
            status=FORM_VERSION_PUBLISHED, definition_json=new_definition)
        db.add_all([old, new])
        db.flush()
        submission = FormSubmission(submission_id=f"version-{current_step}", form_slug=form.slug,
            form_version_id=old.id, data_json={}, process_status="WAITING_FOR_OFFICER_DECISION",
            workflow_step=current_step, workflow_stage=current_step,
            document_states={"workflow_documents": {"paper": {"completed": True, "document_id": "declaration"}}})
        db.add(submission)
        db.flush()
        if current_step == "review":
            db.add(SubmissionWorkflowEvent(submission_id=submission.id, public_submission_id=submission.submission_id,
                form_slug=form.slug, previous_step="paper", new_step="review", source="test"))
        assert service.upgrade_submission(db, submission, new)
        marker = submission.data_json["_form_version_upgrade"]
        # The new required document reopens its own step, also when the case had passed it.
        assert submission.workflow_step == submission.workflow_stage == "paper"
        assert submission.process_status == "DECLARATION_WAITING_FOR_SIGNATURE"
        assert marker["previous_step"] == current_step
        assert [item["document_id"] for item in marker["changed_documents"]] == ["employment_certificate"]


@pytest.mark.parametrize("remove_old", [False, True])
@pytest.mark.parametrize("stage_type", ["documents", "document"])
def test_participant_document_version_reconcile_preserves_signed_history(tmp_path, remove_old, stage_type):
    # Given: an active submission already passed a participant stage with a
    # signed custom document; a new version adds or removes a requirement.
    _url, Session = _database(tmp_path)
    workflow = {"flow_mode": "explicit", "schema_version": 2, "initial_step": "paper", "steps": [
        {"id": "paper", "stage_type": stage_type, "type": "document",
         "document_lifecycle": "group",
         "status": "WAITING_FOR_USER_ACTION", "next": "review"},
        {"id": "review", "stage_type": "decision", "type": "manual_decision",
         "status": "WAITING_FOR_OFFICER_DECISION"}]}
    signed_document = {"id": "old_statement", "label": "Stare oświadczenie", "kind": "uploaded_file",
        "workflow_step": "paper", "required": True, "signature_required": True}
    old_definition = {"title": "Test", "fields": [], "workflow": workflow,
        "documents": [signed_document]}
    new_definition = deepcopy(old_definition)
    if remove_old:
        new_definition["documents"] = []
    else:
        new_definition["documents"].append({"id": "new_statement", "label": "Nowe oświadczenie",
            "kind": "uploaded_file", "workflow_step": "paper", "required": True,
            "signature_required": True})
    with Session.begin() as db:
        form = Form(slug=f"reconcile-{'removed' if remove_old else 'added'}", name="Test",
            title="Test", definition_json=old_definition)
        db.add(form); db.flush()
        old = FormVersion(form_id=form.id, version_major=1, version_minor=0, version_label="1.0",
            status=FORM_VERSION_ARCHIVED, definition_json=old_definition)
        latest = FormVersion(form_id=form.id, version_major=1, version_minor=1, version_label="1.1",
            status=FORM_VERSION_PUBLISHED, definition_json=new_definition)
        db.add_all([old, latest]); db.flush()
        submission = FormSubmission(submission_id="versioned-doc", form_slug=form.slug,
            form_version_id=old.id, data_json={"participant_note": "zachowaj"},
            process_status="WAITING_FOR_OFFICER_DECISION", workflow_step="review", workflow_stage="review",
            document_states={"workflow_documents": {"paper": {"completed": True,
                "documents": {"old_statement": {"completed": True, "uploaded_filename": "old.pdf"}}}}})
        db.add(submission); db.flush()
        historical = SubmissionFile(submission_id=submission.id, public_submission_id=submission.submission_id,
            form_slug=form.slug, document_id="old_statement", document_type="signed_old_statement",
            filename="old.pdf", storage_path="output/old.pdf", workflow_step_at_upload="paper",
            signed=True, status="signed")
        db.add(historical)
        db.add(SubmissionWorkflowEvent(submission_id=submission.id,
            public_submission_id=submission.submission_id, form_slug=form.slug,
            previous_step="paper", new_step="review", source="test"))
        db.flush()
        # When: the shared FormVersion reconcile upgrades the submission.
        assert FormVersionService().upgrade_submission(db, submission, latest)
        # Expected: only a new required document rewinds the active workflow;
        # the historical signed file and answers are preserved in both cases.
        assert submission.workflow_step == ("review" if remove_old else "paper")
        assert submission.process_status == (
            "WAITING_FOR_OFFICER_DECISION" if remove_old else "WAITING_FOR_USER_ACTION")
        assert submission.data_json["participant_note"] == "zachowaj"
        assert historical.status == "signed" and historical.signed
        paper = submission.document_states["workflow_documents"]["paper"]
        assert bool(paper.get("completed")) is remove_old
        assert paper["documents"]["old_statement"]["uploaded_filename"] == "old.pdf"


def test_upgrade_keeps_unmapped_active_case_on_its_version_and_updates_final_one(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form, old, active = _seed_active_versioned_submission(db, service)
        final = FormSubmission(
            submission_id="finished", form_slug=form.slug, form_version_id=old.id,
            data_json={"email": "final@example.org"}, process_status="COMPLETED", workflow_step="submission",
        )
        db.add(final)
        draft = service.clone_to_draft(db, form, old, actor_id=None)
        changed = deepcopy(draft.definition_json)
        changed["workflow"] = {"initial_step": "review", "steps": [{"id": "review"}]}
        changed["fields"][0]["availability"] = [{"step": "review", "visible": True,
            "editable": True, "required": True}]
        service.update_definition(draft, changed)
        old.status = FORM_VERSION_ARCHIVED
        db.flush()
        draft.status = FORM_VERSION_PUBLISHED
        service.upgrade_submission(db, active, draft)
        service.upgrade_submission(db, final, draft)
        # docs/agent/WORKFLOW.md: a removed step needs an explicit workflow.step_migration.
        assert active.form_version_id == old.id
        assert active.workflow_step == "submission"
        assert active.data_json["_form_version_reconciliation"]
        assert service.resolve_for_submission(db, active).id == old.id
        assert final.form_version_id == draft.id
        assert service.upgrade_submission(db, active, draft, target_step="review")
        assert active.form_version_id == draft.id and active.workflow_step == "review"


def test_publish_preserves_signed_file_and_supersedes_unsigned_when_template_changes(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form, old, submission = _seed_active_versioned_submission(db, service)
        for document_type, signed in (("declaration", False), ("signed_declaration", True)):
            db.add(SubmissionFile(
                submission_id=submission.id, public_submission_id=submission.submission_id,
                form_slug=form.slug, document_id=document_type, document_type=document_type,
                filename=f"{document_type}.pdf", storage_path=f"test/{document_type}.pdf",
                signed=signed, status="uploaded",
            ))
        draft = service.clone_to_draft(db, form, old, actor_id=None)
        changed = deepcopy(draft.definition_json)
        changed["workflow"]["declaration_template_html"] = "<p>New</p>"
        draft.definition_json = changed
        old.status = FORM_VERSION_ARCHIVED
        db.flush()
        draft.status = FORM_VERSION_PUBLISHED
        service.upgrade_submission(db, submission, draft)
        files = db.execute(select(SubmissionFile).where(SubmissionFile.submission_id == submission.id)).scalars().all()
        assert {item.document_type: item.status for item in files} == {
            "declaration": "uploaded", "signed_declaration": "uploaded",
        }


def test_reconcile_keeps_removed_values_but_flags_new_option_and_required_field(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form, old, submission = _seed_active_versioned_submission(db, service)
        data = dict(submission.data_json)
        data.update({"choice": "A", "removed": "historical"})
        submission.data_json = data
        draft = service.clone_to_draft(db, form, old, actor_id=None)
        changed = deepcopy(draft.definition_json)
        changed["fields"].extend([
            {"name": "choice", "label": "Wybór", "type": "select", "options": ["B", "C"], "required": True},
            {"name": "telephone", "label": "Telefon", "type": "tel", "required": True, "default": "123456789"},
        ])
        draft.definition_json = changed
        old.status = FORM_VERSION_ARCHIVED
        db.flush()
        draft.status = FORM_VERSION_PUBLISHED
        service.upgrade_submission(db, submission, draft)
        marker = submission.data_json["_form_version_upgrade"]
        assert marker["missing_fields"] == ["choice", "telephone"]
        assert set(service.refresh_submission_completion(db, submission)["errors"]) == {"choice", "telephone"}
        assert submission.data_json["choice"] == "A"
        assert submission.data_json["removed"] == "historical"
        assert "telephone" not in submission.data_json
        assert "removed" not in [field.get("name") for field in service.completion_form_definition(submission, changed)["fields"]]


def test_explicit_migration_moves_final_submission_without_changing_its_state(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form, old, active = _seed_active_versioned_submission(db, service)
        final = FormSubmission(
            submission_id="final-submission", form_slug=form.slug, form_version_id=old.id,
            data_json={"email": "final@example.org"}, process_status="COMPLETED", workflow_step="submission",
        )
        db.add(final)
        draft = service.clone_to_draft(db, form, old, actor_id=None)
        service.publish(db, form, draft, actor_id=None)
        assert active.form_version_id == old.id
        assert final.form_version_id == old.id
        assert service.upgrade_active_submissions(db, form, draft, actor_id=None) == 2
        assert active.form_version_id == draft.id
        assert final.form_version_id == draft.id
        assert final.process_status == "COMPLETED"
        assert final.workflow_step == "submission"


def test_explicit_migration_syncs_corrections_and_final_cases_without_changing_history(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form, old, pending = _seed_active_versioned_submission(db, service)
        pending.process_status = "RETURNED_FOR_CORRECTION"
        pending.workflow_step = "returned_for_correction"
        pending.workflow_stage = "returned_for_correction"
        pending.data_json = {**pending.data_json, "_correction_history": [{"reason": "Popraw dane", "previous_step": "submission"}]}
        waiting = FormSubmission(submission_id="waiting-correction", form_slug=form.slug,
            form_version_id=old.id, process_status="WAITING_FOR_CORRECTION", workflow_step="old-step",
            data_json={"email": "waiting@example.org"})
        completed = FormSubmission(submission_id="completed-case", form_slug=form.slug,
            form_version_id=old.id, process_status="COMPLETED", workflow_step="old-step",
            data_json={"email": "done@example.org"})
        other = _form_with_field(db, slug="another-form")
        other_version = service.create_initial_version(db, other, actor_id=None, status=FORM_VERSION_PUBLISHED)
        unrelated = FormSubmission(submission_id="unrelated-case", form_slug=other.slug,
            form_version_id=other_version.id, process_status="COMPLETED")
        db.add_all([waiting, completed, unrelated])
        db.flush()
        file = SubmissionFile(submission_id=pending.id, public_submission_id=pending.submission_id,
            form_slug=form.slug, document_type="signed_declaration", document_id="declaration",
            filename="signed.pdf", storage_path="signed.pdf", signed=True, status="signed")
        decision = SubmissionDecision(submission_id=pending.id, public_submission_id=pending.submission_id,
            form_slug=form.slug, decision="return", workflow_step="submission")
        db.add_all([file, decision])
        draft = service.clone_to_draft(db, form, old, actor_id=None)
        changed = deepcopy(draft.definition_json)
        changed["workflow"] = {"initial_step": "review", "steps": [{"id": "review", "status": "WAITING_FOR_OFFICER_DECISION"}],
            "step_migration": {"returned_for_correction": "review", "old-step": "review"}}
        changed["fields"][0]["availability"] = [{"step": "review", "visible": True,
            "editable": True, "required": True}]
        service.update_definition(draft, changed)
        from services.admin_form_service import validate_admin_form_config
        assert not (validation_errors := validate_admin_form_config(changed)), validation_errors
        service.publish(db, form, draft, actor_id=None)
        assert [db.get(FormSubmission, pk).form_version_id for pk in [pending.id, waiting.id, completed.id]] == [old.id] * 3
        assert service.upgrade_active_submissions(db, form, draft, actor_id=None) == 3
        ids = [pending.id, waiting.id, completed.id]
        event_count = db.execute(select(SubmissionWorkflowEvent).where(
            SubmissionWorkflowEvent.source == "form_version_upgrade")).scalars().all()
        assert len(event_count) == 3
        assert service.upgrade_active_submissions(db, form, draft, actor_id=None) == 0
    with Session() as db:
        rows = [db.get(FormSubmission, pk) for pk in ids]
        assert [row.form_version_id for row in rows] == [draft.id] * 3
        assert [row.process_status for row in rows] == ["RETURNED_FOR_CORRECTION", "WAITING_FOR_CORRECTION", "COMPLETED"]
        assert [row.workflow_step for row in rows] == ["review", "review", "old-step"]
        assert rows[0].data_json["_correction_history"][0]["reason"] == "Popraw dane"
        assert db.get(SubmissionFile, file.id).status == "signed"
        assert db.get(SubmissionDecision, decision.id).decision == "return"
        assert db.get(FormSubmission, unrelated.id).form_version_id == other_version.id


def test_deferred_publication_synchronizes_multiple_short_batches(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form = _form_with_field(db)
        old = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        old_id = old.id
        db.add_all(FormSubmission(submission_id=f"batch-{index}", form_slug=form.slug,
            form_version_id=old_id, data_json={"email": f"{index}@example.org"}, workflow_step="submission",
            process_status="COMPLETED" if index % 2 else "RETURNED_FOR_CORRECTION")
            for index in range(205))
        draft = service.clone_to_draft(db, form, old, actor_id=None)
        service.publish(db, form, draft, actor_id=None, synchronize_submissions=False)
        form_id, version_id = form.id, draft.id
    with Session() as db:
        assert db.scalar(select(func.count(FormSubmission.id)).where(
            FormSubmission.form_version_id == old_id)) == 205
    assert service.synchronize_published_submissions(Session, form_id, version_id, actor_id=None) == 205
    assert service.synchronize_published_submissions(Session, form_id, version_id, actor_id=None) == 0
    with Session() as db:
        assert db.scalar(select(func.count(FormSubmission.id)).where(
            FormSubmission.form_version_id == version_id)) == 205
        assert db.scalar(select(func.count(SubmissionWorkflowEvent.id)).where(
            SubmissionWorkflowEvent.source == "form_version_upgrade")) == 205


def test_sync_handles_missing_version_legacy_state_and_invalid_foreign_version(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form = _form_with_field(db)
        old = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        draft = service.clone_to_draft(db, form, old, actor_id=None)
        service.publish(db, form, draft, actor_id=None, synchronize_submissions=False)
        other = _form_with_field(db, slug="unrelated-form")
        unrelated = service.create_initial_version(db, other, actor_id=None, status=FORM_VERSION_PUBLISHED)
        db.add_all([
            FormSubmission(submission_id="missing-version", form_slug=form.slug, form_version_id=None, workflow_step="submission",
                data_json={"email": "a@example.org"}, document_states={"legacy_declaration": {"signed": True}}),
            FormSubmission(submission_id="archived-version", form_slug=form.slug, form_version_id=old.id, workflow_step="submission",
                data_json={"email": "b@example.org"}, document_states={"legacy_declaration": {"signed": True}}),
            FormSubmission(submission_id="foreign-version", form_slug=form.slug, form_version_id=unrelated.id,
                data_json={"email": "c@example.org"}),
        ])
        db.flush()
        form_id, version_id, old_id, foreign_id = form.id, draft.id, old.id, unrelated.id
    assert service.synchronize_published_submissions(Session, form_id, version_id, actor_id=None) == 2
    assert service.synchronize_published_submissions(Session, form_id, version_id, actor_id=None) == 0
    with Session() as db:
        rows = {item.submission_id: item for item in db.execute(select(FormSubmission).where(
            FormSubmission.form_slug == "versioned")).scalars()}
        assert rows["missing-version"].form_version_id == version_id
        assert rows["archived-version"].form_version_id == version_id
        assert rows["archived-version"].data_json["_original_form_version_id"] == old_id
        assert rows["archived-version"].document_states["legacy_declaration"] == {"signed": True}
        assert rows["foreign-version"].form_version_id == foreign_id


def test_correction_uses_bound_published_qualification_while_draft_changes(tmp_path):
    from services.qualification_condition_service import QualificationConditionService
    from services.submission_correction_service import SubmissionCorrectionService

    _url, Session = _database(tmp_path)
    versions = FormVersionService()
    with Session.begin() as db:
        form = _form_with_field(db, slug="versioned-qualification")
        published_definition = deepcopy(form.definition_json)
        published_definition["qualification_conditions"] = {"enabled": True, "conditions": [{
            "id": "email-rule", "field_name": "email", "operator": "equals",
            "expected_value": "accepted@example.org", "failure_action": "auto_reject", "is_active": True,
        }]}
        form.definition_json = published_definition
        published = versions.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        draft = versions.clone_to_draft(db, form, published, actor_id=None)
        draft_definition = deepcopy(draft.definition_json)
        draft_definition["qualification_conditions"]["conditions"][0]["expected_value"] = "draft@example.org"
        draft.definition_json = draft_definition
        submission = FormSubmission(
            submission_id="versioned-correction", form_slug=form.slug, form_version_id=published.id,
            process_status="AUTO_REJECTED", workflow_step="auto_rejected",
            data_json={"email": "draft@example.org"}, email="draft@example.org",
        )
        db.add(submission)
        db.flush()
        bound_definition = versions.resolve_for_submission(db, submission).definition_json
        assert QualificationConditionService().evaluate(
            bound_definition["qualification_conditions"], {"email": "draft@example.org"}, bound_definition["fields"],
        )["passed"] is False
        SubmissionCorrectionService().return_for_correction(
            db, submission, form_config=bound_definition, reason="Popraw adres", message_to_user="",
            clear_submission=False, actor=SimpleNamespace(id=None, email="admin@example.org", role="admin"),
        )
        assert submission.form_version_id == published.id
        assert published.definition_json["qualification_conditions"]["conditions"][0]["expected_value"] == "accepted@example.org"
        assert draft.definition_json["qualification_conditions"]["conditions"][0]["expected_value"] == "draft@example.org"


def test_document_name_stays_with_historical_form_version(tmp_path, monkeypatch):
    database_url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form = _form_with_field(db, slug="named-statement")
        original = deepcopy(form.definition_json)
        original["workflow"] = {"flow_mode": "explicit", "schema_version": 2,
            "initial_step": "submission", "steps": [
                {"id": "submission", "stage_type": "user_action", "type": "form_submit",
                 "admin_label": "Zgłoszenie", "user_label": "Zgłoszenie",
                 "status": "FORM_SUBMITTED", "next": "paper"},
                {"id": "paper", "stage_type": "documents", "type": "document",
                 "admin_label": "Oświadczenia", "user_label": "Oświadczenia",
                 "document_lifecycle": "group", "status": "WAITING_FOR_USER_ACTION", "next": "done"},
                {"id": "done", "stage_type": "final", "type": "end", "final": True,
                 "admin_label": "Koniec", "user_label": "Koniec",
                 "status": "COMPLETED"}]}
        original["documents"] = [{"id": "statement", "label": "Oświadczenia",
            "participant_label": "Oświadczenie uczestnika", "kind": "uploaded_file",
            "workflow_step": "paper", "required": True, "signature_required": False}]
        form.definition_json = original
        first = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        historical = FormSubmission(submission_id="finished-statement", form_slug=form.slug,
            form_version_id=first.id, process_status="COMPLETED", workflow_step="done")
        db.add(historical)
        draft = service.clone_to_draft(db, form, first, actor_id=None)
        changed = deepcopy(draft.definition_json)
        changed["documents"][0]["participant_label"] = "Oświadczenie o spełnianiu kryteriów udziału"
        from services.admin_form_service import validate_admin_form_config
        assert not (errors := validate_admin_form_config(changed)), errors
        service.update_definition(draft, changed)
        service.publish(db, form, draft, actor_id=None)
        old_id, new_id = first.id, draft.id

    app = Flask(__name__)
    app.config.update(DATABASE_URL=database_url)
    app.extensions["services"] = SimpleNamespace(
        form_version_service=service, form_config_service=FormConfigService())
    monkeypatch.setattr(document_routes, "create_session_factory", lambda _url: Session)
    with app.app_context():
        old_config = document_routes.get_form_config("named-statement", "finished-statement")
        new_config = document_routes.get_form_config("named-statement")
    with Session() as db:
        assert db.execute(select(FormSubmission).where(
            FormSubmission.submission_id == "finished-statement")).scalar_one().form_version_id == old_id
        assert db.get(FormVersion, old_id).definition_json["documents"][0]["participant_label"] == "Oświadczenie uczestnika"
        assert db.get(FormVersion, new_id).definition_json["documents"][0]["id"] == "statement"
    assert old_config["documents"][0]["participant_label"] == "Oświadczenie uczestnika"
    assert new_config["documents"][0]["participant_label"] == "Oświadczenie o spełnianiu kryteriów udziału"
    legacy = FormConfigService().normalize_form_config({"process": {"documents": [
        {"id": "statement", "label": "Oświadczenia"}]}})
    assert legacy["documents"][0]["label"] == "Oświadczenia"
    assert not legacy["documents"][0].get("participant_label")
    cleared = FormConfigService().normalize_form_config({
        "process": {"documents": [{"id": "statement", "label": "Oświadczenia",
            "participant_label": "Stara nazwa"}]},
        "documents": [{"id": "statement", "participant_label": ""}],
    })
    assert cleared["documents"][0]["participant_label"] == ""


def test_participant_access_preserves_bound_version(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form, old, submission = _seed_active_versioned_submission(db, service)
        submission.access_token = "secret"
        draft = service.clone_to_draft(db, form, old, actor_id=None)
        old.status = FORM_VERSION_ARCHIVED
        db.flush()
        draft.status = FORM_VERSION_PUBLISHED
        newer_id = draft.id

    class SubmissionServiceStub:
        def get_submission_context(self, submission_id, **_kwargs):
            with Session() as db:
                row = db.execute(select(FormSubmission).where(FormSubmission.submission_id == submission_id)).scalar_one()
                return {"submission_id": row.submission_id, "form_slug": row.form_slug, "row": {
                    "submission_id": row.submission_id, "form_slug": row.form_slug,
                    "access_token": row.access_token, "data_json": row.data_json,
                }}

    app = Flask(__name__)
    app.config.update(DATABASE_URL="sqlite:///test", SECRET_KEY="secret")
    app.extensions["services"] = SimpleNamespace(
        submission_service=SubmissionServiceStub(),
        submission_repository=SimpleNamespace(session_factory=Session),
        form_version_service=service, form_config_service=None, storage=None,
        access_token_service=SimpleNamespace(verify_required_token=lambda row, token: row["access_token"] == token),
    )
    with app.test_request_context("/test?token=secret"):
        access = resolve_participant_submission_access("submission-submitted", slug="versioned")
        assert access is not None
        assert "_form_version_upgrade" not in access.submission["row"]["data_json"]
    with Session() as db:
        row = db.execute(select(FormSubmission).where(FormSubmission.submission_id == "submission-submitted")).scalar_one()
        assert row.form_version_id == old.id


def test_required_field_at_future_step_does_not_block_current_step(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form, old, submission = _seed_active_versioned_submission(db, service)
        draft = service.clone_to_draft(db, form, old, actor_id=None)
        changed = deepcopy(draft.definition_json)
        changed["workflow"]["steps"].append({"id": "later"})
        changed["fields"].append({
            "name": "later_answer", "label": "Późniejsza odpowiedź", "type": "text", "required": True,
            "availability": [{"step": "later", "visible": True, "editable": True, "required": True}],
        })
        draft.definition_json = changed
        old.status = FORM_VERSION_ARCHIVED
        db.flush()
        draft.status = FORM_VERSION_PUBLISHED
        service.upgrade_submission(db, submission, draft)
        assert "later_answer" not in submission.data_json["_form_version_upgrade"]["missing_fields"]
        assert "later_answer" in service.submission_data_errors(submission, changed, step="later")


@pytest.mark.parametrize("earlier_value, expected_error", [("complete", None), ("", "earlier")])
def test_declaration_validates_resolved_stage_and_saved_data(tmp_path, earlier_value, expected_error):
    from services.documents.declaration_flow_service import DeclarationFlowService

    _url, Session = _database(tmp_path)
    definition = {
        "title": "Test deklaracji",
        "fields": [
            {"name": "earlier", "label": "Dane wcześniejsze", "type": "text", "required": True,
             "availability": [{"step": "start", "visible": True, "editable": True, "required": True}]},
            {"name": "current", "label": "Dane deklaracji", "type": "text", "required": True,
             "availability": [{"step": "declaration", "visible": True, "editable": True, "required": True}]},
            {"name": "future", "label": "Dane późniejsze", "type": "text", "required": True,
             "availability": [{"step": "future", "visible": True, "editable": True, "required": True}]},
        ],
        "workflow": {"initial_step": "start", "steps": [
            {"id": "start"}, {"id": "declaration"}, {"id": "future"},
        ]},
    }
    with Session.begin() as db:
        form = Form(slug="declaration-stage", name="Test", title="Test", definition_json=definition)
        db.add(form)
        db.flush()
        version = FormVersion(form_id=form.id, version_major=1, version_minor=0,
                              version_label="1.0", status=FORM_VERSION_PUBLISHED,
                              definition_json=definition)
        db.add(version)
        db.flush()
        record = FormSubmission(submission_id="stage-submission", form_slug=form.slug,
                                form_version_id=version.id, workflow_step="OLD_ACCEPTED",
                                workflow_stage="declaration", data_json={"earlier": earlier_value})
        db.add(record)
        due_names = {field["name"] for field in FormVersionService()
                     .completion_form_definition(record, definition)["fields"] if field.get("name")}
        assert due_names == {"earlier", "current"}
        newer_definition = deepcopy(definition)
        newer_definition["fields"].append({
            "name": "new_required", "label": "Nowe wymaganie", "type": "text", "required": True,
            "availability": [{"step": "declaration", "visible": True, "editable": True, "required": True}],
        })
        version.status = FORM_VERSION_ARCHIVED
        newer = FormVersion(form_id=form.id, version_major=1, version_minor=1,
                            version_label="1.1", status=FORM_VERSION_PUBLISHED,
                            definition_json=newer_definition)
        db.add(newer)
        form.definition_json = newer_definition
        db.flush()
        assert FormVersionService().resolve_for_submission(db, record).id == version.id

    row = {"form_slug": "declaration-stage", "workflow_step": "OLD_ACCEPTED",
           "workflow_stage": "declaration", "data_json": {"earlier": earlier_value}}
    generated = []
    document_service = SimpleNamespace(generate_document=lambda *args, **kwargs:
                                       generated.append((args, kwargs)) or {"filename": "deklaracja.pdf"})
    result = DeclarationFlowService().handle_declaration_post(
        submission_id="stage-submission", submission={"row": row}, form_config=definition,
        declaration_config={"id": "declaration", "enabled": True, "fields": []},
        form_data={"current": "complete"},
        rules_service=SimpleNamespace(apply_rules=lambda *_args: {}),
        submission_repository=SimpleNamespace(session_factory=Session, update=lambda *_args: True),
        document_service=document_service,
        refresh_submission=lambda _id: {"row": dict(row)},
    )
    assert set(result.errors) == ({expected_error} if expected_error else set())
    assert result.success is (expected_error is None)
    assert bool(generated) is (expected_error is None)
    if result.success:
        assert result.generated["filename"] == "deklaracja.pdf"


def test_declaration_due_validation_keeps_conditions_consent_and_attachment(tmp_path):
    _url, Session = _database(tmp_path)
    definition = {"workflow": {"initial_step": "start", "steps": [
        {"id": "start"}, {"id": "declaration"}, {"id": "future"},
    ]}, "fields": [
        {"name": "choice", "label": "Wybór", "type": "text", "required": True,
         "availability": [{"step": "start", "visible": True, "editable": True, "required": True}]},
        {"name": "details", "label": "Szczegóły", "type": "text", "required_if":
         {"field": "choice", "operator": "equals", "value": "yes"},
         "availability": [{"step": "declaration", "visible": True, "editable": True, "required": False}]},
        {"name": "consent", "label": "Zgoda", "type": "checkbox", "required": True,
         "availability": [{"step": "declaration", "visible": True, "editable": True, "required": True}]},
        {"name": "proof", "label": "Załącznik", "type": "file", "required_if":
         {"field": "choice", "operator": "equals", "value": "yes"},
         "availability": [{"step": "declaration", "visible": True, "editable": True, "required": False}]},
        {"name": "conditional_hidden", "label": "Ukryte", "type": "text", "required": True,
         "visible_if": {"field": "choice", "operator": "equals", "value": "no"},
         "availability": [{"step": "declaration", "visible": True, "editable": True, "required": True}]},
        {"name": "later", "label": "Późniejsze", "type": "text", "required": True,
         "availability": [{"step": "future", "visible": True, "editable": True, "required": True}]},
    ]}
    with Session.begin() as db:
        submission = FormSubmission(submission_id="conditional-declaration", form_slug="test",
                                    workflow_step="declaration", data_json={"choice": "yes"})
        db.add(submission)
        db.flush()
        service = FormVersionService()
        assert set(service.submission_data_errors(submission, definition, step="declaration", db=db)) == {
            "details", "consent", "proof",
        }
        assert "Załącznik" in service.submission_data_errors(
            submission, definition, step="declaration", db=db,
        )["proof"]
        db.add(SubmissionFile(submission_id=submission.id, public_submission_id=submission.submission_id,
                              form_slug=submission.form_slug, filename="proof.pdf", storage_path="test/proof.pdf",
                              field_key="proof", status="active"))
        db.flush()
        assert service.submission_data_errors(submission, definition, step="declaration", db=db,
                                              values={"choice": "yes", "details": "complete", "consent": "Tak"}) == {}


def test_declaration_without_matching_published_version_does_not_generate(tmp_path):
    from services.documents.declaration_flow_service import DeclarationFlowService

    _url, Session = _database(tmp_path)
    definition = {"fields": [], "workflow": {"initial_step": "declaration", "steps": [{"id": "declaration"}]}}
    with Session.begin() as db:
        db.add(Form(slug="missing-version", name="Test", title="Test", definition_json=definition))
        db.add(FormSubmission(submission_id="missing-version-submission", form_slug="missing-version",
                              workflow_step="declaration", data_json={}))
    generated = []
    result = DeclarationFlowService().handle_declaration_post(
        submission_id="missing-version-submission",
        submission={"row": {"form_slug": "missing-version", "workflow_step": "declaration", "data_json": {}}},
        form_config=definition, declaration_config={"id": "declaration", "fields": []},
        form_data={}, rules_service=SimpleNamespace(apply_rules=lambda *_args: {}),
        submission_repository=SimpleNamespace(session_factory=Session, update=lambda *_args: True),
        document_service=SimpleNamespace(generate_document=lambda *_args, **_kwargs: generated.append(True)),
        refresh_submission=lambda _id: None,
    )
    assert result.success is False
    assert result.error_code == "version_mismatch"
    assert generated == []


def test_required_single_checkbox_reads_legacy_boolean_column():
    service = FormVersionService()
    definition = {"workflow": {"initial_step": "declaration", "steps": [{"id": "declaration"}]},
                  "fields": [{"name": "osw_regulamin", "label": "Zgoda na regulamin", "type": "checkbox",
                              "required": True, "availability": [{"step": "declaration", "visible": True,
                                                                  "editable": True, "required": True}]}]}
    submission = FormSubmission(submission_id="legacy-consent", form_slug="test",
                                workflow_step="declaration", data_json={}, osw_regulamin=True)
    assert service.submission_values(submission, definition)["osw_regulamin"] == "Tak"
    assert service.submission_data_errors(submission, definition, step="declaration") == {}
    submission.osw_regulamin = False
    assert "osw_regulamin" in service.submission_data_errors(submission, definition, step="declaration")


def test_participant_can_complete_upgrade_with_token_and_csrf(tmp_path, monkeypatch):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form, old, submission = _seed_active_versioned_submission(db, service)
        submission.access_token = "secret"
        draft = service.clone_to_draft(db, form, old, actor_id=None)
        changed = deepcopy(draft.definition_json)
        changed["fields"].append({"name": "city", "label": "Miasto", "type": "text", "required": True})
        service.update_definition(draft, changed)
        service.publish(db, form, draft, actor_id=None)
        assert service.upgrade_submission(db, submission, draft)

    class SubmissionServiceStub:
        def get_submission_context(self, submission_id, **_kwargs):
            with Session() as db:
                row = db.execute(select(FormSubmission).where(FormSubmission.submission_id == submission_id)).scalar_one()
                return {"submission_id": row.submission_id, "form_slug": row.form_slug, "row": {
                    "submission_id": row.submission_id, "form_slug": row.form_slug,
                    "access_token": row.access_token, "data_json": row.data_json,
                }}

    app = Flask(__name__, template_folder=str(public_forms.Path(__file__).resolve().parents[1] / "templates"))
    app.config.update(DATABASE_URL="sqlite:///test", SECRET_KEY="secret", TESTING=True)
    register_template_filters(app)  # The setup of the real application, CSP nonce included.
    @app.context_processor
    def _layout_context():
        return {"app_name": "Test", "app_base_path": "", "site_footer": SimpleNamespace(
            logo_position="top", layout="single", logo_html="", left_html="", right_html="",
            social_left_html="", social_right_html="", social_bottom_html="",
        ), "footer_contact": SimpleNamespace(address="", phones=[], email=""),
            "footer_service_documents": []}
    app.extensions["services"] = SimpleNamespace(
        submission_service=SubmissionServiceStub(),
        submission_repository=SimpleNamespace(session_factory=Session),
        form_version_service=service, form_config_service=None, storage=None,
        submission_attachment_service=SimpleNamespace(validate_uploads=lambda *_args, **_kwargs: ([], {})),
        access_token_service=SimpleNamespace(verify_required_token=lambda row, token: row["access_token"] == token),
    )
    monkeypatch.setattr(public_forms, "db_session_factory", lambda: Session)
    documents = Blueprint("documents", __name__)
    documents.add_url_rule("/do-podpisania", "documents_to_sign", lambda: "documents")
    documents.add_url_rule("/training-selection", "training_selection", lambda: "training")
    app.register_blueprint(documents)
    app.register_blueprint(public_forms.bp)
    client = app.test_client()
    url = "/form/versioned/update/submission-submitted?token=secret"
    page = client.get(url)
    assert page.status_code == 200
    assert "Uzupełnij dane" in page.get_data(as_text=True)
    assert 'name="city"' in page.get_data(as_text=True)
    assert 'name="email"' not in page.get_data(as_text=True)
    assert client.post(url, data={"email": "user@example.org", "city": "Zielona Góra"}).status_code == 400
    with client.session_transaction() as session:
        session[public_forms.PUBLIC_CSRF_SESSION_KEY] = "csrf-secret"
    assert client.post(url.replace("secret", "wrong"), data={"csrf_token": "csrf-secret"}).status_code == 404
    response = client.post(url, data={
        "csrf_token": "csrf-secret", "email": "user@example.org", "city": "Zielona Góra",
    })
    assert response.status_code == 302
    assert response.location.startswith("/do-podpisania")
    with Session() as db:
        row = db.execute(select(FormSubmission).where(FormSubmission.submission_id == "submission-submitted")).scalar_one()
        assert row.data_json["city"] == "Zielona Góra"
        assert service.refresh_submission_completion(db, row)["complete"]
        assert db.execute(select(SubmissionWorkflowEvent).where(
            SubmissionWorkflowEvent.submission_id == row.id,
            SubmissionWorkflowEvent.source == "form_version_data_completed",
        )).scalar_one_or_none() is not None


def test_training_upgrade_preserves_valid_and_flags_removed_unlocked_choice(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    definition = _definition()
    definition["documents"] = [{"id": "declaration", "fields": [{
        "type": "training_selection", "name": "selected_trainings", "enabled": True,
        "catalog": [
            {"id": "kept", "name": "Zachowane", "price": "100", "currency": "PLN", "capacity": 20, "active": True},
            {"id": "removed", "name": "Usunięte", "price": "100", "currency": "PLN", "capacity": 20, "active": True},
        ],
    }]}]
    with Session.begin() as db:
        form = _form_with_field(db)
        form.definition_json = definition
        old = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        submission = FormSubmission(
            submission_id="training-upgrade", form_slug=form.slug, form_version_id=old.id,
            data_json={"email": "user@example.org"}, process_status="TRAINING_SELECTION_OPEN", workflow_step="submission",
        )
        db.add(submission)
        db.flush()
        for key in ("kept", "removed"):
            db.add(SubmissionTraining(
                submission_id=submission.id, training_id=key, training_name_snapshot=key,
                training_price_snapshot="100", status="selected",
            ))
        draft = service.clone_to_draft(db, form, old, actor_id=None)
        changed = deepcopy(draft.definition_json)
        changed["documents"][0]["fields"][0]["catalog"] = definition["documents"][0]["fields"][0]["catalog"][:1]
        draft.definition_json = changed
        form.definition_json = deepcopy(changed)  # Published catalog is also the operational catalog.
        old.status = FORM_VERSION_ARCHIVED
        db.flush()
        draft.status = FORM_VERSION_PUBLISHED
        service.upgrade_submission(db, submission, draft)
        assert service.refresh_submission_completion(db, submission)["invalid_training_ids"] == ["removed"]
        assert {row.training_id: row.status for row in db.execute(select(SubmissionTraining).where(
            SubmissionTraining.submission_id == submission.id,
        )).scalars()} == {"kept": "selected", "removed": "selected"}


def test_publish_archives_previous_and_clone_preserves_snapshot(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form = _form_with_field(db)
        first = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_DRAFT)
        service.publish(db, form, first, actor_id=None, change_summary="Pierwsza publikacja")
        first_id = first.id

    with Session.begin() as db:
        form = db.execute(select(Form).where(Form.slug == "versioned")).scalar_one()
        first = db.get(FormVersion, first_id)
        draft = service.clone_to_draft(db, form, first, actor_id=None, bump="minor")
        copied = deepcopy(draft.definition_json)
        copied["title"] = "Formularz 1.1"
        copied["fields"][0]["label"] = "Nowy e-mail"
        service.update_definition(draft, copied, change_summary="Zmiana etykiety")
        service.publish(db, form, draft, actor_id=None)
        draft_id = draft.id

    with Session() as db:
        first = db.get(FormVersion, first_id)
        second = db.get(FormVersion, draft_id)
        assert first.status == FORM_VERSION_ARCHIVED
        assert first.definition_json["title"] == "Formularz"
        assert second.status == FORM_VERSION_PUBLISHED
        assert second.version_label == "1.1"
        assert second.source_version_id == first.id
        assert service.resolve_published(db, first.form_id).id == second.id


def test_publish_cannot_lower_a_training_limit_below_taken_seats(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    catalog_service = TrainingCatalogService()
    definition = _definition()
    definition["documents"] = [{
        "id": "declaration", "kind": "generated_pdf", "template_html": "<p>Deklaracja</p>", "enabled": True,
        "fields": [{
            "type": "training_selection", "name": "selected_trainings", "label": "Wybierz szkolenia",
            "enabled": True, "required": True, "currency": "PLN", "max_total_amount": "5000.00",
            "catalog": [{"id": "excel", "name": "Excel", "price": "500.00", "currency": "PLN",
                         "capacity": 3, "active": True, "sort_order": 1}],
        }],
    }]
    with Session.begin() as db:
        form = _form_with_field(db, slug="limit-versions")
        form.definition_json = deepcopy(definition)
        published = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        draft = service.clone_to_draft(db, form, published, actor_id=None)
        for index in range(2):
            submission = FormSubmission(submission_id=f"limit-{index}", form_slug=form.slug, form_name="Limit")
            db.add(submission)
            db.flush()
            db.add(SubmissionTraining(
                submission_id=submission.id, training_id="excel", training_name_snapshot="Excel",
                training_price_snapshot="500.00", training_snapshot={"id": "excel", "capacity": 3},
                status="agreement_uploaded_by_beneficiary", is_locked=True))
        form_id, draft_id = form.id, draft.id

    def publish_with_limit(limit):
        with Session.begin() as db:
            draft = db.get(FormVersion, draft_id)
            changed = deepcopy(draft.definition_json)
            field = catalog_service.get_training_field(changed)
            field["catalog"] = [{**field["catalog"][0], "capacity": limit}]
            catalog_service._replace_training_field(changed, field)
            service.update_definition(draft, changed)
            service.publish(db, db.get(Form, form_id), draft, actor_id=None)

    with pytest.raises(FormVersionError, match="zajęte miejsca: 2"):
        publish_with_limit(1)
    with Session() as db:
        assert db.get(FormVersion, draft_id).status == FORM_VERSION_DRAFT
        assert catalog_service.get_training_field(db.get(Form, form_id))["catalog"][0]["capacity"] == 3
    publish_with_limit(2)
    with Session() as db:
        assert catalog_service.get_training_field(db.get(Form, form_id))["catalog"][0]["capacity"] == 2


def test_training_catalog_changes_only_draft_until_publish_and_keeps_stable_id(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    catalog_service = TrainingCatalogService()
    initial_definition = _definition()
    initial_definition["documents"] = [
        {
            "id": "declaration",
            "kind": "generated_pdf",
            "template_html": "<p>Deklaracja</p>",
            "enabled": True,
            "fields": [
                {
                    "type": "training_selection",
                    "name": "selected_trainings",
                    "label": "Wybierz szkolenia",
                    "enabled": True,
                    "required": True,
                    "currency": "PLN",
                    "max_total_amount": "5000.00",
                    "catalog": [
                        {
                            "id": "excel-stable",
                            "name": "Excel",
                            "price": "500.00",
                            "currency": "PLN",
                            "capacity": 20,
                            "active": True,
                            "sort_order": 1,
                        }
                    ],
                }
            ],
        }
    ]

    with Session.begin() as db:
        form = _form_with_field(db, slug="training-versions")
        form.definition_json = deepcopy(initial_definition)
        published = service.create_initial_version(
            db, form, actor_id=None, status=FORM_VERSION_PUBLISHED
        )
        published_id = published.id
        draft = service.clone_to_draft(db, form, published, actor_id=None)
        changed_definition = deepcopy(draft.definition_json)
        changed_field = catalog_service.get_training_field(changed_definition)
        changed_field["catalog"] = [
            {
                **changed_field["catalog"][0],
                "name": "Excel zaawansowany",
                "price": "700.00",
                "capacity": 15,
            },
            {
                "id": "power-bi",
                "name": "Power BI",
                "price": "650.00",
                "currency": "PLN",
                "capacity": 10,
                "active": True,
                "sort_order": 2,
            },
        ]
        catalog_service._replace_training_field(changed_definition, changed_field)
        changed_definition, _ = catalog_service.reconcile_definition(
            draft.definition_json,
            changed_definition,
            used_training_ids={"excel-stable"},
        )
        service.update_definition(draft, changed_definition)
        draft_id = draft.id

        historical = db.get(FormVersion, published_id)
        historical_training = catalog_service.get_training_field(historical.definition_json)["catalog"][0]
        draft_training = catalog_service.get_training_field(draft.definition_json)["catalog"][0]
        assert historical_training["name"] == "Excel"
        assert historical_training["price"] == "500.00"
        assert draft_training["id"] == "excel-stable"
        assert draft_training["name"] == "Excel zaawansowany"
        assert draft_training["price"] == "700.00"
        assert draft_training["capacity"] == 15

        service.publish(db, form, draft, actor_id=None)

    with Session() as db:
        historical = db.get(FormVersion, published_id)
        current = db.get(FormVersion, draft_id)
        historical_catalog = catalog_service.get_training_field(historical.definition_json)["catalog"]
        current_catalog = catalog_service.get_training_field(current.definition_json)["catalog"]
        assert historical.status == FORM_VERSION_ARCHIVED
        assert historical_catalog[0]["name"] == "Excel"
        assert historical_catalog[0]["price"] == "500.00"
        assert current.status == FORM_VERSION_PUBLISHED
        assert [item["id"] for item in current_catalog] == ["excel-stable", "power-bi"]


def test_concurrent_training_catalog_edits_block_publication_without_changing_history(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    catalog_service = TrainingCatalogService()
    with Session.begin() as db:
        form = _form_with_field(db, slug="training-conflict")
        definition = deepcopy(form.definition_json)
        definition["documents"] = [{"id": "declaration", "fields": [{
            "type": "training_selection", "name": "selected_trainings", "enabled": True,
            "max_total_amount": "5000", "catalog": [{"id": "excel", "name": "Excel", "price": "500"}],
        }]}]
        form.definition_json = definition
        first = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        historical = deepcopy(first.definition_json)
        draft = service.clone_to_draft(db, form, first, actor_id=None)
        draft_definition = deepcopy(draft.definition_json)
        draft_field = catalog_service.get_training_field(draft_definition)
        draft_field["catalog"].append({"id": "power-bi", "name": "Power BI", "price": "600"})
        catalog_service._replace_training_field(draft_definition, draft_field)
        service.update_definition(draft, draft_definition)
        live_definition = deepcopy(form.definition_json)
        live_field = catalog_service.get_training_field(live_definition)
        live_field["catalog"] = []
        catalog_service._replace_training_field(live_definition, live_field)
        form.definition_json = live_definition
        with pytest.raises(FormVersionError, match="równolegle"):
            service.publish(db, form, draft, actor_id=None)
        assert draft.status == FORM_VERSION_DRAFT
        assert first.definition_json == historical


def test_unbound_submission_is_ambiguous_after_second_publication(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form = _form_with_field(db, slug="legacy-unbound")
        first = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        submission = FormSubmission(submission_id="unbound", form_slug=form.slug, data_json={})
        db.add(submission)
        assert service.resolve_for_submission(db, submission).id == first.id
        draft = service.clone_to_draft(db, form, first, actor_id=None)
        service.publish(db, form, draft, actor_id=None)
        assert service.resolve_for_submission(db, submission) is None


def test_archived_and_published_versions_are_immutable(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form = _form_with_field(db)
        version = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        try:
            service.update_definition(version, _definition("name"))
        except FormVersionError as exc:
            assert "roboczą" in str(exc)
        else:
            raise AssertionError("Opublikowana wersja została zmieniona")

        service.archive(db, version)
        try:
            service.update_definition(version, _definition("name"))
        except FormVersionError as exc:
            assert "roboczą" in str(exc)
        else:
            raise AssertionError("Archiwalna wersja została zmieniona")


def test_clone_uses_unambiguous_minor_and_major_numbers(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form = _form_with_field(db)
        first = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        minor = service.clone_to_draft(db, form, first, actor_id=None, bump="minor")
        assert (minor.version_major, minor.version_minor, minor.version_label) == (1, 1, "1.1")
        service.publish(db, form, minor, actor_id=None)
        major = service.clone_to_draft(db, form, minor, actor_id=None, bump="major")
        assert (major.version_major, major.version_minor, major.version_label) == (2, 0, "2.0")


def test_publish_rejects_label_inconsistent_with_numeric_version(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form = _form_with_field(db)
        draft = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_DRAFT)
        draft.version_label = "1.10"
        try:
            service.publish(db, form, draft, actor_id=None)
        except FormVersionError as exc:
            assert "major/minor" in str(exc)
        else:
            raise AssertionError("Opublikowano wersję z niespójną etykietą")


def test_publish_rejects_field_availability_for_removed_workflow_step(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form = _form_with_field(db)
        draft = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_DRAFT)
        definition = deepcopy(draft.definition_json)
        definition["fields"][0]["availability"] = [{
            "step": "removed_step",
            "visible": True,
            "editable": True,
            "required": True,
        }]
        service.update_definition(draft, definition)
        with pytest.raises(FormVersionValidationError) as exc_info:
            service.publish(db, form, draft, actor_id=None)
        assert any("nieistniejącego etapu" in error for error in exc_info.value.errors)


def test_submission_relationship_points_to_exact_version(tmp_path):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form = _form_with_field(db)
        version = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        submission = FormSubmission(
            submission_id="public-1",
            form_slug=form.slug,
            form_name=form.name,
            form_version_id=version.id,
            data_json={},
            access_token="token",
        )
        db.add(submission)
        db.flush()
        submission_id = submission.id
        version_id = version.id

    with Session() as db:
        submission = db.get(FormSubmission, submission_id)
        assert submission.form_version.id == version_id
        assert service.resolve_for_submission(db, submission).definition_json["title"] == "Formularz"


def _public_app(monkeypatch, Session, calls):
    app = Flask(__name__, template_folder=str(public_forms.Path(__file__).resolve().parents[1] / "templates"))
    app.config.update(TESTING=True, SECRET_KEY="test-secret", DATABASE_URL="sqlite:///test", WTF_CSRF_ENABLED=False)
    register_template_filters(app)  # The setup of the real application, CSP nonce included.

    class SubmissionServiceStub:
        def submit_form(self, slug, definition, payload, *, form_version_id=None):
            calls.append({"slug": slug, "definition": definition, "form_version_id": form_version_id})
            return {
                "ok": True,
                "errors": {},
                "values": {},
                "result": {
                    "submission_id": "new-submission",
                    "form_slug": slug,
                    "form_title": definition["title"],
                    "pdf_filename": "",
                    "pdf_url": "",
                    "signed_pdf_filename": "",
                    "signed_pdf_url": None,
                    "upload_url": "#",
                    "signature_status": "manual",
                    "verification": None,
                },
            }

    app.extensions["services"] = SimpleNamespace(
        form_version_service=FormVersionService(),
        submission_service=SubmissionServiceStub(),
    )
    monkeypatch.setattr(public_forms, "db_session_factory", lambda: Session)
    documents = Blueprint("documents", __name__)
    documents.add_url_rule("/documents-to-sign", "documents_to_sign", lambda: "")
    app.register_blueprint(documents)
    app.register_blueprint(public_forms.bp)
    @app.context_processor
    def _layout_context():
        return {
            "app_name": "Test",
            "app_base_path": "",
            "site_footer": SimpleNamespace(
                logo_position="top",
                layout="single",
                logo_html="",
                left_html="",
                right_html="",
                social_left_html="",
                social_right_html="",
                social_bottom_html="",
            ),
            "footer_contact": SimpleNamespace(address="", phones=[], email=""),
            "footer_service_documents": [],
        }
    return app


def test_published_static_text_uses_version_snapshot(tmp_path, monkeypatch):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form = _form_with_field(db, slug="information-version")
        definition = deepcopy(form.definition_json)
        definition["fields"].append({
            "name": "information", "type": "static_text", "label": "Tekst informacyjny",
            "content_html": "<h2>Pierwsza wersja</h2>",
        })
        form.definition_json = definition
        db.add(FormField(
            form_id=form.id, name="information", label="Tekst informacyjny",
            type="static_text", required=False, sort_order=2, active=True,
        ))
        first = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        first_id = first.id
        assert first.definition_json["fields"][1]["content_html"] == "<h2>Pierwsza wersja</h2>"

    app = _public_app(monkeypatch, Session, [])
    client = app.test_client()
    first_page = client.get("/form/information-version").get_data(as_text=True)
    assert "<h2>Pierwsza wersja</h2>" in first_page

    with Session.begin() as db:
        form = db.execute(select(Form).where(Form.slug == "information-version")).scalar_one()
        draft = service.clone_to_draft(db, form, db.get(FormVersion, first_id), actor_id=None)
        updated = deepcopy(draft.definition_json)
        updated["fields"][1]["content_html"] = "<h2>Druga wersja</h2>"
        service.update_definition(draft, updated)
        service.publish(db, form, draft, actor_id=None)
        assert db.get(FormVersion, first_id).definition_json["fields"][1]["content_html"] == "<h2>Pierwsza wersja</h2>"

    second_page = client.get("/form/information-version").get_data(as_text=True)
    assert "<h2>Druga wersja</h2>" in second_page
    assert "Pierwsza wersja" not in second_page


def test_public_get_requires_published_and_post_stays_on_rendered_version(tmp_path, monkeypatch):
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form = _form_with_field(db, slug="public-version")
        first = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        first_id = first.id

    calls = []
    app = _public_app(monkeypatch, Session, calls)
    client = app.test_client()
    response = client.get("/form/public-version")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    token = re.search(
        r'name="form_version_token"[^>]*value="([^"]+)"',
        html,
        flags=re.DOTALL,
    ).group(1)

    with Session.begin() as db:
        form = db.execute(select(Form).where(Form.slug == "public-version")).scalar_one()
        first = db.get(FormVersion, first_id)
        second = service.clone_to_draft(db, form, first, actor_id=None, bump="minor")
        updated = deepcopy(second.definition_json)
        updated["title"] = "Nowszy formularz"
        service.update_definition(second, updated)
        service.publish(db, form, second, actor_id=None, change_summary="Nowa publikacja")

    response = client.post(
        "/submit/public-version",
        data={"form_version_token": token, "form_version_id": str(first_id), "email": "jan@example.test"},
    )
    assert response.status_code == 200
    assert calls[-1]["form_version_id"] == first_id
    assert calls[-1]["definition"]["title"] == "Formularz"

    with Session.begin() as db:
        second = service.resolve_published(db, db.execute(select(Form.id).where(Form.slug == "public-version")).scalar_one())
        service.archive(db, second)
    assert client.get("/form/public-version").status_code == 404


def test_rejected_public_post_rerenders_its_original_form_version(tmp_path, monkeypatch):
    # Given a rendered version and a newer publication before the participant submits.
    _url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form = _form_with_field(db, slug="rejected-version")
        first = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        first_id = first.id
    calls = []
    app = _public_app(monkeypatch, Session, calls)
    client = app.test_client()
    page = client.get("/form/rejected-version").get_data(as_text=True)
    token = re.search(r'name="form_version_token"[^>]*value="([^"]+)"', page, re.DOTALL).group(1)
    with Session.begin() as db:
        form = db.execute(select(Form).where(Form.slug == "rejected-version")).scalar_one()
        newer = service.clone_to_draft(db, form, db.get(FormVersion, first_id), actor_id=None, bump="minor")
        updated = deepcopy(newer.definition_json)
        updated["fields"][0]["label"] = "New email"
        service.update_definition(newer, updated)
        service.publish(db, form, newer, actor_id=None)

    def reject(_slug, definition, _payload, *, form_version_id=None):
        calls.append({"definition": definition, "form_version_id": form_version_id})
        return {"ok": False, "errors": {"email": "Invalid"}, "values": {"email": "bad-email"}, "result": None}

    monkeypatch.setattr(app.extensions["services"].submission_service, "submit_form", reject)

    # When validation fails, Expected: the current input and old snapshot return.
    response = client.post("/submit/rejected-version", data={"form_version_token": token, "email": "bad-email"})
    html = response.get_data(as_text=True)
    assert response.status_code == 400
    assert calls[-1]["form_version_id"] == first_id
    assert calls[-1]["definition"]["fields"][0]["label"] == "Email"
    assert "New email" not in html
    assert 'value="bad-email"' in html


def test_public_post_rejects_missing_or_tampered_version_token(tmp_path, monkeypatch):
    _url, Session = _database(tmp_path)
    with Session.begin() as db:
        form = _form_with_field(db, slug="secured-version")
        FormVersionService().create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
    calls = []
    client = _public_app(monkeypatch, Session, calls).test_client()
    assert client.post("/submit/secured-version", data={"email": "jan@example.test"}).status_code == 409
    assert client.post(
        "/submit/secured-version",
        data={"email": "jan@example.test", "form_version_token": "tampered"},
    ).status_code == 409
    assert calls == []


def test_document_context_uses_bound_submission_version_after_new_publication(tmp_path, monkeypatch):
    database_url, Session = _database(tmp_path)
    service = FormVersionService()
    with Session.begin() as db:
        form = _form_with_field(db, slug="historical-doc")
        first = service.create_initial_version(db, form, actor_id=None, status=FORM_VERSION_PUBLISHED)
        submission = FormSubmission(
            submission_id="historical-submission",
            form_slug=form.slug,
            form_name=form.name,
            form_version_id=first.id,
            data_json={},
            access_token="token",
        )
        db.add(submission)
        second = service.clone_to_draft(db, form, first, actor_id=None, bump="major")
        updated = deepcopy(second.definition_json)
        updated["title"] = "Nowy dokument"
        updated["fields"].append({
            "name": "late_required",
            "label": "Późniejsze pole",
            "type": "text",
            "availability": [{
                "step": "submission",
                "visible": True,
                "editable": True,
                "required": True,
            }],
        })
        service.update_definition(second, updated)
        service.publish(db, form, second, actor_id=None, change_summary="Nowa treść dokumentów")

    app = Flask(__name__)
    app.config.update(DATABASE_URL=database_url)
    app.extensions["services"] = SimpleNamespace(
        form_version_service=service,
        form_config_service=FormConfigService(),
    )
    monkeypatch.setattr(document_routes, "create_session_factory", lambda _url: Session)
    with app.app_context():
        historical_config = document_routes.get_form_config("historical-doc", "historical-submission")
        current_config = document_routes.get_form_config("historical-doc")

    assert historical_config["title"] == "Formularz"
    assert current_config["title"] == "Nowy dokument"
    assert "late_required" not in {field.get("name") for field in historical_config["fields"]}
    assert "late_required" in {field.get("name") for field in current_config["fields"]}


def test_publication_generates_new_declaration_revision_without_touching_signed_history(admin_app, monkeypatch):
    services = admin_app.extensions["services"]
    version_service = services.form_version_service
    document_service = services.document_service
    session_factory = services.submission_repository.session_factory
    rendered = []
    attempts = 0

    def render(**kwargs):
        nonlocal attempts
        attempts += 1
        rendered.append(kwargs["template_html"])
        if attempts == 1:
            raise RuntimeError("temporary renderer failure")
        return _valid_pdf_bytes()

    monkeypatch.setattr(document_service.pdf_render_service, "render_document_pdf_bytes", render)
    with admin_app.app_context():
        with session_factory.begin() as db:
            old_definition = _definition()
            old_definition["documents"] = [{"id": "declaration", "kind": "generated_pdf",
                "enabled": True, "template_html": "<p>Old declaration</p>"}]
            new_definition = deepcopy(old_definition)
            new_definition["documents"][0]["template_html"] = "<p>New declaration</p>"
            new_definition["fields"].append({"name": "city", "label": "City", "type": "text", "required": True})
            form = Form(slug="revision-declaration", name="Revision", title="Revision",
                        definition_json=new_definition)
            db.add(form)
            db.flush()
            old = FormVersion(form_id=form.id, version_major=1, version_minor=0,
                version_label="1.0", status=FORM_VERSION_ARCHIVED, definition_json=old_definition)
            latest = FormVersion(form_id=form.id, version_major=1, version_minor=1,
                version_label="1.1", status=FORM_VERSION_PUBLISHED, definition_json=new_definition)
            db.add_all([old, latest])
            db.flush()
            submission = FormSubmission(submission_id="revision-case", form_slug=form.slug,
                form_version_id=old.id, data_json={"email": "participant@example.org", "city": "A"},
                email="participant@example.org", process_status="COMPLETED", workflow_step="done")
            db.add(submission)
            db.flush()
            signed = SubmissionFile(submission_id=submission.id, public_submission_id=submission.submission_id,
                form_slug=form.slug, document_id="declaration", document_type="signed_declaration",
                filename="old-signed.pdf", storage_path="historical/old-signed.pdf",
                signed=True, status="signed")
            db.add(signed)
            waiting = FormSubmission(submission_id="revision-waiting", form_slug=form.slug,
                form_version_id=old.id, data_json={"email": "waiting@example.org"},
                email="waiting@example.org", process_status="WAITING_FOR_OFFICER_DECISION",
                workflow_step="submission")
            db.add(waiting)
            db.flush()
            form_id, version_id, submission_pk, signed_id = form.id, latest.id, submission.id, signed.id
            assert version_service.upgrade_submission(db, submission, latest)
            assert version_service.upgrade_submission(db, waiting, latest)
            waiting_pk = waiting.id
        assert version_service.process_document_revisions(session_factory, form_id, version_id, document_service) == 0
        with session_factory() as db:
            assert db.get(FormSubmission, submission_pk).document_states["version_revisions"]["declaration"]["status"] == "failed"
            assert db.get(FormSubmission, waiting_pk).document_states["version_revisions"]["declaration"]["status"] == "waiting_for_data"
        assert version_service.process_document_revisions(session_factory, form_id, version_id, document_service) == 1
        with session_factory.begin() as db:
            waiting = db.get(FormSubmission, waiting_pk)
            waiting.data_json = {**waiting.data_json, "city": "B"}
            version_service.refresh_submission_completion(db, waiting)
        assert version_service.process_document_revisions(session_factory, form_id, version_id, document_service) == 1
        assert version_service.process_document_revisions(session_factory, form_id, version_id, document_service) == 0
        with session_factory() as db:
            submission = db.get(FormSubmission, submission_pk)
            files = db.execute(select(SubmissionFile).where(
                SubmissionFile.submission_id == submission_pk).order_by(SubmissionFile.id)).scalars().all()
            assert len(files) == 2
            assert db.get(SubmissionFile, signed_id).status == "signed"
            assert files[-1].signature_validation_result["form_version_id"] == version_id
            assert files[-1].signature_validation_result["revision"] == 2
            assert submission.process_status == "COMPLETED" and submission.workflow_step == "done"
            assert submission.document_states["version_revisions"]["declaration"]["status"] == "completed"
            assert db.scalar(select(func.count(SubmissionWorkflowEvent.id)).where(
                SubmissionWorkflowEvent.submission_id == submission_pk,
                SubmissionWorkflowEvent.source == "document_revision_generation")) == 1
            # A finished case gets the new revision, but is never reopened for a signature.
            assert submission.data_json["_form_version_upgrade"]["missing_documents"] == []
            generated_file = db.execute(select(SubmissionFile).where(
                SubmissionFile.submission_id == waiting_pk)).scalar_one()
        monkeypatch.setattr(services.document_signing_service, "verify_stored_pdf", lambda *args, **kwargs: {
            "result": "SIGNATURE_PRESENT", "is_signed": True, "cryptographically_valid": True, "integrity_ok": True,
            "validation_status": "VALID", "signature_count": 1,
            "is_allowed_signature": True, "signature_type": "mszafir",
        })
        monkeypatch.setattr(services.mail_dispatch_service, "dispatch_document_received_notification",
                            lambda *args, **kwargs: None)
        original_pdf = services.storage.read_bytes(generated_file.storage_path)
        uploaded = FileStorage(stream=BytesIO(original_pdf + b"\n% signed revision"),
                               filename="signed-revision.pdf", content_type="application/pdf")
        with admin_app.test_request_context("/version-documents/revision-declaration/revision-waiting/declaration/upload"):
            result = document_service.document_workflow.upload_version_gap(
                services.submission_repository.get_by_id("revision-waiting"), new_definition,
                "declaration", uploaded)
        assert result["is_valid"]
        with session_factory() as db:
            refreshed = db.get(FormSubmission, waiting_pk)
            assert refreshed.data_json["_form_version_upgrade"]["missing_documents"] == []
            assert refreshed.document_states["version_revisions"]["declaration"]["signature_status"] == "signed"
            assert db.get(SubmissionFile, signed_id).status == "signed"
    assert rendered == ["<p>New declaration</p>"] * 3


@pytest.mark.parametrize("document_id", ["agreement", "training_agreement"])
def test_publication_generates_current_contract_for_each_training(admin_app, monkeypatch, document_id):
    services = admin_app.extensions["services"]
    version_service = services.form_version_service
    document_service = services.document_service
    session_factory = services.submission_repository.session_factory
    templates = []

    def render(**kwargs):
        templates.append(kwargs["template_html"])
        return _valid_pdf_bytes()

    monkeypatch.setattr(document_service.pdf_render_service, "render_document_pdf_bytes", render)
    with admin_app.app_context():
        with session_factory.begin() as db:
            old_definition = _definition()
            old_definition["documents"] = [{"id": document_id, "kind": "generated_pdf",
                "enabled": True, "generation_mode": "per_training", "repeat_over": "selected_trainings",
                "template_html": "<p>Old contract</p>"}]
            new_definition = deepcopy(old_definition)
            new_definition["documents"][0]["template_html"] = "<p>New contract</p>"
            form = Form(slug=f"revision-{document_id}", name="Revision", title="Revision",
                        definition_json=new_definition)
            db.add(form); db.flush()
            old = FormVersion(form_id=form.id, version_major=1, version_minor=0,
                version_label="1.0", status=FORM_VERSION_ARCHIVED, definition_json=old_definition)
            latest = FormVersion(form_id=form.id, version_major=1, version_minor=1,
                version_label="1.1", status=FORM_VERSION_PUBLISHED, definition_json=new_definition)
            db.add_all([old, latest]); db.flush()
            submission = FormSubmission(submission_id=f"revision-{document_id}-case", form_slug=form.slug,
                form_version_id=old.id, data_json={"email": "participant@example.org"},
                email="participant@example.org", process_status="WAITING_FOR_OFFICER_DECISION", workflow_step="submission",
                selected_trainings=json.dumps([{"id": "one", "name": "Course One", "price": "100"},
                                               {"id": "two", "name": "Course Two", "price": "200"}]))
            db.add(submission); db.flush()
            signed = SubmissionFile(submission_id=submission.id, public_submission_id=submission.submission_id,
                form_slug=form.slug, document_id=document_id, document_type=f"signed_{document_id}",
                filename="old-signed.pdf", storage_path="historical/old-signed.pdf",
                training_key="one", agreement_number="OLD/1", signed=True, status="signed")
            db.add(signed); db.flush()
            form_id, version_id, submission_pk, signed_id = form.id, latest.id, submission.id, signed.id
            version_service.upgrade_submission(db, submission, latest)
        assert version_service.process_document_revisions(session_factory, form_id, version_id, document_service) == 1
        assert version_service.process_document_revisions(session_factory, form_id, version_id, document_service) == 0
        with session_factory() as db:
            files = db.execute(select(SubmissionFile).where(
                SubmissionFile.submission_id == submission_pk).order_by(SubmissionFile.id)).scalars().all()
            assert len(files) == 3
            assert db.get(SubmissionFile, signed_id).agreement_number == "OLD/1"
            assert db.get(SubmissionFile, signed_id).status == "signed"
            assert {file.training_key for file in files[1:]} == {"one", "two"}
            assert len({file.agreement_number for file in files[1:]}) == 2
            assert all(file.signature_validation_result["form_version_id"] == version_id for file in files[1:])
            assert db.get(FormSubmission, submission_pk).process_status == "WAITING_FOR_OFFICER_DECISION"
            missing = db.get(FormSubmission, submission_pk).data_json["_form_version_upgrade"]["missing_documents"]
            assert {item["training_key"] for item in missing} == {"one", "two"}
        monkeypatch.setattr(services.document_signing_service, "verify_stored_pdf", lambda *args, **kwargs: {
            "result": "SIGNATURE_PRESENT", "is_signed": True, "cryptographically_valid": True, "integrity_ok": True,
            "validation_status": "VALID", "signature_count": 1,
            "is_allowed_signature": True, "signature_type": "mszafir",
        })
        monkeypatch.setattr(services.mail_dispatch_service, "dispatch_document_received_notification",
                            lambda *args, **kwargs: None)
        first = next(file for file in files[1:] if file.training_key == "one")
        uploaded = FileStorage(stream=BytesIO(services.storage.read_bytes(first.storage_path) + b"\n% signed"),
                               filename="signed-first.pdf", content_type="application/pdf")
        with admin_app.test_request_context(f"/version-documents/{document_id}/upload"):
            result = document_service.document_workflow.upload_version_gap(
                services.submission_repository.get_by_id(f"revision-{document_id}-case"),
                new_definition, document_id, uploaded, training_key="one")
        assert result["is_valid"]
        with session_factory() as db:
            submission = db.get(FormSubmission, submission_pk)
            assert [item["training_key"] for item in submission.data_json["_form_version_upgrade"]["missing_documents"]] == ["two"]
            assert submission.document_states["version_revisions"][document_id].get("signature_status") != "signed"
            assert submission.process_status == "WAITING_FOR_OFFICER_DECISION"
    assert templates == ["<p>New contract</p>"] * 2


def test_migration_creates_technical_version_and_backfills_submissions(monkeypatch):
    migration = importlib.import_module("migrations.versions.20260812_0031_form_versioning")
    engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    Table("users", metadata, Column("id", Integer, primary_key=True))
    forms = Table(
        "forms",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("slug", String(255), nullable=False),
        Column("name", String(255), nullable=False),
        Column("title", String(255)),
        Column("description", Text),
        Column("definition_json", JSON),
        Column("created_by_id", Integer),
    )
    fields = Table(
        "form_fields",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("form_id", Integer, nullable=False),
        Column("name", String(255)),
        Column("label", Text),
        Column("type", String(64)),
        Column("required", Integer),
        Column("options", JSON),
        Column("default_value", Text),
        Column("section", String(255)),
        Column("sort_order", Integer),
    )
    submissions = Table(
        "form_submissions",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("form_slug", String(255), nullable=False),
    )
    metadata.create_all(engine)

    with engine.begin() as connection:
        connection.execute(forms.insert().values(id=1, slug="legacy", name="Legacy", title="Legacy", description="", definition_json=_definition(), created_by_id=None))
        connection.execute(fields.insert().values(id=1, form_id=1, name="email", label="E-mail", type="email", required=1, options=[], default_value="", section="Kontakt", sort_order=1))
        connection.execute(submissions.insert().values(id=1, form_slug="legacy"))
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        migration.upgrade()
        versions = Table("form_versions", MetaData(), autoload_with=connection)
        migrated_submissions = Table("form_submissions", MetaData(), autoload_with=connection)
        version_rows = connection.execute(select(versions)).mappings().all()
        submission_row = connection.execute(select(migrated_submissions)).mappings().one()

    assert "form_version_id" in {column["name"] for column in inspect(engine).get_columns("form_submissions")}
    assert len(version_rows) == 1
    assert version_rows[0]["status"] == FORM_VERSION_PUBLISHED
    assert version_rows[0]["version_label"] == "1.0"
    assert version_rows[0]["definition_json"]["fields"][1]["name"] == "email"
    assert "Migracja techniczna" in version_rows[0]["change_summary"]
    assert submission_row["form_version_id"] == version_rows[0]["id"]
