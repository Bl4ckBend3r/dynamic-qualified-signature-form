"""Zmiana hasła konta panelu: wspólna logika dla wszystkich ról.

Hasła są haszowane tak samo jak dotąd (werkzeug ``generate_password_hash``), a polityka pochodzi
z ``PasswordPolicyService``. Każda zmiana hasła zwiększa ``User.session_version``, co unieważnia
pozostałe sesje użytkownika. Żadna z metod nie zapisuje haseł ani ich skrótów w logach i audycie.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sqlalchemy import update
from werkzeug.security import check_password_hash, generate_password_hash

from models import User
from services.password_policy_service import MAX_PASSWORD_LENGTH, PasswordPolicyService

logger = logging.getLogger(__name__)

# Klucz limitera: liczony na konto, nie na adres IP, żeby przejęta sesja nie mogła zgadywać
# aktualnego hasła z wielu adresów.
RATE_LIMIT_SCOPE = "\0account-password-change"
# Segment katalogu audytu dla zdarzeń kont panelu (nie dotyczą żadnego formularza).
AUDIT_SCOPE = "admin-accounts"

MESSAGE_SUCCESS = "Hasło zostało pomyślnie zmienione."
MESSAGE_WRONG_CURRENT = "Aktualne hasło jest nieprawidłowe."
MESSAGE_MISMATCH = "Podane hasła nie są identyczne."
MESSAGE_SAME_AS_CURRENT = "Nowe hasło musi różnić się od aktualnego."
MESSAGE_POLICY = "Nowe hasło nie spełnia wymagań bezpieczeństwa."
MESSAGE_FAILED = "Nie udało się zmienić hasła. Spróbuj ponownie."
MESSAGE_LIMITED = "Zbyt wiele nieudanych prób. Odczekaj chwilę i spróbuj ponownie."


@dataclass
class PasswordChangeResult:
    ok: bool
    errors: dict[str, str] = field(default_factory=dict)
    message: str = ""
    status: int = 200
    session_version: int | None = None


class AccountPasswordService:
    def __init__(self, policy: PasswordPolicyService, limiter, audit_log_service=None) -> None:
        self.policy = policy
        self.limiter = limiter
        self.audit_log_service = audit_log_service

    @staticmethod
    def assign_password(user: User, password: str) -> None:
        """Ustawia hasło w obiekcie (tworzenie lub edycja konta przez administratora)."""
        user.password_hash = generate_password_hash(password)
        user.session_version = int(user.session_version or 0) + 1

    def change_own_password(
        self,
        db,
        user: User,
        *,
        current_password: str,
        new_password: str,
        new_password_confirm: str,
    ) -> PasswordChangeResult:
        """Zmienia hasło zalogowanego użytkownika. ``user`` pochodzi wyłącznie z sesji."""
        current_password = str(current_password or "")
        new_password = str(new_password or "")
        new_password_confirm = str(new_password_confirm or "")
        limiter_key = {"client_address": RATE_LIMIT_SCOPE, "email": f"user:{user.id}"}

        if self.limiter.is_limited(db, **limiter_key):
            self._audit(user, "rate_limited")
            return PasswordChangeResult(False, message=MESSAGE_LIMITED, status=429)

        errors: dict[str, str] = {}
        if not current_password:
            errors["current_password"] = "Podaj aktualne hasło."
        if not new_password:
            errors["new_password"] = "Podaj nowe hasło."
        if not new_password_confirm:
            errors["new_password_confirm"] = "Powtórz nowe hasło."
        if errors:
            return PasswordChangeResult(False, errors=errors, status=400)

        # Za długie hasło nie trafia do funkcji skrótu (koszt obliczeń), tylko jest odrzucane.
        if len(current_password) > MAX_PASSWORD_LENGTH or not check_password_hash(user.password_hash, current_password):
            limited = self.limiter.record_failure(db, **limiter_key)
            db.commit()
            self._audit(user, "wrong_current_password")
            if limited:
                return PasswordChangeResult(False, message=MESSAGE_LIMITED, status=429)
            return PasswordChangeResult(False, errors={"current_password": MESSAGE_WRONG_CURRENT}, status=400)

        policy_result = self.policy.validate(new_password)
        if not policy_result.valid:
            errors["new_password"] = f"{MESSAGE_POLICY} {policy_result.errors[0]}"
        elif check_password_hash(user.password_hash, new_password):
            errors["new_password"] = MESSAGE_SAME_AS_CURRENT
        if new_password != new_password_confirm:
            errors["new_password_confirm"] = MESSAGE_MISMATCH
        if errors:
            return PasswordChangeResult(False, errors=errors, status=400)

        expected_version = int(user.session_version or 0)
        new_version = expected_version + 1
        try:
            # Warunek na session_version: z dwóch równoczesnych zmian wygrywa jedna, druga nic nie zmienia.
            changed = db.execute(
                update(User)
                .where(User.id == user.id, User.session_version == expected_version)
                .values(password_hash=generate_password_hash(new_password), session_version=new_version)
            ).rowcount
            if changed != 1:
                db.rollback()
                self._audit(user, "conflict")
                return PasswordChangeResult(False, message=MESSAGE_FAILED, status=409)
            self.limiter.clear_failures(db, **limiter_key)
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("account_password_change_failed user_id=%s", user.id)
            return PasswordChangeResult(False, message=MESSAGE_FAILED, status=500)
        self._audit(user, "success")
        return PasswordChangeResult(True, message=MESSAGE_SUCCESS, session_version=new_version)

    def _audit(self, user: User, outcome: str) -> None:
        if self.audit_log_service is None:
            return
        try:
            self.audit_log_service.log_event(
                "ACCOUNT_PASSWORD_CHANGED" if outcome == "success" else "ACCOUNT_PASSWORD_CHANGE_FAILED",
                f"user:{user.id}",
                AUDIT_SCOPE,
                actor=f"user:{user.id}",
                metadata={"user_id": user.id, "outcome": outcome, "method": "self_service"},
            )
        except Exception:  # Zmiana hasła już się odbyła; awaria zapisu audytu nie może jej cofnąć.
            logger.warning("account_password_audit_failed user_id=%s outcome=%s", user.id, outcome)
