"""Short-lived, per-user storage of analysed form imports between wizard steps.

Records live as JSON files in ``TEMP_DIR/form_imports``.  Only the parsed field
definition is kept: never the uploaded file, SMTP passwords or other settings.
A record moves through three files so that every state change is one atomic
rename shared by all worker processes:

``<token>.json`` (pending) -> ``<token>.creating`` (claimed) -> ``<token>.done``.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32}$")
_SUFFIXES = (".json", ".creating", ".done")


class FormImportStoreError(Exception):
    pass


class ImportNotFound(FormImportStoreError):
    """Unknown, expired or foreign import."""


class ImportInProgress(FormImportStoreError):
    """Another request is creating the form from this import right now."""


class ImportAlreadyCompleted(FormImportStoreError):
    def __init__(self, result: dict[str, Any]) -> None:
        super().__init__("Import został już zakończony.")
        self.result = result


class FormImportStore:
    def __init__(self, directory: Path | str, *, ttl_seconds: int = 7200) -> None:
        self.directory = Path(directory)
        self.ttl_seconds = max(60, int(ttl_seconds))

    # Helpers -------------------------------------------------------------------
    def _path(self, token: str, suffix: str) -> Path:
        if not _TOKEN_RE.fullmatch(str(token or "")):
            raise ImportNotFound("Nieprawidłowy identyfikator importu.")
        return self.directory / f"{token}{suffix}"

    def _read(self, path: Path) -> dict[str, Any]:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ImportNotFound("Import nie istnieje lub wygasł.") from exc

    def _write(self, path: Path, record: dict[str, Any]) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
        temporary.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)

    def _expired(self, record: dict[str, Any]) -> bool:
        return float(record.get("expires_at") or 0) < time.time()

    @staticmethod
    def _owner_matches(record: dict[str, Any], user_id: int) -> bool:
        return int(record.get("user_id") or -1) == int(user_id)

    # Public API ----------------------------------------------------------------
    def purge_expired(self) -> int:
        """Remove abandoned imports; called opportunistically on each new import."""
        if not self.directory.is_dir():
            return 0
        removed = 0
        threshold = time.time() - self.ttl_seconds
        for path in self.directory.iterdir():
            if not path.is_file() or not path.name.endswith((*_SUFFIXES, ".tmp")):
                continue
            try:
                if path.stat().st_mtime < threshold:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed

    def create(self, user_id: int, payload: dict[str, Any]) -> str:
        self.purge_expired()
        token = secrets.token_urlsafe(24)
        now = time.time()
        record = {
            "token": token,
            "user_id": int(user_id),
            "created_at": now,
            "expires_at": now + self.ttl_seconds,
            "payload": payload,
        }
        self._write(self._path(token, ".json"), record)
        return token

    def load(self, token: str, user_id: int) -> dict[str, Any]:
        pending = self._path(token, ".json")
        if not pending.exists():
            self._raise_for_other_states(token, user_id)
        record = self._read(pending)
        if not self._owner_matches(record, user_id):
            raise ImportNotFound("Import nie istnieje lub wygasł.")
        if self._expired(record):
            pending.unlink(missing_ok=True)
            raise ImportNotFound("Import wygasł. Wgraj plik ponownie.")
        return record

    def claim(self, token: str, user_id: int) -> dict[str, Any]:
        """Atomically reserve a pending import for form creation."""
        record = self.load(token, user_id)
        try:
            os.rename(self._path(token, ".json"), self._path(token, ".creating"))
        except FileNotFoundError:
            self._raise_for_other_states(token, user_id)
        except OSError as exc:  # Windows: destination exists
            raise ImportInProgress("Formularz z tego importu jest właśnie zapisywany.") from exc
        return record

    def release(self, token: str) -> None:
        """Return a claimed import to the pending state after a failed save."""
        try:
            os.replace(self._path(token, ".creating"), self._path(token, ".json"))
        except (FileNotFoundError, ImportNotFound):
            pass

    def complete(self, token: str, record: dict[str, Any], result: dict[str, Any]) -> None:
        finished = {key: value for key, value in record.items() if key != "payload"}
        finished["result"] = result
        self._write(self._path(token, ".done"), finished)
        self._path(token, ".creating").unlink(missing_ok=True)

    def discard(self, token: str, user_id: int) -> bool:
        try:
            self.load(token, user_id)
        except FormImportStoreError:
            return False
        self._path(token, ".json").unlink(missing_ok=True)
        return True

    def _raise_for_other_states(self, token: str, user_id: int) -> None:
        done = self._path(token, ".done")
        if done.exists():
            record = self._read(done)
            if self._owner_matches(record, user_id):
                raise ImportAlreadyCompleted(record.get("result") or {})
        creating = self._path(token, ".creating")
        if creating.exists() and self._owner_matches(self._read(creating), user_id):
            raise ImportInProgress("Formularz z tego importu jest właśnie zapisywany.")
        raise ImportNotFound("Import nie istnieje lub wygasł. Wgraj plik ponownie.")
