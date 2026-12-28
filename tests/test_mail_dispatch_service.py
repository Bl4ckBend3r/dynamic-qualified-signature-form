from datetime import datetime, timezone
from hashlib import sha256
import re
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from services.mail_dispatch_service import MailDispatchRequest, MailDispatchService
from services.mail_template_service import html_to_text, render_platform_mail_html, render_platform_mail_text
from services.email_service import _send_email
from services.mail_recipient_service import RecordMailRecipient
from database import create_session_factory
from models import EmailLog, Form, FormSubmission, FormVersion, MailFooter, PlatformMailTemplate
from test_admin_panel import admin_app, create_form


def test_render_template_uses_platform_placeholders():
    rendered = MailDispatchService().render_template("Witaj {{ imiona }}", {"imiona": "Jan"})

    assert rendered == "Witaj Jan"


def test_render_subject_body_and_fallbacks():
    service = MailDispatchService()

    assert service.render_subject("Temat {{ id }}", {"id": "abc"}) == "Temat abc"
    assert service.render_body(None, {"id": "abc"}, fallback="Body {{ id }}") == "Body abc"
    assert service.render_subject(None, {}, fallback="Fallback") == "Fallback"


def test_email_service_sends_selected_files_as_mime_attachments(monkeypatch):
    messages = []
    class FakeSmtp:
        def __init__(self, *_args, **_kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def send_message(self, message):
            messages.append(message)
    monkeypatch.setattr("services.email_service.open_smtp", FakeSmtp)
    _send_email(smtp_host="smtp.test", smtp_port=25, smtp_user="", smtp_password="",
        mail_from="sender@example.com", to_emails=["recipient@example.com"],
        subject="Pliki", html_body="<p>Treść</p>", text_body="Treść", use_tls=False,
        attachments=[{"filename": "one.pdf", "content": b"%PDF-one", "content_type": "application/pdf"},
                     {"filename": "two.pdf", "content": b"%PDF-two", "content_type": "application/pdf"}])
    attached = list(messages[0].iter_attachments())
    assert [item.get_filename() for item in attached] == ["one.pdf", "two.pdf"]
    assert [item.get_content() for item in attached] == [b"%PDF-one", b"%PDF-two"]


def test_record_mail_rejects_submission_files_for_unauthorized_recipient(admin_app, monkeypatch):
    recipient = RecordMailRecipient("people", "record-1", "person@example.com", {}, False)
    monkeypatch.setattr("services.mail_dispatch_service.MailRecipientResolver.resolve",
        lambda *_args, **_kwargs: [recipient])
    with admin_app.app_context():
        result = MailDispatchService()._dispatch_record_notifications(
            db=None, form=None, submission=None, template=SimpleNamespace(is_active=True),
            definition={}, sources=[{"type": "repeatable_group"}], event_type="manual",
            attachments=[{"filename": "private.pdf", "content": b"%PDF", "content_type": "application/pdf"}],
        )
    assert result.status == "failed"
    assert "dostępu" in result.error_message


def test_mail_renderer_escapes_values_and_keeps_structured_plain_text():
    template = SimpleNamespace(content_title="Powiadomienie", html_body=(
        '<p>{{ user_value }}</p><a href="{{ unsafe_url }}">Otwórz</a>'),
        body_text="Otrzymano dane: {{ user_value }}")
    context = {"user_value": "<script>alert(1)</script>", "unsafe_url": "javascript:alert(1)",
               "mail_details": (("Numer zgłoszenia", "ABC"),),
               "mail_documents": ["deklaracja.pdf", "umowa.pdf"]}
    html_body = render_platform_mail_html(template, context)
    text_body = render_platform_mail_text(template, context)
    assert "<script>" not in html_body
    assert "javascript:" not in html_body
    assert "&lt;script&gt;" in html_body
    assert "<script>" not in text_body
    assert "Dane zgłoszenia:\nNumer zgłoszenia: ABC" in text_body
    assert "Dokumenty:\n- deklaracja.pdf\n- umowa.pdf" in text_body


@pytest.mark.parametrize("included", [True, False])
def test_submission_details_section_is_optional_in_html_and_text(included):
    template = SimpleNamespace(
        name="Test", content_html="<p>Treść zachowana</p>", body_text="Treść zachowana",
        include_submission_details=included,
    )
    context = {"mail_details": [("Numer zgłoszenia", "ABC"), ("Formularz", "Szkolenia")]}

    html_body = render_platform_mail_html(template, context)
    text_body = render_platform_mail_text(template, context)

    assert ('class="platform-mail-details"' in html_body) is included
    assert ("Dane zgłoszenia:" in text_body) is included
    assert ("ABC" in html_body) is included
    assert ("ABC" in text_body) is included
    assert "Treść zachowana" in html_body and "Treść zachowana" in text_body
    if not included:
        assert "Szkolenia" not in html_body + text_body
        assert "\n\n\n" not in text_body


@pytest.mark.parametrize(
    "body_html,body_text,instruction_html,instruction_text,footer_note,body_visible,instruction_visible,note_visible",
    [
        (None, None, None, None, None, False, False, False),
        ("", "", "", "", "", False, False, False),
        ("<p><br></p>", "", "<p>&nbsp;</p>", "", "<p></p>", False, False, False),
        ("<p>Treść</p>", None, None, None, None, True, False, False),
        (None, "Treść TXT", None, None, None, False, False, False),
        ("<p>Treść</p>", None, "<p>Krok</p>", None, None, True, True, False),
        ("<p>Treść</p>", None, None, "Krok", None, True, True, False),
        ("<p>Treść</p>", None, None, None, "<p>Uwaga</p>", True, False, True),
        ("None", "None", "None", "None", "None", True, True, True),
    ],
)
def test_mail_renderer_skips_only_empty_sections(
    body_html, body_text, instruction_html, instruction_text, footer_note,
    body_visible, instruction_visible, note_visible,
):
    template = SimpleNamespace(
        name="Test",
        content_title="Test",
        content_html=body_html,
        html_body=body_html,
        content_text=body_text,
        text_body=body_text,
        instruction_html=instruction_html,
        instruction_text=instruction_text,
        footer_note=footer_note,
    )
    html_body = render_platform_mail_html(template, {})
    text_body = render_platform_mail_text(template, {})

    assert ('class="platform-mail-body"' in html_body) is body_visible
    assert ('class="platform-instruction-title"' in html_body) is instruction_visible
    assert ('class="platform-footer-note"' in html_body) is note_visible
    assert 'class="platform-mail-details"' not in html_body
    if not any((body_visible, instruction_visible, note_visible)) and not body_text:
        assert text_body == "Test"
    if not instruction_visible:
        assert "Instrukcja" not in text_body
    else:
        assert html_to_text(instruction_html or instruction_text) in text_body
    if not note_visible:
        assert "Uwaga" not in text_body
    else:
        assert html_to_text(footer_note) in text_body
    if body_html == "<p>Treść</p>":
        assert "Treść" in html_body and "Treść" in text_body
    if body_html == "None":
        assert "None" in html_body and "None" in text_body


def test_mail_dispatch_uses_the_same_optional_section_renderer(monkeypatch):
    service = MailDispatchService()
    layout = {"platform_name": "", "footer_html": ""}
    monkeypatch.setattr(service, "_footer_for_submission", lambda *args, **kwargs: None)
    monkeypatch.setattr(service, "footer_logo_for_email", lambda *args, **kwargs: ("", []))
    monkeypatch.setattr(service, "_layout_for_db", lambda db: layout)
    monkeypatch.setattr(service, "_inline_images_from_layout", lambda current_layout: [])
    template = SimpleNamespace(
        name="Test", content_title="Test", content_html="<p>Treść</p>",
        content_text=None, instruction_html="<p></p>", instruction_text=None,
        footer_note=None, include_submission_details=False,
    )
    context = {"mail_details": [("Numer zgłoszenia", "ABC")]}

    html_body, text_body, footer, images = service._render_submission_message(
        None, form=None, submission=None, template=template, context=context,
        event_type="manual",
    )

    assert html_body == render_platform_mail_html(template, context, layout=layout)
    assert text_body == render_platform_mail_text(template, context)
    assert 'class="platform-mail-details"' not in html_body
    assert "Dane zgłoszenia:" not in text_body
    assert footer is None and images == []


def test_mail_renderer_skips_null_metadata_but_keeps_literal_none():
    template = SimpleNamespace(name="Test", content_title="Test", content_html=None, content_text=None)
    context = {
        "mail_details": [(None, "Ukryte"), ("Puste", None), ("Numer", "123")],
        "mail_documents": [None, "None"],
    }

    html_body = render_platform_mail_html(template, context)
    text_body = render_platform_mail_text(template, context)

    assert "Ukryte" not in html_body + text_body
    assert "Puste" not in html_body + text_body
    assert "Numer: 123" in text_body
    assert "- None" in text_body
    assert "<li" in html_body and ">None</li>" in html_body


def test_mail_renderer_uses_actual_content_after_empty_legacy_markup():
    template = SimpleNamespace(
        name="Test", content_title="Test",
        content_html="<p></p>", html_body="<p>Treść HTML</p>",
        body_text="<p></p>", text_body="Treść TXT", content_text=None,
        instruction_html="<p></p>", instruction_text="Krok", footer_note=None,
    )

    html_body = render_platform_mail_html(template, {})
    text_body = render_platform_mail_text(template, {})

    assert "Treść HTML" in html_body
    assert "Treść TXT" in text_body
    assert 'class="platform-instruction-title"' in html_body
    assert "Krok" in html_body and "Krok" in text_body


def test_mail_sections_follow_the_same_reading_order_in_html_and_text():
    template = SimpleNamespace(
        name="Test", content_title="Powiadomienie", content_html="<p>Treść główna</p>",
        body_text="Treść główna", instruction_html="<p>Krok pierwszy</p>",
        instruction_text="Krok pierwszy", footer_note="Uwaga końcowa",
    )
    context = {
        "mail_details": [("Numer zgłoszenia", "ABC")],
        "mail_documents": ["dokument.pdf"],
    }

    html_body = render_platform_mail_html(template, context)
    text_body = render_platform_mail_text(template, context)

    assert html_body.index('class="platform-mail-details"') < html_body.index('class="platform-mail-body"')
    assert html_body.index('class="platform-mail-body"') < html_body.index('class="platform-instruction-title"')
    assert html_body.index('class="platform-instruction-title"') < html_body.index('>Dokumenty</h2>')
    assert text_body.index("Treść główna") < text_body.index("Dane zgłoszenia:")
    assert text_body.index("Dane zgłoszenia:") < text_body.index("Instrukcja:\nKrok pierwszy")
    assert text_body.index("Instrukcja:\nKrok pierwszy") < text_body.index("Dokumenty:")


def test_mail_instruction_heading_is_not_repeated_when_provided_in_content():
    template = SimpleNamespace(
        name="Test", instruction_html="<h2>Instrukcja</h2><p>Krok</p>",
        instruction_text="Instrukcja\nKrok",
    )

    assert render_platform_mail_html(template, {}).count(">Instrukcja</h2>") == 1
    assert render_platform_mail_text(template, {}).count("Instrukcja") == 1


def test_build_footer_handles_missing_footer_and_logo():
    service = MailDispatchService()
    logo = SimpleNamespace(active=True, name="Logo", filename="logo.png")
    footer = SimpleNamespace(logo=logo, html_body="<p>Stopka</p>")

    html = service.build_footer(footer, logo_url_builder=lambda item: f"https://cdn/{item.filename}")

    assert 'src="https://cdn/logo.png"' in html
    assert "<p>Stopka</p>" in html
    assert service.build_footer(None) == ""


def test_footer_logo_source_uses_library_logo_and_never_renders_legacy_path():
    service = MailDispatchService()
    library_logo = SimpleNamespace(active=True, name="Logo stopki", filename="footer.png")
    own_logo = SimpleNamespace(
        logo=library_logo,
        logo_path="https://legacy.example/legacy.png",
        html_body="<p>Stopka</p>",
    )
    legacy_logo = SimpleNamespace(
        logo=None,
        logo_path="https://legacy.example/footer.png",
        html_body="<p>Stopka</p>",
    )
    no_logo = SimpleNamespace(
        logo=None,
        logo_path=r"C:\private\lubuskie.png",
        html_body="<p>Stopka</p>",
    )

    from_library = service.build_footer(
        own_logo,
        logo_url_builder=lambda logo: f"https://cdn.example/{logo.filename}",
    )
    from_path = service.build_footer(legacy_logo)
    without_logo = service.build_footer(no_logo)

    assert 'src="https://cdn.example/footer.png"' in from_library
    assert "legacy.png" not in from_library
    assert "<img" not in from_path
    assert "legacy.example" not in from_path
    assert "<img" not in without_logo
    assert "Lubuskie" not in without_logo


def test_footer_does_not_fall_back_to_form_or_platform_logo():
    footer = SimpleNamespace(logo=None, logo_path="", html_body="<p>Stopka bez logo</p>")

    rendered = MailDispatchService().build_footer(footer)

    assert rendered == "<p>Stopka bez logo</p>"
    assert "<img" not in rendered
    assert "platform-logo" not in rendered


@pytest.mark.parametrize("alignment", ["left", "center", "right"])
def test_build_footer_aligns_logo(alignment):
    service = MailDispatchService()
    logo = SimpleNamespace(active=True, name="Logo", filename="logo.png")
    footer = SimpleNamespace(
        logo=logo,
        logo_alignment=alignment,
        html_body="<p>Stopka</p>",
    )

    rendered = service.build_footer(
        footer,
        logo_url_builder=lambda item: f"https://cdn/{item.filename}",
    )

    assert f"text-align:{alignment}" in rendered


def _footer_with_logo(**values):
    defaults = {
        "id": 17,
        "logo": SimpleNamespace(active=True, name="Logo", filename="logo.png"),
        "logo_alignment": "left",
        "logo_position": "top",
        "logo_width": None,
        "logo_height": None,
        "html_body": "<p>Treść stopki</p>",
        "contact_html": "",
        "links": [],
        "legal_text": "",
    }
    defaults.update(values)
    return SimpleNamespace(**defaults)


@pytest.mark.parametrize(
    ("position", "logo_before_content"),
    [("top", True), ("bottom", False), ("left", True), ("right", False)],
)
def test_build_footer_places_logo_around_content(position, logo_before_content):
    rendered = MailDispatchService().build_footer(
        _footer_with_logo(logo_position=position),
        logo_url_builder=lambda logo: f"https://cdn/{logo.filename}",
    )

    assert (rendered.index("logo.png") < rendered.index("Treść stopki")) is logo_before_content
    assert ('<table role="presentation"' in rendered) is (position in {"left", "right"})


@pytest.mark.parametrize(
    ("width", "height", "expected_width", "expected_height"),
    [
        (None, None, "width:160px", "height:auto"),
        (240, None, "width:240px", "height:auto"),
        (None, 90, "width:auto", "height:90px"),
        (240, 90, "width:240px", "height:90px"),
    ],
)
def test_build_footer_applies_optional_logo_dimensions(width, height, expected_width, expected_height):
    rendered = MailDispatchService().build_footer(
        _footer_with_logo(logo_width=width, logo_height=height),
        logo_url_builder=lambda logo: f"https://cdn/{logo.filename}",
    )

    assert expected_width in rendered
    assert expected_height in rendered


def test_build_footer_replaces_inline_logo_placeholder():
    rendered = MailDispatchService().build_footer(
        _footer_with_logo(
            logo_position="inline",
            html_body="<p>Przed {{ footer_logo }} po logo.</p>",
        ),
        logo_url_builder=lambda logo: f"https://cdn/{logo.filename}",
    )

    assert "{{ footer_logo }}" not in rendered
    assert '<span class="mail-footer-logo"' in rendered
    assert rendered.index("Przed") < rendered.index("logo.png") < rendered.index("po logo")


def test_build_footer_uses_footer_cid_without_local_or_relative_source():
    rendered = MailDispatchService().build_footer(
        _footer_with_logo(logo_width=240, logo_height=90, logo_alignment="center"),
        logo_url="cid:footer-logo",
    )

    assert 'src="cid:footer-logo"' in rendered
    assert "width:240px" in rendered
    assert "height:90px" in rendered
    assert "text-align:center" in rendered
    assert "/static/" not in rendered
    assert "tmp/" not in rendered


def test_legacy_footer_logo_path_is_embedded_as_cid_when_file_exists(app, tmp_path):
    legacy_path = tmp_path / "legacy-footer.jpg"
    legacy_path.write_bytes(b"jpeg-footer")
    footer = _footer_with_logo(logo=None, logo_id=None, logo_path=str(legacy_path))
    service = MailDispatchService()

    with app.app_context():
        logo_url, inline_images = service.footer_logo_for_email(None, footer)
        rendered = service.build_footer(footer, logo_url=logo_url)

    assert logo_url == "cid:footer-logo"
    assert 'src="cid:footer-logo"' in rendered
    assert str(legacy_path) not in rendered
    assert inline_images[0]["content"] == b"jpeg-footer"
    assert inline_images[0]["mime_type"] == "image/jpeg"


def test_build_footer_falls_back_to_bottom_when_inline_placeholder_is_missing(caplog):
    rendered = MailDispatchService().build_footer(
        _footer_with_logo(logo_position="inline"),
        logo_url_builder=lambda logo: f"https://cdn/{logo.filename}",
    )

    assert rendered.index("Treść stopki") < rendered.index("logo.png")
    assert "mail_footer_inline_logo_placeholder_missing footer_id=17" in caplog.text


def test_dispatch_is_safe_without_sender_and_calls_sender_when_provided():
    service = MailDispatchService()
    request = MailDispatchRequest("EVENT", "user@example.com", "Temat", "<p>Body</p>", {"a": 1})
    calls = []

    assert service.dispatch(request) is False
    assert service.dispatch(request, sender=lambda **kwargs: calls.append(kwargs)) is True
    assert calls[0]["to"] == "user@example.com"
    assert calls[0]["event_type"] == "EVENT"


def test_dispatch_returns_false_for_missing_required_fields_or_sender_error():
    service = MailDispatchService()
    request = MailDispatchRequest("EVENT", "", "Temat", "<p>Body</p>", {})
    failing = MailDispatchRequest("EVENT", "user@example.com", "Temat", "<p>Body</p>", {})

    assert service.dispatch(request, sender=lambda **kwargs: None) is False
    assert service.dispatch(failing, sender=lambda **kwargs: (_ for _ in ()).throw(RuntimeError("boom"))) is False


def test_build_context_for_submission_uses_submission_columns():
    service = MailDispatchService()
    submission = SimpleNamespace(
        __table__=SimpleNamespace(
            columns=[
                SimpleNamespace(name="submission_id"),
                SimpleNamespace(name="email"),
                SimpleNamespace(name="process_status"),
            ]
        ),
        data_json={"imiona": "Jan"},
        submission_id="abc",
        email="jan@example.com",
        process_status="FORM_SUBMITTED",
        pdf_filename="",
    )
    form = SimpleNamespace(name="Form", slug="form")

    context = service.build_context_for_submission(form, submission, [])

    assert context["imiona"] == "Jan"
    assert context["email"] == "jan@example.com"
    assert context["form_name"] == "Form"


def test_dispatch_raw_logs_success_and_failure(app):
    class FakeDb:
        def __init__(self):
            self.rows = []

        def add(self, row):
            self.rows.append(row)

        def execute(self, _statement):  # archive check: the submission is active
            return SimpleNamespace(scalar_one_or_none=lambda: None)

    db = FakeDb()
    sent = []
    def sender(**kwargs):
        assert len(db.rows) == 1 and db.rows[0].status == 'pending'
        assert 'credential-secret' not in db.rows[0].html_body
        sent.append(kwargs)
    service = MailDispatchService(smtp_sender=sender)

    with app.app_context():
        result = service.dispatch_raw(
            event_type="manual",
            recipient="jan@example.com",
            subject="Temat",
            html_body="<p>Body credential-secret</p>",
            db=db,
            form=SimpleNamespace(id=1),
            submission=SimpleNamespace(id=2, submission_id="abc", access_token='credential-secret'),
        )

    assert result.status == "sent"
    assert db.rows[0].status == "sent"
    assert db.rows[0].public_submission_id == "abc"
    assert sent[0]["to_emails"] == ["jan@example.com"]


def test_at_most_once_claim_survives_crash_after_smtp_acceptance(admin_app):
    form_id = create_form(admin_app, slug="at-most-once-mail")
    factory = create_session_factory(admin_app.config["DATABASE_URL"])
    with factory() as db:
        submission = FormSubmission(
            submission_id="at-most-once-1",
            form_slug="at-most-once-mail",
            email="jan@example.com",
            process_status="FORM_SUBMITTED",
            workflow_step="submission",
            workflow_stage="submission",
        )
        db.add(submission)
        db.commit()
        submission_id = submission.id

    deliveries = []

    def sender(**kwargs):
        deliveries.append(kwargs)

    service = MailDispatchService(smtp_sender=sender)
    marker = '{"at_most_once_key": "operation-1"}'
    with admin_app.app_context():
        with factory() as db:
            first = service.dispatch_raw(
                event_type="submission_received",
                recipient="jan@example.com",
                subject="Temat",
                html_body="<p>Body</p>",
                db=db,
                form=db.get(Form, form_id),
                submission=db.get(FormSubmission, submission_id),
                at_most_once_marker=marker,
            )
            assert first.status == "sent"
            db.rollback()  # symulacja utraty aktualizacji sent po akceptacji SMTP

        with factory() as db:
            claimed = db.execute(select(EmailLog).where(
                EmailLog.submission_id == submission_id,
                EmailLog.administrator_message == marker,
            )).scalar_one()
            assert claimed.status == "pending"

        with factory() as db:
            repeated = service.dispatch_raw(
                event_type="submission_received",
                recipient="jan@example.com",
                subject="Temat",
                html_body="<p>Body</p>",
                db=db,
                form=db.get(Form, form_id),
                submission=db.get(FormSubmission, submission_id),
                at_most_once_marker=marker,
            )

    assert repeated.status == "skipped"
    assert len(deliveries) == 1


def test_submission_received_operation_id_uses_at_most_once_claim(admin_app, monkeypatch):
    create_form(admin_app, slug="receipt-at-most-once", mail_mode="system")
    factory = create_session_factory(admin_app.config["DATABASE_URL"])
    with factory() as db:
        db.add(PlatformMailTemplate(
            template_type="submission_received",
            name="Receipt",
            subject="Odebrano {{ submission_id }}",
            html_body="<p>Odebrano</p>",
            text_body="Odebrano",
            is_active=True,
        ))
        db.add(FormSubmission(
            submission_id="receipt-at-most-once-1",
            form_slug="receipt-at-most-once",
            form_name="Receipt",
            email="jan@example.com",
            process_status="FORM_SUBMITTED",
            workflow_step="submission",
            workflow_stage="submission",
        ))
        db.commit()

    deliveries = []
    dispatch = admin_app.extensions["services"].mail_dispatch_service
    dispatch.smtp_sender = lambda **kwargs: deliveries.append(kwargs)
    monkeypatch.setattr(dispatch, "_commit_email_log", lambda _db: False)

    with admin_app.test_request_context("/"):
        first = dispatch.dispatch_submission_received(
            "receipt-at-most-once-1",
            operation_id="pdf-operation-1",
        )
        repeated = dispatch.dispatch_submission_received(
            "receipt-at-most-once-1",
            operation_id="pdf-operation-1",
        )

    assert first.status == "sent"
    assert repeated.status == "skipped"
    assert len(deliveries) == 1
    with factory() as db:
        log = db.execute(select(EmailLog).where(
            EmailLog.public_submission_id == "receipt-at-most-once-1",
        )).scalar_one()
        assert log.status == "pending"


def test_dispatch_raw_missing_recipient_is_safe_and_logged():
    class FakeDb:
        def __init__(self):
            self.rows = []

        def add(self, row):
            self.rows.append(row)

        def execute(self, _statement):  # archive check: the submission is active
            return SimpleNamespace(scalar_one_or_none=lambda: None)

    db = FakeDb()
    result = MailDispatchService().dispatch_raw(
        event_type="manual",
        recipient="",
        subject="Temat",
        html_body="<p>Body</p>",
        db=db,
        form=SimpleNamespace(id=1),
        submission=SimpleNamespace(id=2, submission_id="abc"),
    )

    assert result.status == "skipped"
    assert db.rows[0].status == "skipped"
    assert "Brak odbiorcy" in db.rows[0].error_message


def _seed_new_submission_notice(app, slug, *, enabled, recipient, submitted_at=None,
                                system_mail_disabled=False, submission_email=""):
    definition = {"title": f"Formularz {slug}", "fields": [],
                  "system_mail_disabled": system_mail_disabled,
                  "new_submission_notification": {"enabled": enabled, "recipient_email": recipient}}
    form_id = create_form(app, slug=slug, definition_json=definition)
    factory = create_session_factory(app.config["DATABASE_URL"])
    with factory() as db:
        version = FormVersion(form_id=form_id, version_major=1, version_minor=0,
                              version_label="1.0", status="published", definition_json=definition)
        db.add(version)
        db.flush()
        submission = FormSubmission(submission_id=f"submission-{slug}", form_slug=slug,
                                    form_version_id=version.id, pesel="12345678901",
                                    email=submission_email,
                                    process_status="FORM_SUBMITTED")
        if submitted_at is not None:
            submission.created_at = submitted_at
        db.add(submission)
        db.commit()
    return form_id, f"submission-{slug}"


def test_system_mail_switch_skips_form_mail_but_allows_workflow_manual_and_global(admin_app):
    form_id, public_id = _seed_new_submission_notice(
        admin_app, "system-mail-off", enabled=True, recipient="office@example.org",
        system_mail_disabled=True, submission_email="participant@example.org")
    _, enabled_id = _seed_new_submission_notice(
        admin_app, "system-mail-on", enabled=True, recipient="office@example.org")
    sent = []
    dispatcher = admin_app.extensions["services"].mail_dispatch_service
    dispatcher.smtp_sender = lambda **kwargs: sent.append(kwargs)
    factory = create_session_factory(admin_app.config["DATABASE_URL"])
    with admin_app.test_request_context("/"):
        assert dispatcher.dispatch_new_submission_notification(public_id).error_message == "SYSTEM_MAIL_DISABLED"
        assert dispatcher.dispatch_submission_received(public_id).error_message == "SYSTEM_MAIL_DISABLED"
        assert dispatcher.dispatch_new_submission_notification(enabled_id).sent
        with factory() as db:
            form = db.get(Form, form_id)
            submission = db.execute(select(FormSubmission).where(
                FormSubmission.submission_id == public_id)).scalar_one()
            form.definition_json = {**form.definition_json, "system_mail_disabled": False}
            db.flush()
            workflow = dispatcher.dispatch_to_submission(
                db=db, form=form, submission=submission,
                template=SimpleNamespace(subject="Workflow", html_body="<p>Workflow</p>",
                                         text_body="Workflow", is_active=True),
                to_email=submission.email, event_type="stage_rollback")
            manual = dispatcher.dispatch_raw(
                db=db, form=form, submission=submission, event_type="manual",
                recipient=submission.email, subject="Ręczna", html_body="<p>Ręczna</p>")
            db.commit()
            assert workflow.sent and manual.sent
        global_result = MailDispatchService(smtp_sender=lambda **kwargs: sent.append(kwargs)).dispatch_raw(
            event_type="password_reset", recipient="user@example.org", subject="Reset",
            html_body="<p>Reset</p>", system_mail=True)
        assert global_result.sent
    with factory() as db:
        logs = db.execute(select(EmailLog).where(
            EmailLog.public_submission_id == public_id)).scalars().all()
        assert {log.event_type for log in logs if log.error_message == "SYSTEM_MAIL_DISABLED"} == {
            "new_submission_admin", "submission_received"}
        assert all(log.status == "skipped" for log in logs if log.error_message == "SYSTEM_MAIL_DISABLED")
    assert len(sent) == 4


def test_new_submission_notice_is_per_form_version_and_idempotent(admin_app):
    first_id, first = _seed_new_submission_notice(admin_app, "notice-first", enabled=True,
                                                   recipient="first@example.org")
    _, second = _seed_new_submission_notice(admin_app, "notice-second", enabled=True,
                                            recipient="second@example.org")
    _, disabled = _seed_new_submission_notice(admin_app, "notice-disabled", enabled=False,
                                              recipient="third@example.org")
    sent = []
    dispatcher = admin_app.extensions["services"].mail_dispatch_service
    dispatcher.smtp_sender = lambda **kwargs: sent.append(kwargs)
    factory = create_session_factory(admin_app.config["DATABASE_URL"])
    with factory() as db:
        db.get(Form, first_id).definition_json = {"title": "Zmieniona wersja",
            "fields": [], "new_submission_notification": {"enabled": True, "recipient_email": "new@example.org"}}
        db.commit()
    with admin_app.app_context():
        assert dispatcher.dispatch_new_submission_notification(first).sent
        assert dispatcher.dispatch_new_submission_notification(second).sent
        assert dispatcher.dispatch_new_submission_notification(disabled).status == "skipped"
        assert dispatcher.dispatch_new_submission_notification(first).status == "skipped"
    assert [item["to_emails"] for item in sent] == [["first@example.org"], ["second@example.org"]]
    assert "Formularz notice-first" in sent[0]["subject"]
    assert first in sent[0]["text_body"]
    assert re.search(r"Data wpływu: \d{2}\.\d{2}\.\d{4}, \d{2}:\d{2}:\d{2}", sent[0]["text_body"])
    assert "12345678901" not in str(sent)
    assert all(item["attachments"] == [] for item in sent)
    with factory() as db:
        logs = db.execute(select(EmailLog).where(EmailLog.event_type == "new_submission_admin")).scalars().all()
        assert len(logs) == 2 and all(log.status == "sent" for log in logs)
        submission = db.execute(select(FormSubmission).where(FormSubmission.submission_id == first)).scalar_one()
        submission.process_status = "WAITING_FOR_OFFICER_DECISION"
        db.commit()
    assert admin_app.extensions["services"].submission_document_service.record_generated_document(
        submission_id=first, form_slug="notice-first", filename="extra.pdf",
        file_bytes=b"%PDF-1.4\n", document_id="extra", document_type="extra")
    with admin_app.app_context():
        assert dispatcher.dispatch_new_submission_notification(first).status == "skipped"
    assert len(sent) == 2


def test_notice_uses_historical_version_footer_in_html_and_text(admin_app):
    form_id, public_id = _seed_new_submission_notice(
        admin_app, "historical-footer", enabled=True, recipient="office@example.org")
    factory = create_session_factory(admin_app.config["DATABASE_URL"])
    with factory() as db:
        submission = db.execute(select(FormSubmission).where(
            FormSubmission.submission_id == public_id)).scalar_one()
        version = submission.form_version
        version.definition_json = {
            **version.definition_json,
            "mail_footer": {"html_body": "<p>Historyczna stopka &amp; kontakt</p>",
                            "links": [{"label": "Pomoc", "url": "https://example.org/pomoc"}]},
        }
        db.add(MailFooter(form_id=form_id, name="Nowa stopka", html_body="Nowa treść",
                          is_default=True, is_active=True))
        db.commit()
    sent = []
    dispatcher = admin_app.extensions["services"].mail_dispatch_service
    dispatcher.smtp_sender = lambda **kwargs: sent.append(kwargs)
    with admin_app.app_context():
        assert dispatcher.dispatch_new_submission_notification(public_id).sent
    html_body, text_body = sent[0]["html_body"], sent[0]["text_body"]
    assert "Historyczna stopka &amp; kontakt" in html_body
    assert "Historyczna stopka & kontakt" in text_body
    assert "https://example.org/pomoc" in html_body
    assert "https://example.org/pomoc" in text_body
    assert "Nowa treść" not in html_body + text_body
    assert text_body.strip().endswith("https://example.org/pomoc)")


def test_formatted_training_notice_has_matching_action_and_submission_details(admin_app):
    form_id, public_id = _seed_new_submission_notice(
        admin_app, "training-notice", enabled=False, recipient="office@example.org")
    dispatcher = admin_app.extensions["services"].mail_dispatch_service
    sent = []
    dispatcher.smtp_sender = lambda **kwargs: sent.append(kwargs)
    factory = create_session_factory(admin_app.config["DATABASE_URL"])
    with admin_app.app_context(), factory() as db:
        form = db.get(Form, form_id)
        submission = db.execute(select(FormSubmission).where(
            FormSubmission.submission_id == public_id)).scalar_one()
        result = dispatcher.dispatch_formatted_notice(
            db=db, form=form, submission=submission,
            event_type="training_attendance_invitation", recipient="user@example.org",
            subject="Potwierdź obecność", title="Potwierdzenie obecności",
            message="Potwierdź obecność na szkoleniu A.",
            action_text="Otwórz link i potwierdź obecność.",
            action_url="https://example.org/obecnosc/abc",
            action_link_label="Potwierdź obecność")
        assert result.sent
    assert "Potwierdź obecność na szkoleniu A." in sent[0]["html_body"]
    assert "Potwierdź obecność na szkoleniu A." in sent[0]["text_body"]
    assert public_id in sent[0]["html_body"] and public_id in sent[0]["text_body"]
    assert "https://example.org/obecnosc/abc" in sent[0]["html_body"]
    assert "https://example.org/obecnosc/abc" in sent[0]["text_body"]


def _seed_document_notice(app, slug, *, enabled=True, selected=None):
    definition = {
        "title": f"Formularz {slug}", "fields": [],
        "workflow": {"steps": [
            {"id": "declaration", "admin_label": "Deklaracja"},
            {"id": "agreement", "admin_label": "Umowa"},
        ]},
        "documents": [
            {"id": "decl", "label": "Deklaracja uczestnika", "workflow_step": "declaration"},
            {"id": "contract", "label": "Podpisana umowa", "workflow_step": "agreement"},
        ],
        "new_submission_notification": {
            "enabled": False, "recipient_email": "office@example.org",
            "document_notifications_enabled": enabled,
            "document_notification_steps": ["declaration"] if selected is None else selected,
        },
    }
    form_id = create_form(app, slug=slug, definition_json=definition)
    factory = create_session_factory(app.config["DATABASE_URL"])
    public_id = f"submission-{slug}"
    with factory() as db:
        version = FormVersion(form_id=form_id, version_major=1, version_minor=0,
                              version_label="1.0", status="published", definition_json=definition)
        db.add(version)
        db.flush()
        db.add(FormSubmission(submission_id=public_id, form_slug=slug,
                              form_version_id=version.id, access_token="private-token-123",
                              process_status="FORM_SUBMITTED"))
        db.commit()
    return form_id, public_id


def test_document_notice_uses_versioned_workflow_filters_and_file_log(admin_app):
    form_id, public_id = _seed_document_notice(admin_app, "document-notice")
    dispatcher = admin_app.extensions["services"].mail_dispatch_service
    metadata = admin_app.extensions["services"].submission_document_service
    sent = []
    dispatcher.smtp_sender = lambda **kwargs: sent.append(kwargs)
    factory = create_session_factory(admin_app.config["DATABASE_URL"])
    with factory() as db:
        db.get(Form, form_id).definition_json = {
            "title": "Zmieniona definicja", "new_submission_notification": {
                "document_notifications_enabled": False, "recipient_email": "wrong@example.org"}}
        db.add(FormVersion(form_id=form_id, version_major=2, version_minor=0,
                           version_label="2.0", status="draft", definition_json={
                               "title": "Nowa wersja", "workflow": {"steps": [{"id": "other"}]},
                               "new_submission_notification": {
                                   "document_notifications_enabled": False,
                                   "recipient_email": "wrong@example.org",
                               },
                           }))
        db.commit()
    with admin_app.app_context():
        assert metadata.record_generated_document(
            submission_id=public_id, form_slug="document-notice", filename="generated.pdf",
            file_bytes=b"generated", document_id="decl", document_type="decl",
            storage_path="output/generated.pdf")
        assert metadata.record_document_metadata(
            submission_id=public_id, form_slug="document-notice", filename="contract.pdf",
            file_bytes=b"contract", document_id="contract", document_type="contract",
            original_filename="contract.pdf", status="uploaded", uploaded_by_source="participant",
            workflow_step_at_upload="agreement", storage_path="output/contract.pdf")
        assert metadata.record_document_metadata(
            submission_id=public_id, form_slug="document-notice", filename="office.pdf",
            file_bytes=b"office", document_id="decl", document_type="decl",
            original_filename="office.pdf", status="signed", uploaded_by_source="office",
            workflow_step_at_upload="declaration", storage_path="output/office.pdf")
        assert metadata.record_document_metadata(
            submission_id=public_id, form_slug="document-notice", filename="rejected.pdf",
            file_bytes=b"rejected", document_id="decl", document_type="decl",
            original_filename="rejected.pdf", status="rejected", uploaded_by_source="participant",
            workflow_step_at_upload="declaration", storage_path="output/rejected.pdf")
        assert sent == []
        for _ in range(2):
            assert metadata.record_document_metadata(
                submission_id=public_id, form_slug="document-notice", filename="decl.pdf",
                file_bytes=b"declaration", document_id="decl", document_type="decl",
                original_filename="decl.pdf", status="signed", signed=True,
                uploaded_by_source="participant", workflow_step_at_upload="declaration",
                signed_at=datetime(2026, 10, 22, 12, 32, tzinfo=timezone.utc),
                storage_path="output/decl.pdf")
    assert len(sent) == 1
    assert sent[0]["to_emails"] == ["office@example.org"]
    assert "Dokument: Deklaracja uczestnika" in sent[0]["text_body"]
    assert "Dokumenty:\n- Deklaracja uczestnika" in sent[0]["text_body"]
    assert "<h2" in sent[0]["html_body"] and "Dokumenty" in sent[0]["html_body"]
    assert "<p>" not in sent[0]["text_body"]
    assert "Data wpływu: 22.10.2026, 14:32:00" in sent[0]["text_body"]
    assert "private-token-123" not in str(sent)
    assert "output/" not in str(sent)
    with factory() as db:
        logs = db.execute(select(EmailLog).where(
            EmailLog.event_type == "document_received")).scalars().all()
        assert len(logs) == 1
        assert logs[0].status == "sent"
        assert logs[0].administrator_message.startswith("file:")
        first_event = logs[0].administrator_message
    with admin_app.app_context():
        assert metadata.record_document_metadata(
            submission_id=public_id, form_slug="document-notice", filename="decl.pdf",
            file_bytes=b"corrected declaration", document_id="decl", document_type="decl",
            original_filename="decl.pdf", status="signed", signed=True,
            uploaded_by_source="participant", workflow_step_at_upload="declaration",
            storage_path="output/decl.pdf")
    assert len(sent) == 2
    with factory() as db:
        logs = db.execute(select(EmailLog).where(
            EmailLog.event_type == "document_received")).scalars().all()
        assert len(logs) == 2
        assert logs[-1].administrator_message != first_event


def test_document_notice_can_wait_for_required_audit_before_dispatch(admin_app):
    _, public_id = _seed_document_notice(
        admin_app,
        "document-audit-gate",
        selected=["agreement"],
    )
    services = admin_app.extensions["services"]
    sent = []
    services.mail_dispatch_service.smtp_sender = lambda **kwargs: sent.append(kwargs)
    payload = b"signed training agreement"

    with admin_app.app_context():
        assert services.submission_document_service.record_document_metadata(
            submission_id=public_id,
            form_slug="document-audit-gate",
            filename="agreement-signed.pdf",
            file_bytes=payload,
            document_id="training_agreement",
            document_type="signed_training_agreement",
            original_filename="agreement-signed.pdf",
            status="signed",
            signed=True,
            uploaded_by_source="participant",
            workflow_step_at_upload="agreement",
            storage_path="output/agreement-signed.pdf",
            dispatch_notification=False,
        )
        assert sent == []

        services.mail_dispatch_service.dispatch_document_received_notification(
            public_id,
            document_id="training_agreement",
            filename="agreement-signed.pdf",
            checksum_sha256=sha256(payload).hexdigest(),
        )

    assert len(sent) == 1


@pytest.mark.parametrize("enabled,selected", [(False, ["declaration"]), (True, [])])
def test_document_notice_requires_enabled_selected_step(admin_app, enabled, selected):
    _, public_id = _seed_document_notice(admin_app, f"document-disabled-{enabled}-{len(selected)}",
                                         enabled=enabled, selected=selected)
    dispatcher = admin_app.extensions["services"].mail_dispatch_service
    sent = []
    dispatcher.smtp_sender = lambda **kwargs: sent.append(kwargs)
    with admin_app.app_context():
        assert admin_app.extensions["services"].submission_document_service.record_document_metadata(
            submission_id=public_id, form_slug=f"document-disabled-{enabled}-{len(selected)}",
            filename="decl.pdf", file_bytes=b"declaration", document_id="decl",
            document_type="decl", original_filename="decl.pdf", status="uploaded",
            uploaded_by_source="participant", workflow_step_at_upload="declaration",
            storage_path="output/decl.pdf")
    assert sent == []


def test_document_notice_resolves_document_assignment_without_current_step(admin_app):
    form_id, public_id = _seed_document_notice(admin_app, "document-assignment")
    sent = []
    admin_app.extensions["services"].mail_dispatch_service.smtp_sender = lambda **kwargs: sent.append(kwargs)
    with admin_app.test_request_context("/document-steps/document-assignment/upload"):
        assert admin_app.extensions["services"].submission_document_service.record_document_metadata(
            submission_id=public_id, form_slug="document-assignment",
            filename="decl.pdf", file_bytes=b"document", document_id="decl",
            document_type="decl", original_filename="decl.pdf", status="uploaded",
            uploaded_by_source="participant", workflow_step_at_upload="",
            storage_path="output/decl.pdf")
    assert len(sent) == 1
    assert f"/admin/forms/{form_id}/submissions/" in sent[0]["text_body"]
    assert "Przejdź do zgłoszenia" in sent[0]["html_body"]
    assert "private-token-123" not in str(sent)


@pytest.mark.parametrize("submitted_at, expected", [
    (datetime(2026, 1, 15, 10, 11, 12, tzinfo=timezone.utc), "15.01.2026, 11:11:12"),
    (datetime(2026, 7, 15, 10, 11, 12, tzinfo=timezone.utc), "15.07.2026, 12:11:12"),
    (datetime(2026, 3, 29, 0, 59, 59, tzinfo=timezone.utc), "29.03.2026, 01:59:59"),
    (datetime(2026, 3, 29, 1, 0, 0, tzinfo=timezone.utc), "29.03.2026, 03:00:00"),
    (datetime(2026, 10, 25, 0, 59, 59, tzinfo=timezone.utc), "25.10.2026, 02:59:59"),
    (datetime(2026, 10, 25, 1, 0, 0, tzinfo=timezone.utc), "25.10.2026, 02:00:00"),
])
def test_new_submission_notice_uses_persisted_time_in_warsaw(admin_app, submitted_at, expected):
    _, public_id = _seed_new_submission_notice(
        admin_app, "notice-time", enabled=True, recipient="office@example.org",
        submitted_at=submitted_at,
    )
    admin_app.config["APP_TIMEZONE"] = "UTC"
    sent = []
    dispatcher = admin_app.extensions["services"].mail_dispatch_service
    dispatcher.smtp_sender = lambda **kwargs: sent.append(kwargs)

    with admin_app.app_context():
        assert dispatcher.dispatch_new_submission_notification(public_id).sent

    assert f"Data wpływu: {expected}" in sent[0]["text_body"]
    assert f"Data wpływu: {expected}" in html_to_text(sent[0]["html_body"])


def test_new_submission_creation_persists_full_utc_timestamp(admin_app):
    definition = {"title": "Formularz czasu", "fields": []}
    create_form(admin_app, slug="notice-created-at", definition_json=definition)
    service = admin_app.extensions["services"].submission_service

    before = datetime.now(timezone.utc)
    with admin_app.app_context():
        submission = service.create_submission(
            "notice-created-at", definition, {}, dispatch_received=False, start_workflow=False,
        )
    after = datetime.now(timezone.utc)

    factory = create_session_factory(admin_app.config["DATABASE_URL"])
    with factory() as db:
        saved = db.execute(select(FormSubmission).where(
            FormSubmission.submission_id == submission["submission_id"]
        )).scalar_one()
        stored_at = saved.created_at.replace(tzinfo=timezone.utc) if saved.created_at.tzinfo is None else saved.created_at
    assert before <= stored_at <= after


def test_new_submission_notice_smtp_failure_keeps_submission(admin_app):
    _, public_id = _seed_new_submission_notice(admin_app, "notice-failure", enabled=True,
                                               recipient="office@example.org")
    calls = []
    def failing_sender(**kwargs):
        calls.append(kwargs)
        raise OSError("SMTP unavailable")
    dispatcher = admin_app.extensions["services"].mail_dispatch_service
    dispatcher.smtp_sender = failing_sender
    with admin_app.app_context():
        assert dispatcher.dispatch_new_submission_notification(public_id).status == "failed"
        assert dispatcher.dispatch_new_submission_notification(public_id).status == "skipped"
    assert len(calls) == 1
    factory = create_session_factory(admin_app.config["DATABASE_URL"])
    with factory() as db:
        assert db.execute(select(FormSubmission.id).where(FormSubmission.submission_id == public_id)).scalar_one()
        log = db.execute(select(EmailLog).where(EmailLog.event_type == "new_submission_admin")).scalar_one()
        assert log.status == "failed"
