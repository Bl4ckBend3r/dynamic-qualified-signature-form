from __future__ import annotations

import hashlib
import hmac
import json
import logging
import sys
import re
import time
import uuid
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Iterator

from flask import Flask, Response, current_app, g, has_request_context, request
from flask.logging import default_handler
from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_LATEST
from werkzeug.exceptions import HTTPException


_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_PESEL = re.compile(r"(?<!\d)\d{11}(?!\d)")
_SENSITIVE_PAIR = re.compile(
    r"(?i)(authorization|cookie|csrf|password|passwd|token|secret|pesel|database_url|"
    r"nextcloud_app_password|smtp_password)(\s*[=:]\s*)([^\s,;&]+)"
)
_SENSITIVE_QUERY = re.compile(r"(?i)([?&](?:token|access_token|csrf|signature_token)=)[^&\s]+")
_EMAIL = re.compile(r"(?i)(?<![\w.+-])[\w.+-]+@[a-z0-9.-]+\.[a-z]{2,}(?![\w.-])")
_LOG_RECORD_FIELDS = frozenset(logging.makeLogRecord({}).__dict__)
_BROWSER = re.compile(r"(Firefox|Edg|Chrome|Version)/([0-9.]+)")
_DECLARATION_TRACE: ContextVar[object | None] = ContextVar("declaration_trace", default=None)


def redact_log_text(value: object) -> str:
    text = str(value)
    text = _SENSITIVE_PAIR.sub(lambda match: f"{match.group(1)}{match.group(2)}[REDACTED]", text)
    text = _SENSITIVE_QUERY.sub(lambda match: f"{match.group(1)}[REDACTED]", text)
    text = _EMAIL.sub("[REDACTED_EMAIL]", text)
    return _PESEL.sub("[REDACTED_PESEL]", text)


def safe_identifier_hash(value: str) -> str:
    return hashlib.sha256(str(value).strip().lower().encode("utf-8")).hexdigest()[:16]


def declaration_trace():
    return _DECLARATION_TRACE.get()


def safe_diagnostic_code(value: object) -> str:
    candidate = str(value or "").strip()
    return candidate if _SAFE_ID.fullmatch(candidate) else "unknown"


class DeclarationGenerationTrace:
    def __init__(self, submission_id: str, workflow_step: str = "", document_status: str = "") -> None:
        self.submission_ref = safe_identifier_hash(submission_id)
        self.workflow_step = safe_diagnostic_code(workflow_step)
        self.document_status = safe_diagnostic_code(document_status)
        self.stage = "validation"
        self.reason_code = ""
        self.started = time.monotonic()
        self.browser = "unknown"
        if has_request_context():
            user_agent = request.headers.get("User-Agent", "")
            matches = {match.group(1): match.group(2) for match in _BROWSER.finditer(user_agent)}
            for name in ("Firefox", "Edg", "Chrome", "Version"):
                if name in matches and (name != "Version" or "Safari" in user_agent):
                    self.browser = f"{'Safari' if name == 'Version' else name} {matches[name]}"
                    break

    def emit(self, event: str, *, exception_type: str = "") -> None:
        fields = {
            "event": event,
            "operation": "declaration_generation",
            "document_type": "declaration",
            "submission_ref": self.submission_ref,
            "workflow_step": self.workflow_step,
            "document_status": self.document_status,
            "stage": self.stage,
            "browser": self.browser,
            "duration_ms": round((time.monotonic() - self.started) * 1000, 2),
            "reason_code": self.reason_code,
            "exception_type": exception_type,
        }
        logging.getLogger("declaration_generation").log(
            logging.ERROR if event.endswith(("failed", "blocked")) else logging.INFO,
            event,
            extra=fields,
        )


@contextmanager
def trace_declaration_generation(submission_id: str, workflow_step: str = "", document_status: str = ""):
    existing = declaration_trace()
    if existing is not None:
        yield existing
        return
    trace = DeclarationGenerationTrace(submission_id, workflow_step, document_status)
    token = _DECLARATION_TRACE.set(trace)
    trace.emit("declaration_generation_started")
    try:
        yield trace
    except Exception as exc:
        if trace.stage == "claim":
            trace.reason_code = trace.reason_code or "DOCUMENT_OPERATION_CLAIM_REJECTED"
            event = "declaration_generation_blocked"
        elif trace.stage == "validation" and isinstance(exc, ValueError):
            trace.reason_code = trace.reason_code or "DOCUMENT_VALIDATION_FAILED"
            event = "declaration_generation_validation_failed"
        else:
            codes = {
                "template_load": "TEMPLATE_READ_FAILED",
                "context_build": "TEMPLATE_CONTEXT_FAILED",
                "pdf_conversion": "PDF_CONVERSION_FAILED",
                "storage_write": "DOCUMENT_STORAGE_WRITE_FAILED",
                "metadata_write": "DOCUMENT_METADATA_WRITE_FAILED",
                "workflow_update": "WORKFLOW_STATUS_UPDATE_FAILED",
            }
            trace.reason_code = trace.reason_code or codes.get(trace.stage, "DECLARATION_GENERATION_FAILED")
            cause = exc.__cause__ or exc
            cause_module = getattr(exc, "cause_module", type(cause).__module__)
            if trace.stage == "pdf_conversion" and cause_module.startswith("jinja2"):
                trace.reason_code = "TEMPLATE_SUBSTITUTION_FAILED"
            elif trace.stage in {"template_load", "storage_write"} and cause_module.startswith(("requests", "urllib3", "webdav")):
                trace.reason_code = "NEXTCLOUD_UNAVAILABLE"
            elif trace.stage == "template_load" and isinstance(cause, FileNotFoundError):
                trace.reason_code = "TEMPLATE_FILE_READ_FAILED"
            elif trace.stage == "metadata_write" and cause_module.startswith("sqlalchemy"):
                trace.reason_code = "DOCUMENT_METADATA_DB_FAILED"
            event = "declaration_generation_failed"
        trace.emit(event, exception_type=getattr(exc, "cause_type", type(exc).__name__))
        raise
    else:
        trace.stage = "completed"
        trace.emit("declaration_generation_completed")
    finally:
        _DECLARATION_TRACE.reset(token)


def _request_context() -> dict[str, object]:
    if not has_request_context():
        return {}
    request_id = getattr(g, "request_id", None)
    correlation_id = getattr(g, "correlation_id", None)
    return {
        "request_id": request_id,
        "correlation_id": correlation_id,
        "method": request.method,
        "endpoint": request.endpoint or "unmatched",
    }


class ContextFilter(logging.Filter):
    def __init__(self, *, environment: str, service_name: str) -> None:
        super().__init__()
        self.environment = environment
        self.service_name = service_name

    def filter(self, record: logging.LogRecord) -> bool:
        for key, value in _request_context().items():
            if not hasattr(record, key):
                setattr(record, key, value)
        if not hasattr(record, "environment"):
            record.environment = self.environment
        if not hasattr(record, "service"):
            record.service = self.service_name
        return True


class JsonLogFormatter(logging.Formatter):
    _standard_fields = (
        "request_id",
        "correlation_id",
        "method",
        "endpoint",
        "status_code",
        "duration_ms",
        "environment",
        "service",
        "operation",
        "document_type",
        "workflow_step",
        "form_id",
        "submission_pk",
        "user_id",
        "exception_type",
        "decision_category",
        "selected_count",
        "failure_reason",
        "browser",
        "submission_ref",
        "document_status",
        "stage",
        "reason_code",
    )

    def format(self, record: logging.LogRecord) -> str:
        message = redact_log_text(record.getMessage())
        payload: dict[str, object] = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "message": message,
            "event": redact_log_text(getattr(record, "event", message)),
        }
        for field in self._standard_fields:
            value = getattr(record, field, None)
            if value not in (None, ""):
                payload[field] = redact_log_text(value) if isinstance(value, str) else value
        if record.exc_info:
            payload["exception_type"] = record.exc_info[0].__name__
            payload["stack_trace"] = redact_log_text(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


class TextLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact_log_text(super().format(record))


class RuntimeLogBufferHandler(logging.Handler):
    def __init__(self, capacity: int = 1000) -> None:
        super().__init__()
        self.records = deque(
            maxlen=max(
                100,
                min(int(capacity), 5000),
            )
        )

    def emit(self, record: logging.LogRecord) -> None:
        try:
            rendered = self.format(record)

            entry = {
                "timestamp": datetime.now(
                    timezone.utc
                ).isoformat(
                    timespec="milliseconds"
                ).replace(
                    "+00:00",
                    "Z",
                ),
                "level": record.levelname,
                "logger": record.name,
                "event": redact_log_text(
                    getattr(
                        record,
                        "event",
                        record.getMessage(),
                    )
                ),
                "message": redact_log_text(
                    record.getMessage()
                ),
                "request_id": redact_log_text(
                    getattr(
                        record,
                        "request_id",
                        "",
                    )
                ),
                "correlation_id": redact_log_text(
                    getattr(
                        record,
                        "correlation_id",
                        "",
                    )
                ),
                "endpoint": redact_log_text(
                    getattr(
                        record,
                        "endpoint",
                        "",
                    )
                ),
                "exception_type": redact_log_text(
                    getattr(
                        record,
                        "exception_type",
                        "",
                    )
                ),
                "reason_code": redact_log_text(getattr(record, "reason_code", "")),
                "stage": redact_log_text(getattr(record, "stage", "")),
                "rendered": rendered,
            }

            self.records.append(entry)

        except Exception:
            self.handleError(record)

    def snapshot(
        self,
        *,
        limit: int = 200,
        level: str = "",
        query: str = "",
        logger_name: str = "",
        event_name: str = "",
        endpoint_name: str = "",
        date_from: datetime | None = None,
        date_to: datetime | None = None,
    ) -> list[dict]:
        limit = max(
            1,
            min(int(limit), 500),
        )

        level = str(
            level or ""
        ).strip().upper()

        query = str(
            query or ""
        ).strip().lower()

        logger_name = str(
            logger_name or ""
        ).strip().lower()

        event_name = str(
            event_name or ""
        ).strip().lower()

        endpoint_name = str(
            endpoint_name or ""
        ).strip().lower()

        with self.lock:
            records = list(self.records)

        result = []

        for entry in reversed(records):
            try:
                entry_time = datetime.fromisoformat(
                    str(entry["timestamp"]).replace(
                        "Z",
                        "+00:00",
                    )
                )
            except (TypeError, ValueError):
                entry_time = None

            if date_from and (
                entry_time is None
                or entry_time < date_from
            ):
                continue

            if date_to and (
                entry_time is None
                or entry_time > date_to
            ):
                continue

            if level and entry["level"] != level:
                continue

            if (
                logger_name
                and logger_name
                not in str(
                    entry.get("logger") or ""
                ).lower()
            ):
                continue

            if (
                event_name
                and event_name
                not in str(
                    entry.get("event") or ""
                ).lower()
            ):
                continue

            if (
                endpoint_name
                and endpoint_name
                not in str(
                    entry.get("endpoint") or ""
                ).lower()
            ):
                continue

            if query:
                searchable = " ".join(
                    str(value or "")
                    for value in entry.values()
                ).lower()

                if query not in searchable:
                    continue

            result.append(dict(entry))

            if len(result) >= limit:
                break

        return result


class CurrentStderrHandler(logging.StreamHandler):
    """Writes to the ``sys.stderr`` of the moment.

    One handler serves every application created in the process, so it must not keep the
    stream from its creation: whoever replaced ``sys.stderr`` then may have closed it since.
    """

    def __init__(self) -> None:
        logging.Handler.__init__(self)

    @property
    def stream(self):
        return sys.stderr


def configure_logging(app: Flask) -> None:
    root = logging.getLogger()
    root.setLevel(str(app.config.get("LOG_LEVEL") or "INFO").upper())
    # The application hook below is the canonical access log. Framework access
    # loggers include the raw request target (and therefore query strings).
    logging.getLogger("werkzeug").disabled = True
    logging.getLogger("gunicorn.access").disabled = True
    handler = next((item for item in root.handlers if getattr(item, "_application_log_handler", False)), None)
    if handler is None:
        handler = CurrentStderrHandler()
        handler._application_log_handler = True  # type: ignore[attr-defined]
        root.addHandler(handler)
    formatter: logging.Formatter
    if str(app.config.get("LOG_FORMAT") or "text").lower() == "json":
        formatter = JsonLogFormatter()
    else:
        formatter = TextLogFormatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s")
    handler.setFormatter(formatter)
    for existing_filter in tuple(handler.filters):
        if isinstance(existing_filter, ContextFilter):
            handler.removeFilter(existing_filter)
    handler.addFilter(
        ContextFilter(
            environment=str(app.config.get("ENV") or "development"),
            service_name=str(app.config.get("SERVICE_NAME") or app.config.get("APP_NAME") or "application"),
        )
    )
    runtime_handler = next(
        (
            item
            for item in root.handlers
            if getattr(
                item,
                "_runtime_log_buffer_handler",
                False,
            )
        ),
        None,
    )

    if runtime_handler is None:
        runtime_handler = RuntimeLogBufferHandler(
            capacity=int(
                app.config.get(
                    "ADMIN_RUNTIME_LOG_BUFFER_SIZE",
                    1000,
                )
            )
        )
        runtime_handler._runtime_log_buffer_handler = True
        root.addHandler(runtime_handler)

    runtime_handler.setLevel(root.level)
    runtime_handler.setFormatter(JsonLogFormatter())

    for existing_filter in tuple(
        runtime_handler.filters
    ):
        if isinstance(
            existing_filter,
            ContextFilter,
        ):
            runtime_handler.removeFilter(
                existing_filter
            )

    runtime_handler.addFilter(
        ContextFilter(
            environment=str(
                app.config.get("ENV")
                or "development"
            ),
            service_name=str(
                app.config.get("SERVICE_NAME")
                or app.config.get("APP_NAME")
                or "application"
            ),
        )
    )

    app.extensions[
        "runtime_log_buffer"
    ] = runtime_handler

    app.logger.setLevel(root.level)
    if default_handler in app.logger.handlers:
        app.logger.removeHandler(default_handler)
    app.logger.propagate = True


class ApplicationMetrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry(auto_describe=True)
        self.http_requests = Counter(
            "app_http_requests_total",
            "HTTP requests completed by endpoint and status class.",
            ("method", "endpoint", "status_class"),
            registry=self.registry,
        )
        self.http_duration = Histogram(
            "app_http_request_duration_seconds",
            "HTTP request duration by endpoint.",
            ("method", "endpoint"),
            registry=self.registry,
        )
        self.operation_duration = Histogram(
            "app_operation_duration_seconds",
            "Duration of low-cardinality application operations.",
            ("operation", "kind"),
            registry=self.registry,
        )
        self.operation_failures = Counter(
            "app_operation_failures_total",
            "Failures of low-cardinality application operations.",
            ("operation", "kind"),
            registry=self.registry,
        )
        self.training_capacity_rejections = Counter(
            "app_training_capacity_rejections_total",
            "Training capacity conflicts rejected by the application.",
            registry=self.registry,
        )
        self.readiness_failures = Counter(
            "app_readiness_failures_total",
            "Readiness checks returning a failure.",
            registry=self.registry,
        )

    def observe_request(self, method: str, endpoint: str, status_code: int, duration_seconds: float) -> None:
        status_class = f"{int(status_code) // 100}xx"
        self.http_requests.labels(method=method, endpoint=endpoint, status_class=status_class).inc()
        self.http_duration.labels(method=method, endpoint=endpoint).observe(duration_seconds)

    @contextmanager
    def operation(self, operation: str, kind: str = "default") -> Iterator[None]:
        started = time.perf_counter()
        try:
            yield
        except Exception:
            self.operation_failures.labels(operation=operation, kind=kind).inc()
            raise
        finally:
            self.operation_duration.labels(operation=operation, kind=kind).observe(time.perf_counter() - started)


def get_metrics(app: Flask | None = None) -> ApplicationMetrics | None:
    target = app or (current_app if has_request_context() else None)
    return target.extensions.get("observability_metrics") if target is not None else None


def _trusted_forwarded_id(header_name: str) -> str | None:
    if int(current_app.config.get("TRUSTED_PROXY_HOPS") or 0) <= 0 and not current_app.config.get("PROXY_FIX"):
        return None
    candidate = str(request.headers.get(header_name) or "").strip()
    return candidate if _SAFE_ID.fullmatch(candidate) else None


def _metrics_authorized() -> bool:
    configured_token = str(current_app.config.get("METRICS_TOKEN") or "")
    if configured_token:
        supplied = str(request.headers.get("X-Metrics-Token") or "")
        authorization = str(request.headers.get("Authorization") or "")
        if authorization.lower().startswith("bearer "):
            supplied = authorization[7:].strip()
        return hmac.compare_digest(supplied, configured_token)
    if str(current_app.config.get("ENV") or "").strip().lower() == "production":
        return False  # Behind a local reverse proxy every visitor looks like loopback (SEC-027).
    return request.remote_addr in {"127.0.0.1", "::1"}


def register_observability(app: Flask) -> None:
    metrics = ApplicationMetrics()
    app.extensions["observability_metrics"] = metrics

    @app.before_request
    def observability_request_started() -> None:
        g.request_started_at = time.perf_counter()
        g.request_id = _trusted_forwarded_id("X-Request-ID") or str(uuid.uuid4())
        g.correlation_id = _trusted_forwarded_id("X-Correlation-ID") or g.request_id

    @app.after_request
    def observability_request_completed(response: Response) -> Response:
        duration_seconds = max(0.0, time.perf_counter() - getattr(g, "request_started_at", time.perf_counter()))
        endpoint = request.endpoint or "unmatched"
        response.headers["X-Request-ID"] = g.request_id
        metrics.observe_request(request.method, endpoint, response.status_code, duration_seconds)
        current_app.logger.info(
            "http_request_completed",
            extra={
                "event": "http_request_completed",
                "endpoint": endpoint,
                "status_code": response.status_code,
                "duration_ms": round(duration_seconds * 1000, 3),
            },
        )
        return response

    @app.errorhandler(Exception)
    def observability_unhandled_error(exc: Exception):
        if isinstance(exc, HTTPException):
            return exc
        schema_response = _schema_outdated_response(exc)
        if schema_response is not None:
            return schema_response
        current_app.logger.exception(
            "http_request_failed",
            extra={
                "event": "http_request_failed",
                "endpoint": request.endpoint or "unmatched",
                "exception_type": type(exc).__name__,
            },
        )
        request_id = getattr(g, "request_id", "unknown")
        body = (
            "<!doctype html><html lang=\"pl\"><head><meta charset=\"utf-8\"><title>Błąd serwera</title></head>"
            f"<body><h1>Wystąpił błąd serwera</h1><p>Identyfikator błędu: {request_id}</p></body></html>"
        )
        return Response(body, status=500, content_type="text/html; charset=utf-8")

    def _schema_outdated_response(exc: Exception) -> Response | tuple | None:
        """A table the code needs is missing: the deployment skipped ``alembic upgrade head``.

        Logged once per table and process (one traceback is enough to diagnose it); later
        requests log a single line. Administrators get the procedure, the public only a 503.
        """
        from services.database_schema_service import MIGRATION_HINT, missing_table_from_error

        table = missing_table_from_error(exc)
        if table is None:
            return None
        reported = app.extensions.setdefault("schema_missing_tables_reported", set())
        details = {
            "event": "schema_mismatch",
            "operation": "http_request",
            "endpoint": request.endpoint or "unmatched",
            "table": table,
        }
        if table in reported:
            current_app.logger.error("%s table=%s", MIGRATION_HINT, table, extra=details)
        else:
            reported.add(table)
            current_app.logger.exception("%s table=%s", MIGRATION_HINT, table, extra=details)
        if request.blueprint == "admin":
            try:
                from flask import render_template

                return render_template(
                    "admin/error.html",
                    error_title="Moduł chwilowo niedostępny",
                    error_message=(
                        "Baza danych nie została zaktualizowana do bieżącej wersji aplikacji "
                        f"(brak tabeli „{table}”). Osoba administrująca serwerem powinna wykonać "
                        "kopię zapasową bazy i uruchomić: python -m alembic upgrade head, "
                        "a następnie ponownie uruchomić aplikację."
                    ),
                ), 503
            except Exception:  # noqa: BLE001 - the plain page below must still be served
                current_app.logger.warning("schema_error_page_failed", extra={"event": "schema_mismatch"})
        request_id = getattr(g, "request_id", "unknown")
        body = (
            "<!doctype html><html lang=\"pl\"><head><meta charset=\"utf-8\"><title>Serwis chwilowo niedostępny</title></head>"
            f"<body><h1>Serwis chwilowo niedostępny</h1><p>Spróbuj ponownie później. Identyfikator błędu: {request_id}</p></body></html>"
        )
        return Response(body, status=503, content_type="text/html; charset=utf-8")

    @app.get("/metrics")
    def prometheus_metrics() -> Response:
        if not app.config.get("METRICS_ENABLED", True):
            return Response(status=404)
        if not _metrics_authorized():
            return Response("Forbidden\n", status=403, content_type="text/plain; charset=utf-8")
        return Response(generate_latest(metrics.registry), content_type=CONTENT_TYPE_LATEST)
