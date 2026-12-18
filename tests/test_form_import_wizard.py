"""Testy kreatora tworzenia/importu formularza (routes/admin/form_import.py)."""
from __future__ import annotations

import io
import json
import os
import time
import zipfile

import pytest

from database import create_session_factory
from models import Form, FormVersion
from services.form_import_parsers import (
    ImportFormatError,
    parse_docx_import,
    parse_html_import,
    parse_import,
    parse_json_import,
    read_docx_document_xml,
)
from services.form_import_samples import SAMPLES
from services.form_import_service import FormImportService, contrast_ratio, mail_form_data, normalize_form_slug
from services.form_import_store import FormImportStore, ImportAlreadyCompleted, ImportInProgress, ImportNotFound
from tests.test_admin_panel import (  # noqa: F401 - fixtures used by name
    admin_app,
    admin_client,
    create_form,
    create_user,
    login,
)

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def docx_bytes(body_xml: str, extra: dict[str, bytes] | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "word/document.xml",
            f'<w:document xmlns:w="{W_NS}"><w:body>{body_xml}</w:body></w:document>',
        )
        for name, content in (extra or {}).items():
            archive.writestr(name, content)
    return buffer.getvalue()


def p(text: str, style: str = "") -> str:
    props = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f"<w:p>{props}<w:r><w:t xml:space=\"preserve\">{text}</w:t></w:r></w:p>"


def cell(text: str = "", merge: str = "") -> str:
    props = f'<w:tcPr><w:vMerge w:val="{merge}"/></w:tcPr>' if merge else ""
    return f"<w:tc>{props}{p(text)}</w:tc>"


def table(*rows: list[str]) -> str:
    return "<w:tbl>" + "".join("<w:tr>" + "".join(row) + "</w:tr>" for row in rows) + "</w:tbl>"


def names(parsed) -> list[str]:
    return [row.field.get("name") for row in parsed.rows if row.field.get("type") != "section"]


def by_name(parsed, name):
    return next(row for row in parsed.rows if row.field.get("name") == name)


# --------------------------------------------------------------------- parsers
class TestJsonImport:
    def test_valid_json_keeps_properties_and_marks_rows_verified(self):
        parsed = parse_json_import(json.dumps({
            "title": "Zgłoszenie",
            "workflow": {"requires_declaration": False},
            "fields": [
                {"name": "imie", "label": "Imię", "type": "text", "help_text": "Pełne imię"},
                {"name": "zgoda", "label": "Zgoda", "type": "checkbox", "consent": True,
                 "options": [{"value": "Tak", "label": "Zgoda"}], "visible_if": {"field": "imie", "equals": "x"}},
            ],
        }).encode(), "plik.json")

        assert parsed.title == "Zgłoszenie"
        assert names(parsed) == ["imie", "zgoda"]
        assert by_name(parsed, "imie").field["help_text"] == "Pełne imię"
        assert by_name(parsed, "zgoda").field["visible_if"] == {"field": "imie", "equals": "x"}
        assert all(row.confidence == "high" for row in parsed.rows)
        assert "workflow" in parsed.base_definition and "fields" not in parsed.base_definition

    def test_syntax_error_reports_line_and_column(self):
        with pytest.raises(ImportFormatError) as error:
            parse_json_import(b'{"title": "x",\n "fields": [}', "zly.json")
        assert "wiersz 2" in str(error.value)

    def test_duplicate_names_are_row_errors(self):
        parsed = parse_json_import(json.dumps({"title": "x", "fields": [
            {"name": "pole", "label": "A", "type": "text"},
            {"name": "pole", "label": "B", "type": "text"},
        ]}).encode(), "dup.json")
        assert parsed.row_errors
        assert any("pole" in message for row in parsed.rows for message in row.errors)

    @pytest.mark.parametrize("content", [b"[]", b'"tekst"'])
    def test_wrong_structure_is_rejected(self, content):
        with pytest.raises(ImportFormatError):
            parse_json_import(content, "x.json")

    @pytest.mark.parametrize("content", [b'{"title": "x", "fields": {}}', b'{"title": "x", "fields": [1]}'])
    def test_invalid_schema_is_reported_as_blocking_error(self, content):
        assert parse_json_import(content, "x.json").errors


class TestHtmlImport:
    def test_labels_groups_sections_and_no_script_execution(self):
        html = """
        <h1>Ankieta</h1><script>alert('x'); document.write('<input name="zly">')</script>
        <form>
          <h2>Dane</h2>
          <label for="i">Imię i nazwisko</label><input id="i" name="imie_nazwisko">
          <label>E-mail <input type="email" name="email" pattern=".+"></label>
          <fieldset><legend>Płeć</legend>
            <label><input type="radio" name="plec" value="K"> Kobieta</label>
            <label><input type="radio" name="plec" value="M"> Mężczyzna</label>
          </fieldset>
          <label for="w">Województwo</label><select id="w" name="woj"><option value="lb">Lubuskie</option></select>
          <label for="u">Uwagi</label><textarea id="u" name="uwagi"></textarea>
          <label><input type="checkbox" name="zgoda"> Wyrażam zgodę na przetwarzanie danych</label>
        </form>"""
        parsed = parse_html_import(html.encode(), "a.html")

        assert parsed.title == "Ankieta"
        assert names(parsed) == ["imie_nazwisko", "email", "plec", "woj", "uwagi", "zgoda"]
        assert "zly" not in names(parsed)
        assert by_name(parsed, "imie_nazwisko").field["label"] == "Imię i nazwisko"
        assert by_name(parsed, "plec").field["type"] == "radio"
        assert by_name(parsed, "plec").field["label"] == "Płeć"
        assert len(by_name(parsed, "plec").field["options"]) == 2
        assert by_name(parsed, "woj").field["type"] == "select"
        assert by_name(parsed, "uwagi").field["type"] == "textarea"
        assert by_name(parsed, "zgoda").field.get("consent") is True
        assert parsed.rows[0].field["type"] == "section"
        assert any("pattern" in warning for warning in parsed.warnings)

    def test_unsupported_and_unnamed_controls_become_blocking_rows(self):
        parsed = parse_html_import(b'<input type="color" name="kolor"><input type="text">', "b.html")
        assert len(parsed.row_errors) == 2


class TestDocxImport:
    def test_table_with_label_cells_and_merged_section(self):
        body = (
            p("Formularz rekrutacyjny", "Title")
            + table(
                [cell("Dane uczestnika", merge="restart")],
                [cell("Imię i nazwisko"), cell("")],
                [cell("PESEL"), cell("")],
                [cell("Adres e-mail"), cell("____")],
                [cell("Telefon kontaktowy"), cell("")],
            )
        )
        parsed = parse_docx_import(docx_bytes(body), "t.docx")

        assert parsed.title == "Formularz rekrutacyjny"
        assert names(parsed) == ["imie_i_nazwisko", "pesel", "adres_e_mail", "telefon_kontaktowy"]
        assert by_name(parsed, "pesel").field["type"] == "pesel"
        assert by_name(parsed, "adres_e_mail").field["type"] == "email"
        assert by_name(parsed, "telefon_kontaktowy").field["type"] == "tel"

    def test_polish_characters_choice_groups_and_skipped_text(self):
        body = (
            p("Miejscowość: ________")
            + p("Data urodzenia: ________")
            + p("Czy posiada Pan/Pani orzeczenie o niepełnosprawności?")
            + p("☐ Tak ☐ Nie")
            + p("Projekt jest współfinansowany ze środków Unii Europejskiej w ramach programu regionalnego, "
                "a uczestnictwo w nim jest dobrowolne i bezpłatne dla wszystkich osób spełniających kryteria.")
            + p("☐ Oświadczam, że zapoznałem/am się z regulaminem projektu.")
            + p("Czytelny podpis uczestnika: ____________")
        )
        parsed = parse_docx_import(docx_bytes(body), "d.docx")

        miejscowosc = by_name(parsed, "miejscowosc")
        assert miejscowosc.field["label"] == "Miejscowość"
        assert by_name(parsed, "data_urodzenia").field["type"] == "date"
        choice = next(row for row in parsed.rows if row.field.get("type") == "radio")
        assert [option["label"] for option in choice.field["options"]] == ["Tak", "Nie"]
        assert "niepełnosprawności" in choice.field["label"]
        consent = next(row for row in parsed.rows if row.field.get("consent"))
        assert consent.field["type"] == "checkbox"
        assert parsed.skipped_informational >= 1
        assert parsed.skipped_signature == 1
        assert not any("podpis" in (name or "") for name in names(parsed))
        assert all(row.confidence != "high" for row in parsed.rows if row.field.get("type") != "section")

    def test_placeholders_are_high_confidence(self):
        parsed = parse_docx_import(docx_bytes(p("Adres: {{ adres_zamieszkania }}")), "p.docx")
        assert names(parsed) == ["adres_zamieszkania"]
        assert parsed.rows[0].confidence == "high"

    def test_macro_documents_and_non_zip_are_rejected(self):
        with pytest.raises(ImportFormatError):
            read_docx_document_xml(docx_bytes(p("x"), {"word/vbaProject.bin": b"x"}))
        with pytest.raises(ImportFormatError):
            read_docx_document_xml(b"to nie jest docx")

    def test_zip_bomb_like_document_is_rejected(self):
        huge = docx_bytes(p("x" * 10), {"word/media/big.bin": b"0" * (61 * 1024 * 1024)})
        with pytest.raises(ImportFormatError):
            read_docx_document_xml(huge)

    def test_external_entities_are_not_resolved(self):
        payload = (
            '<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
            f'<w:document xmlns:w="{W_NS}"><w:body>{p("Imię: &x;")}</w:body></w:document>'
        )
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("word/document.xml", payload)
        with pytest.raises(ImportFormatError):
            parse_docx_import(buffer.getvalue(), "xxe.docx")


@pytest.mark.parametrize("sample", sorted(SAMPLES))
def test_downloadable_samples_import_without_errors(sample):
    filename, _mimetype, builder = SAMPLES[sample]
    parsed = parse_import(builder(), filename)
    assert not parsed.errors
    assert not parsed.row_errors
    field_names = names(parsed)
    assert len(field_names) >= 5
    assert len(field_names) == len(set(field_names))


def test_unsupported_extension_is_rejected():
    with pytest.raises(ImportFormatError):
        parse_import(b"a,b", "plik.csv")


# ----------------------------------------------------------------- pure helpers
def test_slug_normalization_transliterates_polish_letters():
    assert normalize_form_slug("Zgłoszenie Łódź – edycja 2") == "zgloszenie_lodz_edycja_2"


def test_contrast_ratio_matches_wcag_reference_values():
    assert round(contrast_ratio("#000000", "#ffffff"), 1) == 21.0
    assert contrast_ratio("#7a5c22", "#f7f3ec") >= 4.5


def test_mail_form_data_maps_security_and_drops_password_outside_custom_mode():
    data = mail_form_data({"mail_mode": "custom", "form_smtp_security": "ssl", "form_smtp_password": "x"})
    assert data["form_smtp_use_ssl"] == "on" and data["form_smtp_use_tls"] == ""
    assert data["form_smtp_password"] == "x"
    data = mail_form_data({"mail_mode": "system", "form_smtp_security": "starttls", "form_smtp_password": "x"})
    assert data["form_smtp_use_tls"] == "on"
    assert "form_smtp_password" not in data


class TestStore:
    def test_owner_expiry_claim_and_completion(self, tmp_path):
        store = FormImportStore(tmp_path, ttl_seconds=60)
        token = store.create(1, {"a": 1})
        assert store.load(token, 1)["payload"] == {"a": 1}
        with pytest.raises(ImportNotFound):
            store.load(token, 2)
        record = store.claim(token, 1)
        with pytest.raises(ImportInProgress):
            store.claim(token, 1)
        store.complete(token, record, {"redirect": "/x"})
        with pytest.raises(ImportAlreadyCompleted) as done:
            store.load(token, 1)
        assert done.value.result["redirect"] == "/x"
        assert not list(tmp_path.glob("*.json"))

    def test_release_allows_retry_and_expired_imports_are_purged(self, tmp_path):
        store = FormImportStore(tmp_path, ttl_seconds=60)
        token = store.create(1, {})
        store.claim(token, 1)
        store.release(token)
        assert store.claim(token, 1)
        old = store.create(1, {})
        path = tmp_path / f"{old}.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        record["expires_at"] = time.time() - 1
        path.write_text(json.dumps(record), encoding="utf-8")
        with pytest.raises(ImportNotFound):
            store.load(old, 1)  # wygasły rekord jest odrzucany nawet przed sprzątaniem
        abandoned = tmp_path / f"{store.create(1, {})}.json"
        os.utime(abandoned, (time.time() - 3600, time.time() - 3600))
        assert store.purge_expired() >= 1
        assert not abandoned.exists()
        with pytest.raises(ImportNotFound):
            store.load(old, 1)

    @pytest.mark.parametrize("token", ["../../etc/passwd", "a" * 31, "x/y" * 11])
    def test_invalid_tokens_never_touch_the_filesystem(self, tmp_path, token):
        with pytest.raises(ImportNotFound):
            FormImportStore(tmp_path).load(token, 1)


# ------------------------------------------------------------------- endpoints
def csrf_token(client) -> str:
    html = client.get("/admin/forms/upload").get_data(as_text=True)
    return html.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]


def analyze(client, token, content: bytes, filename: str):
    return client.post(
        "/admin/forms/import/analyze",
        data={"csrf_token": token, "form_file": (io.BytesIO(content), filename)},
        content_type="multipart/form-data",
    )


def reviewed_rows(view) -> list[dict]:
    return [
        {"id": row["key"], "key": row["key"], "name": row["name"], "label": row["label"],
         "type": row["type"], "required": row["required"]}
        for row in view["rows"]
    ]


def settings(**overrides) -> dict:
    data = {
        "name": "Rekrutacja 2027", "title": "Formularz rekrutacyjny", "slug": "rekrutacja_2027",
        "description": "", "label_text": "PROJEKT", "sort_order": "3",
        "is_active": "on", "import_settings_submitted": "1",
        "mail_mode": "disabled", "logo_alignment": "center",
        "label_color": "#7a5c22", "label_background": "#f7f3ec",
    }
    data.update(overrides)
    return data


def create(client, csrf, import_token, rows, **overrides):
    data = {"csrf_token": csrf, "fields_json": json.dumps(rows), **settings(**overrides)}
    return client.post(f"/admin/forms/import/{import_token}/create", data=data)


@pytest.fixture()
def wizard(admin_app, admin_client):
    create_user(admin_app)
    login(admin_client)
    return admin_client, csrf_token(admin_client)


def test_wizard_page_shows_limits_help_and_samples(wizard):
    client, _csrf = wizard
    html = client.get("/admin/forms/upload").get_data(as_text=True)
    assert "Maksymalny rozmiar: 5,0 MB" in html or "Maksymalny rozmiar: 5 MB" in html
    for sample in ("json", "html", "docx"):
        assert f"/admin/forms/import/samples/{sample}" in html
    assert "<details" in html and "Jak przygotować plik?" in html
    assert 'aria-live="polite"' in html
    assert "Kontrolka" not in html  # brak resztek starego interfejsu


@pytest.mark.parametrize("sample", ["json", "html", "docx"])
def test_samples_download(wizard, sample):
    client, _csrf = wizard
    response = client.get(f"/admin/forms/import/samples/{sample}")
    assert response.status_code == 200
    assert "attachment" in response.headers["Content-Disposition"]
    assert client.get("/admin/forms/import/samples/exe").status_code == 404


def test_full_docx_flow_creates_unpublished_draft_and_redirects(wizard, admin_app):
    client, csrf = wizard
    _name, _mime, builder = SAMPLES["docx"]
    response = analyze(client, csrf, builder(), "formularz.docx")
    view = response.get_json()
    assert response.status_code == 200 and view["ok"]
    assert view["format"] == "docx" and not view["verified_source"]
    assert view["meta"]["slug"]

    rows = reviewed_rows(view)
    rows[1]["label"] = "Imię i nazwisko uczestnika"
    rows.append({"id": "new1", "key": "", "name": "numer_buta", "label": "Numer buta", "type": "number", "required": False})
    rows.insert(0, rows.pop(2))

    missing_verification = create(client, csrf, view["token"], rows)
    assert missing_verification.status_code == 422
    assert "fields_verified" in json.dumps(missing_verification.get_json()["steps"])

    response = create(client, csrf, view["token"], rows, fields_verified="on", is_public="on")
    body = response.get_json()
    assert response.status_code == 200, body
    assert body["ok"] and "/fields" in body["redirect"]

    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        form = db.query(Form).filter_by(slug="rekrutacja_2027").one()
        versions = db.query(FormVersion).filter_by(form_id=form.id).all()
        assert [version.status for version in versions] == ["draft"]
        assert form.sort_order == 3 and form.is_active
        field_names = [field["name"] for field in form.definition_json["fields"] if field.get("name")]
        assert field_names[0] == rows[0]["name"]
        assert "numer_buta" in field_names
        labels = {field.get("name"): field.get("label") for field in form.definition_json["fields"]}
        assert labels[rows[2]["name"]] == "Imię i nazwisko uczestnika" or "Imię i nazwisko uczestnika" in labels.values()
    # Nieopublikowany szkic nie jest publiczny.
    assert client.get("/f/rekrutacja_2027").status_code in {404, 302}

    # Ponowne użycie tokenu po utworzeniu jest blokowane.
    again = create(client, csrf, view["token"], rows, fields_verified="on", slug="inny_slug")
    assert again.status_code == 409
    assert again.get_json()["redirect"] == body["redirect"]


def test_json_import_preserves_properties_and_reports_reserved_and_duplicate_names(wizard, admin_app):
    client, csrf = wizard
    definition = {"title": "JSON", "fields": [
        {"name": "imie", "label": "Imię", "type": "text", "help_text": "Wpisz imię"},
        {"name": "wybor", "label": "Wybór", "type": "select", "options": ["A", "B"]},
    ]}
    view = analyze(client, csrf, json.dumps(definition).encode(), "f.json").get_json()
    assert view["verified_source"] is True
    rows = reviewed_rows(view)

    duplicate = [dict(rows[0]), dict(rows[1], name="imie")]
    response = create(client, csrf, view["token"], duplicate)
    assert response.status_code == 422
    assert response.get_json()["row_errors"]

    reserved = [dict(rows[0], name="process_status"), rows[1]]
    assert create(client, csrf, view["token"], reserved).status_code == 422

    response = create(client, csrf, view["token"], rows, slug="json_form")
    assert response.status_code == 200, response.get_json()
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        form = db.query(Form).filter_by(slug="json_form").one()
        imie = next(field for field in form.definition_json["fields"] if field.get("name") == "imie")
        assert imie["help_text"] == "Wpisz imię"


@pytest.mark.parametrize(
    "content,filename,status",
    [
        (b"", "pusty.json", 400),
        (b"a,b", "dane.csv", 400),
        (b"{zly json", "zly.json", 422),
        (b"<p>Brak pol</p>", "pusty.html", 422),
        (b'{"title": "x", "fields": {}}', "schemat.json", 422),
    ],
)
def test_invalid_files_are_rejected_with_polish_messages(wizard, content, filename, status):
    client, csrf = wizard
    response = analyze(client, csrf, content, filename)
    body = response.get_json()
    assert response.status_code == status
    assert body["ok"] is False and body["error"]


def test_oversized_file_is_rejected(wizard, admin_app):
    client, csrf = wizard
    service = admin_app.extensions["services"].form_import_service
    service.max_bytes = 1024
    response = analyze(client, csrf, b"{" + b" " * 4096 + b"}", "duzy.json")
    assert response.status_code == 413


def test_settings_are_validated_per_step(wizard, admin_app):
    client, csrf = wizard
    create_form(admin_app, slug="zajety")
    view = analyze(client, csrf, SAMPLES["json"][2](), "f.json").get_json()
    rows = reviewed_rows(view)
    response = create(
        client, csrf, view["token"], rows,
        name="", slug="zajety", mail_mode="custom", form_smtp_host="smtp.example.com",
        form_smtp_port="70000", form_smtp_mail_from="niepoprawny", form_smtp_security="starttls",
        form_smtp_user="konto", label_color="red",
    )
    steps = response.get_json()["steps"]
    assert response.status_code == 422
    assert {"basic", "mail", "appearance"} <= set(steps)
    basic_fields = {error["field"] for error in steps["basic"]}
    mail_fields = {error["field"] for error in steps["mail"]}
    assert {"name", "slug"} <= basic_fields
    assert {"form_smtp_port", "form_smtp_mail_from", "form_smtp_password"} <= mail_fields
    assert steps["appearance"][0]["field"] == "label_color"


def test_custom_smtp_password_is_encrypted(wizard, admin_app):
    client, csrf = wizard
    view = analyze(client, csrf, SAMPLES["json"][2](), "f.json").get_json()
    response = create(
        client, csrf, view["token"], reviewed_rows(view), slug="smtp_form", mail_mode="custom",
        form_smtp_host="smtp.example.com", form_smtp_port="465", form_smtp_security="ssl",
        form_smtp_mail_from="biuro@example.com", form_smtp_user="biuro", form_smtp_password="TajneHaslo123",
    )
    assert response.status_code == 200, response.get_json()
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        form = db.query(Form).filter_by(slug="smtp_form").one()
        assert form.mail_mode == "custom"
        assert form.smtp_config["use_ssl"] is True and form.smtp_config["use_tls"] is False
        assert form.smtp_password_encrypted and "TajneHaslo123" not in form.smtp_password_encrypted
        assert "TajneHaslo123" not in json.dumps(form.smtp_config)
        assert admin_app.extensions["services"].mail_settings_service.decrypt_password(form.smtp_password_encrypted) == "TajneHaslo123"


def test_slug_endpoint_reports_availability(wizard, admin_app):
    client, _csrf = wizard
    create_form(admin_app, slug="istnieje")
    taken = client.get("/admin/forms/import/slug?slug=Istnieje").get_json()
    assert taken["slug"] == "istnieje" and taken["available"] is False
    free = client.get("/admin/forms/import/slug?slug=Nowy Formularz Łódź").get_json()
    assert free["available"] is True and free["public_url"].endswith("/nowy_formularz_lodz")


def test_save_failure_rolls_back_and_allows_retry(wizard, admin_app, monkeypatch):
    client, csrf = wizard
    view = analyze(client, csrf, SAMPLES["json"][2](), "f.json").get_json()
    rows = reviewed_rows(view)
    service = admin_app.extensions["services"].form_import_service
    original = service.form_version_service.create_initial_version

    def boom(*args, **kwargs):
        raise RuntimeError("awaria")

    monkeypatch.setattr(service.form_version_service, "create_initial_version", boom)
    response = create(client, csrf, view["token"], rows, slug="awaria")
    assert response.status_code == 500
    assert "Żadne zmiany nie zostały zapisane" in response.get_json()["error"]
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        assert db.query(Form).filter_by(slug="awaria").count() == 0

    monkeypatch.setattr(service.form_version_service, "create_initial_version", original)
    assert create(client, csrf, view["token"], rows, slug="awaria").status_code == 200


def test_cancel_discards_import(wizard):
    client, csrf = wizard
    view = analyze(client, csrf, SAMPLES["json"][2](), "f.json").get_json()
    response = client.post(f"/admin/forms/import/{view['token']}/cancel", data={"csrf_token": csrf})
    assert response.get_json()["discarded"] is True
    assert create(client, csrf, view["token"], reviewed_rows(view)).status_code == 410


def test_import_token_is_bound_to_its_owner(wizard, admin_app):
    client, csrf = wizard
    view = analyze(client, csrf, SAMPLES["json"][2](), "f.json").get_json()
    create_user(admin_app, email="drugi@example.com")
    other = admin_app.test_client()
    login(other, email="drugi@example.com")
    response = create(other, csrf_token(other), view["token"], reviewed_rows(view))
    assert response.status_code == 410


def test_requests_without_csrf_are_rejected(wizard):
    client, _csrf = wizard
    response = client.post(
        "/admin/forms/import/analyze",
        data={"form_file": (io.BytesIO(b"{}"), "a.json")},
        content_type="multipart/form-data",
    )
    assert response.status_code in {400, 403}


def test_users_without_permission_cannot_use_wizard(admin_app, admin_client):
    create_user(admin_app, email="user@example.com", role="user")
    login(admin_client, email="user@example.com")
    assert admin_client.get("/admin/forms/upload").status_code == 403
    assert admin_client.get("/admin/forms/import/slug?slug=a").status_code == 403
    assert admin_client.get("/admin/forms/import/samples/json").status_code == 403


def test_analysis_errors_do_not_log_document_content(wizard, caplog):
    client, csrf = wizard
    secret = "TAJNY_PESEL_90010112345"
    with caplog.at_level("DEBUG"):
        analyze(client, csrf, f'{{"title": "{secret}", "fields": [}}'.encode(), "x.json")
        analyze(client, csrf, docx_bytes(p(secret))[:-20], "x.docx")
    assert secret not in caplog.text


def test_no_javascript_fallback_validates_mail_settings(wizard, admin_app):
    client, csrf = wizard
    response = client.post(
        "/admin/forms/upload",
        data={
            "csrf_token": csrf, "slug": "bez_js", "name": "Bez JS", "title": "Bez JS",
            "mail_mode": "custom", "form_smtp_host": "smtp.example.com", "form_smtp_port": "99999",
            "form_smtp_mail_from": "biuro@example.com", "form_smtp_password": "UkryteHaslo",
            "form_file": (io.BytesIO(SAMPLES["json"][2]()), "f.json"),
        },
        content_type="multipart/form-data",
    )
    html = response.get_data(as_text=True)
    assert response.status_code == 400
    assert "Port" in html
    assert "UkryteHaslo" not in html
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        assert db.query(Form).filter_by(slug="bez_js").count() == 0
