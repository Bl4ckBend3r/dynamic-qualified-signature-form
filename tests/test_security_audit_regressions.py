"""Testy regresyjne audytu bezpieczeństwa (docs/security/VULNERABILITY_REGISTER.md)."""
from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from jinja2.exceptions import SecurityError

from tests.test_admin_panel import admin_app, admin_client, create_user, grant_rbac, login  # noqa: F401 - fixtures


# SEC-005: globalne nagłówki bezpieczeństwa.
def test_security_headers_are_set_on_public_pages(client):
    response = client.get("/live")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "SAMEORIGIN"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert "camera=()" in response.headers["Permissions-Policy"]


def test_admin_responses_are_not_cached(admin_app, admin_client):  # noqa: F811
    response = admin_client.get("/admin/")
    assert "no-store" in response.headers["Cache-Control"]


# SEC-002: globalny limit rozmiaru żądania.
def test_request_body_above_limit_is_rejected(app):
    app.config["MAX_CONTENT_LENGTH"] = 1024
    response = app.test_client().post("/submit/formularz_zgloszeniowy", data={"x": "a" * 4096})
    assert response.status_code == 413


def test_default_config_limits_request_size():
    from config import Config

    assert 0 < Config.MAX_CONTENT_LENGTH <= 1024 * 1024 * 1024


# SEC-009: wygaśnięcie sesji panelu po bezczynności i po czasie maksymalnym.
@pytest.mark.parametrize("key, age", [("admin_session_seen_at", 3 * 3600), ("admin_session_started_at", 13 * 3600)])
def test_admin_session_expires(admin_app, admin_client, key, age):  # noqa: F811
    create_user(admin_app)
    login(admin_client)
    assert admin_client.get("/admin/dashboard").status_code == 200
    with admin_client.session_transaction() as session:
        session[key] = int(time.time()) - age
    response = admin_client.get("/admin/dashboard")
    assert response.status_code == 302
    assert "/admin/" in response.headers["Location"]


def test_active_admin_session_survives(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    login(admin_client)
    with admin_client.session_transaction() as session:
        session["admin_session_seen_at"] = int(time.time()) - 600
    assert admin_client.get("/admin/dashboard").status_code == 200


# SEC-018: logowanie na nieistniejące konto wykonuje weryfikację hasła.
def test_login_for_unknown_account_checks_a_dummy_hash(admin_app, admin_client, monkeypatch):  # noqa: F811
    import routes.admin.auth as auth

    calls = []
    original = auth.check_password_hash
    monkeypatch.setattr(auth, "check_password_hash", lambda *args: calls.append(args) or original(*args))
    response = login(admin_client, "nobody@example.com", "whatever")
    assert response.status_code == 401
    assert len(calls) == 1


# SEC-033: zarządca kont bez can_manage_roles nie przejmuje konta z szerszymi uprawnieniami.
def test_user_manager_cannot_reset_password_of_more_privileged_account(admin_app, admin_client):  # noqa: F811
    manager_id = create_user(admin_app, email="kadry@example.com", role="form_manager")
    grant_rbac(admin_app, manager_id, ["can_manage_users"], global_scope=True)
    target_id = create_user(admin_app, email="role@example.com", role="form_manager")
    grant_rbac(admin_app, target_id, ["can_manage_roles"], global_scope=True)
    plain_id = create_user(admin_app, email="plain@example.com", role="form_manager")
    login(admin_client, "kadry@example.com")
    assert admin_client.get(f"/admin/users/{target_id}/password").status_code == 403
    assert admin_client.get(f"/admin/users/{plain_id}/password").status_code == 200


# SEC-011: sandbox szablonów ogranicza kosztowne operatory.
@pytest.mark.parametrize("source", ["{{ 'a' * 10**9 }}", "{{ 9 ** 999999 }}", "{{ [1] * 1000000 }}"])
def test_mail_template_sandbox_limits_expensive_operators(source):
    from services.template_sandbox import LimitedSandboxedEnvironment

    with pytest.raises(SecurityError):
        LimitedSandboxedEnvironment().from_string(source).render()


def test_mail_template_sandbox_keeps_normal_arithmetic():
    from services.template_sandbox import LimitedSandboxedEnvironment

    assert LimitedSandboxedEnvironment().from_string("{{ 2 ** 10 }} {{ 'ab' * 3 }} {{ 3 * 4 }}").render() == "1024 ababab 12"


# SEC-007/SEC-016: renderer PDF — filtr żądań i escapowanie stopki.
@pytest.mark.parametrize(
    "url, allowed",
    [
        ("data:image/png;base64,AAAA", True),
        ("file:///etc/passwd", False),
        ("http://169.254.169.254/latest/meta-data/", False),
        ("ftp://example.com/x", False),
        ("http://127.0.0.1:8000/static/logo.png", True),
    ],
)
def test_pdf_renderer_request_filter(url, allowed):
    from pdf_generator import _filter_render_request

    calls = []
    route = SimpleNamespace(
        request=SimpleNamespace(url=url),
        continue_=lambda: calls.append("continue"),
        abort=lambda: calls.append("abort"),
    )
    _filter_render_request(route)
    assert calls == ["continue" if allowed else "abort"]


def test_pdf_footer_image_url_is_escaped_and_restricted(monkeypatch):
    import pdf_generator

    monkeypatch.setattr(pdf_generator, "read_nextcloud_logo_as_data_uri", lambda value: value)
    assert pdf_generator.build_footer_template('javascript:alert(1)') == "<div></div>"
    rendered = pdf_generator.build_footer_template('https://example.com/a.png?x="><script>')
    assert '"><script>' not in rendered
    assert "&quot;&gt;&lt;script&gt;" in rendered


# SEC-014: neutralizacja formuł CSV także po białych znakach.
@pytest.mark.parametrize("value", ["=1+1", " =HYPERLINK(1)", "\u200b@SUM(1)", "\n=cmd", "-2"])
def test_submission_export_neutralizes_formulas(value):
    from routes.admin.submissions import _csv_safe

    assert _csv_safe(value).startswith("'")


def test_submission_export_keeps_plain_values():
    from routes.admin.submissions import _csv_safe

    assert _csv_safe("Jan Kowalski") == "Jan Kowalski"


# SEC-034: przekierowanie `next` tylko na ścieżki lokalne.
@pytest.mark.parametrize("value, expected", [("https://evil.example/x", None), ("//evil.example", None), ("/admin/forms?x=1", "/admin/forms?x=1")])
def test_admin_next_redirect_is_local_only(admin_app, value, expected):  # noqa: F811
    from routes.admin.submissions import _safe_next_target

    with admin_app.test_request_context("/admin/x", method="POST", data={"next": value}):
        assert _safe_next_target() == expected


# SEC-013: nazwy pól nie mogą wskazywać kolumn systemowych zgłoszenia.
@pytest.mark.parametrize("name", ["akceptacja", "access_token", "process_status", "signature_status", "officer_decision"])
def test_admin_form_config_rejects_system_field_names(name):
    from services.admin_form_service import validate_admin_form_config

    errors = validate_admin_form_config(
        {"title": "T", "fields": [{"type": "text", "name": name, "label": "X"}]},
        validate_visual_workflow=False,
    )
    assert any("zarezerwowana" in error for error in errors)


def test_system_field_names_do_not_include_participant_columns():
    from services.form_submission_mapper import SYSTEM_SUBMISSION_FIELD_NAMES

    assert {"email", "pesel", "imiona", "selected_trainings"}.isdisjoint(SYSTEM_SUBMISSION_FIELD_NAMES)


# SEC-017: ścieżka szablonu z `..` jest odrzucana.
def test_template_path_traversal_is_rejected(app):
    with app.app_context():
        service = app.extensions["services"].document_service
        with pytest.raises(RuntimeError, match="Nieprawidłowa"):
            service.resolve_template_html("Formularze/../prywatne/x.html")


# SEC-008: podpisany PDF nie jest nadpisywany przez legacy upload.
def test_signed_submission_pdf_cannot_be_replaced(tmp_path):
    from services.documents.document_signing_service import DocumentSigningService

    service = DocumentSigningService(
        storage=object(),
        submission_repository=SimpleNamespace(get_by_id=lambda _id: {"signed_pdf_filename": "x-signed.pdf"}),
        submission_service=SimpleNamespace(build_signed_pdf_filename=lambda *_args: "x-signed.pdf"),
    )
    uploaded = SimpleNamespace(filename="signed.pdf", mimetype="application/pdf", read=lambda: b"%PDF-1.4\n")
    with pytest.raises(ValueError, match="już przesłany"):
        service.upload_signed_submission_pdf(slug="s", submission_id="x", uploaded_file=uploaded, temp_dir=tmp_path)


# SEC-031: archiwum zgłoszeń maskuje dane osobowe bez can_view_sensitive_data.
def test_submission_archive_masks_personal_data_without_sensitive_permission(admin_app, admin_client):  # noqa: F811
    from datetime import datetime, timezone

    from database import create_session_factory
    from models import Form, FormSubmission

    factory = create_session_factory(admin_app.config["DATABASE_URL"])
    with factory() as db:
        form = Form(slug="archive-mask", name="Archive", title="Archive", definition_json={"fields": []}, is_active=True, is_public=True)
        db.add(form)
        db.flush()
        row = FormSubmission(
            submission_id="ARCH-1", form_slug=form.slug, form_name="Archive", imiona="Jan", nazwisko="Tajny",
            email="jan.tajny@example.test", process_status="FORM_SUBMITTED", deleted_at=datetime.now(timezone.utc),
        )
        db.add(row)
        db.commit()
        form_id, submission_pk = form.id, row.id
    reviewer_id = create_user(admin_app, email="reviewer@example.com", role="form_manager")
    grant_rbac(admin_app, reviewer_id, ["can_view_submissions"], form_id=form_id)
    login(admin_client, "reviewer@example.com")
    pages = [
        admin_client.get("/admin/submissions/archive"),
        admin_client.get(f"/admin/forms/{form_id}/submissions/archive/{submission_pk}"),
    ]
    for page in pages:
        html = page.get_data(as_text=True)
        if page.status_code == 200:
            assert "Tajny" not in html and "jan.tajny@example.test" not in html
    assert any(page.status_code == 200 for page in pages)


@pytest.mark.parametrize("raw", ["nan", "NaN", "inf", "-Infinity", "1e999"])
def test_number_field_rejects_non_finite_values(raw):
    from form_loader import validate_submission

    definition = {"fields": [{"type": "number", "name": "age", "label": "Wiek"}]}
    errors = validate_submission(definition, {"age": raw})
    assert errors.get("age") == "Podaj poprawną wartość liczbową."


@pytest.mark.parametrize("raw", ["42", "-3.5", "0"])
def test_number_field_accepts_finite_values(raw):
    from form_loader import validate_submission

    definition = {"fields": [{"type": "number", "name": "age", "label": "Wiek"}]}
    assert "age" not in validate_submission(definition, {"age": raw})


@pytest.mark.parametrize("raw", ["inf", "1e999", "nan"])
def test_mapper_int_conversion_ignores_non_finite_values(raw):
    from services.form_submission_mapper import _to_int

    assert _to_int(raw) is None


# --- SEC-019: server-side visibility of visible_if fields ------------------

def _chain_definition():
    return {"fields": [
        {"type": "radio", "name": "a", "label": "A", "options": ["tak", "nie"]},
        {"type": "text", "name": "b", "label": "B", "visible_if": {"field": "a", "equals": "tak"}},
        {"type": "text", "name": "c", "label": "C", "required": True,
         "visible_if": {"field": "b", "operator": "is_not_empty"}},
        {"type": "checkbox", "name": "zgoda", "label": "Z", "visible_if": {"field": "a", "equals": "tak"}},
        {"type": "checkbox", "name": "opcje", "label": "O", "options": ["x", "y"],
         "visible_if": {"field": "a", "equals": "tak"}},
        {"type": "text", "name": "ro", "label": "R", "readonly": True,
         "visible_if": {"field": "a", "equals": "tak"}},
    ]}


def test_hidden_controller_value_cannot_activate_dependants():
    from form_loader import prune_inactive_values, validate_submission

    data = {"a": "nie", "b": "spoofed", "c": "", "zgoda": "Tak", "opcje": ["x"], "ro": "server"}
    pruned = prune_inactive_values(_chain_definition(), data)
    assert pruned == {"a": "nie", "b": "", "c": "", "zgoda": "Nie", "opcje": [], "ro": "server"}
    assert data["b"] == "spoofed"  # input is not mutated
    assert validate_submission(_chain_definition(), data) == {}


def test_reactivated_field_is_fully_validated():
    from form_loader import validate_submission

    errors = validate_submission(_chain_definition(), {"a": "tak", "b": "x", "c": ""})
    assert "c" in errors


def test_prune_does_not_add_absent_keys():
    from form_loader import prune_inactive_values

    assert prune_inactive_values(_chain_definition(), {"a": "nie"}) == {"a": "nie"}


def test_repeatable_children_are_pruned_per_record_and_by_root_scope():
    from form_loader import prune_inactive_values

    definition = {"fields": [
        {"type": "radio", "name": "mode", "options": ["full", "short"]},
        {"type": "repeatable_group", "name": "people", "fields": [
            {"type": "text", "name": "kind"},
            {"type": "text", "name": "note", "visible_if": {"field": "kind", "equals": "other"}},
            {"type": "checkbox", "name": "flags", "options": ["a"],
             "visible_if": {"field": "mode", "equals": "full", "scope": "root"}},
        ]},
    ]}
    records = [
        {"record_uuid": "1", "kind": "other", "note": "keep", "flags": ["a"]},
        {"record_uuid": "2", "kind": "std", "note": "drop", "flags": ["a"]},
    ]
    pruned = prune_inactive_values(definition, {"mode": "short", "people": records})
    assert pruned["people"] == [
        {"record_uuid": "1", "kind": "other", "note": "keep", "flags": []},
        {"record_uuid": "2", "kind": "std", "note": "", "flags": []},
    ]
    assert records[1]["note"] == "drop"


def test_hidden_repeatable_group_is_cleared():
    from form_loader import prune_inactive_values

    definition = {"fields": [
        {"type": "radio", "name": "a", "options": ["tak", "nie"]},
        {"type": "repeatable_group", "name": "g", "visible_if": {"field": "a", "equals": "tak"},
         "fields": [{"type": "text", "name": "x"}]},
    ]}
    assert prune_inactive_values(definition, {"a": "nie", "g": [{"record_uuid": "1", "x": "v"}]})["g"] == []


def test_finalize_submission_data_prunes_before_and_after_pesel_derivation():
    from form_loader import finalize_submission_data

    data = {"a": "nie", "b": "spoofed", "c": "x"}
    assert finalize_submission_data(_chain_definition(), data) == {"a": "nie", "b": "", "c": ""}


def test_validate_form_returns_only_active_values(app):
    from werkzeug.datastructures import MultiDict

    service = app.extensions["services"].submission_service
    definition = _chain_definition()
    form = MultiDict([("a", "nie"), ("b", "spoofed"), ("c", ""), ("zgoda", "Tak"), ("opcje", "x")])
    with app.test_request_context("/", method="POST", data=form):
        result = service.validate_form(definition, form)
    assert result["values"]["b"] == ""
    assert result["values"]["zgoda"] == "Nie"
    assert result["values"]["opcje"] == []
    assert "c" not in result["errors"]


def test_number_validation_handles_huge_json_integers():
    from form_loader import _validate_repeatable_child

    error = _validate_repeatable_child({"type": "number", "name": "n"}, 10 ** 400, required=False)
    assert error == "Podaj poprawną wartość liczbową."


@pytest.mark.parametrize("raw", ["1e30", "2147483648", "-2147483649"])
def test_mapper_int_conversion_rejects_values_outside_integer_column(raw):
    from services.form_submission_mapper import _to_int

    assert _to_int(raw) is None


def test_mapper_int_conversion_keeps_valid_values():
    from services.form_submission_mapper import _to_int

    assert _to_int("42") == 42 and _to_int("2147483647") == 2147483647


@pytest.mark.parametrize("raw", ["NaN", "Infinity", "-inf", "sNaN"])
def test_mapper_decimal_conversion_rejects_non_finite_values(raw):
    from services.form_submission_mapper import _to_decimal

    assert _to_decimal(raw) is None


# --- SEC-020: participant answers are never active links in the PDF --------

def test_pdf_renders_participant_links_as_text_but_keeps_trusted_consent_links(app):
    from flask import render_template

    payload = '<a href="https://evil.example/login">Kliknij</a>'
    with app.test_request_context("/"):
        html = render_template(
            "pdf_template.html",
            form_definition={"title": "T", "fields": []},
            submission_id="S-1",
            submission_view=[{"title": "Dane", "items": [{"label": "Uwagi", "value": payload}]}],
            consents_view=[{"title": "Zgoda", "text": 'Zob. <a href="https://example.org/rodo">RODO</a>'}],
        )
    assert 'href="https://evil.example/login"' not in html
    assert "&lt;a href=&#34;https://evil.example/login&#34;&gt;" in html
    assert '<a href="https://example.org/rodo">RODO</a>' in html


# --- SEC-021: hashed, expiring, revocable participant tokens ----------------

def _token_submission(app, public_id="sub-tok-1", legacy=""):
    from models import FormSubmission
    from database import create_session_factory

    with create_session_factory(app.config["DATABASE_URL"])() as db:
        db.add(FormSubmission(submission_id=public_id, form_slug="sample_form", access_token=legacy))
        db.commit()
    return public_id


def _token_rows(app, public_id):
    from sqlalchemy import select

    from models import FormSubmission, ParticipantAccessToken
    from database import create_session_factory

    with create_session_factory(app.config["DATABASE_URL"])() as db:
        return db.execute(select(ParticipantAccessToken).join(
            FormSubmission, FormSubmission.id == ParticipantAccessToken.submission_id,
        ).where(FormSubmission.submission_id == public_id)).scalars().all()


def test_issued_token_is_stored_only_as_digest_and_verifies(admin_app):  # noqa: F811
    service = admin_app.extensions["services"].access_token_service
    assert service.hashed_storage
    public_id = _token_submission(admin_app)
    raw = service.issue(public_id, purpose="mail")
    rows = _token_rows(admin_app, public_id)
    assert len(raw) >= 43 and [row.token_hash for row in rows] == [service.hash_token(raw)]
    assert raw not in {row.token_hash for row in rows}
    assert rows[0].expires_at is not None
    row = {"submission_id": public_id, "access_token": ""}
    assert service.verify_required_token(row, raw)
    assert not service.verify_required_token(row, raw + "x")
    assert not service.verify_required_token({"submission_id": "other", "access_token": ""}, raw)


def test_new_link_does_not_break_earlier_links(admin_app):  # noqa: F811
    service = admin_app.extensions["services"].access_token_service
    public_id = _token_submission(admin_app)
    first, second = service.issue(public_id), service.issue(public_id)
    row = {"submission_id": public_id}
    assert first != second
    assert service.verify_required_token(row, first) and service.verify_required_token(row, second)


def test_expired_token_is_rejected(admin_app):  # noqa: F811
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import update

    from models import ParticipantAccessToken
    from database import create_session_factory

    service = admin_app.extensions["services"].access_token_service
    public_id = _token_submission(admin_app)
    raw = service.issue(public_id)
    with create_session_factory(admin_app.config["DATABASE_URL"]).begin() as db:
        db.execute(update(ParticipantAccessToken).values(
            expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    assert not service.verify_required_token({"submission_id": public_id}, raw)


def test_revoke_invalidates_issued_and_legacy_tokens(admin_app):  # noqa: F811
    service = admin_app.extensions["services"].access_token_service
    public_id = _token_submission(admin_app, legacy="legacy-plain-token")
    raw = service.issue(public_id)
    row = {"submission_id": public_id, "access_token": "legacy-plain-token"}
    assert service.verify_required_token(row, "legacy-plain-token")
    assert service.revoke(public_id) == 1
    assert not service.verify_required_token({"submission_id": public_id, "access_token": ""}, raw)
    from sqlalchemy import select

    from models import FormSubmission
    from database import create_session_factory

    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        assert db.execute(select(FormSubmission.access_token).where(
            FormSubmission.submission_id == public_id)).scalar_one() == ""


def test_digest_row_overrides_legacy_column(admin_app):  # noqa: F811
    from sqlalchemy import update

    from models import ParticipantAccessToken
    from database import create_session_factory

    service = admin_app.extensions["services"].access_token_service
    public_id = _token_submission(admin_app, legacy="legacy-plain-token")
    with create_session_factory(admin_app.config["DATABASE_URL"]).begin() as db:
        from models import FormSubmission
        from sqlalchemy import select

        internal = db.execute(select(FormSubmission.id).where(FormSubmission.submission_id == public_id)).scalar_one()
        db.add(ParticipantAccessToken(submission_id=internal, token_hash=service.hash_token("legacy-plain-token"),
                                      purpose="legacy"))
        db.flush()
        db.execute(update(ParticipantAccessToken).values(revoked_at=ParticipantAccessToken.created_at))
    # A revoked digest must win over the plaintext column (no fallback).
    assert not service.verify_required_token({"submission_id": public_id, "access_token": "legacy-plain-token"},
                                             "legacy-plain-token")


def test_link_token_is_reused_within_request_and_redacted(admin_app):  # noqa: F811
    from services.access_token_service import participant_link_token, redact_tokens

    public_id = _token_submission(admin_app)
    with admin_app.test_request_context("/"):
        first = participant_link_token({"submission_id": public_id}, purpose="mail")
        assert participant_link_token({"submission_id": public_id}, purpose="mail") == first
        assert redact_tokens({"submission_id": public_id}, f"x?token={first}") == "x?token=[redacted]"
    assert len(_token_rows(admin_app, public_id)) == 1


def test_admin_view_links_are_short_lived(admin_app):  # noqa: F811
    from datetime import datetime, timedelta, timezone

    from services.access_token_service import participant_link_token

    public_id = _token_submission(admin_app)
    with admin_app.test_request_context("/"):
        participant_link_token({"submission_id": public_id}, purpose="admin_view")
    expires_at = _token_rows(admin_app, public_id)[0].expires_at.replace(tzinfo=timezone.utc)
    assert expires_at < datetime.now(timezone.utc) + timedelta(days=2)


def test_download_token_check_uses_digests_and_never_mints(admin_app):  # noqa: F811
    services = admin_app.extensions["services"]
    public_id = _token_submission(admin_app)
    raw = services.access_token_service.issue(public_id)
    row = {"submission_id": public_id, "form_slug": "sample_form", "access_token": ""}
    with admin_app.test_request_context("/"):
        assert services.document_service.verify_download_token(row, raw)
        assert not services.document_service.verify_download_token(row, "guess")
    assert row["access_token"] == "" and len(_token_rows(admin_app, public_id)) == 1


def test_csv_mode_keeps_legacy_token_verification():
    from services.access_token_service import AccessTokenService

    service = AccessTokenService()
    assert not service.hashed_storage
    assert service.verify_required_token({"access_token": "abc"}, "abc")


# SEC-021 (weryfikacja): atomowość, zgodność wsteczna, wycieki, przyrost tabeli, czyszczenie.
def _age_tokens(app, **values):
    from sqlalchemy import update

    from database import create_session_factory
    from models import ParticipantAccessToken

    with create_session_factory(app.config["DATABASE_URL"]).begin() as db:
        db.execute(update(ParticipantAccessToken).values(**values))


def _create_through_service(app, public_id):
    service = app.extensions["services"].submission_service
    with app.test_request_context("/"):
        return service.create_submission(
            "sample_form", {"title": "T", "fields": []}, {"email": "a@example.com"}, submission_id=public_id,
            dispatch_received=False, start_workflow=False, initialize_operations=False)


def test_submission_and_first_token_are_stored_atomically(admin_app, monkeypatch):  # noqa: F811
    from sqlalchemy import select

    from database import create_session_factory
    from models import FormSubmission

    tokens = admin_app.extensions["services"].access_token_service
    created = _create_through_service(admin_app, "sub-atomic-ok")
    assert tokens.verify_required_token("sub-atomic-ok", created["access_token"])

    # Zapis tokenu narusza unikalność skrótu: zgłoszenie też nie może zostać.
    monkeypatch.setattr(tokens, "generate_token", lambda: created["access_token"])
    with pytest.raises(Exception, match="UNIQUE|Duplicate"):
        _create_through_service(admin_app, "sub-atomic-fail")
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        assert db.execute(select(FormSubmission).where(
            FormSubmission.submission_id == "sub-atomic-fail")).first() is None


def test_raw_token_never_reaches_database_or_logs(admin_app, caplog):  # noqa: F811
    import sqlalchemy as sa

    from database import create_session_factory
    from models import FormSubmission
    from services.access_token_service import participant_link_token

    caplog.set_level("DEBUG")
    raws = [_create_through_service(admin_app, "sub-leak")["access_token"]]
    factory = create_session_factory(admin_app.config["DATABASE_URL"])
    with admin_app.test_request_context("/"), factory() as db:
        submission = db.execute(sa.select(FormSubmission).where(
            FormSubmission.submission_id == "sub-leak")).scalar_one()
        raws.append(participant_link_token(submission, purpose="mail"))
        link = f"https://x.test/d?token={raws[1]}"
        admin_app.extensions["services"].mail_dispatch_service.log_email(
            db, submission=submission, to_email="a@example.com", subject=link, error_message=link,
            html_body=f'<a href="{link}">x</a>', text_body=link)
        db.commit()
    engine = sa.create_engine(admin_app.config["DATABASE_URL"])
    metadata = sa.MetaData()
    metadata.reflect(engine)
    with engine.connect() as connection:
        dump = "\n".join(str(row) for table in metadata.sorted_tables
                         for row in connection.execute(sa.text(f'SELECT * FROM "{table.name}"')))
    engine.dispose()
    assert "[redacted]" in dump
    for raw in raws:
        assert raw and raw not in dump and raw not in caplog.text


def test_legacy_plaintext_fallback_expires_and_ignores_caller_data(admin_app):  # noqa: F811
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import update

    from database import create_session_factory
    from models import FormSubmission

    service = admin_app.extensions["services"].access_token_service
    public_id = _token_submission(admin_app, legacy="legacy-plain-token")
    assert service.verify_required_token(public_id, "legacy-plain-token")
    # Kolumna podana przez wywołującego (np. nieaktualny słownik) nie jest źródłem prawdy.
    assert not service.verify_required_token({"submission_id": public_id, "access_token": "stale"}, "stale")
    with create_session_factory(admin_app.config["DATABASE_URL"]).begin() as db:
        db.execute(update(FormSubmission).values(
            created_at=datetime.now(timezone.utc) - timedelta(days=service.ttl_days + 1)))
    assert not service.verify_required_token(public_id, "legacy-plain-token")


def test_admin_view_refreshes_keep_a_bounded_number_of_rows(admin_app):  # noqa: F811
    from services.access_token_service import PURPOSE_MAX_ROWS

    service = admin_app.extensions["services"].access_token_service
    public_id = _token_submission(admin_app)
    mail = service.issue(public_id, purpose="mail")
    raws = [service.issue(public_id, purpose="admin_view") for _ in range(PURPOSE_MAX_ROWS["admin_view"] + 5)]
    assert len(_token_rows(admin_app, public_id)) == PURPOSE_MAX_ROWS["admin_view"] + 1
    assert service.verify_required_token(public_id, mail) and service.verify_required_token(public_id, raws[-1])
    assert not service.verify_required_token(public_id, raws[0])


def test_mail_preview_does_not_create_tokens(admin_app):  # noqa: F811
    from services.access_token_service import PREVIEW_TOKEN, participant_link_token, preview_link_tokens

    public_id = _token_submission(admin_app)
    with admin_app.test_request_context("/"):
        with preview_link_tokens():
            assert participant_link_token(public_id, purpose="mail") == PREVIEW_TOKEN
        assert _token_rows(admin_app, public_id) == []
        assert participant_link_token(public_id, purpose="mail") != PREVIEW_TOKEN


def test_cached_link_token_is_replaced_after_rollback(admin_app):  # noqa: F811
    from sqlalchemy import select

    from database import create_session_factory
    from models import FormSubmission
    from services.access_token_service import participant_link_token

    service = admin_app.extensions["services"].access_token_service
    public_id = _token_submission(admin_app)
    with admin_app.test_request_context("/"), create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        query = select(FormSubmission).where(FormSubmission.submission_id == public_id)
        lost = participant_link_token(db.execute(query).scalar_one(), purpose="mail")
        db.rollback()
        fresh = participant_link_token(db.execute(query).scalar_one(), purpose="mail")
        db.commit()
    assert fresh != lost and service.verify_required_token(public_id, fresh)


def test_purge_removes_dead_rows_without_reviving_links(admin_app):  # noqa: F811
    from datetime import datetime, timedelta, timezone

    service = admin_app.extensions["services"].access_token_service
    old = datetime.now(timezone.utc) - timedelta(days=40)
    public_id = _token_submission(admin_app, legacy="legacy-plain-token")
    # Skrót z migracji, wygasły, przy wciąż wypełnionej kolumnie jawnej.
    service.generate_token, original = (lambda: "legacy-plain-token"), service.generate_token
    try:
        service.issue(public_id, purpose="legacy")
    finally:
        service.generate_token = original
    expired = service.issue(public_id, purpose="mail")
    _age_tokens(admin_app, expires_at=old)
    live = service.issue(public_id, purpose="mail")
    assert service.purge(dry_run=True) == 1 and len(_token_rows(admin_app, public_id)) == 3
    assert service.purge() == 1
    assert {row.purpose for row in _token_rows(admin_app, public_id)} == {"legacy", "mail"}
    assert not service.verify_required_token(public_id, "legacy-plain-token")
    assert not service.verify_required_token(public_id, expired)
    assert service.verify_required_token(public_id, live)

    service.revoke(public_id)
    assert service.purge() == 1  # kolumna wyczyszczona, więc wiersz legacy może zniknąć
    _age_tokens(admin_app, revoked_at=old)
    assert service.purge() == 1 and _token_rows(admin_app, public_id) == []
    for raw in ("legacy-plain-token", expired, live):
        assert not service.verify_required_token(public_id, raw)


def test_container_access_log_omits_query_string():
    from pathlib import Path

    command = next(line for line in Path("Dockerfile").read_text(encoding="utf-8").splitlines()
                   if line.startswith("CMD"))
    assert "--access-logformat" in command and "%(U)s" in command
    assert not any(field in command for field in ("%(r)s", "%(q)s", "%(f)s"))


# SEC-023: osobne, rotowalne klucze haseł SMTP.
def test_mail_encryption_keys_rotate_and_read_old_passwords():
    from cryptography.fernet import Fernet

    from services.mail_settings_service import MailSettingsService

    first, second = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    derived = MailSettingsService("secret").encrypt_password("p1")
    with_first = MailSettingsService("secret", first)
    assert with_first.decrypt_password(derived) == "p1"
    stored = with_first.encrypt_password("p2")
    assert MailSettingsService("rotated-secret", f"{second}, {first}").decrypt_password(stored) == "p2"
    assert MailSettingsService("secret").decrypt_password(stored) == ""
    with pytest.raises(RuntimeError):
        MailSettingsService("secret", "not-a-key")


def test_documents_view_reuses_current_credential(admin_app):  # noqa: F811
    documents = admin_app.extensions["services"].document_service
    public_id = _token_submission(admin_app)
    row = {"submission_id": public_id, "form_slug": "sample_form", "access_token": ""}
    documents.document_view_service = SimpleNamespace(
        build_documents_view=lambda **kwargs: {"url": kwargs["download_url_builder"]("a.pdf")})
    with admin_app.test_request_context("/"):
        view = documents.build_documents_view(row, {}, access_token="current")
    assert "token=current" in view["url"] and _token_rows(admin_app, public_id) == []


def test_purge_command_reports_and_deletes(admin_app, capsys):  # noqa: F811
    from datetime import datetime, timedelta, timezone

    from manage import purge_participant_tokens

    public_id = _token_submission(admin_app)
    admin_app.extensions["services"].access_token_service.issue(public_id)
    _age_tokens(admin_app, expires_at=datetime.now(timezone.utc) - timedelta(days=40))
    url = admin_app.config["DATABASE_URL"]
    assert purge_participant_tokens(url, dry_run=True) == 0 and len(_token_rows(admin_app, public_id)) == 1
    assert purge_participant_tokens(url) == 0 and _token_rows(admin_app, public_id) == []
    assert "Usunięto nieważne tokeny uczestników: 1" in capsys.readouterr().out


@pytest.mark.parametrize("text", [
    '<!DOCTYPE x [<!ENTITY a "aaaa">]><x>&a;</x>',
    '<x>' + ' ' * 100 + '</x>',
])
def test_webdav_listing_refuses_entities_and_oversized_answers(text, monkeypatch):
    from services import nextcloud_storage

    monkeypatch.setattr(nextcloud_storage, "MAX_WEBDAV_XML_CHARS", 90)
    with pytest.raises(RuntimeError):
        nextcloud_storage._parse_webdav_xml(text)
    assert nextcloud_storage._parse_webdav_xml("<x/>").tag == "x"


def test_legacy_module_cannot_be_started_as_a_server():
    source = Path("legacy_app.py").read_text(encoding="utf-8")
    assert "app.run(" not in source and "raise SystemExit" in source


def test_docx_import_refuses_entity_declarations():
    import io
    import zipfile

    from services.form_import_parsers import ImportFormatError, parse_docx_import

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", '<!DOCTYPE x [<!ENTITY a "aaaa">]><x>&a;</x>')
    with pytest.raises(ImportFormatError):
        parse_docx_import(buffer.getvalue(), "form.docx")


# SEC-045: limit miejsc szkolenia liczony po blokadzie; próba współbieżna: test_training_concurrency_integration.py.
@pytest.mark.parametrize(("url", "expected"), [
    ("mysql+pymysql://u:p@db.invalid/forms", "READ COMMITTED"),
    ("mariadb+pymysql://u:p@db.invalid/forms", "READ COMMITTED"),
    ("postgresql://u:p@db.invalid/forms", None),  # PostgreSQL ma ten poziom domyślnie.
])
def test_checks_after_a_row_lock_see_committed_changes(url, expected):
    from database import create_engine

    assert create_engine.__wrapped__(url).dialect._on_connect_isolation_level == expected
