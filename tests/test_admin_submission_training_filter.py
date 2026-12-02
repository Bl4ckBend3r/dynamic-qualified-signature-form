from __future__ import annotations

from datetime import datetime, timezone
import json

from database import create_session_factory
from models import FormSubmission, SubmissionTraining
from test_admin_panel import admin_app, admin_client, create_form, create_user, grant_rbac, login


def _definition():
    return {"title": "Szkolenia", "fields": [], "documents": [{"id": "declaration", "fields": [{
        "type": "training_selection", "enabled": True, "name": "selected_trainings",
        "catalog": [
            {"id": "alpha", "name": "Alfa", "active": True},
            {"id": "beta", "name": "Beta", "active": True},
            {"id": "archive", "name": "Archiwalne", "archived": True, "active": False},
        ],
    }]}]}


def test_training_filter_combines_with_status_sort_pagination_and_form_scope(admin_app, admin_client):
    create_user(admin_app)
    form_id = create_form(admin_app, slug="training_filter_a", definition_json=_definition())
    other_form_id = create_form(admin_app, slug="training_filter_b", definition_json=_definition())
    factory = create_session_factory(admin_app.config["DATABASE_URL"])
    with factory() as db:
        for index in range(12):
            submission = FormSubmission(
                submission_id=f"a-{index:02d}", form_slug="training_filter_a",
                email=f"match{index:02d}@example.com", nazwisko=f"Osoba {index:02d}",
                process_status="FORM_SUBMITTED" if index < 11 else "OFFICER_REJECTED",
            )
            db.add(submission)
            db.flush()
            db.add(SubmissionTraining(submission_id=submission.id, training_id="alpha", status="selected"))
            if index == 0:
                for training_id in ("beta", "archive", "historic"):
                    db.add(SubmissionTraining(submission_id=submission.id, training_id=training_id,
                        training_name_snapshot="Historyczne" if training_id == "historic" else training_id,
                        status="selected"))
        cancelled = FormSubmission(submission_id="a-cancelled", form_slug="training_filter_a",
                                   email="cancelled@example.com",
                                   selected_trainings=json.dumps([{"id": "alpha", "name": "Alfa"}]))
        withdrawn = FormSubmission(submission_id="a-withdrawn", form_slug="training_filter_a",
                                   email="withdrawn@example.com")
        legacy = FormSubmission(submission_id="a-legacy", form_slug="training_filter_a",
                                email="legacy@example.com",
                                selected_trainings=json.dumps([{"id": "legacy", "name": "Dawne"}]))
        similar = FormSubmission(submission_id="a-similar", form_slug="training_filter_a",
                                 email="similar@example.com")
        foreign = FormSubmission(submission_id="b-foreign", form_slug="training_filter_b",
                                 email="foreign@example.com")
        db.add_all((cancelled, withdrawn, legacy, similar, foreign))
        db.flush()
        db.add(SubmissionTraining(submission_id=cancelled.id, training_id="alpha", status="cancelled"))
        db.add(SubmissionTraining(submission_id=withdrawn.id, training_id="alpha", status="unselected",
                                  unselected_at=datetime.now(timezone.utc)))
        db.add(SubmissionTraining(submission_id=similar.id, training_id="alpha-extra",
                                  training_name_snapshot="Alfa", status="selected"))
        db.add(SubmissionTraining(submission_id=foreign.id, training_id="alpha", status="selected"))
        db.commit()

    login(admin_client)
    url = f"/admin/forms/{form_id}/submissions"
    first = admin_client.get(url, query_string={"training_id": "alpha", "sort": "email",
                                                 "direction": "asc", "per_page": "10"})
    html = first.get_data(as_text=True)
    assert first.status_code == 200
    assert "Znaleziono: <strong>12</strong>" in html
    assert 'name="training_id"' in html and "Wszystkie szkolenia" in html
    assert '<option value="alpha" selected>Alfa</option>' in html
    assert '<option value="archive"' in html and '<option value="historic"' in html
    assert '<option value="legacy"' in html
    assert "match00@example.com" in html and "match10@example.com" not in html
    assert "cancelled@example.com" not in html and "withdrawn@example.com" not in html
    assert "similar@example.com" not in html and "foreign@example.com" not in html
    assert "training_id=alpha" in html
    assert f'href="/admin/forms/{form_id}/submissions"' in html

    second = admin_client.get(url, query_string={"training_id": "alpha", "sort": "email",
                                                  "direction": "asc", "per_page": "10", "page": "2"})
    second_html = second.get_data(as_text=True)
    assert "match10@example.com" in second_html and "match11@example.com" in second_html
    assert "match00@example.com" not in second_html
    assert '<option value="alpha" selected>Alfa</option>' in second_html

    combined = admin_client.get(url, query_string={"training_id": "alpha", "status": "OFFICER_REJECTED"})
    assert "Znaleziono: <strong>1</strong>" in combined.get_data(as_text=True)
    assert "match11@example.com" in combined.get_data(as_text=True)
    for training_id in ("beta", "archive", "historic"):
        page = admin_client.get(url, query_string={"training_id": training_id})
        assert "Znaleziono: <strong>1</strong>" in page.get_data(as_text=True)
        assert "match00@example.com" in page.get_data(as_text=True)
    legacy_page = admin_client.get(url, query_string={"training_id": "legacy"})
    assert "Znaleziono: <strong>1</strong>" in legacy_page.get_data(as_text=True)
    assert "legacy@example.com" in legacy_page.get_data(as_text=True)

    viewer_id = create_user(admin_app, email="viewer@example.com", role="form_manager")
    grant_rbac(admin_app, viewer_id, ["can_view_submissions"], form_id=form_id)
    viewer = admin_app.test_client()
    login(viewer, email="viewer@example.com")
    assert viewer.get(url, query_string={"training_id": "alpha"}).status_code == 200
    assert viewer.get(f"/admin/forms/{other_form_id}/submissions",
                      query_string={"training_id": "alpha"}).status_code in {403, 404}
