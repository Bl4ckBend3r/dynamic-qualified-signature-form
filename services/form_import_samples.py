"""Downloadable example files for the form import wizard.

Each sample uses only constructs the importers recognise; tests import all of
them through the same path as an uploaded file.
"""
from __future__ import annotations

import json
from io import BytesIO

SAMPLE_JSON = {
    "title": "Formularz zgłoszeniowy",
    "description": "Przykładowy formularz zgłoszenia do projektu.",
    "label_text": "PROJEKT PRZYKŁADOWY",
    "fields": [
        {"type": "section", "label": "Dane uczestnika"},
        {"type": "text", "name": "imie", "label": "Imię"},
        {"type": "text", "name": "nazwisko", "label": "Nazwisko"},
        {"type": "pesel", "name": "pesel", "label": "PESEL"},
        {"type": "date", "name": "data_urodzenia", "label": "Data urodzenia"},
        {"type": "section", "label": "Dane kontaktowe"},
        {"type": "email", "name": "email", "label": "Adres e-mail"},
        {"type": "tel", "name": "telefon", "label": "Telefon", "required": False},
        {
            "type": "select", "name": "wojewodztwo", "label": "Województwo",
            "options": [
                {"value": "lubuskie", "label": "Lubuskie"},
                {"value": "wielkopolskie", "label": "Wielkopolskie"},
            ],
        },
        {
            "type": "radio", "name": "status_zawodowy", "label": "Status na rynku pracy",
            "options": ["Osoba pracująca", "Osoba bezrobotna", "Osoba bierna zawodowo"],
        },
        {"type": "textarea", "name": "uwagi", "label": "Uwagi", "required": False},
        {
            "type": "checkbox", "name": "zgoda_rodo", "consent": True,
            "label": "Wyrażam zgodę na przetwarzanie danych osobowych w celu rekrutacji.",
            "options": [{"value": "Tak", "label": "Wyrażam zgodę na przetwarzanie danych osobowych w celu rekrutacji."}],
        },
    ],
}

SAMPLE_HTML = """<!doctype html>
<html lang="pl">
<head><meta charset="utf-8"><title>Formularz zgłoszeniowy</title></head>
<body>
<h1>Formularz zgłoszeniowy</h1>
<form>
  <h2>Dane uczestnika</h2>
  <label for="imie">Imię</label> <input id="imie" name="imie" type="text">
  <label for="nazwisko">Nazwisko</label> <input id="nazwisko" name="nazwisko" type="text">
  <label for="pesel">PESEL</label> <input id="pesel" name="pesel" type="text">
  <label for="data_urodzenia">Data urodzenia</label> <input id="data_urodzenia" name="data_urodzenia" type="date">
  <h2>Dane kontaktowe</h2>
  <label for="email">Adres e-mail</label> <input id="email" name="email" type="email">
  <label for="telefon">Telefon</label> <input id="telefon" name="telefon" type="tel">
  <label for="wojewodztwo">Województwo</label>
  <select id="wojewodztwo" name="wojewodztwo">
    <option value="lubuskie">Lubuskie</option>
    <option value="wielkopolskie">Wielkopolskie</option>
  </select>
  <fieldset>
    <legend>Status na rynku pracy</legend>
    <label><input type="radio" name="status_zawodowy" value="pracujacy"> Osoba pracująca</label>
    <label><input type="radio" name="status_zawodowy" value="bezrobotny"> Osoba bezrobotna</label>
  </fieldset>
  <label for="uwagi">Uwagi</label> <textarea id="uwagi" name="uwagi"></textarea>
  <label><input type="checkbox" name="zgoda_rodo" value="Tak"> Wyrażam zgodę na przetwarzanie danych osobowych w celu rekrutacji.</label>
</form>
</body>
</html>
"""


def sample_json() -> bytes:
    return json.dumps(SAMPLE_JSON, ensure_ascii=False, indent=2).encode("utf-8")


def sample_html() -> bytes:
    return SAMPLE_HTML.encode("utf-8")


def sample_docx() -> bytes:
    from docx import Document

    document = Document()
    document.add_heading("Formularz zgłoszeniowy", level=0)
    document.add_heading("Dane uczestnika", level=1)
    table = document.add_table(rows=4, cols=2)
    table.style = "Table Grid"
    for row, label in zip(table.rows, ("Imię", "Nazwisko", "PESEL", "Data urodzenia")):
        row.cells[0].text = label
    document.add_heading("Dane kontaktowe", level=1)
    document.add_paragraph("Adres e-mail: ______________________")
    document.add_paragraph("Telefon: ______________________")
    document.add_paragraph("Kod pocztowy: ________ Miejscowość: ____________________")
    document.add_paragraph("Czy jest Pan/Pani osobą bezrobotną?")
    document.add_paragraph("☐ Tak")
    document.add_paragraph("☐ Nie")
    document.add_paragraph("Uwagi:")
    document.add_paragraph("________________________________________")
    document.add_paragraph("________________________________________")
    document.add_paragraph(
        "Dane zbieramy wyłącznie w celu rekrutacji do projektu. Ten akapit jest informacją i nie zostanie polem."
    )
    document.add_paragraph("☐ Wyrażam zgodę na przetwarzanie danych osobowych w celu rekrutacji.")
    document.add_paragraph("Miejscowość i data: ______________    Czytelny podpis: ______________")
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


SAMPLES = {
    "json": ("przyklad-formularza.json", "application/json", sample_json),
    "html": ("przyklad-formularza.html", "text/html", sample_html),
    "docx": (
        "przyklad-formularza.docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        sample_docx,
    ),
}
