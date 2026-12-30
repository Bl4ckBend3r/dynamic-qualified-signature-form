import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from database import create_session_factory
from models import Form, SiteSetting
from services.site_appearance_service import BOLD_PRESETS, DEFAULT_LOOK, LINE_PRESETS, bold_style, contrast, get_look, line_style, save_look
from test_admin_panel import admin_app, admin_client  # noqa: F401
from test_site_footer import create_user, login

URL = "/admin/site/appearance"


def add_forms(app, count):
    with create_session_factory(app.config["DATABASE_URL"])() as db:
        db.add_all([
            Form(slug=f"sprawa-{number}", name=f"Sprawa {number}", title=f"Sprawa {number}",
                 description="<p>Opis <b>sprawy</b></p>", definition_json={"title": f"Sprawa {number}", "fields": []},
                 is_active=True, is_public=True, is_listed=True)
            for number in range(count)
        ])
        db.commit()


def stored_look(app):
    with create_session_factory(app.config["DATABASE_URL"])() as db:
        return get_look(db)


def choose(client, value, **settings):
    html = client.get(URL).get_data(as_text=True)
    token = html.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]
    return client.post(URL, data={"appearance": value, "csrf_token": token, **settings})


def test_classic_look_is_the_default(admin_app, admin_client):  # noqa: F811
    add_forms(admin_app, 1)
    html = admin_client.get("/").get_data(as_text=True)
    assert "forms-showcase" in html and "form-tile" in html
    assert "colorful" not in html
    assert admin_client.get("/formularze").headers["Location"] == "/"


def test_admin_switches_the_look_and_back(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    login(admin_client)
    add_forms(admin_app, 4)
    assert choose(admin_client, "colorful").status_code == 302

    start = admin_client.get("/").get_data(as_text=True)
    assert "css/public_colorful.css" in start and "forms-showcase" not in start
    assert start.count('href="/form/') == 3
    assert "<p>Opis sprawy</p>" in start
    listing = admin_client.get("/formularze").get_data(as_text=True)
    assert listing.count('href="/form/') == 4
    form = admin_client.get("/form/sprawa-1").get_data(as_text=True)
    assert "<h1>Sprawa 1</h1>" in form and "colorful-drawing" in form
    for path in ("/sprawdz-status", "/kontakt"):
        page = admin_client.get(path).get_data(as_text=True)
        assert page.count("<h1>") == 1 and "public_colorful.css" in page

    assert choose(admin_client, "classic").status_code == 302
    assert "colorful" not in admin_client.get("/").get_data(as_text=True)


def test_colorful_start_page_without_forms_explains_itself(admin_app, admin_client):  # noqa: F811
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        save_look(db, {"appearance": "colorful"})
        db.commit()
    assert "Obecnie nie prowadzimy naborów" in admin_client.get("/").get_data(as_text=True)


def test_admin_picks_colors_of_the_bold_look(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    login(admin_client)
    add_forms(admin_app, 2)
    assert choose(admin_client, "bold", main_color="#0B6B45", button_color="#112233").status_code == 302
    for path in ("/", "/formularze", "/form/sprawa-1", "/sprawdz-status", "/kontakt"):
        page = admin_client.get(path).get_data(as_text=True)
        assert "css/public_bold.css" in page and "--light-top: #0b6b45" in page and page.count("<h1>") == 1
    for bad in ("red", "#fff", "#0b6b45;x:y", "#0b6b45\"><script>"):
        assert choose(admin_client, "classic", main_color=bad, button_color="#112233").status_code == 400
    assert stored_look(admin_app) == DEFAULT_LOOK | {"appearance": "bold", "main_color": "#0b6b45", "button_color": "#112233"}
    assert choose(admin_client, "classic").status_code == 302
    assert "--light-top" not in admin_client.get("/").get_data(as_text=True)


def test_any_color_choice_keeps_text_readable():
    levels = ("00", "55", "80", "aa", "ff")
    palette = [f"#{r}{g}{b}" for r in levels for g in levels for b in levels]
    for main, button in [*zip(palette, reversed(palette)), *zip(palette, palette)]:
        style = dict(part.split(": ") for part in bold_style(main, button).split("; "))
        for theme, page, page_text, visible in (("light", "#ffffff", "#17181a", 1.3), ("dark", "#161415", "#f0f6fc", 3)):
            color = {name: style[f"--{theme}-{name}"] for name in
                     ("top", "top-text", "top-inverse", "soft", "button", "button-text", "button-hover")}
            pairs = [("top", "top-text"), ("top-inverse", "top-text"), ("button", "button-text"), ("button-hover", "button-text")]
            assert all(contrast(color[a], color[b]) >= 4.5 for a, b in pairs), (main, button, theme, color)
            assert contrast(color["soft"], page_text) >= 4.5 and contrast(color["button"], page) >= visible


def test_any_line_color_keeps_text_and_line_visible():
    levels = ("00", "55", "80", "aa", "ff")
    for color in (f"#{r}{g}{b}" for r in levels for g in levels for b in levels):
        style = dict(part.split(": ") for part in line_style(color).split("; "))
        for theme in ("light", "dark"):
            page, soft, ink, muted, line, on_line, hover = (
                style[f"--{theme}-{name}"] for name in ("page", "soft", "ink", "muted", "line", "on-line", "line-hover"))
            assert all(contrast(text, back) >= 4.5 for text, back in (
                (ink, page), (ink, soft), (muted, page), (muted, soft), (on_line, line), (on_line, hover))), (color, theme, style)
            assert contrast(line, page) >= 3


@pytest.mark.parametrize("look, marks", [
    ("line", ("css/public_line.css", "--light-line: #e0246f", 'class="line-stops', "<h2>Sprawa 1</h2>")),
    ("folders", ("css/public_folders.css", 'data-palette="cool"', 'class="folders"', "<h2>Sprawa 1</h2>")),
    ("capsules", ("css/public_capsules.css", 'data-palette="cool"', 'class="capsules"', "<h2>Sprawa 1</h2>")),
    ("glow", ("css/public_glow.css", 'data-palette="cool"', 'class="glow-cards"', "<h2>Sprawa 1</h2>")),
])
def test_looks_with_their_own_start_page(admin_app, admin_client, look, marks):  # noqa: F811
    create_user(admin_app)
    login(admin_client)
    assert choose(admin_client, look, line_color="#E0246F", palette="cool").status_code == 302
    assert "Obecnie nie prowadzimy naborów" in admin_client.get("/").get_data(as_text=True)
    add_forms(admin_app, 7)
    start = admin_client.get("/").get_data(as_text=True)
    assert all(mark in start for mark in marks) and "public_bold" not in start
    assert start.count('href="/form/') == 5 and "Wszystkie formularze" in start and 'name="submission_id"' in start
    assert admin_client.get("/formularze").get_data(as_text=True).count('href="/form/') == 7
    for path in ("/", "/formularze", "/form/sprawa-1", "/sprawdz-status", "/kontakt"):
        page = admin_client.get(path).get_data(as_text=True)
        assert marks[0] in page and page.count("<h1>") == 1
        assert ("form_progress.js" in page) == (look in ("capsules", "glow") and path.startswith("/form/"))
    assert choose(admin_client, look, line_color="blue").status_code == 400


def test_unknown_look_is_refused_and_not_stored(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    login(admin_client)
    assert choose(admin_client, "../x").status_code == 400
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        assert db.query(SiteSetting).count() == 0
        db.add(SiteSetting(key="public_appearance", value="usunięty"))
        db.commit()
    assert stored_look(admin_app) == DEFAULT_LOOK


@pytest.mark.parametrize("role", [None, "form_manager"])
def test_only_site_managers_can_change_the_look(admin_app, admin_client, role):  # noqa: F811
    if role:
        create_user(admin_app, role=role)
        login(admin_client)
    assert admin_client.get(URL).status_code in (302, 403)
    admin_client.post(URL, data={"appearance": "colorful"})
    assert stored_look(admin_app) == DEFAULT_LOOK
    # An unsaved look in the address works only for a site manager.
    assert "colorful" not in admin_client.get("/?podglad_wygladu=1&appearance=colorful").get_data(as_text=True)


def test_details_of_the_look_reach_the_page(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    login(admin_client)
    add_forms(admin_app, 1)
    details = {"palette": "cool", "font": "serif", "corners": "square", "drawings": "hide", "default_theme": "dark",
               "home_title": "  Załatw <b>sprawę</b> ", "home_text": "Szybko i prosto"}
    assert choose(admin_client, "colorful", **details).status_code == 302
    page = admin_client.get("/").get_data(as_text=True)
    for part in ('data-palette="cool"', 'data-font="serif"', 'data-corners="square"', 'data-default-theme="dark"',
                 "<h1>Załatw &lt;b&gt;sprawę&lt;/b&gt;</h1>", "<p>Szybko i prosto</p>"):
        assert part in page
    main = page.split("<main", 1)[1].split("</main>", 1)[0]
    assert "<svg" not in main and "colorful-drawing" not in admin_client.get("/form/sprawa-0").get_data(as_text=True)
    for wrong in ({"font": "x"}, {"home_title": "x" * 81}, {"home_text": "x" * 201}):
        assert choose(admin_client, "bold", **wrong).status_code == 400
    assert stored_look(admin_app)["appearance"] == "colorful"

    assert choose(admin_client, "classic").status_code == 302
    page = admin_client.get("/").get_data(as_text=True)
    assert "<h2>Załatw &lt;b&gt;sprawę&lt;/b&gt;</h2>" in page and 'data-default-theme="dark"' in page


def test_preview_shows_unsaved_look_only_in_that_response(admin_app, admin_client):  # noqa: F811
    create_user(admin_app)
    login(admin_client)
    add_forms(admin_app, 1)
    query = "?podglad_wygladu=1&motyw=dark&appearance=bold&main_color=%230b6b45&button_color=zly&home_title=Nowe"
    for path in ("/", "/form/sprawa-0", "/sprawdz-status", "/kontakt"):
        page = admin_client.get(path + query).get_data(as_text=True)
        assert "--light-top: #0b6b45" in page and 'data-preview-theme="dark"' in page
        assert "public_bold" not in admin_client.get(path).get_data(as_text=True)
    assert "<h1>Nowe</h1>" in admin_client.get("/" + query).get_data(as_text=True)
    assert stored_look(admin_app) == DEFAULT_LOOK
    editor = admin_client.get(URL).get_data(as_text=True)
    assert "/form/sprawa-0" in editor and all(name in editor for name in [*BOLD_PRESETS, *LINE_PRESETS])


def test_public_pages_open_before_the_migration(admin_app, admin_client):  # noqa: F811
    with create_session_factory(admin_app.config["DATABASE_URL"])() as db:
        db.execute(sa.text("DROP TABLE site_settings"))
        db.commit()
    response = admin_client.get("/")
    assert response.status_code == 200 and "colorful" not in response.get_data(as_text=True)


def test_migration_is_repeatable(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "site_settings", Path("migrations/versions/20261228_0060_site_settings.py"))
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.upgrade()
            assert {column["name"] for column in sa.inspect(connection).get_columns("site_settings")} == {"key", "value"}
            migration.downgrade()
            migration.downgrade()
        assert "site_settings" not in sa.inspect(connection).get_table_names()
    engine.dispose()
