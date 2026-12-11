from copy import deepcopy
import json

import pytest
from lxml import html
from werkzeug.datastructures import MultiDict

from models import Form, FormVersion, FormSubmission, SubmissionTraining, SubmissionFile
from services.training_management_service import TrainingManagementService
from services.training_availability_service import TrainingAvailabilityService
from test_admin_panel import admin_app
from test_composite_document_workflow import composite_env, configure_document_fields


@pytest.fixture
def picker_env(composite_env):
    env = composite_env()
    configure_document_fields(env)
    field = env.definition["documents"][0]["fields"][1]
    field["catalog"].append({"id": "course-b", "name": "Szkolenie B", "price": "200", "capacity": 10})
    with env.repo.session_factory() as db:
        db.get(Form, env.form_id).definition_json = deepcopy(env.definition)
        db.get(FormVersion, env.row()["form_version_id"]).definition_json = deepcopy(env.definition)
        db.commit()
    env.enter()
    with env.repo.session_factory() as db:
        env.services.submission_training_service.save(
            db, db.get(FormSubmission, env.row()["id"]), field, ["course-a"], advance_workflow=False)
        db.commit()
    saved = env.document.save_fields(env.row(), env.definition, "paper", MultiDict({
        "deklaracja_18_lat": "Tak", "wybor_szkolen": "course-a", "declaration_note": "Dane"}))
    assert saved.success, saved.errors
    env.app.config.update(PUBLIC_CSRF_ENABLED=True, WTF_CSRF_ENABLED=True)
    env.client = env.app.test_client()
    env.url = f"/submissions/{env.public_id}/trainings?token={env.row()['access_token']}"
    env.status_url = f"/do-podpisania?submission_id={env.public_id}&token={env.row()['access_token']}"
    page = env.client.get(env.status_url)
    assert page.status_code == 200
    env.csrf = html.fromstring(page.text).xpath('//input[@name="csrf_token"]/@value')[0]
    env.post = lambda ids, **extra: env.client.post(env.url, data={"csrf_token": env.csrf, "wybor_szkolen": ids, **extra})
    env.unlock = lambda: env.document.upload(env.row(), env.definition, "paper", env.file())["completed"]
    return env


@pytest.mark.parametrize("signed", [False, True])
def test_status_picker_unlocks_after_signed_declaration(picker_env, signed):
    env = picker_env
    if signed:
        assert env.unlock()
    page = env.client.get(env.status_url)
    assert page.status_code == 200
    doc = html.fromstring(page.text)
    if not signed:
        assert not doc.xpath('//form[@data-training-picker]')
        assert not doc.xpath('//a[contains(@href, "/trainings")]')
        assert env.client.get(env.url).status_code == 403
        before = env.row()["selected_trainings"]
        assert env.post(["course-a", "course-b"]).status_code == 403
        assert env.row()["selected_trainings"] == before
        return
    assert env.client.get(env.url).status_code == 200
    assert doc.xpath('//form[@data-training-picker]')
    assert doc.xpath('//input[@value="course-a" and @checked and not(@disabled)]')
    assert doc.xpath('//input[@value="course-b" and not(@disabled)]')
    previous_stage = env.row()["workflow_stage"]
    previous_states = deepcopy(env.row()["document_states"])
    previous_snapshot = deepcopy(env.row()["data_json"].get("_signed_declaration_snapshot"))
    response = env.post(["course-a", "course-b"], price="1", name="Injected")
    assert response.status_code == 302 and "token=" in response.location
    assert {x["id"] for x in json.loads(env.row()["selected_trainings"])} == {"course-a", "course-b"}
    assert env.row()["data_json"]["wybor_szkolen"] == env.row()["selected_trainings"]
    assert env.row()["workflow_stage"] == previous_stage
    assert env.row()["document_states"] == previous_states
    assert env.row()["data_json"].get("_signed_declaration_snapshot") == previous_snapshot
    assert "Wybór szkoleń został zapisany." in env.client.get(response.location).text
    with env.repo.session_factory() as db:
        added = db.query(SubmissionTraining).filter_by(training_id="course-b").one()
        assert added.training_name_snapshot == "Szkolenie B"
        assert str(added.training_price_snapshot) == "200.00"


def test_admin_cancellation_and_catalog_removal_update_public_picker_and_seats(picker_env):
    env = picker_env
    assert env.unlock()
    availability = TrainingAvailabilityService(env.repo)
    with env.repo.session_factory() as db:
        form = db.get(Form, env.form_id)
        submission = db.get(FormSubmission, env.row()["id"])
        row = db.query(SubmissionTraining).filter_by(
            submission_id=submission.id, training_id="course-a"
        ).one()
        row.status = "agreement_uploaded_by_beneficiary"
        row.is_locked = True
        data = dict(submission.data_json or {})
        data["wybor_szkolen"] = submission.selected_trainings
        submission.data_json = data
        submission.training_agreements = json.dumps([{
            "id": "course-a", "training_id": "course-a", "signature_valid": True,
            "filename": "old-agreement.pdf",
        }])
        db.add(SubmissionFile(
            submission_id=submission.id, public_submission_id=submission.submission_id,
            form_slug=submission.form_slug, document_type="training_agreement",
            training_key="course-a", filename="old-agreement.pdf",
            storage_path="archive/old-agreement.pdf", status="signed", signed=True,
        ))
        db.commit()
        row_id = row.id
    assert availability.occupied_counts(form_slug=env.row()["form_slug"])["course-a"] == 1

    with env.repo.session_factory() as db:
        form = db.get(Form, env.form_id)
        TrainingManagementService().cancel_participation(
            db, form, "course-a", row_id, actor_id=None, reason="Rezygnacja"
        )
        db.commit()
    assert availability.occupied_counts(form_slug=env.row()["form_slug"])["course-a"] == 0
    assert json.loads(env.row()["data_json"]["wybor_szkolen"]) == []


    page = env.client.get(env.url)
    assert page.status_code == 200
    document = html.fromstring(page.text)
    assert document.xpath('//input[@value="course-a" and @type="checkbox" and not(@checked)]')
    assert document.xpath('//article[contains(@class, "training-card--historical")][contains(., "Anulowane")]')
    assert document.xpath('//article[contains(@class, "training-card--historical")][contains(., "Umowa unieważniona")]')
    assert document.xpath('//details[contains(@class, "training-picker__history") and not(@open)]')
    status_page = env.client.get(env.status_url)
    assert status_page.status_code == 200
    assert html.fromstring(status_page.text).xpath('//form[@data-training-picker] | //a[contains(@href, "/trainings")]')
    assert env.post(["course-a"]).status_code == 302
    with env.repo.session_factory() as db:
        row = db.get(SubmissionTraining, row_id)
        assert row.status == "selected" and not row.is_locked
        form = db.get(Form, env.form_id)
        updated = deepcopy(form.definition_json)
        field = updated["documents"][0]["fields"][1]
        field["catalog"] = [item for item in field["catalog"] if item["id"] != "course-a"]
        form.definition_json = updated
        TrainingManagementService().retire_catalog_participations(
            db, form, {"course-a"}, actor_id=None
        )
        db.commit()
    page = env.client.get(env.url)
    assert page.status_code == 200
    document = html.fromstring(page.text)
    assert not document.xpath('//input[@value="course-a" and @type="checkbox"]')
    assert document.xpath('//article[contains(@class, "training-card--historical")][contains(., "Szkolenie A")]')
    assert env.post(["course-a"]).status_code == 400
    assert json.loads(env.row()["selected_trainings"]) == []
    assert json.loads(env.row()["data_json"]["wybor_szkolen"]) == []


def test_past_training_date_obeys_catalog_and_recruitment_controls(picker_env):
    env = picker_env
    assert env.unlock()
    with env.repo.session_factory() as db:
        form = db.get(Form, env.form_id)
        definition = deepcopy(form.definition_json)
        field = definition["documents"][0]["fields"][1]
        next(item for item in field["catalog"] if item["id"] == "course-b")["dates"] = [
            {"start_date": "2020-01-01"}
        ]
        form.definition_json = definition
        db.commit()

    page = html.fromstring(env.client.get(env.url).text)
    assert page.xpath('//input[@type="checkbox" and @value="course-b" and not(@disabled)]')
    assert env.post(["course-a", "course-b"]).status_code == 302
    assert {item["id"] for item in json.loads(env.row()["selected_trainings"])} == {"course-a", "course-b"}

    with env.repo.session_factory() as db:
        db.get(Form, env.form_id).training_selection_open = False
        db.commit()
    assert env.post(["course-a"]).status_code == 409
    assert {item["id"] for item in json.loads(env.row()["selected_trainings"])} == {"course-a", "course-b"}


def test_training_correction_clears_upgrade_marker_and_uses_training_action(picker_env):
    env = picker_env
    assert env.unlock()
    with env.repo.session_factory() as db:
        form = db.get(Form, env.form_id)
        current = deepcopy(form.definition_json)
        current["documents"][0]["fields"][1]["catalog"] = [
            item for item in current["documents"][0]["fields"][1]["catalog"]
            if item["id"] == "course-b"
        ]
        form.definition_json = current
        submission = db.get(FormSubmission, env.row()["id"])
        data = dict(submission.data_json or {})
        data["_form_version_upgrade"] = {
            "old_version_id": submission.form_version_id,
            "new_version_id": submission.form_version_id,
            "missing_fields": [], "invalid_training_ids": ["course-a"],
            "missing_documents": [],
        }
        submission.data_json = data
        db.commit()

    page = env.client.get(env.status_url)
    assert page.status_code == 200
    assert "Wybór szkoleń wymaga aktualizacji." in page.text
    assert "Formularz został zaktualizowany. Przed kontynuowaniem uzupełnij wymagane dane." not in page.text
    assert html.fromstring(page.text).xpath('//a[contains(@href, "/trainings") and normalize-space()="Wybierz szkolenia"]')

    assert env.post(["course-b"]).status_code == 302
    with env.repo.session_factory() as db:
        submission = db.get(FormSubmission, env.row()["id"])
        assert submission.data_json["_form_version_upgrade"]["invalid_training_ids"] == []
        rows = {row.training_id: row.status for row in db.query(SubmissionTraining).filter_by(
            submission_id=submission.id).all()}
        assert rows == {"course-a": "unselected", "course-b": "selected"}
    refreshed = env.client.get(env.status_url)
    assert refreshed.status_code == 200
    assert "Wybór szkoleń wymaga aktualizacji." not in refreshed.text
    assert "Formularz został zaktualizowany. Przed kontynuowaniem uzupełnij wymagane dane." not in refreshed.text

    env.definition["documents"].append({
        "id": "agreement", "label": "Umowa", "kind": "generated_pdf",
        "template_html": "<p>{{ training.name }}</p>", "repeat_over": "selected_trainings",
        "repeat_item_alias": "training", "filename_pattern": "agreement-{training_id}.pdf",
    })
    env.definition["workflow"]["steps"].append({
        "id": "agreement", "status": "AGREEMENT_READY", "stage_type": "document",
        "type": "document", "document_lifecycle": "composite", "document_id": "agreement",
        "next": "done",
    })
    with env.repo.session_factory() as db:
        db.get(FormVersion, env.row()["form_version_id"]).definition_json = deepcopy(env.definition)
        submission = db.get(FormSubmission, env.row()["id"])
        data = dict(submission.data_json)
        data["_form_version_upgrade"] = {**data["_form_version_upgrade"], "missing_fields": ["obsolete"]}
        submission.data_json = data
        db.commit()
    env.repo.update(env.public_id, {"workflow_step": "agreement", "workflow_stage": "agreement",
                                     "process_status": "AGREEMENT_READY"})
    ready = html.fromstring(env.client.get(env.status_url).text)
    assert not ready.xpath('//*[contains(text(), "Formularz został zaktualizowany")]')
    generate = ready.xpath('//form[contains(@action, "/agreement/generate/agreement")]')
    assert generate
    assert env.client.post(generate[0].action, data={
        "csrf_token": env.csrf, "access_token": env.row()["access_token"],
    }).status_code == 302
    generated = html.fromstring(env.client.get(env.status_url).text)
    downloads = generated.xpath('//a[contains(@href, "/agreement/download/")]/@href')
    assert downloads and env.client.get(downloads[0]).status_code == 200
    assert env.document.upload(env.row(), env.definition, "agreement", env.file(), instance="course-b")["is_valid"]


def test_closed_after_render_rejects_post_and_keeps_readonly_selection(picker_env):
    env = picker_env
    assert env.unlock()
    before = env.row()["selected_trainings"]
    with env.repo.session_factory() as db:
        db.get(Form, env.form_id).training_selection_open = False
        db.commit()
    assert env.post(["course-a", "course-b"]).status_code == 409
    assert env.row()["selected_trainings"] == before
    page = env.client.get(env.status_url)
    assert "Wybór szkoleń jest zamknięty." in page.text
    doc = html.fromstring(page.text)
    assert not doc.xpath('//input[@type="checkbox" and @value="course-a"]')
    assert doc.xpath('//input[@type="hidden" and @value="course-a" and @data-training-price]')
    assert not doc.xpath('//button[@data-training-submit]')


@pytest.mark.parametrize("ids,message", [(["outside"], "nie jest już dostępne"), ([], "co najmniej jedno")])
def test_invalid_selection_is_atomic(picker_env, ids, message):
    env = picker_env
    assert env.unlock()
    before = env.row()["selected_trainings"]
    response = env.post(ids)
    assert response.status_code == 400 and message in response.text
    assert env.row()["selected_trainings"] == before


def test_current_catalog_and_versioned_limit_checked_on_post(picker_env):
    env = picker_env
    assert env.unlock()
    with env.repo.session_factory() as db:
        form = db.get(Form, env.form_id)
        definition = deepcopy(form.definition_json)
        definition["documents"][0]["fields"][1]["catalog"][1]["price"] = "3000"
        form.definition_json = definition
        db.commit()
    before = env.row()["selected_trainings"]
    response = env.post(["course-a", "course-b"])
    assert response.status_code == 400 and "przekracza limit" in response.text
    assert env.row()["selected_trainings"] == before


def test_forged_post_with_two_trainings_from_one_selection_group_is_rejected(picker_env):
    env = picker_env
    assert env.unlock()
    with env.repo.session_factory() as db:
        form = db.get(Form, env.form_id)
        definition = deepcopy(form.definition_json)
        catalog = definition["documents"][0]["fields"][1]["catalog"]
        for training in catalog:
            training["selection_group"] = "Pierwsza pomoc"
        form.definition_json = definition
        db.commit()

    before = env.row()["selected_trainings"]
    response = env.post(["course-a", "course-b"])

    assert response.status_code == 400
    assert "Możesz wybrać tylko jeden termin szkolenia „Pierwsza pomoc”." in response.text
    assert env.row()["selected_trainings"] == before

    page = env.client.get(env.status_url)
    doc = html.fromstring(page.text)
    assert len(doc.xpath('//input[@data-selection-group="Pierwsza pomoc"]')) == 2


@pytest.mark.parametrize("status,locked", [("locked", True), ("agreement_signed_by_office", False)])
def test_locked_training_and_signed_history_survive_other_changes(picker_env, status, locked):
    env = picker_env
    assert env.unlock()
    with env.repo.session_factory() as db:
        row = db.query(SubmissionTraining).filter_by(training_id="course-a").one()
        row.status, row.is_locked = status, locked
        file = SubmissionFile(submission_id=row.submission_id, public_submission_id=env.public_id,
            form_slug=env.row()["form_slug"], filename="historical-agreement.pdf", document_type="agreement_signed_by_office",
            document_id="agreement", training_key="course-a", signed=True, status="signed", storage_path="history/agreement.pdf")
        db.add(file)
        db.commit()
    response = env.post(["course-b"])
    assert response.status_code == 400 and "zablokowanego" in response.text
    assert env.post(["course-a", "course-b"]).status_code == 302
    with env.repo.session_factory() as db:
        file = db.query(SubmissionFile).filter_by(filename="historical-agreement.pdf").one()
        assert file.status == "signed"
        assert db.query(SubmissionTraining).filter_by(training_id="course-a").one().status == status
    doc = html.fromstring(env.client.get(env.status_url).text)
    assert not doc.xpath('//input[@type="checkbox" and @value="course-a"]')
    assert doc.xpath('//input[@type="hidden" and @value="course-a" and @data-training-price]')


def test_inactive_contracted_training_is_rendered_only_in_history(picker_env):
    env = picker_env
    assert env.unlock()
    with env.repo.session_factory() as db:
        row = db.query(SubmissionTraining).filter_by(training_id="course-a").one()
        row.status = "agreement_signed_by_office"
        row.is_locked = True
        form = db.get(Form, env.form_id)
        definition = deepcopy(form.definition_json)
        definition["documents"][0]["fields"][1]["catalog"][0]["active"] = False
        form.definition_json = definition
        db.commit()

    page = html.fromstring(env.client.get(env.status_url).text)
    history = page.xpath('//details[contains(@class, "training-picker__history")]')
    assert len(history) == 1
    assert len(history[0].xpath('.//input[@type="hidden" and @value="course-a" and @data-training-price]')) == 1
    assert not page.xpath('//input[@type="checkbox" and @value="course-a"]')
    assert page.xpath('//input[@type="checkbox" and @value="course-b"]')


def test_access_and_csrf(picker_env):
    env = picker_env
    assert env.unlock()
    url = env.url.split("?")[0]
    assert env.client.get(url).status_code == 404
    assert env.client.post(url, data={"csrf_token": env.csrf}).status_code == 404
    assert env.client.post(url + "?token=wrong", data={"csrf_token": env.csrf}).status_code == 404
    assert env.client.post(env.url, data={"wybor_szkolen": "course-b"}).status_code == 400
    assert env.client.post(env.url.replace(env.public_id, "different-id"), data={"csrf_token": env.csrf}).status_code == 404


def test_dependent_signed_declaration_requires_new_revision_without_deleting_file(picker_env):
    env = picker_env
    document = env.definition["documents"][0]
    document["builder_document"]["blocks"][0]["content"] += " {% for t in selected_trainings %}{{ t.name }}{% endfor %}"
    with env.repo.session_factory() as db:
        db.get(FormVersion, env.row()["form_version_id"]).definition_json = deepcopy(env.definition)
        db.commit()
    assert env.document.upload(env.row(), env.definition, "paper", env.file())["completed"]
    signed_snapshot = deepcopy(env.row()["data_json"]["_signed_declaration_snapshot"])
    old_files = env.services.submission_document_service.list_documents(env.public_id)
    assert env.post(["course-a", "course-b"]).status_code == 302
    assert env.state()["substate"] == "collect_data"
    assert not env.row()["declaration_signature_valid"]
    assert "_signed_declaration_snapshot" not in env.row()["data_json"]
    assert env.row()["data_json"]["_declaration_signature_history"][-1]["document_sha256"] == signed_snapshot["document_sha256"]
    files = env.services.submission_document_service.list_documents(env.public_id)
    assert {f["filename"] for f in files} == {f["filename"] for f in old_files}
    assert all(f["status"] == "superseded" for f in files)
    saved = env.document.save_fields(env.row(), env.definition, "paper", MultiDict({"deklaracja_18_lat": "Tak",
        "wybor_szkolen": ["course-a", "course-b"], "declaration_note": "Dane"}))
    assert saved.success, saved.errors
    assert env.state()["generated_filename"] not in {f["filename"] for f in old_files}
    assert {x["id"] for x in env.generated[-1]["context"]["selected_trainings"]} == {"course-a", "course-b"}


def test_added_training_gets_agreement_without_regenerating_signed_training(picker_env):
    env = picker_env
    assert env.document.upload(env.row(), env.definition, "paper", env.file())["completed"]
    env.definition["documents"].append({"id": "agreement", "label": "Umowa", "kind": "generated_pdf",
        "template_html": "<p>{{ training.name }}</p>", "repeat_over": "selected_trainings", "repeat_item_alias": "training",
        "filename_pattern": "agreement-{training_id}.pdf"})
    env.definition["workflow"]["steps"].append({"id": "contracts", "admin_label": "Umowy", "user_label": "Umowy",
        "status": "AGREEMENT_WAITING_FOR_BENEFICIARY_SIGNATURE", "stage_type": "document", "type": "document",
        "document_lifecycle": "composite", "document_id": "agreement", "next": "done",
        "document_options": {"participant_signature": True, "office_signature": True}})
    with env.repo.session_factory() as db:
        db.get(FormVersion, env.row()["form_version_id"]).definition_json = deepcopy(env.definition)
        db.commit()
    env.repo.update(env.public_id, {"workflow_stage": "contracts", "workflow_step": "contracts"})
    env.document.start(env.row(), env.definition)
    assert env.document.upload(env.row(), env.definition, "contracts", env.file(), instance="course-a")["result"] == "SIGNATURE_PRESENT"
    from services.documents.document_workflow_service import document_step_state
    old_state = document_step_state(env.row(), "contracts")
    old_instance = deepcopy(old_state["documents"]["agreement"]["instances"]["course-a"])
    old_files = {f["filename"]: deepcopy(f) for f in env.services.submission_document_service.list_documents(env.public_id)}
    count = len(env.generated)
    assert env.post(["course-a", "course-b"]).status_code == 302
    env.document.start(env.row(), env.definition)
    state = document_step_state(env.row(), "contracts")
    assert {f["training_key"] for f in state["documents"]["agreement"]["files"]} == {"course-a", "course-b"}
    assert state["documents"]["agreement"]["instances"]["course-a"] == old_instance
    assert len(env.generated) == count + 1
    assert env.generated[-1]["context"]["training"]["id"] == "course-b"
    current_files = {f["filename"]: f for f in env.services.submission_document_service.list_documents(env.public_id)}
    for filename, old in old_files.items():
        assert current_files[filename]["status"] == old["status"]
        assert current_files[filename]["checksum_sha256"] == old["checksum_sha256"]


def test_composite_agreement_generates_only_new_training_and_keeps_both_downloads(picker_env):
    env = picker_env
    assert env.unlock()
    env.definition["documents"].append({
        "id": "agreement", "label": "Umowa", "kind": "generated_pdf",
        "template_html": "<p>{{ training.name }}</p>", "repeat_over": "selected_trainings",
        "repeat_item_alias": "training", "filename_pattern": "agreement-{training_id}.pdf",
    })
    env.definition["workflow"]["steps"].append({
        "id": "agreement", "admin_label": "Umowy", "user_label": "Umowy",
        "status": "AGREEMENT_READY", "stage_type": "document", "type": "document",
        "document_lifecycle": "composite", "document_id": "agreement", "next": "done",
    })
    with env.repo.session_factory() as db:
        db.get(FormVersion, env.row()["form_version_id"]).definition_json = deepcopy(env.definition)
        db.commit()
    env.repo.update(env.public_id, {"workflow_step": "agreement", "workflow_stage": "agreement",
                                     "process_status": "AGREEMENT_READY"})

    # Given A is selected and no agreement exists, the participant can generate A.
    initial_view = env.document.view(env.row(), env.definition)
    assert initial_view["can_generate"] is True
    assert {file["instance"] for file in initial_view["files"] if file["pending_generation"]} == {"course-a"}
    token = env.row()["access_token"]
    retry_url = f"/document-steps/{env.row()['form_slug']}/{env.public_id}/agreement/retry"
    assert env.client.post(retry_url, data={"csrf_token": env.csrf, "access_token": token}).status_code == 302
    first_file = env.document.view(env.row(), env.definition)["files"][0]["filename"]
    first_count = len(env.generated)
    assert first_file and first_count > 0

    # When B is added, A remains downloadable and B waits for generation.
    assert env.post(["course-a", "course-b"]).status_code == 302
    pending_view = env.document.view(env.row(), env.definition)
    assert pending_view["can_generate"] is True
    assert {file["instance"] for file in pending_view["files"] if file["pending_generation"]} == {"course-b"}
    assert next(file for file in pending_view["files"] if file["instance"] == "course-a")["filename"] == first_file
    pending_page = html.fromstring(env.client.get(env.status_url).text)
    assert pending_page.xpath('//a[contains(@href, "/agreement/download/")]')
    generate_form = pending_page.xpath('//form[contains(@action, "/agreement/generate/agreement")]')
    assert generate_form and "Wygeneruj dokument" in generate_form[0].text_content()

    # When the participant generates again, only B is rendered and both PDFs stay available.
    assert env.client.post(generate_form[0].action, data={"csrf_token": env.csrf, "access_token": token}).status_code == 302
    assert len(env.generated) == first_count + 1
    assert env.generated[-1]["context"]["training"]["id"] == "course-b"
    files = env.document.view(env.row(), env.definition)["files"]
    filenames = {file["instance"]: file["filename"] for file in files}
    assert filenames["course-a"] == first_file
    assert filenames["course-b"] and filenames["course-b"] != first_file
    assert env.document.view(env.row(), env.definition)["can_generate"] is False
    agreements = {item["id"]: item for item in json.loads(env.row()["training_agreements"])}
    assert set(agreements) == {"course-a", "course-b"}
    assert all(agreements[key]["filename"] == filename for key, filename in filenames.items())
    assert all(agreements[key]["training_id"] == key and agreements[key]["number"]
               and agreements[key]["generated_at"] for key in filenames)
    stored = [file for file in env.services.submission_document_service.list_documents(env.public_id)
              if file["document_id"] == "agreement" and not file["signed"]]
    assert {file["training_key"] for file in stored} == {"course-a", "course-b"}
    final_page = html.fromstring(env.client.get(env.status_url).text)
    links = final_page.xpath('//a[contains(@href, "/agreement/download/")]/@href')
    assert len(links) == 2
    assert all(env.client.get(link).status_code == 200 for link in links)


def test_completed_workflow_reopens_contract_for_new_training_with_old_course_unavailable(composite_env):
    env = composite_env()
    configure_document_fields(env)
    env.definition["documents"][0]["fields"][1]["catalog"].append(
        {"id": "course-b", "name": "Szkolenie B", "price": "200", "capacity": 10})
    env.definition["documents"].append({
        "id": "agreement", "label": "Umowa", "kind": "generated_pdf",
        "template_html": "<p>{{ training.name }}</p>", "repeat_over": "selected_trainings",
        "repeat_item_alias": "training", "filename_pattern": "agreement-{training_id}.pdf",
    })
    env.definition["workflow"]["steps"].append({
        "id": "contracts", "status": "AGREEMENT_READY", "stage_type": "document",
        "type": "document", "document_lifecycle": "composite", "document_id": "agreement",
        "next": "done", "document_options": {"participant_signature": True, "office_signature": True},
    })
    with env.repo.session_factory() as db:
        db.get(Form, env.form_id).definition_json = deepcopy(env.definition)
        db.get(FormVersion, env.row()["form_version_id"]).definition_json = deepcopy(env.definition)
        db.commit()
    env.enter()
    with env.repo.session_factory() as db:
        env.services.submission_training_service.save(
            db, db.get(FormSubmission, env.row()["id"]), env.definition["documents"][0]["fields"][1],
            ["course-a"], advance_workflow=False)
        db.commit()
    saved = env.document.save_fields(env.row(), env.definition, "paper", MultiDict({
        "deklaracja_18_lat": "Tak", "wybor_szkolen": "course-a", "declaration_note": "Dane"}))
    assert saved.success, saved.errors
    env.app.config.update(PUBLIC_CSRF_ENABLED=True, WTF_CSRF_ENABLED=True)
    env.client = env.app.test_client()
    env.url = f"/submissions/{env.public_id}/trainings?token={env.row()['access_token']}"
    env.status_url = f"/do-podpisania?submission_id={env.public_id}&token={env.row()['access_token']}"
    env.csrf = html.fromstring(env.client.get(env.status_url).text).xpath('//input[@name="csrf_token"]/@value')[0]
    env.post = lambda ids: env.client.post(env.url, data={"csrf_token": env.csrf, "wybor_szkolen": ids})
    assert env.document.upload(env.row(), env.definition, "paper", env.file())["completed"]
    env.repo.update(env.public_id, {"workflow_step": "contracts", "workflow_stage": "contracts",
                                    "process_status": "AGREEMENT_READY"})
    env.document.start(env.row(), env.definition)
    assert env.document.upload(env.row(), env.definition, "contracts", env.file(), instance="course-a")["is_valid"]
    env.verification["signature_count"] = 2
    assert env.document.upload(env.row(), env.definition, "contracts",
        env.file(b"\n% participant signature\n\n% office signature\n"), signer="office",
        instance="course-a")["is_valid"]
    assert env.row()["workflow_step"] == "done"
    with env.repo.session_factory() as db:
        old_row = db.query(SubmissionTraining).filter_by(training_id="course-a").one()
        old_status = old_row.status
        old_files = {file.id: (file.filename, file.status, file.agreement_number, file.storage_path)
                     for file in db.query(SubmissionFile).filter_by(submission_id=old_row.submission_id,
                                                                      training_key="course-a").all()}
        form = db.get(Form, env.form_id)
        definition = deepcopy(form.definition_json)
        definition["documents"][0]["fields"][1]["catalog"][0]["capacity"] = 0
        form.definition_json = definition
        db.commit()
    assert old_files
    with env.repo.session_factory() as db:
        assert {file.id for file in db.query(SubmissionFile).filter_by(training_key="course-a").all()} == set(old_files)

    page = html.fromstring(env.client.get(env.status_url).text)
    with env.repo.session_factory() as db:
        assert {file.id for file in db.query(SubmissionFile).filter_by(training_key="course-a").all()} == set(old_files)
    assert not page.xpath('//input[@type="checkbox" and @value="course-a"]')
    assert page.xpath('//input[@type="hidden" and @value="course-a" and @data-training-price]')
    assert env.post(["course-a", "course-b"]).status_code == 302
    assert env.row()["workflow_step"] == "contracts"
    with env.repo.session_factory() as db:
        assert {file.id for file in db.query(SubmissionFile).filter_by(training_key="course-a").all()} == set(old_files)
    pending = env.document.view(env.row(), env.definition)
    assert {file["instance"] for file in pending["files"] if file["pending_generation"]} == {"course-b"}
    assert "Wszystkie wymagane podpisane umowy zostały wgrane" not in env.client.get(env.status_url).text
    count = len(env.generated)
    env.document.generate_group_document(env.row(), env.definition, "contracts", "agreement")
    assert len(env.generated) == count + 1
    assert env.generated[-1]["context"]["training"]["id"] == "course-b"
    assert env.document.upload(env.row(), env.definition, "contracts", env.file(), instance="course-b")["is_valid"]
    assert env.document.view(env.row(), env.definition, signer="office")["files"][1]["can_upload"]
    assert env.document.upload(env.row(), env.definition, "contracts",
        env.file(b"\n% participant signature\n\n% office signature\n"), signer="office",
        instance="course-b")["is_valid"]
    with env.repo.session_factory() as db:
        assert db.query(SubmissionTraining).filter_by(training_id="course-a").one().status == old_status
        assert {file.id: (file.filename, file.status, file.agreement_number, file.storage_path)
                for file in db.query(SubmissionFile).filter_by(training_key="course-a").all()} == old_files


def test_legacy_completed_status_reopens_agreement_generation(picker_env):
    env = picker_env
    assert env.unlock()
    definition = deepcopy(env.definition)
    definition.pop("workflow")
    definition["documents"].append({
        "id": "training_agreement", "enabled": True, "template_html": "<p>{{ training.name }}</p>"})
    with env.repo.session_factory() as db:
        db.get(FormVersion, env.row()["form_version_id"]).definition_json = definition
        submission = db.get(FormSubmission, env.row()["id"])
        submission.workflow_step = submission.workflow_stage = "done"
        submission.process_status = "PROCESS_COMPLETED"
        submission.agreement_required = "Tak"
        db.commit()
    assert env.post(["course-a", "course-b"]).status_code == 302
    assert env.row()["process_status"] == "AGREEMENT_READY"


def test_removed_current_catalog_id_and_disabled_configuration_rejected(picker_env):
    env = picker_env
    assert env.unlock()
    with env.repo.session_factory() as db:
        form = db.get(Form, env.form_id)
        definition = deepcopy(form.definition_json)
        definition["documents"][0]["fields"][1]["catalog"].pop()
        form.definition_json = definition
        db.commit()
    assert env.post(["course-a", "course-b"]).status_code == 400
    with env.repo.session_factory() as db:
        version = db.get(FormVersion, env.row()["form_version_id"])
        definition = deepcopy(version.definition_json)
        definition["documents"][0]["fields"][1]["enabled"] = False
        version.definition_json = definition
        db.commit()
    assert env.post(["course-a"]).status_code == 409
    doc = html.fromstring(env.client.get(env.status_url).text)
    assert doc.xpath('//input[@type="hidden" and @value="course-a" and @data-training-price]')


def test_unselection_after_declaration_signature_keeps_row_history(picker_env):
    env = picker_env
    assert env.unlock()
    assert env.post(["course-b"]).status_code == 302
    assert [item["id"] for item in json.loads(env.row()["selected_trainings"])] == ["course-b"]
    with env.repo.session_factory() as db:
        row = db.query(SubmissionTraining).filter_by(training_id="course-a").one()
        assert row.status == "unselected" and row.unselected_at


def test_admin_removed_training_is_selectable_again_in_participant_panel(picker_env):
    from services.training_management_service import TrainingManagementService

    env = picker_env
    assert env.unlock()
    with env.repo.session_factory() as db:
        form = db.get(Form, env.form_id)
        row = db.query(SubmissionTraining).filter_by(training_id="course-a").one()
        original_id = row.id
        assert TrainingManagementService().remove_participation(
            db, form, "course-a", row.id, actor_id=None, reason="Korekta administracyjna")
        db.commit()
    page = html.fromstring(env.client.get(env.status_url).text)
    assert page.xpath('//input[@type="checkbox" and @value="course-a" and not(@disabled)]')
    assert env.post(["course-a"]).status_code == 302
    with env.repo.session_factory() as db:
        rows = db.query(SubmissionTraining).filter_by(training_id="course-a").all()
        assert len(rows) == 1 and rows[0].id == original_id
        assert rows[0].status == "selected"
    assert [item["id"] for item in json.loads(env.row()["selected_trainings"])] == ["course-a"]


def test_removed_training_new_agreement_stays_in_sync_across_panels(picker_env):
    from services.training_management_service import TrainingManagementService

    env = picker_env
    assert env.unlock()
    env.definition["documents"].append({
        "id": "agreement", "label": "Umowa", "kind": "generated_pdf",
        "template_html": "<p>{{ training.name }}</p>", "repeat_over": "selected_trainings",
        "repeat_item_alias": "training", "filename_pattern": "agreement-{training_id}.pdf",
    })
    env.definition["workflow"]["steps"].append({
        "id": "contracts", "status": "AGREEMENT_READY", "stage_type": "document",
        "type": "document", "document_lifecycle": "composite", "document_id": "agreement",
        "next": "done", "document_options": {"participant_signature": True, "office_signature": True},
    })
    with env.repo.session_factory() as db:
        db.get(Form, env.form_id).definition_json = deepcopy(env.definition)
        db.get(FormVersion, env.row()["form_version_id"]).definition_json = deepcopy(env.definition)
        db.commit()
    env.repo.update(env.public_id, {"workflow_step": "contracts", "workflow_stage": "contracts",
                                    "process_status": "AGREEMENT_READY"})
    env.document.start(env.row(), env.definition)
    old_filename = env.document.view(env.row(), env.definition)["files"][0]["filename"]

    def assert_panels(label):
        with env.repo.session_factory() as db:
            form = db.get(Form, env.form_id)
            participant = TrainingManagementService().participants(db, form, "course-a", include_pii=False)[0]
            assert participant["agreement_stage_label"] == label
        page = html.fromstring(env.client.get(env.status_url).text)
        card = page.xpath('//li[@data-document-key="agreement::course-a"]')
        assert card and label in card[0].text_content()

    assert_panels("Oczekuje na podpis uczestnika")
    with env.repo.session_factory() as db:
        form = db.get(Form, env.form_id)
        row = db.query(SubmissionTraining).filter_by(training_id="course-a").one()
        original_id = row.id
        assert TrainingManagementService().remove_participation(
            db, form, "course-a", row.id, actor_id=None, reason="Korekta administracyjna")
        db.commit()
    assert env.post(["course-a"]).status_code == 302
    with env.repo.session_factory() as db:
        row = db.query(SubmissionTraining).filter_by(training_id="course-a").one()
        assert row.id == original_id and row.status == "selected" and row.agreement_file_id is None
        assert db.query(SubmissionTraining).filter_by(training_id="course-a").count() == 1
    assert_panels("Oczekuje na wygenerowanie umowy")
    assert old_filename not in [file["filename"] for file in env.document.view(env.row(), env.definition)["files"]]
    env.document.generate_group_document(env.row(), env.definition, "contracts", "agreement")
    new_filename = env.document.view(env.row(), env.definition)["files"][0]["filename"]
    assert new_filename and new_filename != old_filename
    stored_agreements = [file for file in env.services.submission_document_service.list_documents(env.public_id)
                         if file["filename"] in {old_filename, new_filename}]
    assert len({file["agreement_number"] for file in stored_agreements}) == 2
    assert_panels("Oczekuje na podpis uczestnika")
    page = html.fromstring(env.client.get(env.status_url).text)
    download = page.xpath('//li[@data-document-key="agreement::course-a"]//a[contains(@href, "/download/")]/@href')
    assert download and env.client.get(download[0]).status_code == 200
    assert env.document.upload(env.row(), env.definition, "contracts", env.file(), instance="course-a")["is_valid"]
    assert_panels("Oczekuje na podpis urzędu")
    env.verification["signature_count"] = 2
    assert env.document.upload(env.row(), env.definition, "contracts",
        env.file(b"\n% participant signature\n\n% office signature\n"),
        signer="office", instance="course-a")["is_valid"]
    assert_panels("Umowa podpisana przez urząd")
    files = env.services.submission_document_service.list_documents(env.public_id)
    assert any(file["filename"] == old_filename and file["status"] == "superseded" for file in files)


@pytest.mark.parametrize("expression,dependent", [("{{ submission.first_name }}", False),
    ("{{ submission['wybor_szkolen'] }}", True), ("{{ data_json.wybor_szkolen }}", True)])
def test_declaration_dependencies_distinguish_training_from_other_fields(picker_env, expression, dependent):
    env = picker_env
    env.definition["documents"][0]["builder_document"]["blocks"][0]["content"] = expression
    with env.repo.session_factory() as db:
        db.get(FormVersion, env.row()["form_version_id"]).definition_json = deepcopy(env.definition)
        db.commit()
    assert env.unlock()
    before = deepcopy(env.state())
    assert env.post(["course-a", "course-b"]).status_code == 302
    assert (env.state()["substate"] == "collect_data") is dependent
    if not dependent:
        assert env.state() == before


def test_document_fields_cannot_bypass_closed_recruitment(picker_env):
    env = picker_env
    # An unsigned, unconfirmed declaration is still in its data collection stage.
    with env.repo.session_factory() as db:
        model = db.get(FormSubmission, env.row()["id"])
        states = deepcopy(model.document_states)
        states["workflow_documents"]["paper"] = {"document_id": "declaration", "substate": "collect_data"}
        model.document_states = states
        db.get(Form, env.form_id).training_selection_open = False
        db.commit()
    before = env.row()["selected_trainings"]
    page = html.fromstring(env.client.get(env.status_url).text)
    assert not page.xpath('//form[@data-training-picker]')
    assert env.client.get(env.url).status_code == 403
    url = f"/document-steps/{env.row()['form_slug']}/{env.public_id}/paper/fields?token={env.row()['access_token']}"
    response = env.client.post(url, data={"csrf_token": env.csrf, "deklaracja_18_lat": "Tak",
        "wybor_szkolen": ["course-a", "course-b"], "declaration_note": "Dane", "document_action": "save"})
    assert response.status_code in {302, 303}
    assert env.row()["selected_trainings"] == before
