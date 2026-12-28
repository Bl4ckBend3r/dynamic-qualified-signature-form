import csv
import hashlib
import io
import json
import logging
import os
import random
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Union
from urllib.parse import quote, unquote, urlparse
import xml.etree.ElementTree as ET  # nosec B405 - only _parse_webdav_xml() parses, without DTD

import requests
from flask import current_app, has_app_context

from services.csv_safety import csv_safe
from services.file_lock import exclusive_lock

logger = logging.getLogger(__name__)


MAX_WEBDAV_XML_CHARS = 32 * 1024 * 1024


def _parse_webdav_xml(text: str) -> ET.Element:
    """Parse a directory listing. WebDAV needs no DTD, so entity expansion is refused (SEC-028)."""
    if len(text) > MAX_WEBDAV_XML_CHARS or "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise RuntimeError("Unexpected WebDAV directory listing.")
    return ET.fromstring(text)  # nosec B314


class NextcloudStorageError(Exception):
    pass


class StorageConflictError(NextcloudStorageError):
    """The file changed (or was locked) between reading and writing it."""


@dataclass
class _RowStore:
    separate: bool  # Data in the source file, CSV only as an export.
    fieldnames: list[str]
    rows: list[dict]
    etag: str | None  # None: the file does not exist yet; "": the server gave no ETag.


# Credentials (also as digests) do not belong in a spreadsheet.
CSV_EXPORT_EXCLUDED = {"access_token", "access_tokens"}
MAX_WRITE_ATTEMPTS = 6
# Lock shared by all servers that use the same Nextcloud account: a directory next to the data.
# A holder starts no write after LOCK_WRITE_SECONDS; with the request timeout added that is still
# less than LOCK_STALE_SECONDS, after which another server may take an abandoned lock over.
LOCK_WAIT_SECONDS = 30
LOCK_WRITE_SECONDS = 40
LOCK_STALE_SECONDS = 90
SKIP_TRASH = {"X-NC-Skip-Trashbin": "true"}
# Outside the form directories, which are often shared with the office staff.
CSV_BACKUP_DIR = "formularze-kopie-csv"


class NextcloudStorage:
    PDF_DECLARATION_DIR = "deklaracja"
    PDF_AGREEMENT_DIR = "umowy"
    PDF_SIGNED_DIR = "podpisane"
    PDF_OFFICE_SIGNED_DIR = "podpisane_przez_urząd"
    PDF_UNSIGNED_DIR = "niepodpisane"

    def __init__(
        self,
        base_url: str,
        username: str,
        app_password: str,
        forms_dir: str = "Formularze",
        output_dir: str = "output",
        csv_filename: str = "dane.csv",
        timeout: int = 30,
        verify_ssl: Union[bool, str] = True,
    ) -> None:
        if not base_url:
            raise ValueError("NEXTCLOUD_BASE_URL is required")
        if not username:
            raise ValueError("NEXTCLOUD_USERNAME is required")
        if not app_password:
            raise ValueError("NEXTCLOUD_APP_PASSWORD is required")

        self.base_url = base_url.rstrip("/")
        self.username = username
        self.app_password = app_password
        self.forms_dir = forms_dir.strip("/")
        self.output_dir = output_dir.strip("/")
        self.csv_filename = csv_filename.strip("/") or "dane.csv"
        self.timeout = timeout
        self.verify_ssl = self._normalize_verify_ssl(verify_ssl)

        self._lease = threading.local()
        self.auth = (self.username, self.app_password)
        self.dav_root = f"{self.base_url}/remote.php/dav/files/{quote(self.username)}"

        logger.info("storage_adapter_initialized verify_ssl=%r", self.verify_ssl, extra={"event": "storage_adapter_initialized", "operation": "storage"})

        if self.verify_ssl is False:
            logger.warning("Nextcloud SSL verification is DISABLED. Use only for local diagnostics.")

    @staticmethod
    def _normalize_verify_ssl(value: Union[bool, str]) -> Union[bool, str]:
        if isinstance(value, bool):
            return value

        if isinstance(value, str):
            normalized = value.strip()
            lowered = normalized.lower()

            if lowered in {"true", "1", "yes", "on"}:
                return True
            if lowered in {"false", "0", "no", "off"}:
                return False

            return normalized

        return True

    def _encode_path(self, path: str) -> str:
        clean = path.strip("/")

        if not clean:
            return self.dav_root

        encoded = "/".join(quote(part) for part in clean.split("/"))
        return f"{self.dav_root}/{encoded}"

    def _csv_path(self, slug: str) -> str:
        return f"{self.output_dir}/{slug}/{self.csv_filename}"

    def _request(self, method: str, path: str, **kwargs) -> requests.Response:
        url = self._encode_path(path)
        started = time.perf_counter()

        try:
            response = requests.request(
                method=method,
                url=url,
                auth=self.auth,
                timeout=self.timeout,
                verify=self.verify_ssl,
                **kwargs,
            )
            return response

        except requests.exceptions.SSLError as exc:
            self._record_failure(method)
            verify_description = (
                self.verify_ssl if isinstance(self.verify_ssl, str) else str(self.verify_ssl)
            )
            raise NextcloudStorageError(
                f"Storage SSL error during {method}; path_ref={self._path_ref(path)}. "
                f"verify={verify_description!r}. "
                f"Check server certificate chain or configure "
                f"NEXTCLOUD_CA_BUNDLE / NEXTCLOUD_VERIFY_SSL. "
                f"Original error type: {type(exc).__name__}"
            ) from exc

        except requests.exceptions.RequestException as exc:
            self._record_failure(method)
            raise NextcloudStorageError(
                f"Storage HTTP request failed during {method}; path_ref={self._path_ref(path)}; error={type(exc).__name__}"
            ) from exc
        finally:
            if has_app_context():
                metrics = current_app.extensions.get("observability_metrics")
                if metrics is not None:
                    metrics.operation_duration.labels(operation="storage", kind=str(method).lower()).observe(time.perf_counter() - started)

    @staticmethod
    def _path_ref(path: str) -> str:
        return hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:12]

    @staticmethod
    def _record_failure(method: str) -> None:
        if not has_app_context():
            return
        metrics = current_app.extensions.get("observability_metrics")
        if metrics is not None:
            metrics.operation_failures.labels(operation="storage", kind=str(method).lower()).inc()
        current_app.logger.error(
            "storage_operation_failed",
            extra={"event": "storage_operation_failed", "operation": str(method).lower()},
        )

    def _check_status(
        self,
        response: requests.Response,
        allowed_statuses: tuple[int, ...],
        message: str,
    ) -> None:
        if response.status_code not in allowed_statuses:
            self._record_failure("status")
            raise NextcloudStorageError(
                f"{message}. HTTP {response.status_code}."
            )

    def exists(self, path: str) -> bool:
        response = self._request("PROPFIND", path, headers={"Depth": "0"})

        if response.status_code in (200, 207):
            return True

        for fallback_path in self._pdf_lookup_paths_from_storage_path(path):
            fallback_response = self._request("PROPFIND", fallback_path, headers={"Depth": "0"})
            if fallback_response.status_code in (200, 207):
                return True

        return False

    def mkdir(self, path: str) -> None:
        if self.exists(path):
            return

        for attempt in range(MAX_WRITE_ATTEMPTS):
            response = self._request("MKCOL", path)
            if response.status_code in (201, 405):
                return
            # Nextcloud answers 423 (sometimes 403) while another request creates the same directory.
            if response.status_code not in (403, 423):
                break
            time.sleep(random.uniform(0.05, 0.2) * 2 ** attempt)  # nosec B311 - back-off, not a secret
            if self.exists(path):
                return

        raise NextcloudStorageError(
            f"Cannot create storage directory; path_ref={self._path_ref(path)}. HTTP {response.status_code}."
        )

    def ensure_base_structure(self) -> None:
        self.mkdir(self.forms_dir)
        self.mkdir(self.output_dir)

    def ensure_form_output_structure(self, slug: str) -> None:
        pdf_root = f"{self.output_dir}/{slug}/pdf"

        self.mkdir(f"{self.output_dir}/{slug}")
        self.mkdir(pdf_root)
        self.mkdir(f"{pdf_root}/{self.PDF_DECLARATION_DIR}")
        self.mkdir(f"{pdf_root}/{self.PDF_DECLARATION_DIR}/{self.PDF_SIGNED_DIR}")
        self.mkdir(f"{pdf_root}/{self.PDF_DECLARATION_DIR}/{self.PDF_UNSIGNED_DIR}")
        self.mkdir(f"{pdf_root}/{self.PDF_AGREEMENT_DIR}")
        self.mkdir(f"{pdf_root}/{self.PDF_AGREEMENT_DIR}/{self.PDF_SIGNED_DIR}")
        self.mkdir(f"{pdf_root}/{self.PDF_AGREEMENT_DIR}/{self.PDF_UNSIGNED_DIR}")

    def _normalize_pdf_document_type(self, document_type: str | None) -> str | None:
        normalized = str(document_type or "").strip().lower()

        if normalized in {"declaration", "deklaracja", "declarations", "deklaracje"}:
            return self.PDF_DECLARATION_DIR

        if normalized in {
            "agreement",
            "training_agreement",
            "signed_agreement",
            "signed_training_agreement",
            "umowa",
            "umowy",
            "agreements",
        }:
            return self.PDF_AGREEMENT_DIR

        return None

    def _infer_pdf_document_type_from_filename(self, filename: str) -> str | None:
        normalized = Path(filename).name.lower()

        if "deklar" in normalized or "declaration" in normalized:
            return self.PDF_DECLARATION_DIR

        if "umow" in normalized or "agreement" in normalized:
            return self.PDF_AGREEMENT_DIR

        return None

    def _infer_pdf_signed_from_filename(self, filename: str) -> bool:
        normalized = Path(filename).name.lower()
        return any(marker in normalized for marker in ("-signed", "_signed", "podpisane", "podpisany"))

    def _pdf_directory(
        self,
        slug: str,
        document_type: str | None = None,
        signed: bool | None = None,
    ) -> str:
        pdf_root = f"{self.output_dir}/{slug}/pdf"
        normalized_document_type = self._normalize_pdf_document_type(document_type)

        if not normalized_document_type:
            return pdf_root

        signature_dir = self.PDF_SIGNED_DIR if signed else self.PDF_UNSIGNED_DIR
        return f"{pdf_root}/{normalized_document_type}/{signature_dir}"

    def _pdf_lookup_paths(self, slug: str, filename: str) -> list[str]:
        pdf_root = f"{self.output_dir}/{slug}/pdf"
        clean_filename = filename.strip("/")

        if "/" in clean_filename:
            return [f"{pdf_root}/{clean_filename}"]

        inferred_document_type = self._infer_pdf_document_type_from_filename(clean_filename)
        inferred_signed = self._infer_pdf_signed_from_filename(clean_filename)

        paths = []

        if inferred_document_type:
            preferred_signature_dir = self.PDF_SIGNED_DIR if inferred_signed else self.PDF_UNSIGNED_DIR
            fallback_signature_dir = self.PDF_UNSIGNED_DIR if inferred_signed else self.PDF_SIGNED_DIR
            paths.extend(
                [
                    f"{pdf_root}/{inferred_document_type}/{preferred_signature_dir}/{clean_filename}",
                    f"{pdf_root}/{inferred_document_type}/{fallback_signature_dir}/{clean_filename}",
                ]
            )

        paths.extend(
            [
                f"{pdf_root}/{self.PDF_DECLARATION_DIR}/{self.PDF_UNSIGNED_DIR}/{clean_filename}",
                f"{pdf_root}/{self.PDF_DECLARATION_DIR}/{self.PDF_SIGNED_DIR}/{clean_filename}",
                f"{pdf_root}/{self.PDF_AGREEMENT_DIR}/{self.PDF_UNSIGNED_DIR}/{clean_filename}",
                f"{pdf_root}/{self.PDF_AGREEMENT_DIR}/{self.PDF_SIGNED_DIR}/{clean_filename}",
                f"{pdf_root}/{clean_filename}",
            ]
        )

        return list(dict.fromkeys(paths))

    def _pdf_lookup_paths_from_storage_path(self, path: str) -> list[str]:
        normalized = str(path or "").replace("\\", "/").strip("/")
        parts = normalized.split("/")

        if len(parts) < 4 or "pdf" not in parts:
            return []

        pdf_index = parts.index("pdf")

        if pdf_index < 1 or pdf_index + 1 >= len(parts):
            return []

        slug = parts[pdf_index - 1]
        filename = parts[-1]

        if "/" in filename or not filename.lower().endswith(".pdf"):
            return []

        return [lookup_path for lookup_path in self._pdf_lookup_paths(slug, filename) if lookup_path != normalized]

    def _extract_relative_path_from_href(self, href: str) -> str:
        parsed = urlparse(href)
        path = unquote(parsed.path)

        raw_prefix = f"/remote.php/dav/files/{self.username}/"
        encoded_prefix = f"/remote.php/dav/files/{quote(self.username)}/"

        if raw_prefix in path:
            return path.split(raw_prefix, 1)[1]

        if encoded_prefix in path:
            return path.split(encoded_prefix, 1)[1]

        return path.lstrip("/")

    def list_form_files(self) -> list[str]:
        self.ensure_base_structure()

        xml_body = """<?xml version="1.0" encoding="UTF-8"?>
<d:propfind xmlns:d="DAV:">
  <d:prop>
    <d:resourcetype/>
    <d:getcontenttype/>
  </d:prop>
</d:propfind>"""

        response = self._request(
            "PROPFIND",
            self.forms_dir,
            headers={
                "Depth": "1",
                "Content-Type": "application/xml; charset=utf-8",
            },
            data=xml_body.encode("utf-8"),
        )

        self._check_status(response, (207,), f"Cannot list forms in '{self.forms_dir}'")

        ns = {"d": "DAV:"}
        root = _parse_webdav_xml(response.text)

        files: list[str] = []

        for item in root.findall("d:response", ns):
            href = item.findtext("d:href", default="", namespaces=ns)
            relative_path = self._extract_relative_path_from_href(href)

            if not relative_path:
                continue

            path_obj = Path(relative_path)
            name = path_obj.name

            if path_obj.parent.as_posix().strip("/") != self.forms_dir.strip("/"):
                continue

            if name.endswith(".json"):
                files.append(name)

        return sorted(set(files))

    def list_children(self, path: str) -> list[tuple[str, bool]]:
        """Read-only immediate WebDAV children as (name, is_directory)."""
        parent = str(path or "").strip("/")
        response = self._request("PROPFIND", parent, headers={"Depth": "1"})
        if response.status_code == 404:
            return []
        self._check_status(response, (207,), f"Cannot list directory '{parent}'")
        root = _parse_webdav_xml(response.text)
        namespace = {"d": "DAV:"}
        children = []
        for item in root.findall("d:response", namespace):
            href = item.findtext("d:href", default="", namespaces=namespace)
            relative = self._extract_relative_path_from_href(href).strip("/")
            if not relative or str(Path(relative).parent).replace("\\", "/") != parent:
                continue
            name = relative.rsplit("/", 1)[-1]
            if not name or name in {".", ".."} or "/" in name or "\\" in name:
                continue
            is_dir = item.find(".//d:resourcetype/d:collection", namespace) is not None
            children.append((name, is_dir))
        return sorted(set(children))

    def read_form_json(self, filename: str) -> dict:
        response = self._request("GET", f"{self.forms_dir}/{filename}")
        self._check_status(response, (200,), f"Cannot read form '{filename}'")

        try:
            return json.loads(response.text)
        except json.JSONDecodeError as exc:
            raise NextcloudStorageError(f"Invalid JSON in stored form; file_ref={self._path_ref(filename)}; error={type(exc).__name__}") from exc

    def read_text_or_empty(self, path: str) -> str:
        response = self._request("GET", path)

        if response.status_code == 404:
            return ""

        self._check_status(response, (200,), f"Cannot read file '{path}'")
        return self._text(response)

    @staticmethod
    def _text(response) -> str:
        """Files are written as UTF-8; without a charset in the header requests would guess."""
        content = getattr(response, "content", None)
        if isinstance(content, bytes):
            try:
                return content.decode("utf-8-sig")
            except UnicodeDecodeError:
                pass
        return response.text

    def read_bytes(self, path: str) -> bytes:
        response = self._request("GET", path)
        self._check_status(response, (200,), "Cannot read binary file")
        return response.content

    def write_text(self, path: str, content: str, content_type: str) -> None:
        response = self._request(
            "PUT",
            path,
            headers={"Content-Type": content_type},
            data=content.encode("utf-8"),
        )

        self._check_status(response, (200, 201, 204), f"Cannot write file '{path}'")

    def write_bytes(self, path: str, content: bytes, content_type: str) -> None:
        response = self._request(
            "PUT",
            path,
            headers={"Content-Type": content_type},
            data=content,
        )

        self._check_status(response, (200, 201, 204), f"Cannot write file '{path}'")

    def write_bytes_if_absent(self, path: str, content: bytes, content_type: str) -> bool:
        """Use the WebDAV conditional PUT as the collision arbitration point."""
        response = self._request(
            "PUT", path,
            headers={"Content-Type": content_type, "If-None-Match": "*"},
            data=content,
        )
        if response.status_code == 201:
            return True
        if response.status_code == 412:
            return False
        self._check_status(response, (201, 412), "Cannot create PDF exclusively")
        raise NextcloudStorageError("Cannot create PDF exclusively")

    def move_if_absent(self, source_path: str, destination_path: str) -> bool:
        """Atomically move a staged file without replacing a destination."""
        response = self._request(
            "MOVE", source_path,
            headers={"Destination": self._encode_path(destination_path), "Overwrite": "F"},
        )
        if response.status_code == 201:
            return True
        if response.status_code == 412:
            return False
        self._check_status(response, (201, 412), "Cannot move PDF exclusively")
        raise NextcloudStorageError("Cannot move PDF exclusively")

    def delete(self, path: str, *, missing_ok: bool = False) -> None:
        response = self._request("DELETE", path)
        expected = (200, 204, 404) if missing_ok else (200, 204)
        self._check_status(response, expected, f"Cannot delete file '{path}'")

    # --- Submissions without a database (SEC-022) ---
    # New forms keep their data in ``<csv name>.source.json``; the CSV next to it is only an
    # export with neutralised formulas. A form that already has a CSV file keeps using it as
    # its data until ``split_csv_store`` is run for it (manage.py csv-store-split).
    # Every change is read-modify-write under two locks: a local one for the processes of this
    # server (cheap) and a directory in Nextcloud for all servers. Measured on Nextcloud 35:
    # MKCOL lets exactly one caller in, whereas LOCK and If-Match are checked before the write
    # and not atomically with it. The ETag stays as a second barrier against other programs.

    @contextmanager
    def _store_lock(self, slug: str):
        try:
            with exclusive_lock(f"{self.dav_root}|{self._csv_path(slug)}"), self._server_lock(slug):
                yield
        except TimeoutError as exc:
            raise NextcloudStorageError("Submission data is busy") from exc

    @contextmanager
    def _server_lock(self, slug: str):
        path = f"{self.output_dir}/{slug}/.dane.lock"
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        next_check = 0.0
        while True:
            started = time.monotonic()
            status = self._request("MKCOL", path).status_code
            if status == 201:
                break
            if status in (401, 507):
                raise NextcloudStorageError(f"Cannot lock submission data. HTTP {status}.")
            if time.monotonic() >= deadline:
                logger.error("submission_store_lock_timeout form_slug=%s status=%s", slug, status)
                raise TimeoutError("lock is busy")
            if status == 409:  # The directory of the form does not exist yet.
                try:
                    self.mkdir(self.output_dir)
                    self.mkdir(f"{self.output_dir}/{slug}")
                    continue
                except NextcloudStorageError:
                    pass  # Another server is creating it.
            elif status == 405 and time.monotonic() >= next_check:
                next_check = time.monotonic() + 5
                self._drop_abandoned_lock(path)
            time.sleep(random.uniform(0.2, 0.6))  # nosec B311 - back-off, not a secret
        self._lease.write_until = started + LOCK_WRITE_SECONDS
        try:
            yield
        finally:
            self._lease.write_until = None
            # Later the directory may already belong to another server.
            if time.monotonic() - started < LOCK_STALE_SECONDS - self.timeout:
                self._release_lock(path)

    def _release_lock(self, path: str) -> None:
        for _ in range(3):
            try:
                if self._request("DELETE", path, headers=SKIP_TRASH).status_code in (200, 204, 404):
                    return
            except NextcloudStorageError:
                pass
            time.sleep(0.2)
        logger.warning("submission_store_lock_not_released path_ref=%s", self._path_ref(path))

    def _directory_age(self, path: str) -> float | None:
        """Age in seconds by the clock of the server only; None when it is gone or unknown."""
        response = self._request("PROPFIND", path, headers={"Depth": "0"})
        if response.status_code != 207:
            return None
        try:
            modified = _parse_webdav_xml(response.text).findtext(".//{DAV:}getlastmodified")
            return (parsedate_to_datetime(response.headers["Date"]) - parsedate_to_datetime(modified)).total_seconds()
        except (KeyError, TypeError, ValueError, RuntimeError, ET.ParseError):
            return None

    def _drop_abandoned_lock(self, path: str) -> None:
        """Remove the lock of a server that stopped while holding it.

        Only one server at a time may do it, and it looks again first: otherwise a slower one
        could remove the fresh lock of the server that has just taken over.
        """
        if (self._directory_age(path) or 0) < LOCK_STALE_SECONDS:
            return
        guard = f"{path}.takeover"
        if self._request("MKCOL", guard).status_code != 201:
            if (self._directory_age(guard) or 0) > 10 * LOCK_STALE_SECONDS:
                self._release_lock(guard)
            return
        try:
            if (self._directory_age(path) or 0) >= LOCK_STALE_SECONDS:
                logger.warning("submission_store_lock_abandoned path_ref=%s", self._path_ref(path))
                self._release_lock(path)
        finally:
            self._release_lock(guard)

    def _csv_source_path(self, slug: str) -> str:
        return f"{self.output_dir}/{slug}/{Path(self.csv_filename).stem}.source.json"

    def _read_versioned(self, path: str, *, strict: bool = False) -> tuple[str, str | None]:
        # "identity": Apache adds a suffix to the ETag of a compressed response.
        response = self._request("GET", path, headers={"Accept-Encoding": "identity"})
        if response.status_code == 404:
            return "", None
        self._check_status(response, (200,), f"Cannot read file; path_ref={self._path_ref(path)}")
        if strict:
            try:
                text = response.content.decode("utf-8-sig")
            except UnicodeDecodeError:
                raise NextcloudStorageError("File is not UTF-8") from None
        else:
            text = self._text(response)
        etag = str(response.headers.get("ETag") or "").removeprefix("W/").replace('-gzip"', '"')
        return text, etag

    def _write_versioned(self, path: str, content: str, content_type: str, etag: str | None) -> None:
        write_until = getattr(self._lease, "write_until", None)
        if write_until is not None and time.monotonic() > write_until:
            raise NextcloudStorageError("Submission data lock expired before the write")
        headers = {"Content-Type": content_type}
        if etag is None:
            headers["If-None-Match"] = "*"
        elif etag:
            headers["If-Match"] = etag
        response = self._request("PUT", path, headers=headers, data=content.encode("utf-8"))
        if response.status_code in (412, 423):
            raise StorageConflictError(f"File changed meanwhile; path_ref={self._path_ref(path)}")
        self._check_status(response, (200, 201, 204), f"Cannot write file; path_ref={self._path_ref(path)}")

    @staticmethod
    def _parse_csv(text: str) -> tuple[list[str], list[dict]]:
        reader = csv.DictReader(io.StringIO(text))
        rows = list(reader)
        return list(reader.fieldnames or []), rows

    @staticmethod
    def _raw_csv(fieldnames: list[str], rows: list[dict]) -> str:
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        return buffer.getvalue()

    @staticmethod
    def _export_csv(fieldnames: list[str], rows: list[dict]) -> str:
        names = [name for name in fieldnames if name not in CSV_EXPORT_EXCLUDED]
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow([csv_safe(name) for name in names])
        writer.writerows([csv_safe(row.get(name, "")) for name in names] for row in rows)
        return "\ufeff" + buffer.getvalue()  # BOM: Excel would otherwise misread Polish letters.

    @staticmethod
    def _source_json(fieldnames: list[str], rows: list[dict]) -> str:
        # Text only, as a CSV round trip gave.
        rows = [{name: "" if row.get(name) is None else str(row.get(name)) for name in fieldnames} for row in rows]
        return json.dumps({"version": 1, "fieldnames": fieldnames, "rows": rows}, ensure_ascii=False)

    def _load_rows(self, slug: str) -> _RowStore:
        """The values are always the original ones, never those of the export."""
        source, etag = self._read_versioned(self._csv_source_path(slug))
        if etag is not None:
            try:
                data = json.loads(source)
                return _RowStore(True, list(data["fieldnames"]), [dict(row) for row in data["rows"]], etag)
            except (ValueError, KeyError, TypeError) as exc:
                # Never fall back to the export: its values are altered and may be older.
                raise NextcloudStorageError("Submission data file is damaged") from exc
        existing, csv_etag = self._read_versioned(self._csv_path(slug))
        if existing.strip():
            return _RowStore(False, *self._parse_csv(existing), csv_etag)
        return _RowStore(True, [], [], None)

    def _store_rows(self, slug: str, store: _RowStore) -> None:
        if not store.separate:
            self._write_versioned(self._csv_path(slug), self._raw_csv(store.fieldnames, store.rows),
                                  "text/csv; charset=utf-8", store.etag)
            return
        self._write_versioned(self._csv_source_path(slug), self._source_json(store.fieldnames, store.rows),
                              "application/json; charset=utf-8", store.etag)
        try:
            self.write_text(self._csv_path(slug), self._export_csv(store.fieldnames, store.rows),
                            "text/csv; charset=utf-8")
        except NextcloudStorageError:
            # The data is saved; failing here would make the participant submit twice.
            logger.exception("csv_export_failed form_slug=%s", slug)

    def _change_rows(self, slug: str, change) -> bool:
        """Apply ``change(rows)`` (new column names or None for no change) without losing parallel writes."""
        with self._store_lock(slug):
            return self._change_rows_locked(slug, change)

    def _change_rows_locked(self, slug: str, change) -> bool:
        for attempt in range(MAX_WRITE_ATTEMPTS):
            store = self._load_rows(slug)
            names = change(store.rows)
            if names is None:
                return False
            store.fieldnames += [name for name in names if name not in store.fieldnames]
            try:
                self._store_rows(slug, store)
                return True
            except StorageConflictError:
                logger.info("submission_store_conflict form_slug=%s attempt=%s", slug, attempt + 1)
                if attempt + 1 == MAX_WRITE_ATTEMPTS:
                    raise
                time.sleep(random.uniform(0.02, 0.1) * 2 ** attempt)  # nosec B311 - back-off, not a secret
        return False

    def append_csv_row(self, slug: str, row: dict) -> None:
        def add(rows):
            rows.append(row)
            return list(row)

        self.ensure_form_output_structure(slug)  # Several requests, so not under the lock.
        self._change_rows(slug, add)

    def read_csv_rows(self, slug: str) -> list[dict]:
        return self._load_rows(slug).rows

    def mutate_csv_row(self, slug: str, submission_id: str, change) -> bool:
        """Atomically update one row with what ``change(row)`` returns; it may run more than once."""
        def edit(rows):
            names: list[str] = []
            found = False
            for row in rows:
                if str(row.get("submission_id") or "").strip() == submission_id:
                    updates = change(dict(row))
                    if updates is not None:
                        found = True
                        row.update(updates)
                        names += list(updates)
            return names if found else None

        return self._change_rows(slug, edit)

    def split_csv_store(self, slug: str, *, dry_run: bool = True) -> str:
        """Move the data of an existing CSV file to the separate source file (SEC-022).

        Order: exclusive backup of the original bytes, source file, export. Until the source
        file exists the CSV stays the data, afterwards the source is, so an interruption at any
        point leaves a readable store and the command can be run again. Returns ``empty``,
        ``already``, ``ready``/``export_stale`` (dry run), ``converted`` or ``repaired``.
        """
        with self._store_lock(slug):
            return self._split_locked(slug, dry_run=dry_run)

    def _split_locked(self, slug: str, *, dry_run: bool) -> str:
        csv_path, source_path = self._csv_path(slug), self._csv_source_path(slug)
        store = self._load_rows(slug)
        if store.separate:
            if store.etag is None:
                return "empty"
            # An interrupted run leaves the raw CSV next to a complete source.
            current, _ = self._read_versioned(csv_path)
            export = self._export_csv(store.fieldnames, store.rows)
            if current == export.removeprefix("\ufeff"):
                return "already"
            if dry_run:
                return "export_stale"
            self.write_text(csv_path, export, "text/csv; charset=utf-8")
            return "repaired"
        text, csv_etag = self._read_versioned(csv_path, strict=True)
        fieldnames, rows = self._parse_csv(text)
        if len(set(fieldnames)) != len(fieldnames) or any(None in row or None in row.values() for row in rows):
            raise NextcloudStorageError("CSV rows do not match the header")
        if dry_run:
            return "ready"
        original = self.read_bytes(csv_path)
        if original.decode("utf-8-sig") != text:
            raise StorageConflictError("CSV changed during the conversion")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup_path = f"{self._private_backup_dir(slug)}/{Path(csv_path).stem}.backup-{stamp}.csv"
        if not self.write_bytes_if_absent(backup_path, original, "text/csv; charset=utf-8") \
                or self.read_bytes(backup_path) != original:
            raise NextcloudStorageError("Backup could not be verified")
        self._write_versioned(source_path, self._source_json(fieldnames, rows),
                              "application/json; charset=utf-8", None)
        saved = self._load_rows(slug)
        try:
            if not saved.separate or (saved.fieldnames, saved.rows) != (fieldnames, rows):
                raise StorageConflictError("Converted data differs from the CSV file")
            # Fails when another process still wrote to the CSV after it was read.
            self._write_versioned(csv_path, self._export_csv(fieldnames, rows), "text/csv; charset=utf-8", csv_etag)
        except StorageConflictError:
            self._discard_source(source_path, saved.etag)
            raise
        return "converted"

    def _private_backup_dir(self, slug: str) -> str:
        """Directory for raw copies (personal data, plaintext links); refused when it is shared."""
        self.mkdir(CSV_BACKUP_DIR)
        body = ('<?xml version="1.0"?><d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
                "<d:prop><oc:share-types/></d:prop></d:propfind>")
        response = self._request("PROPFIND", CSV_BACKUP_DIR, headers={"Depth": "infinity"}, data=body)
        self._check_status(response, (207,), "Cannot check who can read the backup directory")
        if _parse_webdav_xml(response.text).find(".//{http://owncloud.org/ns}share-type") is not None:
            raise NextcloudStorageError("The backup directory is shared; stop sharing it first")
        self.mkdir(f"{CSV_BACKUP_DIR}/{slug}")
        return f"{CSV_BACKUP_DIR}/{slug}"

    def _discard_source(self, path: str, etag: str | None) -> None:
        """Undo an unfinished conversion, unless someone already saved data in the new file."""
        response = self._request("DELETE", path, headers={"If-Match": etag} if etag else {})
        if response.status_code not in (200, 204, 404):
            logger.error("csv_split_rollback_failed path_ref=%s status=%s", self._path_ref(path), response.status_code)

    def save_pdf(
        self,
        slug: str,
        filename: str,
        pdf_bytes: bytes,
        document_type: str | None = None,
        signed: bool | None = None,
    ) -> None:
        self.ensure_form_output_structure(slug)

        resolved_document_type = document_type or self._infer_pdf_document_type_from_filename(filename)
        resolved_signed = self._infer_pdf_signed_from_filename(filename) if signed is None else signed

        pdf_directory = self._pdf_directory(
            slug=slug,
            document_type=resolved_document_type,
            signed=resolved_signed,
        )

        self.write_bytes(
            f"{pdf_directory}/{filename}",
            pdf_bytes,
            "application/pdf",
        )

    def pdf_storage_path(
        self,
        slug: str,
        filename: str,
        document_type: str | None = None,
        signed: bool | None = None,
    ) -> str:
        resolved_document_type = document_type or self._infer_pdf_document_type_from_filename(filename)
        resolved_signed = self._infer_pdf_signed_from_filename(filename) if signed is None else signed
        return f"{self._pdf_directory(slug, resolved_document_type, resolved_signed)}/{Path(filename).name}"

    def office_signed_agreement_directory(self, slug: str) -> str:
        """Canonical Nextcloud folder for files signed outside the application."""
        return (
            f"{self.output_dir}/{str(slug).strip('/')}/pdf/"
            f"{self.PDF_AGREEMENT_DIR}/{self.PDF_OFFICE_SIGNED_DIR}"
        )

    def save_declaration_pdf(
        self,
        slug: str,
        filename: str,
        pdf_bytes: bytes,
        signed: bool = False,
    ) -> None:
        self.save_pdf(
            slug=slug,
            filename=filename,
            pdf_bytes=pdf_bytes,
            document_type=self.PDF_DECLARATION_DIR,
            signed=signed,
        )

    def save_agreement_pdf(
        self,
        slug: str,
        filename: str,
        pdf_bytes: bytes,
        signed: bool = False,
    ) -> None:
        self.save_pdf(
            slug=slug,
            filename=filename,
            pdf_bytes=pdf_bytes,
            document_type=self.PDF_AGREEMENT_DIR,
            signed=signed,
        )

    def get_pdf_bytes(self, slug: str, filename: str) -> bytes:
        last_error: Exception | None = None

        for path in self._pdf_lookup_paths(slug, filename):
            try:
                return self.read_bytes(path)
            except NextcloudStorageError as exc:
                last_error = exc

        if last_error:
            raise last_error

        raise NextcloudStorageError(f"Cannot read PDF file; file_ref={self._path_ref(filename)}")

    def get_file_bytes(self, path: str) -> bytes:
        normalized_path = str(path).replace("\\", "/").lstrip("/")
        return self.read_bytes(normalized_path)

    def ensure_outputs_for_all_forms(self) -> None:
        for filename in self.list_form_files():
            slug = Path(filename).stem
            self.ensure_form_output_structure(slug)

    def update_csv_row_by_submission_id(self, slug: str, submission_id: str, updates: dict) -> bool:
        return self.mutate_csv_row(slug, str(submission_id or "").strip(), lambda _row: updates)


def create_nextcloud_storage_from_env() -> NextcloudStorage:
    ca_bundle = os.environ.get("NEXTCLOUD_CA_BUNDLE", "").strip()
    verify_ssl_raw = os.environ.get("NEXTCLOUD_VERIFY_SSL", "true").strip()

    verify_ssl: Union[bool, str]

    if ca_bundle:
        verify_ssl = ca_bundle
    else:
        verify_ssl = verify_ssl_raw

    return NextcloudStorage(
        base_url=os.environ["NEXTCLOUD_BASE_URL"],
        username=os.environ["NEXTCLOUD_USERNAME"],
        app_password=os.environ["NEXTCLOUD_APP_PASSWORD"],
        forms_dir=os.environ.get("NEXTCLOUD_FORMS_DIR", "Formularze"),
        output_dir=os.environ.get("NEXTCLOUD_OUTPUT_DIR", "output"),
        csv_filename=os.environ.get("CSV_FILENAME", "dane.csv"),
        verify_ssl=verify_ssl,
    )
