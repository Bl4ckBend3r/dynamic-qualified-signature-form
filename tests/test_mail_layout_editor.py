"""Układ wiadomości: kontrakt, renderer, podgląd bez zapisu i zapis globalny."""
from __future__ import annotations

import re
import smtplib
from types import SimpleNamespace

import pytest

from database import create_session_factory
from models import EmailLog, FormSubmission, Logo, MailFooter, PlatformMailTemplate, SystemMailSettings
from services.mail_layout_preview_service import EXAMPLE_URL, isolate_preview
from services.mail_layout_spec import (
    CHOICES, COLORS, DEFAULT_LAYOUT, NUMBERS, OPTIONAL_COLORS, PALETTES, layout_revision, normalize_layout,
    palette_colors, parse_layout_form,
)
from services.mail_template_service import render_platform_mail_html
from services.system_mail_registry import SYSTEM_MAIL_TYPES
from tests.test_admin_panel import admin_app, admin_client, admin_csrf, create_user, login  # noqa: F401

URL = "/admin/mail-settings/layout"
PREVIEW = f"{URL}/preview"
JSON = {"Accept": "application/json"}
SMTP = {"host": "smtp.example.test", "mail_from": "biuro@example.test"}
PNG = b"\x89PNG\r\n\x1a\n"


def session(app):
    return create_session_factory(app.config["DATABASE_URL"])()


@pytest.fixture()
def editor(admin_app, admin_client, tmp_path, monkeypatch):  # noqa: F811
    def no_network(*_args, **_kwargs):
        raise AssertionError("Edytor układu nie może wysyłać wiadomości.")

    monkeypatch.setattr(smtplib, "SMTP", no_network)
    monkeypatch.setattr(smtplib, "SMTP_SSL", no_network)
    monkeypatch.setattr("services.email_service.open_smtp", no_network)
    create_user(admin_app)
    with session(admin_app) as db:
        logos = []
        for name, active in (("Aktywne", True), ("Wyłączone", False)):
            path = tmp_path / f"{name}.png"
            path.write_bytes(PNG)
            logo = Logo(name=name, filename=path.name, storage_path=str(path), mime_type="image/png", active=active)
            db.add(logo)
            logos.append(logo)
        db.add(SystemMailSettings(smtp_config=SMTP, smtp_password_encrypted="zaszyfrowane", layout_config={
            "platform_name": "Platforma", "body_background": "#abcdef", "footer_html": "<p>Stara stopka</p>",
            "nieznane_pole": "zostaje"}))
        db.commit()
        logo_ids = [logo.id for logo in logos]
    login(admin_client)
    token = admin_csrf(admin_client)

    def post(url=URL, headers=JSON, **values):
        data = {"csrf_token": token}
        data.update({key if key in {"csrf_token", "mail_type", "base_revision", "overwrite"} else f"layout_{key}": value
                     for key, value in values.items()})
        return admin_client.post(url, data=data, headers=headers)

    def stored():
        with session(admin_app) as db:
            row = db.query(SystemMailSettings).one()
            return SimpleNamespace(layout=row.layout_config, smtp=row.smtp_config, password=row.smtp_password_encrypted)

    return SimpleNamespace(app=admin_app, client=admin_client, post=post, stored=stored, logo=logo_ids[0], disabled_logo=logo_ids[1], token=token)


def message(**layout):
    template = SimpleNamespace(
        name="Wiadomość", content_title="Tytuł", html_body='<p>Treść <a href="https://a.test/?x=1&amp;y=2">link</a></p>',
        instruction_html="<p>Instrukcja</p>", footer_note="<p>Nota</p>")
    context = {"submission_id": "1", "form_name": "F", "submitted_at": "dziś", "mail_documents": ["a.pdf"],
               "mail_action_text": "Zrób", "mail_action_url": "https://b.test/akcja?t=1&u=2", "mail_action_link_label": "Dalej"}
    return render_platform_mail_html(template, context, footer_html="<p>Stopka</p>", layout=layout or None)


# ---------- Kontrakt i renderer ----------

def test_defaults_keep_the_previous_look():
    html = message()
    # Wartości sprzed rozszerzenia, zapisane na stałe w dawnym rendererze.
    for fragment in (
        "max-width:600px;border-collapse:collapse;background:#ffffff;", "font-size:30px;font-weight:700;line-height:1.3;",
        "padding:24px 0;", "padding:24px;color:#1d2e5b;font-size:16px;line-height:1.4;", "padding:16px 20px;", "line-height:1.5;",
        "border:1px solid #e3dbcd;border-radius:20px;", '<a href="https://b.test/akcja?t=1&amp;u=2">Dalej</a>',
    ):
        assert fragment in html
    for added in ("<!--[if mso]>", "platform-button", "platform-footer-separator", "border-collapse:separate"):
        assert added not in html


def test_old_configuration_and_explicit_defaults_render_the_same():
    old = {"platform_name": "P", "primary_color": "#123456", "accent_color": "#ffcc00", "card_background": "#fffff0"}
    assert message(**old) == message(**normalize_layout(old))


def test_renderer_applies_every_new_property():
    html = message(
        heading_color="#111111", content_text_color="#222222", link_color="#0000c8", details_background="#333333", details_text_color="#eeeeee",
        border_soft="#444444", font_family_id="georgia", title_size_px=36, text_size_px=18, section_heading_size_px=24, line_height_percent=160,
        container_width_px=640, outer_margin_px=32, card_top_padding_px=20, content_padding_px=30, block_padding_px=28, section_gap_px=22,
        card_radius_px=12, card_border_px=2, block_radius_px=8, action_style="button", button_background="#555555", button_text_color="#fafafa",
        button_radius_px=10, button_padding_y_px=14, button_padding_x_px=30, button_alignment="center", footer_separator="line")
    for fragment in (
        "color:#111111;font-size:36px", "color:#222222;font-size:18px;line-height:1.6", "background:#333333;border-radius:8px", "color:#eeeeee",
        "font-family:Georgia, 'Times New Roman', serif", "font-size:24px;color:#111111", "max-width:640px", '<!--[if mso]><table role="presentation" align="center" width="640"',
        "padding:32px 0;", 'height="20"', "padding:0 30px 22px;", "border-radius:12px;border:2px solid #444444", 'align="center" cellpadding="0" cellspacing="0" class="platform-button"',
        'bgcolor="#555555"', "mso-padding-alt:14px 30px", "border-radius:10px;color:#fafafa", "border-top:1px solid #444444",
        '<a href="https://a.test/?x=1&amp;y=2" style="color:#0000c8">',
    ):
        assert fragment in html, fragment
    # Adres i etykieta odnośnika nie zmieniają się razem z wyglądem.
    assert html.count("https://b.test/akcja?t=1&amp;u=2") == 1 and ">Dalej</a>" in html
    for forbidden in ("<script", "display:flex", "display:grid", "@import", "@font-face", "<link"):
        assert forbidden not in html


def test_wide_logo_keeps_proportions_on_small_screens():
    html = message(logo_url="cid:logo", logo_position="header", logo_height_px=80)
    assert 'height="80"' in html and "object-fit:contain" in html
    assert ".platform-logo img { height:auto !important; max-height:80px !important; }" in html


@pytest.mark.parametrize("value", ["red", "#12345", "#1234567", "#fff;position:fixed", "url(https://x.test)", "\"><script>", None, 5, ["#ffffff"]])
def test_damaged_stored_values_never_reach_the_message(value):
    layout = normalize_layout({key: value for key in (*COLORS, *OPTIONAL_COLORS, *NUMBERS, *CHOICES)} | {"logo_height_px": "x"})
    assert {key: layout[key] for key in COLORS} == COLORS
    assert all(layout[key] == "" for key in OPTIONAL_COLORS)
    assert all(layout[key] == CHOICES[key][0] for key in CHOICES)
    html = message(**{key: value for key in (*OPTIONAL_COLORS, "border_soft", "details_text_color", "button_text_color", *CHOICES)})
    assert "position:fixed" not in html and "<script" not in html and "url(" not in html


def test_form_parser_reports_wrong_values_and_ignores_missing_ones():
    values, errors = parse_layout_form({
        "layout_primary_color": "#ABCDEF", "layout_link_color": "", "layout_accent_color": "", "layout_text_size_px": "99", "layout_title_size_px": "28.5",
        "layout_logo_position": "W nagłówku", "layout_logo_id": "7", "layout_platform_name": "x" * 256, "layout_footer_html": "<p>nie</p>"}, logo_ids=[3])
    assert values == {"primary_color": "#abcdef", "link_color": ""}
    assert set(errors) == {"accent_color", "text_size_px", "title_size_px", "logo_position", "logo_id", "platform_name"}


def luminance(color):
    parts = [int(color[index:index + 2], 16) / 255 for index in (1, 3, 5)]
    red, green, blue = (part / 12.92 if part <= 0.04045 else ((part + 0.055) / 1.055) ** 2.4 for part in parts)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


@pytest.mark.parametrize("palette", PALETTES, ids=lambda item: item["id"])
def test_palettes_are_readable_and_complete(palette):
    colors = palette_colors(palette)
    assert set(colors) == set(COLORS) | set(OPTIONAL_COLORS)
    primary, card, panel = colors["primary_color"], colors["card_background"], colors["light_panel_background"]
    details, link = colors["details_background"] or primary, colors["link_color"] or "#0000ee"
    pairs = [(colors["heading_color"] or primary, card), (colors["content_text_color"] or primary, panel), (colors["content_text_color"] or "#1d2e5b", card),
             (link, card), (link, panel), (colors["details_text_color"], details), (colors["accent_color"], details), (colors["button_text_color"], primary)]
    for text, background in pairs:
        light, dark = sorted((luminance(text), luminance(background)), reverse=True)
        assert (light + 0.05) / (dark + 0.05) >= 4.5, (text, background)


def test_preview_isolation_limits_images_and_links():
    html = isolate_preview('<html><head></head><body><img src="https://app.test/base/logo"><a target="_self" href="https://a.test">x</a></body></html>', image_source="https://app.test/base/assets/logos/0/logo")
    assert "img-src http://app.test https://app.test;" in html and '<img src="/base/logo">' in html and "default-src 'none'" in html
    assert '<base target="_blank">' in html and "_self" not in html


# ---------- Edytor ----------

def test_editor_page_loads_saved_configuration(editor):
    html = editor.client.get(URL).get_data(as_text=True)
    assert 'name="layout_body_background" value="#abcdef"' in html
    assert f'name="layout_logo_id" value="{editor.logo}"' in html
    assert f'name="layout_logo_id" value="{editor.disabled_logo}"' not in html
    assert "zaszyfrowane" not in html and "smtp.example.test" not in html
    assert re.search(r"<iframe[^>]*data-frame", html) and not re.search(r"sandbox=", html)


def test_preview_uses_unsaved_values_and_changes_nothing(editor):
    before = editor.stored()
    response = editor.post(PREVIEW, platform_name="Nowa <nazwa>", primary_color="#0b3d2e", logo_id=str(editor.logo), logo_position="header")
    payload = response.get_json()
    assert response.status_code == 200 and payload["ok"]
    assert "Nowa &lt;nazwa&gt;" in payload["html"] and "#0b3d2e" in payload["html"]
    assert f"/assets/logos/{editor.logo}/" in payload["html"]
    assert "#abcdef" in payload["html"], "niewysłane pola zachowują zapisaną wartość"
    assert response.headers["Cache-Control"] == "no-store"
    after = editor.stored()
    assert vars(after) == vars(before)
    with session(editor.app) as db:
        assert db.query(EmailLog).count() == 0 and db.query(FormSubmission).count() == 0 and db.query(PlatformMailTemplate).count() == 0


@pytest.mark.parametrize("mail_type", [item.id for item in SYSTEM_MAIL_TYPES])
def test_every_registered_message_can_be_previewed(editor, mail_type):
    payload = editor.post(PREVIEW, mail_type=mail_type, action_style="button").get_json()
    assert payload["ok"] and payload["subject"] and "platform-mail-card" in payload["html"]
    hrefs = set(re.findall(r'href="([^"]*)"', payload["html"]))
    assert hrefs <= {EXAMPLE_URL}


def test_preview_shows_global_footer_like_real_mail(editor):
    assert "Stara stopka" in editor.post(PREVIEW).get_json()["html"]
    with session(editor.app) as db:
        db.add(MailFooter(form_id=None, name="Ogólna", html_body="<p>Stopka ogólna ABC</p>", is_default=True, is_active=True))
        db.commit()
    html = editor.post(PREVIEW).get_json()["html"]
    assert "Stopka ogólna ABC" in html and "Stara stopka" not in html
    assert "Stopka ogólna ABC" in editor.client.get(URL).get_data(as_text=True)


def test_preview_and_dispatched_message_are_the_same(editor):
    from services.system_mail_registry import load_default_template
    from services.mail_layout_preview_service import sample_mail_context

    with session(editor.app) as db:
        db.add(MailFooter(form_id=None, name="Ogólna", html_body="<p>Stopka ogólna</p>", is_default=True, is_active=True))
        db.commit()
    saved = editor.post(primary_color="#14532d", title_size_px="34", container_width_px="640", footer_separator="line", logo_id=str(editor.logo), logo_position="header")
    assert saved.status_code == 200
    preview = editor.post(PREVIEW).get_json()["html"]
    services = editor.app.extensions["services"]
    template = load_default_template("submission_received")
    with editor.app.app_context(), session(editor.app) as db:
        sent, _text, _footer, images = services.mail_dispatch_service._render_submission_message(
            db, form=None, submission=None, template=template, context=sample_mail_context("submission_received", template), event_type="submission_received")
    assert len(images) == 1
    same = lambda html: re.sub(r'src="[^"]*"', 'src=""', html)  # noqa: E731
    preview = re.sub(r'\n<meta http-equiv="Content-Security-Policy"[^>]*>\n<base target="_blank">', "", preview)
    assert same(preview) == same(sent)


def test_save_keeps_smtp_footer_and_unknown_properties(editor):
    before = editor.stored()
    response = editor.post(accent_color="#FFCC00", text_size_px="18", footer_html="<p>Podmiana</p>")
    assert response.status_code == 200
    after = editor.stored()
    assert after.layout == {**before.layout, "accent_color": "#ffcc00", "text_size_px": 18}
    assert (after.smtp, after.password) == (before.smtp, before.password)
    assert response.get_json()["revision"] == layout_revision(after.layout)


def test_plain_form_post_still_saves(editor):
    response = editor.post(headers={}, platform_name="Bez skryptu")
    assert response.status_code == 302 and editor.stored().layout["platform_name"] == "Bez skryptu"
    assert editor.post(headers={}, primary_color="niebieski").status_code == 302
    assert "primary_color" not in editor.stored().layout


@pytest.mark.parametrize(("field", "value"), [
    ("primary_color", "red"), ("primary_color", ""), ("link_color", "#fff;background:url(x)"), ("logo_height_px", "201"), ("logo_height_px", "15"),
    ("text_size_px", "-1"), ("font_family_id", "Comic Sans"), ("logo_position", "footer"), ("action_style", "<b>"), ("logo_id", "999"), ("logo_id", "x"),
])
def test_invalid_values_are_refused_by_preview_and_save(editor, field, value):
    before = editor.stored().layout
    for url in (PREVIEW, URL):
        response = editor.post(url, **{field: value})
        assert response.status_code == 422 and list(response.get_json()["errors"]) == [field]
    assert editor.stored().layout == before


def test_disabled_logo_cannot_be_chosen_but_a_stored_one_does_not_block_saving(editor):
    assert editor.post(logo_id=str(editor.disabled_logo)).status_code == 422
    with session(editor.app) as db:
        row = db.query(SystemMailSettings).one()
        row.layout_config = {**row.layout_config, "logo_id": editor.disabled_logo, "logo_position": "header"}
        db.commit()
    assert "Logo niedostępne" in editor.client.get(URL).get_data(as_text=True)
    assert "<img" not in editor.post(PREVIEW, logo_id=str(editor.disabled_logo)).get_json()["html"]
    assert editor.post(logo_id=str(editor.disabled_logo), accent_color="#ffcc00").status_code == 200


def test_hiding_logo_keeps_its_preferences(editor):
    editor.post(logo_id=str(editor.logo), logo_position="header", logo_alignment="right", logo_height_px="90")
    editor.post(logo_position="none")
    layout = editor.stored().layout
    assert (layout["logo_id"], layout["logo_alignment"], layout["logo_height_px"], layout["logo_position"]) == (editor.logo, "right", 90, "none")


def test_concurrent_save_is_detected(editor):
    revision = layout_revision(editor.stored().layout)
    assert editor.post(base_revision=revision, accent_color="#ffcc00").status_code == 200
    conflict = editor.post(base_revision=revision, accent_color="#00ffcc")
    assert conflict.status_code == 409 and conflict.get_json()["conflict"]
    assert editor.stored().layout["accent_color"] == "#ffcc00"
    assert editor.post(base_revision=revision, overwrite="1", accent_color="#00ffcc").status_code == 200
    assert editor.stored().layout["accent_color"] == "#00ffcc"


def test_saving_smtp_settings_does_not_reset_the_layout(editor):
    editor.post(body_background="#e8eef5", card_background="#fffffe", light_panel_background="#f1f5fa", title_size_px="34", link_color="#0b57a4")
    before = editor.stored().layout
    response = editor.client.post("/admin/mail-settings", data={
        "csrf_token": editor.token, "system_smtp_host": "smtp.inny.test", "system_smtp_mail_from": "a@example.test", "template_subject": "T", "template_html_body": "<p>T</p>",
        "layout_platform_name": "Z formularza SMTP", "layout_primary_color": "#123456", "layout_accent_color": "#abcdef", "layout_logo_id": "",
        "layout_logo_position": "none", "layout_logo_alignment": "center", "layout_logo_height_px": "64", "layout_footer_html": "<p>Stara stopka</p>"})
    assert response.status_code == 302
    after = editor.stored().layout
    assert after["platform_name"] == "Z formularza SMTP"
    for key in ("body_background", "card_background", "light_panel_background", "title_size_px", "link_color", "nieznane_pole"):
        assert after[key] == before[key]


def test_access_requires_permission_and_csrf(editor):
    for url in (URL, PREVIEW):
        assert editor.client.post(url, data={"layout_primary_color": "#000000"}).status_code == 400
        assert editor.post(url, csrf_token="zly").status_code == 400
    editor.client.post("/admin/logout", data={"csrf_token": editor.token})
    assert editor.client.get(URL).status_code == 302
    create_user(editor.app, email="regular@example.com", role="admin")
    login(editor.client, email="regular@example.com")
    token = admin_csrf(editor.client)
    assert editor.client.get(URL).status_code == 403
    for url in (URL, PREVIEW):
        assert editor.post(url, csrf_token=token).status_code == 403


def test_unknown_message_type_is_refused(editor):
    assert editor.post(PREVIEW, mail_type="../../etc").status_code == 422


def test_broken_template_is_reported_without_server_error(editor):
    with session(editor.app) as db:
        db.add(PlatformMailTemplate(template_type="submission_received", name="N", subject="T", html_body="<p>{{ zle", text_body="T", is_active=True))
        db.commit()
    response = editor.post(PREVIEW)
    assert response.status_code == 422 and "szablonu" in response.get_json()["error"]
    assert editor.client.get(URL).status_code == 200
