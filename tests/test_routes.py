import io
import json
import re
from pathlib import Path
from types import SimpleNamespace

from flask import g, render_template, url_for
from werkzeug.datastructures import MultiDict
from source_helpers import csrf_token, read_css


def issued_token(response):
    """Without a database the token is only in the links of the confirmation, never in the row."""
    return re.search(r"token=([\w-]{43})", response.get_data(as_text=True)).group(1)


def test_index_lists_available_forms(client):
    response = client.get("/")

    assert response.status_code == 200
    assert "Formularz" in response.get_data(as_text=True)
    assert "Wybierz formularz</p>" in response.get_data(as_text=True)
    assert 'aria-label="Wypełnij formularz:' in response.get_data(as_text=True)
    assert 'class="form-tile__action">Wypełnij formularz</span>' in response.get_data(as_text=True)


def test_form_page_loads(client):
    response = client.get("/form/formularz_zgloszeniowy")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Formularz" in html
    assert 'name="imie"' in html
    assert 'name="pesel"' in html
    assert '<h3>Twoje dane</h3>' in html
    assert "Sprawdź dane przed wysłaniem" in html


def test_public_form_description_keeps_safe_formatting(client, app):
    app.testing_storage.form_definition = {
        **app.testing_storage.form_definition,
        "description": '<p style="text-align:right"><strong>Opis</strong><br>Linia</p>'
                       '<ul><li>Punkt</li></ul><svg onload="alert(1)"></svg>',
    }
    html = client.get("/form/formularz_zgloszeniowy").get_data(as_text=True)
    assert '<div class="form-description"><p class="form-description-align-right"><strong>Opis</strong><br>Linia</p><ul><li>Punkt</li></ul></div>' in html
    assert "alert(1)" not in html


def test_public_review_validates_without_saving_and_confirmation_is_single_use(client, app, valid_form_data):
    invalid = client.post("/form/formularz_zgloszeniowy/review", data={**valid_form_data, "email": "invalid"})
    assert invalid.status_code == 400
    assert invalid.json["errors"].get("email")
    assert app.extensions["services"].submission_repository.list_by_form("formularz_zgloszeniowy") == []

    preview = client.post("/form/formularz_zgloszeniowy/review", data=valid_form_data)
    assert preview.status_code == 200
    assert preview.json["ok"] is True
    assert any(item["value"] == "Jan" for item in preview.json["summary"])
    assert app.extensions["services"].submission_repository.list_by_form("formularz_zgloszeniowy") == []

    revalidated = client.post("/submit/formularz_zgloszeniowy/confirm", data={
        **valid_form_data, "email": "invalid", "review_token": preview.json["review_token"],
    }, headers={"Accept": "application/json"})
    assert revalidated.status_code == 400
    assert "email" in revalidated.json["errors"]
    assert app.extensions["services"].submission_repository.list_by_form("formularz_zgloszeniowy") == []

    changed = client.post("/submit/formularz_zgloszeniowy/confirm", data={
        **valid_form_data, "imie": "Adam", "review_token": preview.json["review_token"],
    })
    assert changed.status_code == 409
    confirmed = client.post("/submit/formularz_zgloszeniowy/confirm", data={
        **valid_form_data, "review_token": preview.json["review_token"],
    }, headers={"Accept": "application/json"})
    assert confirmed.status_code == 200
    assert confirmed.json["ok"] is True
    assert "/result/formularz_zgloszeniowy/" in confirmed.json["result_url"]
    assert client.get(confirmed.json["result_url"]).status_code == 200
    repeated = client.post("/submit/formularz_zgloszeniowy/confirm", data={
        **valid_form_data, "review_token": preview.json["review_token"],
    })
    assert repeated.status_code == 409
    repeated_json = client.post("/submit/formularz_zgloszeniowy/confirm", data={
        **valid_form_data, "review_token": preview.json["review_token"],
    }, headers={"Accept": "application/json"})
    assert repeated_json.status_code == 200
    # The same submission through a new link: a stored digest cannot give back the first one.
    assert repeated_json.json["result_url"].split("?")[0] == confirmed.json["result_url"].split("?")[0]
    assert client.get(repeated_json.json["result_url"]).status_code == 200


def test_public_review_and_confirmation_require_csrf(client, app, valid_form_data):
    app.config["WTF_CSRF_ENABLED"] = True
    page = client.get("/form/formularz_zgloszeniowy").get_data(as_text=True)
    token = csrf_token(page)
    assert client.post("/form/formularz_zgloszeniowy/review", data=valid_form_data).status_code == 400
    reviewed = client.post("/form/formularz_zgloszeniowy/review", data={**valid_form_data, "csrf_token": token})
    assert reviewed.status_code == 200
    assert client.post("/submit/formularz_zgloszeniowy/confirm", data={
        **valid_form_data, "review_token": reviewed.json["review_token"],
    }).status_code == 400


def test_public_section_wording_preserves_definition_and_address_fields(client, app):
    from copy import deepcopy

    definition = app.testing_storage.form_definition
    definition['fields'].append({'type': 'section', 'label': 'Status kandydata / kandydatki i dane dodatkowe'})
    definition['fields'].append({'type': 'text', 'name': 'status_note', 'label': 'Dodatkowe informacje'})
    original = deepcopy(definition)
    html = client.get('/form/formularz_zgloszeniowy').get_data(as_text=True)
    assert '<h3>Twój status</h3>' in html
    assert '<h3>Dane kontaktowe</h3>' in html
    for name in ('wojewodztwo', 'powiat', 'gmina', 'miejscowosc', 'ulica', 'nr_budynku', 'nr_lokalu', 'kod_pocztowy'):
        assert f'name="{name}"' in html
    assert definition == original


def test_contact_preserves_details_without_duplicate_heading(app):
    from flask import render_template

    page = dict(title='Kontakt', content_html='<p>Biuro projektu</p>', address='Testowa 1\nZielona Góra',
                email='biuro@example.org', phones=[dict(label='tel.', number='123456789')])
    with app.test_request_context('/kontakt'):
        html = render_template('contact.html', page=page)
    assert '<h2>Kontakt</h2>' in html
    assert 'Dane kontaktowe' not in html
    for value in ('Biuro projektu', 'Testowa 1', 'Zielona Góra', '123456789', 'mailto:biuro@example.org'):
        assert value in html


def test_form_page_pesel_autofill_locks_dependent_fields(client):
    response = client.get("/form/formularz_zgloszeniowy")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "lockAutoField" in html
    assert 'mirror.type = "hidden"' in html
    assert 'el.addEventListener("blur", updateFromPesel)' in html


def test_initial_form_hides_after_acceptance_fields(client, app):
    app.testing_storage.form_definition = {
        **app.testing_storage.form_definition,
        "fields": [
            *app.testing_storage.form_definition["fields"],
            {
                "type": "text",
                "name": "post_acceptance_note",
                "label": "Dodatkowa informacja",
                "required": True,
                "stage": "after_officer_acceptance",
            },
        ],
    }

    response = client.get("/form/formularz_zgloszeniowy")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert 'name="post_acceptance_note"' not in html


def test_public_form_renders_admin_logo_under_title_without_static_header(client, app):
    app.testing_storage.form_definition = {
        **app.testing_storage.form_definition,
        "logo_url": "/assets/logos/1/admin-logo.png",
        "logo_alignment": "left",
        "header_image": "Logo/static-big-logo.png",
    }

    response = client.get("/form/formularz_zgloszeniowy")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert html.index("<h2>Formularz") < html.index('src="/assets/logos/1/admin-logo.png"')
    assert "form-logo-row form-logo-row--left" in html
    assert "form-header-image" not in html
    assert "Logo/static-big-logo.png" not in html


def test_public_form_without_logo_does_not_render_logo_container(client, app):
    app.testing_storage.form_definition = {
        **app.testing_storage.form_definition,
        "logo_url": "",
    }

    response = client.get("/form/formularz_zgloszeniowy")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "form-logo-row" not in html


def test_public_form_logo_alignment_classes(client, app):
    for alignment in ["left", "center", "right"]:
        app.testing_storage.form_definition = {
            **app.testing_storage.form_definition,
            "logo_url": f"/assets/logos/1/{alignment}.png",
            "logo_alignment": alignment,
        }

        html = client.get("/form/formularz_zgloszeniowy").get_data(as_text=True)

        assert f"form-logo-row form-logo-row--{alignment}" in html


def test_public_form_logo_css_keeps_fixed_height_and_alignment_rules():
    stylesheet = read_css("static/css/style.css")
    logo_block = stylesheet.split(".form-logo {", 1)[1].split("}", 1)[0]

    assert "height: 84px;" in logo_block
    assert "width: auto;" in logo_block
    assert "object-fit: contain;" in logo_block
    assert "justify-content: flex-start;" in stylesheet
    assert "justify-content: center;" in stylesheet
    assert "justify-content: flex-end;" in stylesheet


def test_form_page_sanitizes_configured_html(client, app):
    app.testing_storage.form_definition = {
        **app.testing_storage.form_definition,
        "fields": [
            {
                "type": "static_text",
                "label": '<script>alert("x")</script><strong>Bezpieczny opis</strong>',
            },
            *app.testing_storage.form_definition["fields"],
        ],
    }

    response = client.get("/form/formularz_zgloszeniowy")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert 'alert("x")' not in html
    assert "<strong>Bezpieczny opis</strong>" in html


def test_static_text_renders_saved_html_in_field_order_without_becoming_an_answer(client, app, valid_form_data):
    fields = app.testing_storage.form_definition["fields"]
    app.testing_storage.form_definition = {
        **app.testing_storage.form_definition,
        "fields": [
            fields[0], fields[1],
            {
                "type": "static_text", "name": "informacja", "label": "Tekst informacyjny",
                "required": True,
                "content_html": (
                    '<h2>Ważna informacja</h2><p><strong>Pogrubienie</strong> i <em>kursywa</em></p>'
                    '<ul><li>Punkt</li></ul><ol><li>Krok</li></ol>'
                    '<a href="https://example.org" onclick="alert(1)">Odnośnik</a>'
                    '<a href="javascript:alert(2)">Niebezpieczny link</a>'
                    '<a href="data:text/html,broken">Niebezpieczny adres</a>'
                    '<div><img src=x onerror="alert(4)"></div>'
                    '<script>alert(3)</script>'
                ),
            },
            *fields[2:],
        ],
    }

    response = client.get("/form/formularz_zgloszeniowy")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert html.index('name="imie"') < html.index("Ważna informacja") < html.index('name="nazwisko"')
    assert '<h2>Ważna informacja</h2>' in html
    assert '<p><strong>Pogrubienie</strong> i <em>kursywa</em></p>' in html
    assert '<ul><li>Punkt</li></ul><ol><li>Krok</li></ol>' in html
    assert 'href="https://example.org"' in html
    assert 'href="javascript:' not in html
    assert 'onclick=' not in html
    assert 'alert(3)' not in html
    assert 'alert(4)' not in html
    assert 'name="informacja"' not in html
    assert "Tekst informacyjny" not in html

    review = client.post("/form/formularz_zgloszeniowy/review", data=valid_form_data)
    assert review.status_code == 200
    assert "informacja" not in review.json.get("errors", {})


def test_version_preview_renders_static_text_from_snapshot(app):
    definition = {
        "title": "Formularz", "workflow": {"steps": []}, "documents": [],
        "fields": [
            {"name": "first", "type": "text", "label": "Pierwsze"},
            {"type": "static_text", "label": "Tekst informacyjny",
             "content_html": '<h3>Treść wersji</h3><a href="javascript:alert(1)">Link</a>'},
            {"name": "last", "type": "text", "label": "Ostatnie"},
        ],
    }
    with app.test_request_context("/admin/forms/1/versions/2/preview"):
        g.admin_user = None
        html = render_template(
            "admin/forms/version_preview.html", definition=definition,
            form=SimpleNamespace(id=1, name="Formularz"),
            version=SimpleNamespace(id=2, version_label="1.0", status="published"),
        )

    assert html.index("Pierwsze") < html.index("Treść wersji") < html.index("Ostatnie")
    assert "<h3>Treść wersji</h3>" in html
    assert 'href="javascript:' not in html
    assert "Tekst informacyjny" not in html.split("Pokaż pełną migawkę JSON", 1)[0]


def test_unknown_form_returns_404(client):
    response = client.get("/form/brak-formularza")

    assert response.status_code == 404


def test_submit_empty_form_returns_validation_errors(client):
    response = client.post("/submit/formularz_zgloszeniowy", data={})
    html = response.get_data(as_text=True)

    assert response.status_code == 400
    assert "Formularz" in html
    assert "wymagane" in html


def test_submit_invalid_email_returns_validation_error(client, valid_form_data):
    valid_form_data["email"] = "invalid-email"

    response = client.post("/submit/formularz_zgloszeniowy", data=valid_form_data)
    html = response.get_data(as_text=True)

    assert response.status_code == 400
    assert "adres e-mail" in html


def test_submit_validation_preserves_current_values_across_field_types(client, app, valid_form_data):
    # Given a populated form with one invalid field and several choice types.
    app.testing_storage.form_definition = {
        **app.testing_storage.form_definition,
        "fields": [
            *app.testing_storage.form_definition["fields"],
            {"type": "text", "name": "custom_text", "label": "Text", "default": "old default"},
            {"type": "textarea", "name": "custom_note", "label": "Note"},
            {"type": "checkbox", "name": "newsletter", "label": "Newsletter", "required": False,
             "options": [{"value": "yes", "label": "Yes"}]},
            {"type": "checkbox", "name": "optional_consent", "label": "Optional", "required": False,
             "options": [{"value": "yes", "label": "Yes"}]},
            {"type": "checkbox", "name": "interests", "label": "Interests", "required": False,
             "options": [{"value": choice, "label": choice} for choice in ("A", "B", "C")]},
            {"type": "select", "name": "topics", "label": "Topics", "multiple": True, "required": False,
             "options": ["A", "B", "C"]},
            {"type": "text", "name": "dynamic_note", "label": "Dynamic", "required": False,
             "visible_if": {"field": "praca_lubuskie", "operator": "equals", "value": "Tak"}},
        ],
    }
    data = MultiDict(list({
        **valid_form_data, "email": "invalid-email", "custom_text": "entered now",
        "custom_note": "kept textarea", "newsletter": "yes", "dynamic_note": "visible value",
    }.items()) + [("interests", "A"), ("interests", "C"), ("topics", "A"), ("topics", "C")])

    # When validation rejects the submit.
    response = client.post("/submit/formularz_zgloszeniowy", data=data)
    html = response.get_data(as_text=True)

    # Expected: no submission or workflow advance, and every current value is rendered.
    assert response.status_code == 400
    assert not app.testing_storage.csv_rows
    assert 'value="entered now"' in html
    assert 'value="invalid-email"' in html
    assert 'value="visible value"' in html
    assert 'value="600700800"' in html
    assert 'value="1990-01-01"' in html
    assert 'value="36"' in html
    assert "kept textarea" in html
    assert re.search(r'<input\b[^>]*name="newsletter"[^>]*\bchecked\b', html, re.DOTALL)
    assert not re.search(r'<input\b[^>]*name="optional_consent"[^>]*\bchecked\b', html, re.DOTALL)
    assert {
        match.group(1) for match in re.finditer(r'<input\b[^>]*name="interests"[^>]*value="([A-C])"[^>]*\bchecked\b', html, re.DOTALL)
    } == {"A", "C"}
    topics = re.search(r'<select\b[^>]*name="topics"[^>]*>(.*?)</select>', html, re.DOTALL).group(1)
    assert set(re.findall(r'<option\s+value="([A-C])"\s+selected', topics)) == {"A", "C"}
    assert re.search(r'<input\b[^>]*name="plec"[^>]*value="Mężczyzna"[^>]*\bchecked\b', html, re.DOTALL)
    assert re.search(r'<option\s+value="Wyższe magisterskie"\s+selected', html)


def test_submit_rejects_unknown_multivalue_option(client, app, valid_form_data):
    # Given a multivalue checkbox, When an unknown option is posted,
    # Expected: validation rejects it and does not finalize the submission.
    app.testing_storage.form_definition = {
        **app.testing_storage.form_definition,
        "fields": [*app.testing_storage.form_definition["fields"], {
            "type": "checkbox", "name": "interests", "label": "Interests", "required": False,
            "options": [{"value": "A", "label": "A"}, {"value": "B", "label": "B"}],
        }],
    }
    response = client.post("/submit/formularz_zgloszeniowy", data={**valid_form_data, "interests": "unknown"})
    assert response.status_code == 400
    assert "Wybrano nieprawidłową wartość" in response.get_data(as_text=True)
    assert not app.testing_storage.csv_rows


def test_predictable_compliance_error_returns_validation_response(client, app, valid_form_data, monkeypatch):
    from services.compliance_service import ComplianceError

    def reject(*_args, **_kwargs):
        raise ComplianceError("Wymagana zgoda etapowa nie została zaakceptowana.")

    monkeypatch.setattr(app.extensions["services"].submission_service, "submit_form", reject)
    response = client.post("/submit/formularz_zgloszeniowy", data=valid_form_data)
    html = response.get_data(as_text=True)

    assert response.status_code == 400
    assert "Wymagana zgoda etapowa" in html
    assert response.status_code != 500


def test_submit_valid_form_generates_pdf_and_csv_row(client, app, valid_form_data, monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "validate_submission", lambda *args, **kwargs: {})

    response = client.post("/submit/formularz_zgloszeniowy", data=valid_form_data)
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Formularz" in html

    storage = app.testing_storage
    assert len(storage.csv_rows) == 1
    assert storage.csv_rows[0]["form_slug"] == "formularz_zgloszeniowy"
    assert storage.csv_rows[0]["imie"] == valid_form_data["imie"]
    assert storage.csv_rows[0]["pdf_filename"].endswith(".pdf")
    assert storage.saved_pdfs


def test_submit_overwrites_tampered_pesel_derived_values(client, app, valid_form_data):
    tampered = {
        **valid_form_data,
        "pesel": "90010112356",
        "data_urodzenia": "2001-02-03",
        "plec": "Kobieta",
        "wiek": "7",
    }

    response = client.post("/submit/formularz_zgloszeniowy", data=tampered)

    assert response.status_code == 200
    row = app.testing_storage.csv_rows[0]
    assert row["data_urodzenia"] == "1990-01-01"
    assert row["plec"] == "Mężczyzna"
    assert row["wiek"] == "36"
    assert row["data_json"]["data_urodzenia"] == "1990-01-01"
    assert row["data_json"]["plec"] == "Mężczyzna"
    assert row["data_json"]["wiek"] == "36"


def test_submit_creates_submission_through_service(client, app, valid_form_data, monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "validate_submission", lambda *args, **kwargs: {})

    service = app.extensions["submission_service"]
    original = service.create_submission
    calls = []

    def spy_create_submission(*args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})
        return original(*args, **kwargs)

    service.create_submission = spy_create_submission
    try:
        response = client.post("/submit/formularz_zgloszeniowy", data=valid_form_data)
    finally:
        service.create_submission = original

    assert response.status_code == 200
    assert calls
    assert calls[0]["args"][0] == "formularz_zgloszeniowy"


def test_show_result_for_existing_submission(client, app, valid_form_data, monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "validate_submission", lambda *args, **kwargs: {})

    submit_response = client.post("/submit/formularz_zgloszeniowy", data=valid_form_data)
    assert submit_response.status_code == 200

    submission_id = app.testing_storage.csv_rows[0]["submission_id"]
    assert app.testing_storage.csv_rows[0]["access_token"] == ""
    response = client.get(f"/result/formularz_zgloszeniowy/{submission_id}?token={issued_token(submit_response)}")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert submission_id in html
    assert "Formularz" in html
    assert '<h2>Potwierdzamy przesłanie Twojego zgłoszenia</h2>' in html
    assert 'Status PDF' in html


def test_show_result_does_not_render_stored_access_token(client, app, valid_form_data, monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "validate_submission", lambda *args, **kwargs: {})

    submit_response = client.post("/submit/formularz_zgloszeniowy", data=valid_form_data)
    assert submit_response.status_code == 200

    row = app.testing_storage.csv_rows[0]
    token = issued_token(submit_response)
    assert token not in json.dumps(row, default=str)
    response = client.get(f"/result/formularz_zgloszeniowy/{row['submission_id']}?token={token}")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert row["access_tokens"] not in html


def test_pdf_generation_failed_result_disables_download_and_signing(client, app):
    row = {
        "submission_id": "pdf-failed-1",
        "form_slug": "formularz_zgloszeniowy",
        "form_name": "Formularz zgłoszeniowy",
        "access_token": "secret-token",
        "process_status": "PDF_GENERATION_FAILED",
        "workflow_step": "submission",
        "pdf_filename": "",
    }
    app.testing_storage.csv_rows = [row]

    response = client.get(
        "/result/formularz_zgloszeniowy/pdf-failed-1?token=secret-token"
    )
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Oczekuje na przygotowanie" in html
    assert "Pobierz PDF" not in html
    assert "Przejdź do dokumentów do podpisania" not in html
    assert "Utworzono" not in html

    upload = client.post(
        "/upload-signed/formularz_zgloszeniowy/pdf-failed-1",
        data={
            "access_token": "secret-token",
            "signed_pdf": (io.BytesIO(b"%PDF-1.4\nsigned"), "signed.pdf"),
        },
        content_type="multipart/form-data",
    )
    assert upload.status_code == 302
    assert not any("pdf-failed-1-signed.pdf" in path for path in app.testing_storage.saved_pdfs)


def test_download_pdf_returns_generated_pdf(client, app, valid_form_data, monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "validate_submission", lambda *args, **kwargs: {})

    submit_response = client.post("/submit/formularz_zgloszeniowy", data=valid_form_data)
    assert submit_response.status_code == 200

    row = app.testing_storage.csv_rows[0]
    response = client.get(
        f"/downloads/pdfs/formularz_zgloszeniowy/{row['pdf_filename']}?token={issued_token(submit_response)}"
    )

    assert response.status_code == 200
    assert response.mimetype == "application/pdf"
    assert response.data.startswith(b"%PDF-1.4")


def test_download_pdf_returns_503_when_required_audit_is_unavailable(
    client, app, monkeypatch,
):
    row = {
        "submission_id": "audit-download-1",
        "form_slug": "formularz_zgloszeniowy",
        "form_name": "Formularz zgłoszeniowy",
        "access_token": "secret-token",
        "pdf_filename": "audit-download.pdf",
    }
    app.testing_storage.csv_rows = [row]
    app.testing_storage.saved_pdfs[
        "output/formularz_zgloszeniowy/pdf/audit-download.pdf"
    ] = b"%PDF-1.4\n"

    def fail_audit(*_args, **_kwargs):
        raise OSError("nextcloud unavailable")

    monkeypatch.setattr(app.extensions["services"].audit_log_service, "log_event", fail_audit)
    response = client.get(
        f"/downloads/pdfs/formularz_zgloszeniowy/{row['pdf_filename']}?token={row['access_token']}"
    )

    assert response.status_code == 503
    assert response.mimetype != "application/pdf"


def test_download_pdf_returns_503_when_document_dependency_is_unavailable(client, app, monkeypatch):
    def fail_lookup(*_args, **_kwargs):
        raise ConnectionError("database unavailable")

    monkeypatch.setattr(app.extensions["services"].submission_repository, "find_by_pdf", fail_lookup)

    response = client.get(
        "/downloads/pdfs/formularz_zgloszeniowy/audit-download.pdf?token=secret-token"
    )

    assert response.status_code == 503
    assert response.mimetype != "application/pdf"


def test_download_pdf_returns_403_without_valid_token(client, app, valid_form_data, monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "validate_submission", lambda *args, **kwargs: {})

    submit_response = client.post("/submit/formularz_zgloszeniowy", data=valid_form_data)
    assert submit_response.status_code == 200

    row = app.testing_storage.csv_rows[0]
    response = client.get(f"/downloads/pdfs/formularz_zgloszeniowy/{row['pdf_filename']}?token=invalid")

    assert response.status_code == 404


def test_download_pdf_rejects_token_from_other_submission(client, app):
    app.testing_storage.csv_rows = [
        {
            "submission_id": "first",
            "form_slug": "formularz_zgloszeniowy",
            "form_name": "Formularz zgłoszeniowy",
            "access_token": "first-token",
            "pdf_filename": "first.pdf",
        },
        {
            "submission_id": "second",
            "form_slug": "formularz_zgloszeniowy",
            "form_name": "Formularz zgłoszeniowy",
            "access_token": "second-token",
            "pdf_filename": "second.pdf",
        },
    ]
    app.testing_storage.saved_pdfs["output/formularz_zgloszeniowy/pdf/second.pdf"] = b"%PDF-1.4\n"

    response = client.get("/downloads/pdfs/formularz_zgloszeniowy/second.pdf?token=first-token")

    assert response.status_code == 404


def test_download_signed_pdf_requires_valid_token(client, app):
    row = {
        "submission_id": "signed-1",
        "form_slug": "formularz_zgloszeniowy",
        "form_name": "Formularz zgłoszeniowy",
        "access_token": "secret-token",
        "signed_pdf_filename": "formularz_zgloszeniowy-signed-1-signed.pdf",
    }
    app.testing_storage.csv_rows = [row]
    app.testing_storage.saved_pdfs[
        "output/formularz_zgloszeniowy/pdf/formularz_zgloszeniowy-signed-1-signed.pdf"
    ] = b"%PDF-1.4\n"

    ok_response = client.get(
        "/downloads/signed/formularz_zgloszeniowy/formularz_zgloszeniowy-signed-1-signed.pdf?token=secret-token"
    )
    bad_response = client.get(
        "/downloads/signed/formularz_zgloszeniowy/formularz_zgloszeniowy-signed-1-signed.pdf?token=wrong"
    )

    assert ok_response.status_code == 200
    assert bad_response.status_code == 404


def test_upload_signed_pdf_rejects_file_without_pdf_header(client, app):
    app.testing_storage.csv_rows = [
        {
            "submission_id": "signed-1",
            "form_slug": "formularz_zgloszeniowy",
            "form_name": "Formularz zgłoszeniowy",
            "access_token": "secret-token",
            "pdf_filename": "formularz_zgloszeniowy-signed-1.pdf",
        }
    ]

    response = client.post(
        "/upload-signed/formularz_zgloszeniowy/signed-1",
        data={"access_token": "secret-token", "signed_pdf": (io.BytesIO(b"not a pdf"), "signed.pdf")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 302
    assert "output/formularz_zgloszeniowy/pdf/formularz_zgloszeniowy-signed-1-signed.pdf" not in app.testing_storage.saved_pdfs


def test_download_pdf_without_token_for_new_submission_is_forbidden(client, app):
    row = {
        "submission_id": "new-no-token",
        "form_slug": "formularz_zgloszeniowy",
        "form_name": "Formularz zgłoszeniowy",
        "pdf_filename": "formularz_zgloszeniowy-new-no-token.pdf",
    }
    app.testing_storage.csv_rows = [row]
    app.testing_storage.saved_pdfs[
        "output/formularz_zgloszeniowy/pdf/formularz_zgloszeniowy-new-no-token.pdf"
    ] = b"%PDF-1.4\n"

    response = client.get("/downloads/pdfs/formularz_zgloszeniowy/formularz_zgloszeniowy-new-no-token.pdf")

    assert response.status_code == 404
    assert "access_token" not in app.testing_storage.csv_rows[0]


def test_documents_to_sign_get_loads(client):
    response = client.get("/do-podpisania")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Twoje zgłoszenie" in html
    assert 'Otwórz link dostępu' in html
    assert 'Podaj numer zgłoszenia wniosku (ID)' not in html
    assert 'data-access-token=' not in html
    assert 'Sprawdzimy status wniosku przed pokazaniem dokumentów do podpisu.' in html
    assert 'aria-describedby="signing-status-help acceptance-status"' in html


def test_document_endpoint_names_stay_registered(app):
    from routes.documents import bp as documents_bp

    assert documents_bp.name == "documents"
    with app.test_request_context():
        assert url_for("documents.documents_to_sign") == "/do-podpisania"
        assert url_for("documents.declaration_form", slug="sample", submission_id="abc") == "/declaration/sample/abc"
        assert url_for("documents.save_additional_fields", slug="sample", submission_id="abc") == "/additional-fields/sample/abc"
        assert url_for("documents.generate_training_agreements", slug="sample", submission_id="abc") == "/agreements/sample/abc/generate"
        assert url_for("documents.upload_signed_declaration", slug="sample", submission_id="abc") == "/upload-declaration-signed/sample/abc"
        assert url_for("documents.upload_signed_pdf", slug="sample", submission_id="abc") == "/upload-signed/sample/abc"
        assert (
            url_for("documents.upload_signed_training_agreement", slug="sample", submission_id="abc", agreement_id="excel")
            == "/agreements/sample/abc/excel/upload"
        )
        assert url_for("documents.upload_signed_training_agreements", slug="sample", submission_id="abc") == "/agreements/sample/abc/upload-all"
        assert url_for("documents.download_pdf", slug="sample", filename="file.pdf") == "/downloads/pdfs/sample/file.pdf"
        assert url_for("documents.download_signed_pdf", slug="sample", filename="file.pdf") == "/downloads/signed/sample/file.pdf"


def test_documents_to_sign_shows_declaration_and_training_agreements(client, app):
    import json

    app.testing_storage.form_definition = {
        **app.testing_storage.form_definition,
        "documents": {
            "declaration": {"enabled": True},
            "agreement": {"enabled": True, "template_html": "<main class=\"document\">Umowa</main>"},
        },
    }
    row = {
        "submission_id": "abc",
        "form_slug": "formularz_zgloszeniowy",
        "form_name": "Formularz zgłoszeniowy",
        "email": "jan.kowalski@example.com",
        "access_token": "secret-token",
        "officer_decision": "TAK",
        "acceptance_required": "TAK",
        "declaration_required": "Tak",
        "declaration_generated": "Tak",
        "declaration_filename": "deklaracja.pdf",
        "declaration_signature_valid": "",
        "agreement_required": "Tak",
        "agreement_generated": "Tak",
        "agreement_generated_at": "2026-05-25",
        "selected_trainings": json.dumps([
            {"id": "excel", "name": "Excel", "price": 1200},
            {"id": "english", "name": "English", "price": 900},
        ]),
        "training_agreements": json.dumps(
            [
                {
                    "id": "excel",
                    "training_name": "Excel",
                    "filename": "excel-umowa.pdf",
                    "signature_valid": False,
                    "participant_status": "agreement_waiting_for_beneficiary_signature",
                    "agreement_downloaded": True,
                },
                {
                    "id": "english",
                    "training_name": "English",
                    "filename": "english-umowa.pdf",
                    "signature_valid": False,
                    "participant_status": "agreement_waiting_for_beneficiary_signature",
                    "agreement_downloaded": True,
                },
            ]
        ),
    }
    app.testing_storage.csv_rows = [row]
    app.testing_storage.saved_pdfs["output/formularz_zgloszeniowy/pdf/deklaracja.pdf"] = b"%PDF-1.4\n"
    app.testing_storage.saved_pdfs["output/formularz_zgloszeniowy/pdf/excel-umowa.pdf"] = b"%PDF-1.4\n"
    app.testing_storage.saved_pdfs["output/formularz_zgloszeniowy/pdf/english-umowa.pdf"] = b"%PDF-1.4\n"

    declaration_response = client.post(
        "/do-podpisania",
        data={"submission_id": "abc", "akceptacja": "Tak", "access_token": "secret-token"},
    )
    declaration_html = declaration_response.get_data(as_text=True)

    assert declaration_response.status_code == 200
    assert "deklaracja.pdf" in declaration_html
    assert "token=secret-token" in declaration_html

    row["declaration_signature_valid"] = "Tak"
    agreement_response = client.post(
        "/do-podpisania",
        data={"submission_id": "abc", "akceptacja": "Tak", "access_token": "secret-token"},
    )
    agreement_html = agreement_response.get_data(as_text=True)

    assert agreement_response.status_code == 200
    assert "excel-umowa.pdf" in agreement_html
    assert "english-umowa.pdf" in agreement_html
    assert "token=secret-token" in agreement_html
    assert agreement_html.count('class="participant-document"') == 3
    assert agreement_html.count('data-document-key="agreement::') == 2
    assert agreement_html.count('data-document-key="declaration::"') == 1
    assert "Oczekuje na podpis uczestnika" in agreement_html
    assert "Pobierz umowę, podpisz ją i wgraj podpisany plik w sekcji „Wgraj podpisane umowy”." in agreement_html
    assert agreement_html.count("data-public-current-status") == 1
    assert "<strong>Status wniosku:</strong>" not in agreement_html
    assert "<strong>Status deklaracji:</strong>" not in agreement_html
    assert "Pobierz deklarację, podpisz" not in agreement_html
    assert "signing-document-card--spaced" not in agreement_html
    assert agreement_html.count("data-bulk-agreement-upload") == 1
    assert agreement_html.count('id="submission-status-tiles"') == 1
    assert '<summary>Szczegóły dokumentu</summary>' in agreement_html
    assert agreement_html.index('id="submission-status-tiles"') < agreement_html.index('class="participant-document-list"')
    assert "data-bulk-agreement-files" in agreement_html
    assert "signed_agreement_pdf_1" not in agreement_html
    assert "signed_agreement_pdf_2" not in agreement_html


def test_agreement_cards_put_pending_first_and_do_not_show_conflicting_office_status(app):
    from flask import render_template
    from services.documents.document_view_service import DocumentViewService

    with app.test_request_context():
        result = {"submission_id": "case-1", "agreement_items": [
                {"id": "complete", "training_name": "Zakończone", "office_signed": True,
                 "beneficiary_uploaded": True, "status_label": "Umowa oczekuje na podpis urzędu",
                 "state_description": "Finalna umowa jest dostępna do pobrania.", "final_url": "/final.pdf"},
                {"id": "pending", "training_name": "W toku", "office_signed": False,
                 "beneficiary_uploaded": True, "status_label": "Umowa oczekuje na podpis urzędu",
                 "state_description": "Czeka na urząd.", "signed_url": "/signed.pdf"},
            ], "uploadable_training_agreements": [], "form_slug": "sample", "access_token": "secret"}
        result["document_list"] = DocumentViewService.build_participant_document_list(result)
        html = render_template("_participant_document_list.html", result=result)

    assert html.index('data-document-key="agreement::pending"') < html.index('data-document-key="agreement::complete"')
    completed = html.split('data-document-key="agreement::complete"', 1)[1].split("</li>", 1)[0]
    assert "Umowa podpisana przez urząd" in completed
    assert "Umowa oczekuje na podpis urzędu" not in completed
    assert 'href="/signed.pdf"' in html and 'href="/final.pdf"' in html


def test_participant_document_actions_are_separate_and_visible(app):
    from flask import render_template
    from services.documents.document_view_service import DocumentViewService

    with app.test_request_context():
        result = {
            "submission_id": "case-1", "form_slug": "sample", "access_token": "secret",
            "agreement_items": [
                {"id": "pending", "training_name": "Do podpisania", "filename": "pending.pdf",
                 "url": "/pending.pdf", "can_upload": True, "upload_url": "/upload"},
                {"id": "office", "training_name": "W urzędzie", "filename": "office.pdf",
                 "beneficiary_uploaded": True, "signed_url": "/signed.pdf"},
                {"id": "done", "training_name": "Zakończone", "office_signed": True,
                 "final_url": "/final.pdf"},
            ],
        }
        result["document_list"] = DocumentViewService.build_participant_document_list(result)
        rendered = render_template("_participant_document_list.html", result=result)

    assert rendered.index("Dokumenty do uzupełnienia") < rendered.index('id="participant-documents-title"')
    action_section = rendered.split('id="participant-documents-action-title"', 1)[1].split("</section>", 1)[0]
    archive_section = rendered.split('id="participant-documents-title"', 1)[1].split("</section>", 1)[0]
    assert 'data-document-key="agreement::pending"' in action_section
    assert '<input type="file" name="signed_agreement_pdf"' in action_section
    assert "Szczegóły dokumentu" not in action_section
    assert 'data-document-key="agreement::office"' in archive_section
    assert 'data-document-key="agreement::done"' in archive_section
    assert 'data-document-key="agreement::pending"' not in archive_section
    assert "Szczegóły dokumentu" in archive_section


def test_signed_declaration_and_training_agreements_share_upload_component(app):
    from flask import render_template
    from services.documents.document_view_service import DocumentViewService

    with app.test_request_context():
        result = {
            "submission_id": "case-1", "form_slug": "sample", "access_token": "secret",
            "declaration_enabled": True, "declaration_url": "/declaration.pdf",
            "declaration_upload_url": "/upload-declaration", "can_upload_signed_declaration": True,
            "agreement_items": [
                {"id": "excel", "training_name": "Excel", "filename": "excel.pdf",
                 "url": "/excel.pdf", "can_upload": True, "upload_url": "/upload-excel"},
                {"id": "python", "training_name": "Python", "filename": "python.pdf",
                 "url": "/python.pdf", "can_upload": True, "upload_url": "/upload-python"},
            ],
            "uploadable_training_agreements": [{"id": "excel", "filename": "excel.pdf"}],
        }
        result["document_list"] = DocumentViewService.build_participant_document_list(result)
        rendered = render_template("_participant_document_list.html", result=result)

    for key, action, field in (
        ("declaration::", "/upload-declaration", "signed_declaration_pdf"),
        ("agreement::excel", "/upload-excel", "signed_agreement_pdf"),
        ("agreement::python", "/upload-python", "signed_agreement_pdf"),
    ):
        card = rendered.split(f'data-document-key="{key}"', 1)[1].split("</li>", 1)[0]
        assert f'action="{action}"' in card
        assert f'name="{field}" class="upload-dropzone__input"' in card
        assert 'data-upload-dropzone' in card and 'data-upload-input' in card
        assert 'data-upload-filename aria-live="polite"' in card
        assert 'name="csrf_token"' in card and 'name="access_token"' in card
    assert 'name="signed_agreement_files" class="upload-dropzone__input"' in rendered
    assert 'data-bulk-agreement-files' in rendered


def test_workflow_training_agreement_upload_keeps_document_instance(app):
    from flask import render_template
    from services.documents.document_view_service import DocumentViewService

    with app.test_request_context():
        result = {
            "submission_id": "case-1", "form_slug": "sample", "access_token": "secret",
            "document_step": {"group": True, "step_id": "contracts", "files": [
                {"document_id": "agreement", "instance": "python", "filename": "new.pdf",
                 "can_upload": True, "status": "Oczekuje na podpis uczestnika"},
            ]},
        }
        result["document_list"] = DocumentViewService.build_participant_document_list(result)
        rendered = render_template("_participant_document_list.html", result=result)

    card = rendered.split('data-document-key="agreement::python"', 1)[1].split("</li>", 1)[0]
    assert 'name="document_ids" value="agreement::python"' in card
    assert 'name="document_files" class="upload-dropzone__input"' in card
    assert 'data-upload-dropzone' in card and 'data-upload-input' in card
    assert 'name="csrf_token"' in card and 'name="access_token"' in card


def test_version_data_action_and_training_action_have_distinct_targets(app):
    from flask import render_template

    def page(missing_fields, invalid_training_ids):
        submission = {"form_slug": "sample", "row": {"data_json": {
            "_form_version_upgrade": {
                "missing_fields": missing_fields, "invalid_training_ids": invalid_training_ids,
            },
        }}}
        return render_template("documents_to_sign.html", result=None, submission=submission,
                               submission_id="case-1", access_token="secret", errors={})

    with app.test_request_context():
        data_page = page(["city"], [])
        training_page = page([], ["course-a"])

    assert "Formularz został zaktualizowany" in data_page
    assert 'href="/form/sample/update/case-1?token=secret"' in data_page
    assert "Wybierz szkolenia" not in data_page
    assert "Formularz został zaktualizowany" not in training_page
    assert 'href="/submissions/case-1/trainings?token=secret"' in training_page
    assert "Wybierz szkolenia" in training_page


def test_participant_action_section_hidden_without_action(app):
    from flask import render_template
    from services.documents.document_view_service import DocumentViewService

    with app.test_request_context():
        result = {"submission_id": "case-1", "form_slug": "sample", "access_token": "secret",
                  "agreement_items": [{"id": "office", "training_name": "W urzędzie",
                                       "beneficiary_uploaded": True, "signed_url": "/signed.pdf"}]}
        result["document_list"] = DocumentViewService.build_participant_document_list(result)
        rendered = render_template("_participant_document_list.html", result=result)
    assert "Dokumenty do uzupełnienia" not in rendered
    assert 'id="participant-documents-title"' in rendered


def test_generated_agreement_requires_download_before_upload():
    from services.documents.document_view_service import DocumentViewService

    rows = DocumentViewService.build_participant_document_list({
        "agreement_items": [{"id": "course-a", "training_name": "A",
                             "filename": "agreement.pdf", "url": "/agreement.pdf",
                             "can_upload": False, "can_download_for_action": True}],
    })
    assert rows[0]["needs_action"] is True
    assert rows[0]["download_url"] == "/agreement.pdf"


def test_current_participation_overrides_historical_workflow_agreement_status():
    from services.documents.document_view_service import DocumentViewService

    rows = DocumentViewService.build_participant_document_list({
        "agreement_stages": {"python": "awaiting_generation"},
        "completed_document_files": [{"document_id": "agreement", "training_key": "python",
                                      "filename": "old-final.pdf", "office_signed": True}],
        "document_step": {"files": [{"document_id": "agreement", "instance": "python",
                                     "filename": "", "signed": False, "can_generate": True}]},
    })
    assert len(rows) == 1
    assert rows[0]["status"] == "Oczekuje na wygenerowanie umowy"
    assert rows[0]["office_signed"] is False


def test_removed_training_completed_file_is_labelled_historical():
    from services.documents.document_view_service import DocumentViewService

    rows = DocumentViewService.build_participant_document_list({
        "agreement_stages_authoritative": True, "agreement_stages": {},
        "completed_document_files": [{"document_id": "agreement", "training_key": "python",
                                      "filename": "old-final.pdf", "office_signed": True}],
    })
    assert rows[0]["status"] == "Umowa historyczna"
    assert rows[0]["office_signed"] is False


def test_participant_document_list_deduplicates_by_document_and_training_instance():
    from services.documents.document_view_service import DocumentViewService

    result = {
        "submission_id": "case-1", "declaration_label": "Deklaracja",
        "declaration_filename": "shared.pdf", "declaration_url": "/declaration.pdf",
        "agreement_items": [
            {"id": "excel", "training_id": "excel", "training_name": "Excel",
             "filename": "shared.pdf", "status_label": "Oczekuje", "url": "/old.pdf"},
            {"id": "english", "training_id": "english", "training_name": "English",
             "filename": "shared.pdf", "status_label": "Oczekuje", "url": "/english.pdf"},
            {"id": "excel", "training_id": "excel", "training_name": "Excel",
             "office_signed": True, "office_signed_filename": "final.pdf",
             "final_url": "/final.pdf", "status_label": "Umowa oczekuje na podpis urzędu"},
        ],
        "completed_document_files": [
            {"document_id": "agreement", "training_key": "excel", "filename": "old.pdf", "label": "Excel"},
        ],
    }
    files = [
        {"id": 2, "document_id": "agreement", "training_key": "excel", "filename": "final.pdf", "status": "signed"},
        {"id": 1, "document_id": "agreement", "training_key": "excel", "filename": "old.pdf", "status": "generated"},
    ]

    rows = DocumentViewService.build_participant_document_list(result, document_files=files)

    assert len(rows) == 3
    assert {(row["document_id"], row["instance"]) for row in rows} == {
        ("declaration", ""), ("agreement", "excel"), ("agreement", "english")}
    excel = next(row for row in rows if row["instance"] == "excel")
    assert excel["status"] == "Umowa podpisana przez urząd"
    assert excel["download_url"] == "/final.pdf"
    assert excel["history"] == [{"filename": "old.pdf", "status": "generated"}]


def test_current_document_revision_overrides_completed_previous_step():
    from services.documents.document_view_service import DocumentViewService

    rows = DocumentViewService.build_participant_document_list({
        "completed_document_files": [
            {"document_id": "agreement", "training_key": "excel", "filename": "old-final.pdf", "office_signed": True}],
        "document_step": {"files": [
            {"document_id": "agreement", "instance": "excel", "filename": "new.pdf",
             "status": "Oczekuje na podpis", "can_upload": True}]},
    })

    assert len(rows) == 1
    assert rows[0]["source"] == "workflow"
    assert rows[0]["status"] == "Oczekuje na podpis"


def test_office_signed_workflow_agreement_uses_final_status():
    from services.documents.document_view_service import DocumentViewService

    rows = DocumentViewService.build_participant_document_list({
        "document_step": {"files": [
            {"document_id": "agreement", "instance": "excel", "filename": "final.pdf",
             "status": "Gotowy", "signed": True, "completed": True}]},
    })

    assert len(rows) == 1
    assert rows[0]["status"] == "Umowa podpisana przez urząd"
    assert rows[0]["office_signed"] is True


def test_process_heading_does_not_contradict_per_agreement_status():
    from services.documents.document_view_service import DocumentViewService

    result = {"status": {"title": "Umowa podpisana przez urząd", "message": "Gotowe"}}
    entries = [{"document_id": "agreement", "office_signed": True},
               {"document_id": "agreement", "office_signed": False}]

    display = DocumentViewService.participant_display_status(result, entries)

    assert display["title"] == "Umowy w trakcie obsługi"
    assert "podpisana przez urząd" not in display["title"].lower()


def test_participant_document_list_hides_disabled_declaration():
    from services.documents.document_view_service import DocumentViewService

    assert DocumentViewService.build_participant_document_list({
        "declaration_enabled": False, "declaration_label": "Deklaracja",
        "agreement_required": False,
    }) == []


def test_all_training_agreement_downloads_return_pdf(client, app, monkeypatch):
    import json
    import routes.documents as document_routes

    filenames = ["Jan_Kowalski-excel-umowa.pdf", "Jan_Kowalski-english-umowa.pdf"]
    marked_downloads = []
    monkeypatch.setattr(
        document_routes,
        "_mark_training_agreement_downloaded",
        lambda submission_id, agreement_key, filename: marked_downloads.append((submission_id, agreement_key, filename)) or True,
    )
    app.testing_storage.csv_rows = [
        {
            "submission_id": "training-download",
            "form_slug": "formularz_zgloszeniowy",
            "form_name": "Formularz",
            "access_token": "training-token",
            "agreement_filename": filenames[0],
            "training_agreements": json.dumps(
                [
                    {"id": "excel", "filename": filenames[0]},
                    {"id": "english", "filename": filenames[1]},
                ]
            ),
        }
    ]
    for filename in filenames:
        app.testing_storage.saved_pdfs[f"output/formularz_zgloszeniowy/pdf/{filename}"] = b"%PDF-1.4\ntraining"

    for filename in filenames:
        response = client.get(
            f"/downloads/pdfs/formularz_zgloszeniowy/{filename}?token=training-token"
        )
        assert response.status_code == 200
        assert response.data.startswith(b"%PDF-1.4")
    assert [item[2] for item in marked_downloads] == filenames


def test_documents_to_sign_does_not_render_dead_training_agreement_link(client, app):
    import json

    filename = "missing-training-agreement.pdf"
    app.testing_storage.form_definition = {
        **app.testing_storage.form_definition,
        "documents": {
            "declaration": {"enabled": True, "template_html": "<p>Deklaracja</p>"},
            "agreement": {"enabled": True, "template_html": "<p>Umowa</p>"},
        },
    }
    app.testing_storage.csv_rows = [
        {
            "submission_id": "missing-agreement",
            "form_slug": "formularz_zgloszeniowy",
            "form_name": "Formularz",
            "access_token": "secret-token",
            "officer_decision": "TAK",
            "declaration_signature_valid": "Tak",
            "agreement_generated": "Tak",
            "agreement_filename": filename,
            "selected_trainings": json.dumps([{"id": "excel", "name": "Excel", "price": "1200.00"}]),
            "training_agreements": json.dumps([{"id": "excel", "training_name": "Excel", "filename": filename}]),
        }
    ]

    response = client.get("/do-podpisania?submission_id=missing-agreement&token=secret-token")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert f'href="/downloads/pdfs/formularz_zgloszeniowy/{filename}' not in html


def test_documents_to_sign_get_with_submission_id_shows_current_submission(client, app):
    app.testing_storage.form_definition = {
        **app.testing_storage.form_definition,
        "documents": {
            "declaration": {"enabled": True},
            "agreement": {"enabled": True},
        },
    }
    row = {
        "submission_id": "abc",
        "form_slug": "formularz_zgloszeniowy",
        "form_name": "Formularz zgłoszeniowy",
        "email": "jan.kowalski@example.com",
        "access_token": "secret-token",
        "officer_decision": "TAK",
        "acceptance_required": "TAK",
        "declaration_required": "Tak",
        "declaration_generated": "Tak",
        "declaration_filename": "deklaracja.pdf",
        "agreement_required": "Tak",
    }
    app.testing_storage.csv_rows = [row]
    app.testing_storage.saved_pdfs["output/formularz_zgloszeniowy/pdf/deklaracja.pdf"] = b"%PDF-1.4\n"

    response = client.get("/do-podpisania?submission_id=abc&token=secret-token")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "deklaracja.pdf" in html
    assert "abc" in html
    assert 'id="generate-button"' not in html
    assert 'id="akceptacja"' not in html
    assert 'id="sign-documents-form"' not in html

    # Given the legacy POST URL, When a participant posts without the removed
    # acceptance field, Expected: the same current step remains accessible.
    legacy_response = client.post("/do-podpisania", data={"submission_id": "abc", "access_token": "secret-token"})
    assert legacy_response.status_code == 200
    assert "deklaracja.pdf" in legacy_response.get_data(as_text=True)


def test_documents_to_sign_requires_additional_fields_before_declaration(client, app):
    app.testing_storage.form_definition = {
        **app.testing_storage.form_definition,
        "fields": [
            *app.testing_storage.form_definition["fields"],
            {
                "type": "text",
                "name": "post_acceptance_note",
                "label": "Dodatkowa informacja",
                "required": True,
                "stage": "after_officer_acceptance",
            },
        ],
        "documents": {"declaration": {"enabled": True}},
    }
    row = {
        "submission_id": "abc",
        "form_slug": "formularz_zgloszeniowy",
        "form_name": "Formularz zgłoszeniowy",
        "email": "jan.kowalski@example.com",
        "access_token": "secret-token",
        "officer_decision": "TAK",
        "declaration_required": "Tak",
        "process_status": "accepted_waiting_for_additional_fields",
    }
    app.testing_storage.csv_rows = [row]

    response = client.get("/do-podpisania?submission_id=abc&token=secret-token")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert 'name="post_acceptance_note"' in html
    assert "Pobierz deklarację" not in html


def test_additional_fields_validation_preserves_current_step_values(client, app):
    # Given editable fields on the participant's current workflow step.
    app.testing_storage.form_definition = {
        **app.testing_storage.form_definition,
        "fields": [*app.testing_storage.form_definition["fields"],
            {"type": "text", "name": "later_required", "label": "Required", "required": True,
             "stage": "after_officer_acceptance"},
            {"type": "text", "name": "later_note", "label": "Note", "required": False,
             "stage": "after_officer_acceptance"},
            {"type": "checkbox", "name": "later_choices", "label": "Choices", "required": False,
             "stage": "after_officer_acceptance",
             "options": [{"value": choice, "label": choice} for choice in ("A", "B", "C")]},
        ],
        "documents": {"declaration": {"enabled": True}},
    }
    row = {"submission_id": "abc", "form_slug": "formularz_zgloszeniowy", "form_name": "Formularz",
           "access_token": "secret-token", "officer_decision": "TAK", "declaration_required": "Tak",
           "process_status": "accepted_waiting_for_additional_fields"}
    app.testing_storage.csv_rows = [row]
    payload = MultiDict([("later_required", ""), ("later_note", "new note"),
                         ("later_choices", "A"), ("later_choices", "C"), ("access_token", "secret-token")])

    # When one required field is missing, Expected: no workflow transition and
    # the remaining values are rendered on the same step.
    response = client.post("/additional-fields/formularz_zgloszeniowy/abc", data=payload)
    html = response.get_data(as_text=True)
    assert response.status_code == 400
    assert row["process_status"] == "accepted_waiting_for_additional_fields"
    assert 'value="new note"' in html
    assert {match.group(1) for match in re.finditer(
        r'<input\b[^>]*name="later_choices"[^>]*value="([A-C])"[^>]*\bchecked\b', html, re.DOTALL
    )} == {"A", "C"}


def test_additional_fields_unlock_declaration_download(client, app):
    app.testing_storage.form_definition = {
        **app.testing_storage.form_definition,
        "fields": [
            *app.testing_storage.form_definition["fields"],
            {
                "type": "text",
                "name": "post_acceptance_note",
                "label": "Dodatkowa informacja",
                "required": True,
                "stage": "after_officer_acceptance",
            },
        ],
        "documents": {"declaration": {"enabled": True}},
    }
    app.testing_storage.csv_rows = [
        {
            "submission_id": "abc",
            "form_slug": "formularz_zgloszeniowy",
            "form_name": "Formularz zgłoszeniowy",
            "email": "jan.kowalski@example.com",
            "access_token": "secret-token",
            "officer_decision": "TAK",
            "declaration_required": "Tak",
            "process_status": "accepted_waiting_for_additional_fields",
        }
    ]

    form_html = client.get("/do-podpisania?submission_id=abc&token=secret-token").get_data(as_text=True)
    csrf_token = form_html.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]
    save_response = client.post(
        "/additional-fields/formularz_zgloszeniowy/abc",
        data={"post_acceptance_note": "Uzupełniono", "csrf_token": csrf_token, "access_token": "secret-token"},
    )
    assert save_response.status_code == 302
    assert app.testing_storage.csv_rows[0]["process_status"] == "additional_fields_completed"
    html = client.get("/do-podpisania?submission_id=abc&token=secret-token").get_data(as_text=True)

    assert app.testing_storage.csv_rows[0]["additional_fields_completed"] == "Tak"
    assert "Pobierz deklarację" in html


def test_completed_declaration_creates_downloadable_pdf(client, app, monkeypatch):
    app.testing_storage.form_definition = {
        **app.testing_storage.form_definition,
        "fields": [],
        "documents": {"declaration": {
            "enabled": True,
            "template_html": "<main class='document'>Deklaracja testowa</main>",
            "filename_pattern": "deklaracja.pdf",
        }},
    }
    row = {"submission_id": "declaration-pdf", "form_slug": "formularz_zgloszeniowy",
           "form_name": "Formularz", "access_token": "secret-token", "officer_decision": "TAK",
           "declaration_required": "Tak", "process_status": "additional_fields_completed",
           "data_json": {}}
    app.testing_storage.csv_rows = [row]
    services = app.extensions["services"]
    monkeypatch.setattr(services.document_service.pdf_render_service, "render_document_pdf_bytes",
                        lambda **_kwargs: b"%PDF-1.4\nsynthetic declaration\n%%EOF")

    path = "/declaration/formularz_zgloszeniowy/declaration-pdf?token=secret-token"
    form_response = client.get(path)
    assert form_response.status_code == 200
    csrf_token = re.search(r'name="csrf_token" value="([^"]+)"', form_response.get_data(as_text=True)).group(1)
    response = client.post(path, data={"csrf_token": csrf_token})
    assert response.status_code == 302
    assert row["declaration_generated"] == "Tak"
    filename = row["declaration_filename"]
    assert app.testing_storage.get_pdf_bytes("formularz_zgloszeniowy", filename).startswith(b"%PDF-1.4")
    page = client.get("/do-podpisania?submission_id=declaration-pdf&token=secret-token")
    html = page.get_data(as_text=True)
    download_url = f"/downloads/pdfs/formularz_zgloszeniowy/{filename}?token=secret-token"
    assert download_url.replace("&", "&amp;") in html
    downloaded = client.get(download_url)
    assert downloaded.status_code == 200
    assert downloaded.data.startswith(b"%PDF-1.4")
    stored_pdfs = dict(app.testing_storage.saved_pdfs)
    client.post(path, data={"csrf_token": csrf_token})
    assert app.testing_storage.saved_pdfs == stored_pdfs


def test_declaration_form_names_missing_required_field_without_generating_pdf(client, app):
    app.testing_storage.form_definition = {
        **app.testing_storage.form_definition,
        "fields": [],
        "documents": {"declaration": {"enabled": True, "fields": [
            {"name": "confirmation", "label": "Potwierdzenie danych", "type": "text", "required": True},
        ]}},
    }
    app.testing_storage.csv_rows = [{
        "submission_id": "declaration-missing", "form_slug": "formularz_zgloszeniowy",
        "form_name": "Formularz", "access_token": "secret-token", "officer_decision": "TAK",
        "declaration_required": "Tak", "process_status": "additional_fields_completed", "data_json": {},
    }]
    path = "/declaration/formularz_zgloszeniowy/declaration-missing?token=secret-token"
    form_html = client.get(path).get_data(as_text=True)
    csrf_token = re.search(r'name="csrf_token" value="([^"]+)"', form_html).group(1)
    response = client.post(path, data={"csrf_token": csrf_token})
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Potwierdzenie danych" in html
    assert "jest wymagane" in html
    assert 'class="form-row width-full has-error"' in html
    assert app.testing_storage.saved_pdfs == {}


def test_generate_agreements_uses_today_and_redirects_to_current_submission(client, app, monkeypatch):
    from datetime import date

    captured = {}
    app.testing_storage.form_definition = {
        **app.testing_storage.form_definition,
        "documents": {
            "agreement": {
                "enabled": True,
                "template_html": "<main class=\"document\">Umowa</main>",
            }
        },
    }
    row = {
        "submission_id": "abc",
        "form_slug": "formularz_zgloszeniowy",
        "form_name": "Formularz zgłoszeniowy",
        "email": "jan.kowalski@example.com",
        "access_token": "secret-token",
        "officer_decision": "TAK",
        "acceptance_required": "TAK",
        "declaration_signature_valid": "Tak",
        "selected_trainings": '[{"id": "excel", "name": "Excel", "price": 1200}]',
    }
    app.testing_storage.csv_rows = [row]

    def fake_generate_documents_for_collection(*args, **kwargs):
        captured["context_extra"] = kwargs["context_extra"]
        return []

    monkeypatch.setattr(
        app.extensions["document_service"],
        "generate_documents_for_collection",
        fake_generate_documents_for_collection,
    )

    response = client.post(
        "/agreements/formularz_zgloszeniowy/abc/generate",
        data={"agreement_generated_at": "2000-01-01", "access_token": "secret-token"},
    )

    assert response.status_code == 302
    assert "submission_id=abc" in response.location
    assert "token=secret-token" in response.location
    assert captured["context_extra"]["generated_date"] == date.today().isoformat()


def test_upload_participant_signed_training_agreement_notifies_with_default_nextcloud_config(client, app, monkeypatch):
    import json

    notified = []
    row = {
        "submission_id": "abc",
        "form_slug": "formularz_zgloszeniowy",
        "form_name": "Formularz zgłoszeniowy",
        "email": "jan.kowalski@example.com",
        "access_token": "secret-token",
        "officer_decision": "TAK",
        "acceptance_required": "TAK",
        "agreement_required": "Tak",
        "agreement_generated": "Tak",
        "agreement_signature_valid": "",
        "training_agreements": json.dumps(
            [
                {
                    "id": "excel",
                    "training_name": "Excel",
                    "filename": "excel-umowa.pdf",
                    "signature_valid": False,
                }
            ]
        ),
    }
    app.testing_storage.csv_rows = [row]
    app.config["FORM_NOTIFICATION_EMAILS"] = ["koordynator@example.com"]

    def fake_upload_signed_document(submission, document_id, uploaded_file, instance_id=None):
        agreements = json.loads(row["training_agreements"])
        agreements[0].update(
            {
                "signed": True,
                "signature_valid": True,
                "signed_filename": "excel-umowa-signed.pdf",
                "signature_type": "mszafir",
            }
        )
        app.extensions["submission_repository"].update(
            "abc",
            {
                "training_agreements": json.dumps(agreements),
                "agreement_signed": "Tak",
                "agreement_signature_valid": "Tak",
                "agreement_signed_filename": "excel-umowa-signed.pdf",
                "process_status": "AGREEMENT_SIGNED",
            },
        )
        return {
            "is_signed": True,
            "is_valid": True,
            "source_filename": "excel-umowa.pdf",
            "signed_filename": "excel-umowa-signed.pdf",
            "verification": {"signature_type": "mszafir"},
        }

    def fake_notify_event_once(event_type, submission, form_config, **kwargs):
        notified.append(
            {
                "event_type": event_type,
                "submission": submission,
                "form_config": form_config,
                "kwargs": kwargs,
            }
        )
        return [{"event": event_type, "to": ["koordynator@example.com"]}]

    monkeypatch.setattr(app.extensions["document_service"], "upload_signed_document", fake_upload_signed_document)
    monkeypatch.setattr(app.extensions["notification_service"], "notify_event_once", fake_notify_event_once)

    response = client.post(
        "/agreements/formularz_zgloszeniowy/abc/excel/upload",
        data={"access_token": "secret-token", "signed_agreement_pdf": (io.BytesIO(b"%PDF-1.4"), "signed.pdf")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 302
    assert "submission_id=abc" in response.location
    assert "token=secret-token" in response.location
    assert notified == []


def test_upload_all_training_agreements_matches_filenames_and_supports_partial_success(client, app, monkeypatch):
    row = {
        "submission_id": "batch-abc",
        "form_slug": "formularz_zgloszeniowy",
        "form_name": "Formularz zgłoszeniowy",
        "email": "jan@example.com",
        "access_token": "secret-token",
        "officer_decision": "TAK",
        "acceptance_required": "TAK",
        "agreement_generated": "Tak",
        "training_agreements": json.dumps(
            [
                {"id": "excel", "training_name": "Excel", "number": "1/2026", "filename": "excel-umowa.pdf"},
                {"id": "kadry", "training_name": "Kadry", "number": "2/2026", "filename": "kadry-umowa.pdf"},
            ]
        ),
    }
    app.testing_storage.csv_rows = [row]
    calls = []

    def fake_upload(*, submission, document_id, uploaded_file, instance_id=None):
        calls.append((instance_id, uploaded_file.filename))
        if instance_id == "kadry":
            raise ValueError("Niepoprawny podpis")
        return {"is_signed": True, "is_valid": True}

    monkeypatch.setattr(app.extensions["services"].document_signing_service, "upload_signed_document", fake_upload)
    response = client.post(
        "/agreements/formularz_zgloszeniowy/batch-abc/upload-all",
        data={
            "access_token": "secret-token",
            "signed_agreement_files": [
                (io.BytesIO(b"%PDF-1.4 kadry"), "kadry-umowa_signed.pdf"),
                (io.BytesIO(b"%PDF-1.4 excel"), "excel-umowa.pdf"),
            ],
        },
        content_type="multipart/form-data",
        headers={"Accept": "application/json"},
    )

    payload = response.get_json()
    assert response.status_code == 200
    assert calls == [("kadry", "kadry-umowa_signed.pdf"), ("excel", "excel-umowa.pdf")]
    assert payload["uploaded"] == 1
    assert payload["failed"] == 1
    assert [item["status"] for item in payload["results"]] == ["rejected", "uploaded"]
    assert payload["pending_agreements"] == [{"filename": "kadry-umowa.pdf", "id": "kadry", "training_name": "Kadry"}]


def test_upload_all_training_agreements_reports_unmatched_and_existing_signed_file(client, app, monkeypatch):
    row = {
        "submission_id": "batch-existing",
        "form_slug": "formularz_zgloszeniowy",
        "access_token": "token-existing",
        "training_agreements": json.dumps([
            {"id": "excel", "filename": "excel-umowa.pdf", "signed_filename": "excel-umowa-signed.pdf", "signature_valid": True},
        ]),
    }
    app.testing_storage.csv_rows = [row]
    calls = []
    monkeypatch.setattr(
        app.extensions["services"].document_signing_service,
        "upload_signed_document",
        lambda **kwargs: calls.append(kwargs),
    )

    response = client.post(
        "/agreements/formularz_zgloszeniowy/batch-existing/upload-all",
        data={
            "access_token": "token-existing",
            "signed_agreement_files": [
                (io.BytesIO(b"%PDF-1.4 unknown"), "unknown.pdf"),
                (io.BytesIO(b"%PDF-1.4 excel"), "excel-umowa-podpisana.pdf"),
            ],
        },
        content_type="multipart/form-data",
        headers={"Accept": "application/json"},
    )

    payload = response.get_json()
    assert response.status_code == 200
    assert calls == []
    assert [item["status"] for item in payload["results"]] == ["unmatched", "rejected"]
    assert payload["results"][1]["message"] == "Podpisany plik dla tej umowy został już wgrany."


def test_upload_all_training_agreements_accepts_one_matching_file(client, app, monkeypatch):
    app.testing_storage.csv_rows = [{
        "submission_id": "batch-single",
        "form_slug": "formularz_zgloszeniowy",
        "access_token": "single-token",
        "officer_decision": "TAK",
        "declaration_signature_valid": "Tak",
        "training_agreements": json.dumps([{
            "id": "excel",
            "training_name": "Excel",
            "filename": "excel-umowa.pdf",
            "participant_status": "agreement_waiting_for_beneficiary_signature",
            "agreement_downloaded": True,
        }]),
    }]
    calls = []

    def fake_upload(**kwargs):
        calls.append((kwargs["instance_id"], kwargs["uploaded_file"].filename))
        return {"is_signed": True, "is_valid": True}

    monkeypatch.setattr(app.extensions["services"].document_signing_service, "upload_signed_document", fake_upload)
    response = client.post(
        "/agreements/formularz_zgloszeniowy/batch-single/upload-all",
        data={
            "access_token": "single-token",
            "signed_agreement_files": [(io.BytesIO(b"%PDF-1.4 excel"), "excel-umowa-podpisana.pdf")],
        },
        content_type="multipart/form-data",
        headers={"Accept": "application/json"},
    )

    payload = response.get_json()
    assert response.status_code == 200
    assert calls == [("excel", "excel-umowa-podpisana.pdf")]
    assert payload["uploaded"] == 1
    assert payload["failed"] == 0
    assert payload["pending_agreements"] == []


def test_upload_all_training_agreements_requires_public_access_token(client, app):
    app.testing_storage.csv_rows = [{
        "submission_id": "batch-token",
        "form_slug": "formularz_zgloszeniowy",
        "access_token": "required-token",
        "training_agreements": "[]",
    }]

    response = client.post(
        "/agreements/formularz_zgloszeniowy/batch-token/upload-all",
        data={"signed_agreement_files": [(io.BytesIO(b"%PDF-1.4"), "umowa.pdf")]},
        content_type="multipart/form-data",
        headers={"Accept": "application/json"},
    )

    assert response.status_code == 404


def test_acceptance_status_missing_submission(client):
    response = client.get("/api/submissions/brak-id/acceptance-status")
    payload = response.get_json()

    assert response.status_code == 404
    assert payload["exists"] is False
    assert payload["authorized"] is False
    assert payload["can_sign_documents"] is False


def test_public_status_requires_token_scoped_to_requested_submission(client, app):
    app.testing_storage.csv_rows = [
        {
            "submission_id": "case-a",
            "access_token": "token-a",
            "form_slug": "formularz_zgloszeniowy",
            "form_name": "Formularz A",
            "officer_decision": "TAK",
            "process_status": "OFFICER_ACCEPTED",
        },
        {
            "submission_id": "case-b",
            "access_token": "token-b",
            "form_slug": "formularz_zgloszeniowy",
            "form_name": "Formularz B",
            "officer_decision": "TAK",
            "process_status": "OFFICER_ACCEPTED",
        },
    ]

    missing = client.get("/api/submissions/missing/acceptance-status?token=token-a")
    no_token = client.get("/api/submissions/case-b/acceptance-status")
    wrong_case = client.get("/api/submissions/case-b/acceptance-status?token=token-a")

    assert missing.status_code == no_token.status_code == wrong_case.status_code == 404
    assert missing.get_json() == no_token.get_json() == wrong_case.get_json()
    assert "form_title" not in wrong_case.get_json()

    authorized = client.get(
        "/api/submissions/case-b/acceptance-status",
        headers={"Authorization": "Bearer token-b"},
    )
    assert authorized.status_code == 200
    assert authorized.get_json()["form_title"] == "Formularz B"
    assert authorized.headers["Cache-Control"] == "no-store"

    workflow_wrong = client.get("/api/submissions/case-b/workflow-status?token=token-a")
    workflow_ok = client.get("/api/submissions/case-b/workflow-status?token=token-b")
    assert workflow_wrong.status_code == 404
    assert workflow_ok.status_code == 200
    assert workflow_ok.get_json()["submission_id"] == "case-b"


def test_documents_to_sign_details_require_matching_access_token(client, app):
    app.testing_storage.csv_rows = [
        {
            "submission_id": "secured-case",
            "access_token": "secured-token",
            "form_slug": "formularz_zgloszeniowy",
            "form_name": "Poufny formularz",
            "officer_decision": "TAK",
            "process_status": "OFFICER_ACCEPTED",
        }
    ]

    denied = client.get("/do-podpisania?submission_id=secured-case")
    allowed = client.get("/do-podpisania?submission_id=secured-case&token=secured-token")

    assert denied.status_code == 404
    assert "Poufny formularz" not in denied.get_data(as_text=True)
    assert allowed.status_code == 200


def test_acceptance_status_refresh_does_not_send_decision_email(client, app):
    sent = []
    row = {
        "submission_id": "abc",
        "access_token": "status-token",
        "form_slug": "formularz_zgloszeniowy",
        "form_name": "Formularz zgłoszeniowy",
        "email": "jan.kowalski@example.com",
        "officer_decision": "TAK",
        "acceptance_required": "TAK",
        "process_status": "OFFICER_ACCEPTED",
        "decision_email_sent": "",
        "decision_email_sent_for": "",
    }
    app.testing_storage.csv_rows = [row]
    service = app.extensions["notification_service"]
    original_sender = service.smtp_sender

    def fake_sender(**kwargs):
        sent.append(kwargs)

    service.smtp_sender = fake_sender
    try:
        first_response = client.get("/api/submissions/abc/acceptance-status?token=status-token")
        second_response = client.get("/api/submissions/abc/acceptance-status?token=status-token")
    finally:
        service.smtp_sender = original_sender

    assert first_response.status_code == 200
    assert second_response.status_code == 200
    payload = first_response.get_json()
    assert payload["normalized_process_status"] == "REVIEW_ACCEPTED"
    assert payload["process_status_label"] == "Wniosek zaakceptowany"
    assert payload["is_rejected"] is False
    assert sent == []
    assert app.testing_storage.csv_rows[0]["decision_email_sent"] == ""
    assert app.testing_storage.csv_rows[0]["decision_email_sent_for"] == ""


def test_acceptance_status_returns_form_instruction_steps_and_next_action(client, app):
    instruction = "Pobierz deklarację.\nPodpisz ją elektronicznie."
    app.testing_storage.form_definition["user_instruction"] = instruction
    app.testing_storage.form_definition["user_instruction_config"] = {
        "title": "Instrukcja dla tego formularza",
        "description": instruction,
        "stages": [
            {
                "key": "sent",
                "label": "Wysłano własny formularz",
                "status_codes": ["FORM_SUBMITTED"],
                "description": "Etap zakończony.",
                "next_action": "Czekaj.",
            },
            {
                "key": "declaration",
                "label": "Własna deklaracja",
                "status_codes": ["OFFICER_ACCEPTED", "REVIEW_ACCEPTED"],
                "description": "Opis aktualnego etapu.",
                "next_action": "Wykonaj czynność skonfigurowaną przez urzędnika.",
            },
        ],
    }
    app.testing_storage.csv_rows = [
        {
            "submission_id": "instruction-1",
            "access_token": "instruction-token-1",
            "form_slug": "formularz_zgloszeniowy",
            "form_name": "Formularz zgłoszeniowy",
            "officer_decision": "TAK",
            "process_status": "OFFICER_ACCEPTED",
            "user_instruction": "Ta wartość ze zgłoszenia ma być ignorowana.",
        },
        {
            "submission_id": "instruction-empty",
            "access_token": "instruction-token-2",
            "form_slug": "formularz_zgloszeniowy",
            "form_name": "Formularz zgłoszeniowy",
            "officer_decision": "TAK",
            "process_status": "OFFICER_ACCEPTED",
            "user_instruction": "Instrukcja pojedynczego zgłoszenia",
        },
    ]

    with_instruction = client.get(
        "/api/submissions/instruction-1/acceptance-status?token=instruction-token-1",
        headers={"X-Forwarded-Prefix": "/aplikacja"},
    ).get_json()
    assert with_instruction["form_instruction"] == instruction
    assert with_instruction["has_form_instruction"] is True
    assert with_instruction["current_step"] == "declaration"
    assert with_instruction["current_step_label"] == "Własna deklaracja"
    assert with_instruction["next_action"] == "Wykonaj czynność skonfigurowaną przez urzędnika."
    assert len(with_instruction["instruction_version"]) == 64
    current = [step for step in with_instruction["instruction_steps"] if step["current"]]
    assert len(current) == 1
    assert current[0]["key"] == "declaration"
    assert current[0]["description"] == "Opis aktualnego etapu."
    assert with_instruction["instruction"]["title"] == "Instrukcja dla tego formularza"
    assert with_instruction["instruction"]["current_stage_key"] == "declaration"

    app.testing_storage.csv_rows[1]["process_status"] = "DECLARATION_WAITING_FOR_SIGNATURE"
    changed_status = client.get("/api/submissions/instruction-empty/acceptance-status?token=instruction-token-2").get_json()
    assert changed_status["instruction_version"] != with_instruction["instruction_version"]

    app.testing_storage.form_definition["user_instruction"] = ""
    app.testing_storage.form_definition["user_instruction_config"] = {}
    without_instruction = client.get("/api/submissions/instruction-empty/acceptance-status?token=instruction-token-2").get_json()
    assert without_instruction["form_instruction"] is None
    assert without_instruction["has_form_instruction"] is False
    assert without_instruction["next_action"] == ""
    assert without_instruction["instruction"]["has_instruction"] is False
    assert "user_instruction" not in without_instruction


def test_public_instruction_api_hides_conditional_future_and_past_stages(client, app):
    app.testing_storage.form_definition["user_instruction_config"] = {
        "stages": [
            {"key": "start", "label": "Wniosek", "status_codes": ["FORM_SUBMITTED"]},
            {"key": "correction", "label": "Prywatna korekta", "status_codes": ["WAITING_FOR_CORRECTION"],
             "show_only_when_current": True, "description": "Popraw formularz."},
            {"key": "review", "label": "Ocena", "status_codes": ["WAITING_FOR_OFFICER_DECISION"]},
        ],
    }
    app.testing_storage.csv_rows = [{
        "submission_id": "conditional-instruction", "access_token": "conditional-token",
        "form_slug": "formularz_zgloszeniowy", "form_name": "Formularz zgłoszeniowy",
        "process_status": "FORM_SUBMITTED",
    }]
    url = "/api/submissions/conditional-instruction/acceptance-status?token=conditional-token"
    before = client.get(url).get_json()
    assert [item["label"] for item in before["instruction"]["stages"]] == ["Wniosek", "Ocena"]
    assert before["instruction_steps"] == before["instruction"]["stages"]
    assert "Prywatna korekta" not in str(before["instruction"])

    app.testing_storage.csv_rows[0]["process_status"] = "WAITING_FOR_CORRECTION"
    current = client.get(url).get_json()
    assert [item["label"] for item in current["instruction_steps"]] == ["Wniosek", "Prywatna korekta", "Ocena"]
    assert current["instruction"]["current_stage_description"] == "Popraw formularz."

    app.testing_storage.csv_rows[0]["process_status"] = "WAITING_FOR_OFFICER_DECISION"
    after = client.get(url).get_json()
    assert [item["label"] for item in after["instruction_steps"]] == ["Wniosek", "Ocena"]
    assert [item["sort_order"] for item in after["instruction_steps"]] == [1, 2]
    assert "Prywatna korekta" not in str(after["instruction"])


def test_blocked_agreement_status_has_no_positive_signing_message_or_actions(client, app):
    app.testing_storage.form_definition["user_instruction"] = "Możesz przejść do podpisywania dokumentów."
    app.testing_storage.form_definition["user_instruction_config"] = {
        "title": "Stara instrukcja",
        "description": "Możesz przejść do podpisywania dokumentów.",
        "stages": [
            {
                "key": "agreement",
                "label": "Umowa",
                "status_codes": ["AGREEMENT_READY"],
                "next_action": "Podpisz umowę.",
            }
        ],
    }
    app.testing_storage.form_definition["documents"] = {
        "declaration": {"enabled": True, "template_html": "<p>Deklaracja</p>"},
        "agreement": {"enabled": True, "template_html": "<p>Umowa</p>"},
    }
    app.testing_storage.csv_rows = [
        {
            "submission_id": "blocked-agreement",
            "access_token": "blocked-token",
            "form_slug": "formularz_zgloszeniowy",
            "form_name": "Formularz zgłoszeniowy",
            "officer_decision": "TAK",
            "acceptance_required": "TAK",
            "process_status": "AGREEMENT_READY",
            "declaration_required": "Tak",
            "declaration_signature_valid": "Tak",
            "agreement_required": "Tak",
            "agreement_blocked": "Tak",
            "agreement_block_reason": "Warunki nie zostały spełnione na podstawie deklaracji uczestnika.",
            "agreement_generated": "Tak",
            "agreement_filename": "umowa.pdf",
        }
    ]

    payload = client.get("/api/submissions/blocked-agreement/acceptance-status?token=blocked-token").get_json()

    assert payload["process_status"] == "AGREEMENT_BLOCKED"
    assert payload["status_title"] == "Umowa nie może zostać wygenerowana"
    assert payload["can_sign_documents"] is False
    assert payload["can_view_status_details"] is True
    assert payload["can_download_agreement"] is False
    assert payload["can_upload_signed_agreement"] is False
    assert payload["blocking_reason"] == "Warunki nie zostały spełnione na podstawie deklaracji uczestnika."
    assert payload["next_action"].startswith("Na tym etapie nie możesz")
    assert payload["instruction"]["next_action"] == payload["next_action"]
    assert "Możesz przejść do podpisywania dokumentów" not in payload["message"]
    assert payload["status_messages"] == [
        {"type": "current", "text": "Umowa nie może zostać wygenerowana"}
    ]

    response = client.get("/do-podpisania?submission_id=blocked-agreement&token=blocked-token")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Umowa nie może zostać wygenerowana" in html
    assert "Warunki nie zostały spełnione na podstawie deklaracji uczestnika." in html
    assert html.count("data-public-current-status") == 1
    assert "Etap zakończony poprawnie" not in html
    assert "Pobierz umowę PDF" not in html
    assert "Wyślij podpisaną umowę" not in html
    assert "Wygeneruj umowę" not in html
