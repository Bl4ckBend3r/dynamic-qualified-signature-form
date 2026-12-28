from pathlib import Path
import logging
import runpy

import pytest
from flask import Flask


def test_invalid_smtp_port_uses_default(monkeypatch):
    monkeypatch.setenv("SMTP_PORT", "invalid")
    config_class = runpy.run_path("config.py")["Config"]
    assert config_class.SMTP_PORT == 587


def test_create_app_uses_nextcloud_when_local_failover_flag_set(form_definition, tmp_path, monkeypatch, caplog):
    import app as app_module
    import services.container as container_module
    from config import Config
    from testing_support import InMemoryStorage

    nextcloud_storage = InMemoryStorage(form_definition)
    monkeypatch.setattr(container_module, "create_nextcloud_storage_from_env", lambda: nextcloud_storage)

    class FailoverConfig(Config):
        TESTING = True
        DATABASE_URL = ""
        TEMP_DIR = tmp_path
        STORAGE_FAILOVER_ENABLED = True

    created = app_module.create_app(config_object=FailoverConfig)

    assert created.extensions["services"].storage is nextcloud_storage
    assert "STORAGE_FAILOVER_ENABLED is ignored" in caplog.text


def test_app_py_does_not_replace_module_with_sys_modules():
    source = Path("app.py").read_text(encoding="utf-8")

    assert "sys.modules" not in source


def test_create_app_returns_flask_app(app):
    assert isinstance(app, Flask)
    assert "services" in app.extensions


def test_blueprints_are_registered(app):
    assert {"public_forms", "documents", "api"}.issubset(set(app.blueprints))


def test_public_api_endpoint_urls_are_registered(app):
    with app.test_request_context():
        assert (
            app.url_for("api.api_acceptance_status", submission_id="abc")
            == "/api/submissions/abc/acceptance-status"
        )
        assert (
            app.url_for("api.api_workflow_status", submission_id="abc")
            == "/api/submissions/abc/workflow-status"
        )


def test_create_app_rejects_default_secret_key_in_production(monkeypatch, form_definition):
    import app as app_module
    from testing_support import InMemoryStorage
    from config import Config

    class ProductionConfig(Config):
        ENV = "production"
        TESTING = True
        SECRET_KEY = "change-me-in-production"
        SESSION_COOKIE_SECURE = True
        AUTO_DB_MIGRATE = False
        AUTO_CREATE_DB_SCHEMA = False
        ALLOW_UNSCANNED_UPLOADS = False

    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        app_module.create_app(config_object=ProductionConfig, storage_override=InMemoryStorage(form_definition))


def test_create_app_rejects_insecure_session_cookie_in_production(form_definition):
    import app as app_module
    from testing_support import InMemoryStorage
    from config import Config

    class ProductionConfig(Config):
        ENV = "production"
        TESTING = True
        SECRET_KEY = "production-test-secret-key"
        SESSION_COOKIE_SECURE = False
        AUTO_DB_MIGRATE = False
        AUTO_CREATE_DB_SCHEMA = False
        ALLOW_UNSCANNED_UPLOADS = False

    with pytest.raises(RuntimeError, match="SESSION_COOKIE_SECURE"):
        app_module.create_app(config_object=ProductionConfig, storage_override=InMemoryStorage(form_definition))


def test_create_app_requires_database_in_production(form_definition):
    import app as app_module
    from testing_support import InMemoryStorage
    from config import Config

    class ProductionConfig(Config):
        ENV = "production"
        TRUSTED_HOSTS = ["forms.example.com"]
        TESTING = True
        SECRET_KEY = "production-test-secret-key"
        SESSION_COOKIE_SECURE = True
        DATABASE_URL = ""
        AUTO_DB_MIGRATE = False
        AUTO_CREATE_DB_SCHEMA = False
        ALLOW_UNSCANNED_UPLOADS = False

    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        app_module.create_app(config_object=ProductionConfig, storage_override=InMemoryStorage(form_definition))


def test_strict_flags_are_disabled_by_default():
    from config import Config

    assert Config.STRICT_DOCUMENT_METADATA_READ is False
    assert Config.STRICT_WORKFLOW_HISTORY_READ is False
    assert Config.STRICT_DECISION_AUDIT_READ is False
    assert Config.REQUIRE_STRICT_READINESS_CHECK is False


def test_create_app_logs_active_strict_flags_independently(monkeypatch, tmp_path, form_definition, caplog):
    import app as app_module
    from testing_support import InMemoryStorage

    monkeypatch.setenv("FLASK_ENV", "testing")
    monkeypatch.setenv("TESTING", "1")
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("TEMP_DIR", str(tmp_path / "strict-test"))
    monkeypatch.setenv("NEXTCLOUD_BASE_URL", "https://nextcloud.test")
    monkeypatch.setenv("NEXTCLOUD_USERNAME", "tester")
    monkeypatch.setenv("NEXTCLOUD_APP_PASSWORD", "secret")
    monkeypatch.setenv("STRICT_WORKFLOW_HISTORY_READ", "true")
    monkeypatch.delenv("STRICT_DOCUMENT_METADATA_READ", raising=False)
    monkeypatch.delenv("STRICT_DECISION_AUDIT_READ", raising=False)

    with caplog.at_level(logging.WARNING):
        created = app_module.create_app(storage_override=InMemoryStorage(form_definition))

    assert created.config["STRICT_WORKFLOW_HISTORY_READ"] is True
    assert created.config["STRICT_DOCUMENT_METADATA_READ"] is False
    assert "strict_mode_enabled" in caplog.text
    assert "STRICT_WORKFLOW_HISTORY_READ" in caplog.text
    assert "STRICT_DOCUMENT_METADATA_READ" not in caplog.text


def test_require_strict_readiness_check_logs_external_gate(monkeypatch, tmp_path, form_definition, caplog):
    import app as app_module
    from testing_support import InMemoryStorage

    monkeypatch.setenv("FLASK_ENV", "testing")
    monkeypatch.setenv("TESTING", "1")
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("TEMP_DIR", str(tmp_path / "strict-readiness-test"))
    monkeypatch.setenv("NEXTCLOUD_BASE_URL", "https://nextcloud.test")
    monkeypatch.setenv("NEXTCLOUD_USERNAME", "tester")
    monkeypatch.setenv("NEXTCLOUD_APP_PASSWORD", "secret")
    monkeypatch.setenv("STRICT_DECISION_AUDIT_READ", "true")
    monkeypatch.setenv("REQUIRE_STRICT_READINESS_CHECK", "true")

    with caplog.at_level(logging.WARNING):
        app_module.create_app(storage_override=InMemoryStorage(form_definition))

    assert "strict_mode_enabled" in caplog.text
    assert "strict_readiness_blocker" in caplog.text
    assert "external_readiness_required" in caplog.text
