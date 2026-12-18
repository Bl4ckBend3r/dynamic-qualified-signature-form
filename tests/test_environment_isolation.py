"""Regresja: testy nie mogą widzieć konfiguracji produkcyjnej z procesu ani z pliku .env.

conftest.py wyłącza python-dotenv i usuwa z os.environ zmienne baz danych, poczty, Nextcloud i sekrety,
zanim zostanie zaimportowany kod aplikacji (config.py i app.py wywołują load_dotenv() przy imporcie).
"""
import os

SENSITIVE_PREFIXES = ("SMTP_", "NEXTCLOUD_", "MAIL_", "SIGNATURE_API_", "REDIS_")
SENSITIVE_NAMES = ("DATABASE_URL", "SECRET_KEY", "METRICS_TOKEN", "FORM_NOTIFICATION_EMAILS")


def test_dotenv_loading_is_disabled_for_tests():
    assert os.environ.get("PYTHON_DOTENV_DISABLED") == "1"


def test_no_production_connection_settings_or_secrets_in_test_environment():
    leaked = sorted(
        name
        for name in os.environ
        if name in SENSITIVE_NAMES
        or name.startswith(SENSITIVE_PREFIXES)
        or any(marker in name for marker in ("PASSWORD", "SECRET", "TOKEN", "API_KEY"))
    )
    assert leaked == []


def test_importing_config_does_not_reload_dotenv_values():
    import config  # noqa: F401 - import wywołuje load_dotenv()

    assert "DATABASE_URL" not in os.environ
    assert not any(name.startswith(("SMTP_", "NEXTCLOUD_")) for name in os.environ)
