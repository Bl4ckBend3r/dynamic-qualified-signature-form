import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(override=False)

def _env_bool(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "tak", "on"}


def _env_list(name: str) -> list[str]:
    value = os.getenv(name, "")
    return [item.strip() for item in value.replace(";", ",").split(",") if item.strip()]


def _env_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return min(maximum, max(minimum, value))


def normalize_app_base_path(value: str | None) -> str:
    value = (value or "").strip()
    if not value or value == "/":
        return ""
    return "/" + value.strip("/")


class Config:
    APP_NAME = "Wnioski Lubuskie"
    SERVICE_NAME = os.getenv("SERVICE_NAME", "dynamic-qualified-signature-form").strip() or "dynamic-qualified-signature-form"
    LOG_FORMAT = os.getenv("LOG_FORMAT", "text").strip().lower() or "text"
    LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"
    METRICS_ENABLED = _env_bool("METRICS_ENABLED", "true")
    CSP_REPORT_ONLY = _env_bool("CSP_REPORT_ONLY")
    METRICS_TOKEN = os.getenv("METRICS_TOKEN", "")
    ENV = os.getenv("FLASK_ENV", "development")
    DEBUG = os.getenv("FLASK_DEBUG", "true").lower() == "true"
    SECRET_KEY = os.getenv("SECRET_KEY", "change-me-in-production")
    DOCUMENT_SOURCE_MATCH_REQUIRED = _env_bool(
        "DOCUMENT_SOURCE_MATCH_REQUIRED",
        "true",
    )
    APP_BASE_PATH = normalize_app_base_path(
        os.getenv("APP_BASE_PATH")
        or os.getenv("APPLICATION_ROOT")
        or os.getenv("SCRIPT_NAME")
        or ""
    )
    APPLICATION_ROOT = APP_BASE_PATH or "/"
    PROXY_FIX = _env_bool("PROXY_FIX", "false")
    TRUSTED_PROXY_HOPS = _env_int("TRUSTED_PROXY_HOPS", 0, minimum=0, maximum=10)
    PUBLIC_CSRF_ENABLED = _env_bool("PUBLIC_CSRF_ENABLED", "true")
    APP_TIMEZONE = os.getenv("APP_TIMEZONE", "Europe/Warsaw").strip() or "Europe/Warsaw"
    SESSION_COOKIE_SECURE = _env_bool(
        "SESSION_COOKIE_SECURE",
        "true" if ENV.strip().lower() == "production" else "false",
    )
    SESSION_COOKIE_HTTPONLY = _env_bool("SESSION_COOKIE_HTTPONLY", "true")
    SESSION_COOKIE_SAMESITE = os.getenv("SESSION_COOKIE_SAMESITE", "Lax").strip() or "Lax"
    # Podpis cookie sesji wygasa po tym czasie od ostatniego zapisu (Flask: max_age).
    PERMANENT_SESSION_LIFETIME = _env_int("SESSION_LIFETIME_SECONDS", 12 * 3600, minimum=900, maximum=7 * 86400)
    ADMIN_SESSION_IDLE_SECONDS = _env_int("ADMIN_SESSION_IDLE_SECONDS", 2 * 3600, minimum=300, maximum=86400)
    ADMIN_SESSION_MAX_SECONDS = _env_int("ADMIN_SESSION_MAX_SECONDS", 12 * 3600, minimum=900, maximum=7 * 86400)
    # Globalny limit treści żądania; trasy mogą go zawęzić (np. import formularza).
    MAX_CONTENT_LENGTH = _env_int("MAX_REQUEST_BYTES", 110 * 1024 * 1024, minimum=1024 * 1024, maximum=1024 * 1024 * 1024)
    # Dozwolone nagłówki Host (Flask TRUSTED_HOSTS); pusta lista = brak kontroli (tylko dev).
    TRUSTED_HOSTS = _env_list("TRUSTED_HOSTS") or None

    BASE_DIR = Path(__file__).resolve().parent
    TEMPLATE_DIR = BASE_DIR / "templates"
    STATIC_DIR = BASE_DIR / "static"
    TEMP_DIR = Path(os.getenv("TEMP_DIR", str(BASE_DIR / "tmp")))

    NEXTCLOUD_BASE_URL = os.getenv("NEXTCLOUD_BASE_URL", "")
    NEXTCLOUD_USERNAME = os.getenv("NEXTCLOUD_USERNAME", "")
    NEXTCLOUD_APP_PASSWORD = os.getenv("NEXTCLOUD_APP_PASSWORD", "")
    NEXTCLOUD_FORMS_DIR = os.getenv("NEXTCLOUD_FORMS_DIR", "Formularze")
    NEXTCLOUD_OUTPUT_DIR = os.getenv("NEXTCLOUD_OUTPUT_DIR", "output")

    FORMS_DIR = BASE_DIR / "examples" / "forms"
    OUTPUT_DIR = BASE_DIR / "output"
    PDF_OUTPUT_DIR = TEMP_DIR / "pdfs"
    CSV_OUTPUT_DIR = TEMP_DIR / "csv"
    SIGNED_OUTPUT_DIR = TEMP_DIR / "signed"

    FORM_DEFINITION_PATH = FORMS_DIR / os.getenv("FORM_JSON_FILE", "sample_form.json")
    CSV_FILENAME = os.getenv("CSV_FILENAME", "dane.csv")
    DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
    AUTO_CREATE_DB_SCHEMA = _env_bool("AUTO_CREATE_DB_SCHEMA", "false")
    AUTO_DB_MIGRATE = _env_bool("AUTO_DB_MIGRATE", "false")
    STRICT_DOCUMENT_METADATA_READ = _env_bool("STRICT_DOCUMENT_METADATA_READ", "false")
    STRICT_WORKFLOW_HISTORY_READ = _env_bool("STRICT_WORKFLOW_HISTORY_READ", "false")
    STRICT_DECISION_AUDIT_READ = _env_bool("STRICT_DECISION_AUDIT_READ", "false")
    REQUIRE_STRICT_READINESS_CHECK = _env_bool("REQUIRE_STRICT_READINESS_CHECK", "false")
    ALLOW_UNSCANNED_UPLOADS = _env_bool("ALLOW_UNSCANNED_UPLOADS", "false")

    ADMIN_LOGIN_RATE_LIMIT_SHORT_ATTEMPTS = _env_int(
        "ADMIN_LOGIN_RATE_LIMIT_SHORT_ATTEMPTS", 5, minimum=1, maximum=100
    )
    ADMIN_LOGIN_RATE_LIMIT_SHORT_WINDOW_SECONDS = _env_int(
        "ADMIN_LOGIN_RATE_LIMIT_SHORT_WINDOW_SECONDS", 60, minimum=10, maximum=3600
    )
    ADMIN_LOGIN_RATE_LIMIT_LONG_ATTEMPTS = _env_int(
        "ADMIN_LOGIN_RATE_LIMIT_LONG_ATTEMPTS", 30, minimum=2, maximum=1000
    )
    ADMIN_LOGIN_RATE_LIMIT_LONG_WINDOW_SECONDS = _env_int(
        "ADMIN_LOGIN_RATE_LIMIT_LONG_WINDOW_SECONDS", 3600, minimum=60, maximum=86400
    )

    SIGNATURE_API_BASE_URL = os.getenv("SIGNATURE_API_BASE_URL", "")
    SIGNATURE_API_TOKEN = os.getenv("SIGNATURE_API_TOKEN", "")

    SMTP_HOST = os.getenv("SMTP_HOST", "")
    SMTP_PORT = _env_int("SMTP_PORT", 587, minimum=1, maximum=65535)
    SMTP_USER = os.getenv("SMTP_USER", "")
    SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
    MAIL_FROM = os.getenv("MAIL_FROM", SMTP_USER)
    SMTP_USE_TLS = _env_bool("SMTP_USE_TLS", "true")
    SMTP_USE_SSL = _env_bool("SMTP_USE_SSL", "false")
    # SEC-006: extra CA for a private mail server; verification cannot be turned off in production.
    SMTP_CA_FILE = os.getenv("SMTP_CA_FILE", "").strip()
    SMTP_TLS_VERIFY = _env_bool("SMTP_TLS_VERIFY", "true")
    # SEC-010: "host" or "host:port"; when set, only these servers (and SMTP_HOST) can be used.
    SMTP_ALLOWED_HOSTS = _env_list("SMTP_ALLOWED_HOSTS")
    # SEC-023: optional Fernet keys for stored SMTP passwords, newest first, comma-separated.
    MAIL_ENCRYPTION_KEYS = os.getenv("MAIL_ENCRYPTION_KEYS", "")
    SMTP_TIMEOUT = _env_int("SMTP_TIMEOUT", 10, minimum=1, maximum=120)

    FORM_NOTIFICATION_EMAILS = _env_list("FORM_NOTIFICATION_EMAILS")
    FORM_DRAFT_TTL_DAYS = _env_int("FORM_DRAFT_TTL_DAYS", 30, minimum=1, maximum=365)
    # SEC-021: participant link lifetime in days; 0 = no expiry (revocation still works).
    PARTICIPANT_TOKEN_TTL_DAYS = _env_int("PARTICIPANT_TOKEN_TTL_DAYS", 90, minimum=0, maximum=3650)
    FORM_IMPORT_MAX_BYTES = _env_int("FORM_IMPORT_MAX_BYTES", 5 * 1024 * 1024, minimum=65536, maximum=26214400)
    FORM_IMPORT_TTL_MINUTES = _env_int("FORM_IMPORT_TTL_MINUTES", 120, minimum=10, maximum=1440)
    FORM_DRAFT_MAX_DATA_BYTES = _env_int("FORM_DRAFT_MAX_DATA_BYTES", 262144, minimum=4096, maximum=1048576)
    
    STORAGE_FAILOVER_ENABLED = _env_bool("STORAGE_FAILOVER_ENABLED", "false")
    

    @classmethod
    def validate(cls) -> None:
        production_like = str(getattr(cls, "ENV", "")).strip().lower() == "production"
        secret_key = str(getattr(cls, "SECRET_KEY", "") or "").strip()
        if production_like and secret_key in {"", "change-me-in-production"}:
            raise RuntimeError("SECRET_KEY must be configured in production.")
