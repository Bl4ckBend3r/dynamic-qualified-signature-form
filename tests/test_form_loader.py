from datetime import date

import pytest

from form_loader import (
    FIELD_STAGE_INITIAL,
    apply_pesel_derived_values,
    build_consents_view,
    build_submission_view,
    calculate_age,
    extract_submission_data,
    form_definition_for_stage,
    normalize_form_definition,
    parse_pesel,
    resolve_signature_method,
    validate_signature_submission,
    validate_form_definition,
    validate_pesel,
    validate_submission,
    values_for_rerender,
)


@pytest.mark.parametrize('mode', ['qualified', 'trusted_profile', 'optional'])
@pytest.mark.parametrize('method', ['qualified', 'trusted_profile', 'personal', 'other-provider'])
def test_legacy_form_signature_mode_does_not_restrict_actual_method(mode, method):
    definition = {'signature': {'mode': mode, 'require_before_submit': True}}
    data = {'signature_method': method}

    assert validate_signature_submission(definition, data) == {}
    assert resolve_signature_method(definition, data) == method


def test_signature_method_label_respects_storage_limit():
    definition = {'signature': {'mode': 'optional'}}
    assert 'signature_method' in validate_signature_submission(
        definition, {'signature_method': 'x' * 65})


class RequestForm(dict):
    def get(self, key, default=None):
        return super().get(key, default)


def make_valid_identifier():
    digits = [9, 0, 0, 1, 0, 1, 1, 2, 3, 5]
    weights = [1, 3, 7, 9, 1, 3, 7, 9, 1, 3]
    control = (10 - (sum(d * w for d, w in zip(digits, weights)) % 10)) % 10
    return "".join(map(str, [*digits, control]))


def make_invalid_identifier():
    value = make_valid_identifier()
    replacement = "0" if value[-1] != "0" else "1"
    return value[:-1] + replacement


def with_checksum(first_ten_digits):
    weights = [1, 3, 7, 9, 1, 3, 7, 9, 1, 3]
    control = (10 - (sum(int(digit) * weight for digit, weight in zip(first_ten_digits, weights)) % 10)) % 10
    return f"{first_ten_digits}{control}"


def make_pesel(birth_date, serial="123", gender_digit="4"):
    month_offsets = {
        1800: 80,
        1900: 0,
        2000: 20,
        2100: 40,
        2200: 60,
    }
    century = birth_date.year // 100 * 100
    encoded_month = birth_date.month + month_offsets[century]
    digits = f"{birth_date.year % 100:02d}{encoded_month:02d}{birth_date.day:02d}{serial}{gender_digit}"
    weights = [1, 3, 7, 9, 1, 3, 7, 9, 1, 3]
    control = (10 - (sum(int(digit) * weight for digit, weight in zip(digits, weights)) % 10)) % 10
    return f"{digits}{control}"


def test_validate_pesel_accepts_valid_number():
    assert validate_pesel(make_valid_identifier()) is True


def test_parse_pesel_returns_birth_date_and_gender_for_woman():
    pesel = make_pesel(date(1990, 1, 1), gender_digit="4")

    data = parse_pesel(pesel, today=date(2026, 6, 30))

    assert data["birth_date"] == date(1990, 1, 1)
    assert data["gender"] == "Kobieta"


def test_parse_pesel_returns_birth_date_and_gender_for_man():
    pesel = make_pesel(date(1990, 1, 1), gender_digit="5")

    data = parse_pesel(pesel, today=date(2026, 6, 30))

    assert data["birth_date"] == date(1990, 1, 1)
    assert data["gender"] == "Mężczyzna"


def test_validate_pesel_rejects_invalid_checksum():
    assert validate_pesel(make_invalid_identifier()) is False


def test_validate_pesel_rejects_invalid_length():
    assert validate_pesel("1234567890") is False


def test_validate_pesel_rejects_invalid_birth_date():
    assert validate_pesel(with_checksum("9002311234")) is False


def test_validate_pesel_rejects_non_numeric_value():
    assert validate_pesel("abcdefghijk") is False


def test_parse_pesel_handles_birth_date_after_2000():
    pesel = make_pesel(date(2002, 7, 8), gender_digit="4")

    data = parse_pesel(pesel, today=date(2026, 6, 30))

    assert data["birth_date"] == date(2002, 7, 8)


def test_calculate_age_uses_birthday_in_current_year():
    assert calculate_age(date(2000, 7, 1), date(2026, 6, 30)) == 25
    assert calculate_age(date(2000, 6, 30), date(2026, 6, 30)) == 26


def test_form_definition_requires_title():
    with pytest.raises(ValueError, match="title"):
        validate_form_definition({"fields": []})


def test_form_definition_rejects_unsupported_field_type():
    with pytest.raises(ValueError, match="Nieobsługiwany typ pola"):
        validate_form_definition({"title": "Test", "fields": [{"type": "unsupported", "name": "x"}]})


def test_normalize_form_definition_adds_defaults(form_definition):
    normalized = normalize_form_definition(form_definition)

    assert normalized["submit_label"] == "Generuj i wyślij"
    assert normalized["signature"]["mode"] == "none"
    assert all("width" in field for field in normalized["fields"])


def test_extract_submission_data_maps_checkboxes_to_tak(form_definition):
    request_form = RequestForm({"imie": " Jan ", "nazwisko": "Kowalski", "accept_regulamin": "Tak"})

    data = extract_submission_data(form_definition, request_form)

    assert data["imie"] == "Jan"
    assert data["nazwisko"] == "Kowalski"
    assert data["accept_regulamin"] == "Tak"
    assert data["accept_rodo"] == "Nie"


def test_rerender_values_keep_multivalue_and_current_empty_input():
    # Given saved values and a current POST with multiple options and an empty text field.
    from werkzeug.datastructures import MultiDict

    definition = normalize_form_definition({"fields": [
        {"type": "text", "name": "note", "default": "default", "required": False},
        {"type": "checkbox", "name": "choices", "required": False,
         "options": [{"value": item, "label": item} for item in ("A", "B", "C")]},
        {"type": "select", "name": "topics", "multiple": True, "required": False,
         "options": ["A", "B", "C"]},
        {"type": "repeatable_group", "name": "people", "required": False,
         "fields": [{"type": "text", "name": "person", "required": False}]},
    ]})
    current = MultiDict([
        ("note", ""), ("choices", "A"), ("choices", "C"),
        ("topics", "A"), ("topics", "C"),
        ("people", '[{"person":"One"}]'),
    ])

    # When rebuilding values after a validation error, Expected: the request wins.
    values = values_for_rerender(definition, current, saved_values={"note": "old", "choices": ["B"]})
    assert values["note"] == ""
    assert values["choices"] == ["A", "C"]
    assert values["topics"] == ["A", "C"]
    assert isinstance(values["people"], list)
    assert values["people"][0]["person"] == "One"


def test_validate_submission_accepts_valid_data(form_definition, valid_form_data):
    valid_form_data["pesel"] = make_valid_identifier()

    errors = validate_submission(form_definition, valid_form_data)

    assert errors == {}


def test_apply_pesel_derived_values_overwrites_birth_date(form_definition, valid_form_data):
    payload = {**valid_form_data, "pesel": make_pesel(date(2002, 7, 8), gender_digit="4"), "data_urodzenia": "1999-01-01"}

    normalized = apply_pesel_derived_values(form_definition, payload, today=date(2026, 6, 30))

    assert normalized["data_urodzenia"] == "2002-07-08"


def test_apply_pesel_derived_values_overwrites_gender(form_definition, valid_form_data):
    payload = {**valid_form_data, "pesel": make_pesel(date(1990, 1, 1), gender_digit="4"), "plec": "Mężczyzna"}

    normalized = apply_pesel_derived_values(form_definition, payload, today=date(2026, 6, 30))

    assert normalized["plec"] == "Kobieta"


def test_apply_pesel_derived_values_overwrites_age(form_definition, valid_form_data):
    payload = {**valid_form_data, "pesel": make_pesel(date(2000, 7, 1), gender_digit="5"), "wiek": "99"}

    normalized = apply_pesel_derived_values(form_definition, payload, today=date(2026, 6, 30))

    assert normalized["wiek"] == "25"


def test_validate_submission_rejects_birth_date_inconsistent_with_pesel(form_definition, valid_form_data):
    valid_form_data["pesel"] = make_pesel(date(1990, 1, 1), gender_digit="5")
    valid_form_data["data_urodzenia"] = "1991-01-01"

    errors = validate_submission(form_definition, valid_form_data)

    assert errors["data_urodzenia"] == "Data urodzenia jest niezgodna z numerem PESEL."


def test_validate_submission_rejects_gender_inconsistent_with_pesel(form_definition, valid_form_data):
    valid_form_data["pesel"] = make_pesel(date(1990, 1, 1), gender_digit="5")
    valid_form_data["plec"] = "Kobieta"

    errors = validate_submission(form_definition, valid_form_data)

    assert errors["plec"] == "Płeć jest niezgodna z numerem PESEL."


def test_validate_submission_requires_required_fields(form_definition, valid_form_data):
    valid_form_data["imie"] = ""
    valid_form_data["accept_regulamin"] = "Nie"

    errors = validate_submission(form_definition, valid_form_data)

    assert "imie" in errors
    assert "accept_regulamin" in errors


def test_validate_submission_rejects_invalid_email(form_definition, valid_form_data):
    valid_form_data["email"] = "niepoprawny-email"

    errors = validate_submission(form_definition, valid_form_data)

    assert errors["email"] == "Podaj poprawny adres e-mail."


def test_validate_submission_rejects_invalid_phone(form_definition, valid_form_data):
    valid_form_data["telefon"] = "abc"

    errors = validate_submission(form_definition, valid_form_data)

    assert errors["telefon"] == "Podaj poprawny numer telefonu."


def test_validate_submission_rejects_invalid_date(form_definition, valid_form_data):
    valid_form_data["data_urodzenia"] = "01-01-1990"

    errors = validate_submission(form_definition, valid_form_data)

    assert errors["data_urodzenia"] == "Podaj poprawną datę w formacie RRRR-MM-DD."


def test_validate_submission_rejects_invalid_select_option(form_definition, valid_form_data):
    valid_form_data["wyksztalcenie"] = "Nieistniejąca opcja"

    errors = validate_submission(form_definition, valid_form_data)

    assert errors["wyksztalcenie"] == "Wybrano nieprawidłową wartość."


def test_build_submission_view_excludes_consents_section(form_definition, valid_form_data):
    valid_form_data["pesel"] = make_valid_identifier()
    view = build_submission_view(form_definition, valid_form_data)

    section_titles = [section["title"] for section in view]

    assert "Dane kandydata" in section_titles
    assert "Oświadczenia" not in section_titles


def test_build_consents_view_contains_required_consents(form_definition, valid_form_data):
    consents = build_consents_view(form_definition, valid_form_data)

    consent_names = {item["name"] for item in consents}

    assert "accept_regulamin" in consent_names
    assert "accept_rodo" in consent_names
    assert all(item["accepted"] is True for item in consents)


@pytest.mark.parametrize(
    ("visible", "required_if", "expect_error"),
    [(False, None, False), (True, None, True), (False, True, False), (True, True, True), (True, False, False)],
)
def test_conditional_required_respects_visibility(visible, required_if, expect_error):
    condition = {"field": "answer", "operator": "equals", "value": "Tak"}
    field = {"type": "text", "name": "detail", "label": "Detail", "required": required_if is None}
    if not visible:
        field["visible_if"] = condition
    if required_if is not None:
        field["required_if"] = {"field": "answer", "operator": "equals", "value": "Nie" if not visible or not required_if else "Tak"}
    values = {"answer": "Nie" if not visible else "Tak", "detail": ""}
    assert ("detail" in validate_submission({"fields": [field]}, values)) is expect_error


@pytest.mark.parametrize(
    ("operator", "value", "answer", "matches"),
    [
        ("equals", "Tak", "Tak", True),
        ("not_equals", "Tak", "Nie", True),
        ("in", ["Tak", "Może"], "Tak", True),
        ("not_in", ["Nie"], "Tak", True),
        ("is_empty", None, "", True),
        ("is_not_empty", None, "Tak", True),
    ],
)
def test_all_condition_operators_control_required(operator, value, answer, matches):
    condition = {"field": "answer", "operator": operator, "value": value}
    field = {"type": "text", "name": "detail", "label": "Detail", "required": False, "required_if": condition}
    assert ("detail" in validate_submission({"fields": [field]}, {"answer": answer, "detail": ""})) is matches


def test_pdf_views_partition_checkbox_fields_and_respect_visibility():
    fields = [
        {"type": "section", "label": "Oświadczenia"},
        {"type": "checkbox", "name": "ordinary", "label": "Kompetencje Cyfrowe"},
        {"type": "checkbox", "name": "consent", "label": "Akceptuję", "consent": True},
        {"type": "checkbox", "name": "conditional", "label": "Warunkowa", "consent": True,
         "visible_if": {"field": "answer", "operator": "equals", "value": "Tak"}},
    ]
    definition = {"fields": fields}
    for answer, conditional_count in [("Nie", 0), ("Tak", 1)]:
        values = {"answer": answer, "ordinary": "Tak", "consent": "Tak", "conditional": "Tak"}
        submission = build_submission_view(definition, values)
        consents = build_consents_view(definition, values)
        labels = [item["label"] for section in submission for item in section["items"]]
        consent_names = [item["name"] for item in consents]
        assert labels == ["Kompetencje Cyfrowe"]
        assert consent_names == ["consent"] + (["conditional"] if conditional_count else [])


def test_repeatable_hidden_required_child_is_ignored():
    from uuid import uuid4

    definition = {"fields": [{"type": "repeatable_group", "name": "people", "fields": [
        {"type": "text", "name": "detail", "label": "Detail", "required": True,
         "visible_if": {"field": "answer", "operator": "equals", "value": "Tak"}},
    ]}]}
    record = {"record_uuid": str(uuid4()), "answer": "Nie", "detail": ""}
    assert not validate_submission(definition, {"people": [record]})
    record["answer"] = "Tak"
    assert f"people.{record['record_uuid']}.detail" in validate_submission(definition, {"people": [record]})


def test_public_stage_and_pdf_view_omit_complete_training_section():
    definition = {
        "title": "Formularz",
        "fields": [
            {"type": "text", "name": "email", "label": "E-mail", "required": True},
            {"type": "section", "label": "Wybór szkoleń"},
            {"type": "static_text", "label": "Limit finansowania"},
            {"type": "checkbox", "name": "kompetencje_cyfrowe", "label": "Kompetencje Cyfrowe"},
            {
                "type": "training_selection",
                "name": "selected_trainings",
                "label": "Wybierz szkolenie",
                "required": True,
                "catalog": [{"id": "excel", "name": "Excel"}],
            },
            {"type": "section", "label": "Oświadczenia uczestnika"},
            {"type": "checkbox", "name": "osw_rodo", "label": "RODO"},
        ],
    }

    public_definition = form_definition_for_stage(definition, FIELD_STAGE_INITIAL)
    errors = validate_submission(
        public_definition,
        {"email": "test@example.com", "osw_rodo": "Tak"},
    )
    pdf_view = build_submission_view(definition, {"email": "test@example.com"})

    labels = [
        field.get("name") or field.get("label")
        for field in public_definition["fields"]
    ]
    assert "Wybór szkoleń" not in labels
    assert "selected_trainings" not in labels
    assert "selected_trainings" not in errors
    assert "Wybór szkoleń" not in {section["title"] for section in pdf_view}
    assert not build_consents_view(definition, {"kompetencje_cyfrowe": "Tak"})
