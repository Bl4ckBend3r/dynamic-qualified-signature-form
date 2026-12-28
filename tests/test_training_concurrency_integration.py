from __future__ import annotations

import json
import os
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from copy import deepcopy
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select
from werkzeug.security import generate_password_hash

from database import create_session_factory
from models import Base, Form, FormSubmission, FormVersion, SubmissionTraining, User
from services.submission_training_service import (
    SubmissionTrainingService,
    TrainingSelectionError,
    lock_form_seats,
    occupied_seats,
    reject_limit_below_occupied,
)
from services.training_management_service import TrainingManagementService


DATABASES = [
    ("postgresql", os.getenv("P3_POSTGRES_TEST_URL", "")),
    ("mariadb", os.getenv("P3_MARIADB_TEST_URL", "")),
]


def _database_parameters():
    return [pytest.param(url, id=name, marks=pytest.mark.skipif(not url, reason=f"{name} integration URL is not configured")) for name, url in DATABASES]


def _run_capacity_scenario(database_url: str, *, capacity: int, attempts: int, prelocked: int = 0) -> tuple[int, int]:
    session_factory = create_session_factory(database_url)
    slug = f"p3-concurrency-{uuid.uuid4().hex}"
    training_id = "last-seat-training"
    public_ids = []
    with session_factory() as db:
        db.add(Form(slug=slug, name="Synthetic concurrency form", definition_json={}))
        db.flush()
        for index in range(prelocked + attempts):
            public_id = f"CONC-{uuid.uuid4().hex}"
            agreement_id = f"agreement-{index}"
            agreement = {
                "id": agreement_id,
                "training_id": training_id,
                "training": {"id": training_id, "name": "Synthetic training", "price": "1.00", "capacity": capacity},
            }
            submission = FormSubmission(
                submission_id=public_id,
                form_slug=slug,
                form_name="Synthetic concurrency form",
                data_json={},
                selected_trainings="[]",
                training_agreements=json.dumps([agreement]),
            )
            db.add(submission)
            db.flush()
            locked = index < prelocked
            db.add(
                SubmissionTraining(
                    submission_id=submission.id,
                    training_id=training_id,
                    training_name_snapshot="Synthetic training",
                    training_price_snapshot="1.00",
                    training_snapshot={"id": training_id, "name": "Synthetic training", "price": "1.00", "capacity": capacity},
                    status="agreement_uploaded_by_beneficiary" if locked else "selected",
                    is_locked=locked,
                    agreement_id=agreement_id,
                )
            )
            if not locked:
                public_ids.append((public_id, agreement_id))
        db.commit()

    start = threading.Event()

    def reserve(item: tuple[str, str]) -> bool:
        start.wait(timeout=10)
        with session_factory() as db:
            submission = db.execute(select(FormSubmission).where(FormSubmission.submission_id == item[0])).scalar_one()
            try:
                SubmissionTrainingService().lock_for_agreement(db, submission, item[1])
                db.commit()
                return True
            except TrainingSelectionError:
                db.rollback()
                return False

    with ThreadPoolExecutor(max_workers=min(20, attempts)) as pool:
        futures = [pool.submit(reserve, item) for item in public_ids]
        start.set()
        successes = sum(1 for future in futures if future.result(timeout=60))

    with session_factory() as db:
        locked_count = db.execute(
            select(func.count()).select_from(SubmissionTraining).join(FormSubmission).where(
                FormSubmission.form_slug == slug,
                SubmissionTraining.training_id == training_id,
                SubmissionTraining.is_locked.is_(True),
            )
        ).scalar_one()
        duplicate_count = db.execute(
            select(func.count()).select_from(
                select(SubmissionTraining.submission_id, SubmissionTraining.training_id)
                .join(FormSubmission)
                .where(FormSubmission.form_slug == slug)
                .group_by(SubmissionTraining.submission_id, SubmissionTraining.training_id)
                .having(func.count() > 1)
                .subquery()
            )
        ).scalar_one()
    assert duplicate_count == 0
    return successes, locked_count


@pytest.mark.parametrize("database_url", _database_parameters())
def test_ten_participants_competing_for_one_seat(database_url):
    successes, locked = _run_capacity_scenario(database_url, capacity=1, attempts=10)
    assert successes == 1
    assert locked == 1


@pytest.mark.parametrize("database_url", _database_parameters())
def test_fifty_participants_competing_for_twenty_seats_with_existing_occupancy(database_url):
    successes, locked = _run_capacity_scenario(database_url, capacity=20, attempts=50, prelocked=5)
    assert successes == 15
    assert locked == 20


# SEC-045: every operation that changes seats or limits, on SQLite and on the configured servers.
@pytest.fixture(params=["sqlite", *_database_parameters()])
def seats(request, tmp_path):
    url = request.param
    if url == "sqlite":
        url = f"sqlite:///{(tmp_path / 'seats.db').as_posix()}"
        Base.metadata.create_all(create_session_factory(url).kw["bind"])
    result = Seats(create_session_factory(url))
    result.url = url
    return result


class Seats:
    """One synthetic form; each operation runs in the session it is given, without committing."""

    def __init__(self, factory):
        self.factory = factory
        self.slug = f"seats-{uuid.uuid4().hex}"
        with factory() as db:
            user = User(email=f"{self.slug}@example.com", password_hash="x", role="super_admin")
            db.add_all([user, Form(slug=self.slug, name="Synthetic", definition_json=self.catalog({}))])
            db.commit()
            self.user_id = user.id

    @staticmethod
    def catalog(limits):
        return {"documents": [{"id": "declaration", "fields": [{
            "type": "training_selection", "name": "selected_trainings",
            "catalog": [{"id": key, "name": f"Training {key}", "price": "1.00", "capacity": limit}
                        for key, limit in limits.items()]}]}]}

    def limits(self, **limits):
        with self.factory() as db:
            db.scalar(select(Form).where(Form.slug == self.slug)).definition_json = self.catalog(limits)
            db.commit()

    def submission(self, *trainings, taken=False, archived=False, stored_limit=3):
        with self.factory() as db:
            row = FormSubmission(
                submission_id=uuid.uuid4().hex, form_slug=self.slug, form_name="Synthetic", data_json={},
                selected_trainings="[]",
                training_agreements=json.dumps([{"id": f"agreement-{key}", "training_id": key} for key in trainings]),
                deleted_at=datetime.now(timezone.utc) if archived else None,
                deleted_by_user_id=self.user_id if archived else None,
            )
            db.add(row)
            db.flush()
            for key in trainings:
                db.add(SubmissionTraining(
                    submission_id=row.id, training_id=key, training_name_snapshot=f"Training {key}",
                    training_price_snapshot="1.00", training_snapshot={"id": key, "capacity": stored_limit},
                    status="agreement_uploaded_by_beneficiary" if taken else "agreement_generated",
                    is_locked=taken, agreement_id=f"agreement-{key}"))
            db.commit()
            return row.id

    def get(self, db, pk):
        return db.execute(select(FormSubmission).where(FormSubmission.id == pk)
                          .execution_options(include_deleted_submissions=True)).scalar_one()

    def upload(self, db, pk, key="a"):
        SubmissionTrainingService().lock_for_agreement(db, self.get(db, pk), f"agreement-{key}")

    def restore(self, db, pk):
        form = lock_form_seats(db, self.slug)
        submission = db.execute(select(FormSubmission).where(FormSubmission.id == pk).with_for_update()
                                .execution_options(include_deleted_submissions=True, populate_existing=True)).scalar_one()
        SubmissionTrainingService().require_seats_for_restore(db, form, submission)
        submission.deleted_at = submission.deleted_by_user_id = None

    def set_limits(self, db, **limits):
        form = lock_form_seats(db, self.slug)
        updated = self.catalog(limits)
        reject_limit_below_occupied(db, self.slug, form.definition_json, updated)
        form.definition_json = updated

    def cancel(self, db, pk, key="a"):
        form = db.scalar(select(Form).where(Form.slug == self.slug))
        row = db.scalar(select(SubmissionTraining).where(
            SubmissionTraining.submission_id == pk, SubmissionTraining.training_id == key))
        TrainingManagementService().cancel_participation(
            db, form, key, row.id, actor_id=self.user_id, reason="Synthetic")

    def run(self, operation, *args, before=None, **kwargs):
        """Commit one operation; False when it was refused."""
        with self.factory() as db:
            # What a real request has already read before it waits for the lock.
            db.execute(select(Form).where(Form.slug == self.slug)).scalar_one()
            db.execute(select(SubmissionTraining).join(FormSubmission).where(
                FormSubmission.form_slug == self.slug)).scalars().all()
            if before:
                before()
            try:
                operation(db, *args, **kwargs)
                db.commit()
                return True
            except TrainingSelectionError:
                db.rollback()
                return False

    def taken(self, key="a"):
        with self.factory() as db:
            return occupied_seats(db, self.slug, key)

    def archived(self, pk):
        with self.factory() as db:
            row = self.get(db, pk)
            assert (row.deleted_at is None) == (row.deleted_by_user_id is None)
            return row.deleted_at is not None

    def overlap(self, first, second, *, commit=True):
        """Run `second` while `first` holds its uncommitted change; returns the result of `second`."""
        ready = threading.Event()
        with self.factory() as db, ThreadPoolExecutor(1) as pool:
            first[0](db, *first[1:-1], **first[-1])
            db.flush()
            waiting = pool.submit(self.run, second[0], *second[1:-1], before=ready.set, **second[-1])
            assert ready.wait(10)
            with pytest.raises(TimeoutError):
                waiting.result(timeout=0.4)
            db.commit() if commit else db.rollback()
            return waiting.result(timeout=30)


def test_current_catalog_limit_wins_over_the_limit_stored_at_selection(seats):
    seats.limits(a=3)
    people = [seats.submission("a") for _ in range(3)]
    assert seats.run(seats.set_limits, a=1)  # Selections alone take no seats.
    assert [seats.run(seats.upload, pk) for pk in people] == [True, False, False]
    assert seats.run(seats.upload, people[0])  # Repeating the upload changes nothing.
    assert seats.taken() == 1
    assert not seats.run(seats.set_limits, a=0)
    assert seats.run(seats.set_limits, a=2)
    assert [seats.run(seats.upload, pk) for pk in people] == [True, True, False]


def test_training_outside_the_catalog_keeps_the_limit_stored_at_selection(seats):
    people = [seats.submission("gone", stored_limit=1) for _ in range(2)]
    assert [seats.run(seats.upload, pk, "gone") for pk in people] == [True, False]
    archived = seats.submission("gone", taken=True, archived=True, stored_limit=1)
    assert not seats.run(seats.restore, archived)


def test_historical_excess_blocks_new_seats_but_not_corrections(seats):
    seats.limits(a=1)
    people = [seats.submission("a", taken=True) for _ in range(3)]
    waiting = seats.submission("a")
    archived = seats.submission("a", taken=True, archived=True)
    assert not seats.run(seats.set_limits, a=0)
    assert seats.run(seats.set_limits, a=1)
    assert seats.run(seats.set_limits, a=2)  # Raised, still below the three taken seats.
    assert not seats.run(seats.upload, waiting) and not seats.run(seats.restore, archived)
    assert seats.taken() == 3
    assert seats.run(seats.cancel, people[0]) and seats.run(seats.cancel, people[1])
    assert seats.run(seats.upload, waiting)
    assert seats.taken() == 2


def test_restore_checks_every_training_and_changes_nothing_when_refused(seats):
    seats.limits(a=2, b=1)
    archived = seats.submission("a", "b", taken=True, archived=True)
    selected_only = seats.submission("b", archived=True)
    other = seats.submission("b", taken=True)
    assert not seats.run(seats.restore, archived)
    assert seats.archived(archived) and (seats.taken("a"), seats.taken("b")) == (0, 1)
    assert seats.run(seats.restore, selected_only) and not seats.archived(selected_only)
    assert seats.run(seats.cancel, other, "b")
    assert seats.run(seats.restore, archived) and not seats.archived(archived)
    assert (seats.taken("a"), seats.taken("b")) == (1, 1)


def test_restore_counts_a_signed_agreement_from_before_the_seat_table(seats):
    seats.limits(a=1)
    archived = seats.submission(archived=True)
    with seats.factory() as db:
        row = seats.get(db, archived)
        row.selected_trainings = json.dumps([{"id": "a", "name": "Training a", "price": "1.00"}])
        row.training_agreements = json.dumps([{"id": "a", "training_id": "a", "signature_valid": True}])
        db.commit()
    seats.submission("a", taken=True)
    assert not seats.run(seats.restore, archived)
    with seats.factory() as db:
        assert db.query(SubmissionTraining).filter_by(submission_id=archived).count() == 0
    assert seats.archived(archived)


@pytest.mark.parametrize("commit", [True, False], ids=["commit", "rollback"])
@pytest.mark.parametrize("pair", ["upload-restore", "restore-upload", "restore-restore",
                                  "lower-upload", "lower-restore", "upload-lower", "restore-lower"])
def test_overlapping_operations_never_exceed_the_limit(seats, pair, commit):
    first, second = pair.split("-")
    seats.limits(a=1)
    operations = {
        "upload": lambda: (seats.upload, seats.submission("a"), {}),
        "restore": lambda: (seats.restore, seats.submission("a", taken=True, archived=True), {}),
        "lower": lambda: (seats.set_limits, {"a": 0}),
    }
    # The second operation succeeds only if the first one was rolled back.
    assert seats.overlap(operations[first](), operations[second](), commit=commit) is not commit
    expected = {"lower": 0}.get(first, 1) if commit else {"lower": 0}.get(second, 1)
    assert seats.taken() == expected


def test_released_seat_is_available_to_an_operation_waiting_for_it(seats):
    seats.limits(a=1)
    holder = seats.submission("a", taken=True)
    assert seats.overlap((seats.cancel, holder, {}), (seats.upload, seats.submission("a"), {}))
    assert seats.taken() == 1


def test_cancelling_during_an_upload_releases_the_seat(seats):
    seats.limits(a=1)
    person = seats.submission("a")
    assert seats.overlap((seats.upload, person, {}), (seats.cancel, person, {}))
    assert seats.taken() == 0


def test_mixed_uploads_and_restores_fill_exactly_the_free_seats(seats):
    seats.limits(a=3)
    work = [(seats.upload, seats.submission("a")) for _ in range(5)]
    work += [(seats.restore, seats.submission("a", taken=True, archived=True)) for _ in range(5)]
    start = threading.Barrier(len(work))
    with ThreadPoolExecutor(len(work)) as pool:
        results = list(pool.map(lambda item: seats.run(*item, before=start.wait), work))
    assert results.count(True) == seats.taken() == 3


# SEC-045: the form and SLA editors save a whole definition, so they must not work on an outdated one.
STEPS = [{"id": "review", "type": "form_submit", "status": "FORM_SUBMITTED", "admin_label": "Formularz", "next": "end"},
         {"id": "end", "type": "end", "status": "PROCESS_COMPLETED", "admin_label": "Koniec"}]


@pytest.fixture(params=["unversioned", "draft"])
def editors(request, seats, tmp_path, form_definition):
    import app as app_module
    from tests.test_admin_panel import AdminTestConfig, InMemoryStorage, login

    class EditorConfig(AdminTestConfig):
        TEMP_DIR = tmp_path / "tmp"
        DATABASE_URL = seats.url

    app = app_module.create_app(config_object=EditorConfig, storage_override=InMemoryStorage(form_definition))
    return Editors(app, seats, login, versioned=request.param == "draft")


class Editors:
    """Two signed-in administrators editing the synthetic form over HTTP."""

    def __init__(self, app, seats, login, *, versioned):
        self.app, self.seats, self.versioned = app, seats, versioned
        with seats.factory() as db:
            form = db.scalar(select(Form).where(Form.slug == seats.slug))
            form.title = "Synthetic"
            catalog = seats.catalog({"a": 3})
            catalog["documents"][0].update(kind="generated_pdf", enabled=True, template_html="<p>Deklaracja</p>")
            catalog["documents"][0]["fields"][0]["max_total_amount"] = "100.00"
            form.definition_json = {**catalog, "title": "Synthetic", "fields": [],
                                    "workflow": {"initial_step": "review", "steps": STEPS}}
            user = db.get(User, seats.user_id)
            user.password_hash, user.is_active, user.is_blocked = generate_password_hash("secret"), True, False
            db.flush()
            if versioned:
                app.extensions["services"].form_version_service.create_initial_version(
                    db, form, actor_id=None, status="draft")
            db.commit()
            self.form_id, email = form.id, user.email
        self.clients = [app.test_client(), app.test_client()]
        for client in self.clients:
            assert login(client, email=email).status_code == 302

    def open(self, page, who=0):
        """The hidden fields a browser would send back from the opened page."""
        html = self.clients[who].get(f"/admin/forms/{self.form_id}/{page}").get_data(as_text=True)
        return {name: match.group(1) for name in ("csrf_token", "base_revision")
                if (match := re.search(rf'name="{name}" value="([^"]+)"', html))}

    def post(self, page, data, who=0):
        return self.clients[who].post(f"/admin/forms/{self.form_id}/{page}", data=data)

    def edit(self, opened, who=0, **changes):
        return self.post("edit", {**opened, "name": "Synthetic", "slug": self.seats.slug, "title": "Synthetic",
                                  "sort_order": "0", "workflow_name": "Workflow", "workflow_initial_step": "review",
                                  **changes}, who)

    def sla(self, opened, days, who=0):
        return self.post("sla", {**opened, "deadline_value__review": days}, who)

    def notices(self, who=0):
        with self.clients[who].session_transaction() as session:
            return " ".join(message for _category, message in session.pop("_flashes", []))

    def state(self):
        """Limit, review SLA days and workflow name, as the draft (or the unversioned form) stores them."""
        from services.training_catalog_service import TrainingCatalogService

        with self.seats.factory() as db:
            form = db.scalar(select(Form).where(Form.id == self.form_id))
            definitions = [form.definition_json]
            if self.versioned:
                definitions.append(db.scalar(select(FormVersion).where(
                    FormVersion.form_id == self.form_id)).definition_json)
            states = []
            for definition in definitions:
                step = next(item for item in definition["workflow"]["steps"] if item["id"] == "review")
                states.append((TrainingCatalogService.get_training_field(definition)["catalog"][0]["capacity"],
                               ((step.get("sla") or {}).get("deadline") or {}).get("value"),
                               definition["workflow"].get("name")))
            assert all(item == states[0] for item in states), states
            return states[0]

    def set_limit(self, limit, before_commit=lambda: None):
        """The training module: lock, read, change only the limit, save."""
        from services.training_catalog_service import TrainingCatalogService

        with self.app.test_request_context(), self.seats.factory() as db:
            from flask import g
            from routes.admin.training_management import _save_training_catalog_with_draft

            g.admin_user = db.get(User, self.seats.user_id)
            form = lock_form_seats(db, self.seats.slug)
            definition = deepcopy(form.definition_json)
            field = TrainingCatalogService.get_training_field(definition)
            field["catalog"] = [{**field["catalog"][0], "capacity": limit}]
            TrainingCatalogService._replace_training_field(definition, field)
            _save_training_catalog_with_draft(db, form, definition)
            db.flush()
            before_commit()
            db.commit()

    def during(self, monkeypatch, target, name, action, request):
        """Run `request`; `action` starts after it has read the form and before it saves."""
        original, started = getattr(target, name), []
        with ThreadPoolExecutor(1) as pool:
            def hooked(*args, **kwargs):
                if not started:
                    started.append(pool.submit(action))
                    wait(started, timeout=0.6)  # Finishes here only when nothing makes it wait.
                return original(*args, **kwargs)

            monkeypatch.setattr(target, name, hooked)
            response = request()
            assert started
            started[0].result(timeout=30)
        return response


def _save_during(editors, monkeypatch, page, action):
    import routes.admin.forms as forms_routes
    import routes.admin.sla as sla_routes

    opened = editors.open(page)
    if page == "sla":
        return editors.during(monkeypatch, sla_routes.WorkflowConfigValidator, "validate", action,
                              lambda: editors.sla(opened, "5"))
    return editors.during(monkeypatch, forms_routes, "validate_admin_form_config", action,
                          lambda: editors.edit(opened, workflow_name="Zmieniony"))


@pytest.mark.parametrize("page", ["edit", "sla"])
def test_limit_changed_while_an_editor_saves_is_kept(editors, monkeypatch, page):
    response = _save_during(editors, monkeypatch, page, lambda: editors.set_limit(1))
    assert response.status_code == 302, re.findall(r"Nie można zapisać[^<]+|Nie zapisano[^<]+", response.get_data(as_text=True))
    limit, days, name = editors.state()
    assert limit == 1
    assert (days == 5) if page == "sla" else (name == "Zmieniony")


@pytest.mark.parametrize("page", ["edit", "sla"])
def test_editor_waiting_for_a_limit_change_starts_from_the_new_definition(editors, page):
    opened, waiting = editors.open(page), []
    save = {"edit": lambda: editors.edit(opened, workflow_name="Zmieniony"), "sla": lambda: editors.sla(opened, "5")}[page]
    with ThreadPoolExecutor(1) as pool:
        def start_save():
            waiting.append(pool.submit(save))
            assert not wait(waiting, timeout=0.6).done

        editors.set_limit(1, before_commit=start_save)
        assert waiting[0].result(timeout=30).status_code == 302
    assert editors.state() == ((1, None, "Zmieniony") if page == "edit" else (1, 5, editors.state()[2]))


def test_seats_taken_while_an_editor_saves_respect_the_new_limit(editors, monkeypatch):
    seats = editors.seats
    people = [seats.submission("a") for _ in range(3)]
    results = []

    def lower_and_upload():
        editors.set_limit(1)
        results.extend(seats.run(seats.upload, pk) for pk in people[:2])

    assert _save_during(editors, monkeypatch, "edit", lower_and_upload).status_code == 302
    assert results == [True, False]
    assert not seats.run(seats.upload, people[2])
    assert (editors.state()[0], seats.taken()) == (1, 1)


def test_page_opened_before_independent_changes_keeps_them(editors):
    edit_page, sla_page = editors.open("edit"), editors.open("sla", who=1)
    editors.set_limit(1)
    assert editors.edit(edit_page, workflow_name="Zmieniony").status_code == 302
    assert "Formularz został zapisany." in editors.notices()
    assert editors.sla(sla_page, "5", who=1).status_code == 302
    assert "SLA została zapisana" in editors.notices(who=1)
    assert editors.state() == (1, 5, "Zmieniony")


@pytest.mark.parametrize("page", ["edit", "sla"])
def test_second_administrator_does_not_overwrite_the_first(editors, page):
    first, second = editors.open(page), editors.open(page, who=1)
    save = {"edit": lambda opened, value, who: editors.edit(opened, who, workflow_name=f"Nazwa {value}"),
            "sla": lambda opened, value, who: editors.sla(opened, value, who)}[page]
    assert save(first, "3", 0).status_code == 302
    saved = editors.state()
    assert save(second, "7", 1).status_code == 302
    assert "zmieniony przez inną osobę" in editors.notices(who=1)
    assert editors.state() == saved
    assert (saved[1] == 3) if page == "sla" else (saved[2] == "Nazwa 3")
    assert save(editors.open(page, who=1), "7", 1).status_code == 302  # A reopened page can be saved.
    assert editors.state() != saved


def test_editor_page_older_than_an_sla_change_is_refused(editors):
    opened = editors.open("edit")
    assert editors.sla(editors.open("sla", who=1), "4", who=1).status_code == 302
    editors.edit(opened, workflow_name="Zmieniony")
    assert "zmieniony przez inną osobę" in editors.notices()
    assert editors.state()[1] == 4


def test_simultaneous_saves_of_two_administrators_keep_exactly_one(editors):
    pages = [editors.open("edit", who) for who in (0, 1)]
    start = threading.Barrier(2)

    def save(who):
        start.wait(10)
        editors.edit(pages[who], who, workflow_name=f"Nazwa {who}")
        return "Formularz został zapisany." in editors.notices(who)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(save, (0, 1)))
    assert sorted(results) == [False, True]
    assert editors.state()[2] == f"Nazwa {results.index(True)}"


@pytest.mark.parametrize("page", ["edit", "sla"])
def test_failed_editor_save_changes_nothing_and_releases_the_lock(editors, monkeypatch, page):
    import routes.admin.forms as forms_routes
    import routes.admin.sla as sla_routes

    opened, before = editors.open(page), editors.state()
    save = {"edit": lambda: editors.edit(opened, workflow_name="Zmieniony"), "sla": lambda: editors.sla(opened, "5")}[page]

    def fail(db, *_args, **_kwargs):
        db.flush()
        raise RuntimeError("synthetic failure")

    with monkeypatch.context() as patch:
        patch.setattr(forms_routes if page == "edit" else sla_routes, "_sync_editable_form_version", fail)
        assert save().status_code == 500
    assert editors.state() == before
    assert save().status_code == 302
    assert editors.state() != before


def test_saving_the_document_builder_does_not_block_the_page_it_belongs_to(editors):
    opened = editors.open("edit")
    from services.documents.document_builder_service import default_document_builder_document

    saved = editors.post("declaration-template/builder", {
        "csrf_token": opened["csrf_token"], "base_updated_at": "", "action": "activate",
        "builder_json": json.dumps(default_document_builder_document("declaration"))})
    assert saved.status_code == 200, saved.get_data(as_text=True)
    assert editors.edit(opened, workflow_name="Zmieniony").status_code == 302
    assert "Formularz został zapisany." in editors.notices()
    with editors.seats.factory() as db:
        workflow = db.get(Form, editors.form_id).definition_json["workflow"]
    assert workflow["name"] == "Zmieniony" and workflow["declaration_builder_status"] == "active"


def test_sla_of_a_published_form_needs_a_draft(editors):
    if not editors.versioned:
        assert editors.sla(editors.open("sla"), "5").status_code == 302
        return
    with editors.seats.factory() as db:
        db.scalar(select(FormVersion).where(FormVersion.form_id == editors.form_id)).status = "published"
        db.commit()
    before = editors.state()
    refused = editors.sla(editors.open("sla"), "5")
    assert refused.status_code == 409 and "wersj" in refused.get_data(as_text=True)
    assert editors.state() == before
