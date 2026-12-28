from __future__ import annotations

import secrets
import time
from functools import wraps
from urllib.parse import urlsplit, urlunsplit

from flask import abort, current_app, flash, g, redirect, render_template, request, session, url_for
from sqlalchemy import select
from werkzeug.security import check_password_hash, generate_password_hash

from models import User
from services.admin_session_service import is_revoked, revoke_session

from . import bp, db_session_factory


def csrf_token() -> str:
    token = session.get("admin_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["admin_csrf_token"] = token
    return token


def validate_csrf() -> None:
    if request.method != "POST":
        return
    expected = session.get("admin_csrf_token")
    provided = request.form.get("csrf_token")
    if not expected or not provided or not secrets.compare_digest(expected, provided):
        abort(400)


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("admin_user_id"):
            return redirect(url_for("admin.login", next=request.path))
        return view(*args, **kwargs)

    return wrapped


def role_required(*roles: str):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            user = get_current_user()
            if not user or user.role not in roles:
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    return decorator


def permission_required(permission: str, *, message: str | None = None):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            from services.permission_service import PermissionService
            with db_session_factory()() as db:
                user = db.get(User, g.admin_user.id) if g.admin_user else None
                if not PermissionService().has_permission(db, user, permission):
                    abort(
                        403,
                        description=message or "Nie masz uprawnień do wykonania tej operacji.",
                    )
            return view(*args, **kwargs)
        return wrapped
    return decorator


SESSION_ID_KEY = "admin_session_id"
SESSION_VERSION_KEY = "admin_session_version"
SESSION_STARTED_KEY = "admin_session_started_at"
SESSION_SEEN_KEY = "admin_session_seen_at"


def start_admin_session(user_id: int, session_version: int) -> None:
    """Nowa sesja (nowy token CSRF) związana z bieżącą wersją sesji konta."""
    session.clear()
    session["admin_user_id"] = user_id
    session[SESSION_ID_KEY] = secrets.token_urlsafe(24)
    session[SESSION_VERSION_KEY] = int(session_version or 0)
    now = int(time.time())
    session[SESSION_STARTED_KEY] = now
    session[SESSION_SEEN_KEY] = now
    csrf_token()


def _enforce_admin_session_timeouts() -> None:
    """Wylogowanie po bezczynności i po maksymalnym czasie życia sesji panelu."""
    if not session.get("admin_user_id"):
        return
    now = int(time.time())
    # Sesje sprzed wprowadzenia limitów nie mają znaczników: liczymy od teraz.
    started = int(session.setdefault(SESSION_STARTED_KEY, now) or now)
    seen = int(session.setdefault(SESSION_SEEN_KEY, now) or now)
    idle_limit = int(current_app.config.get("ADMIN_SESSION_IDLE_SECONDS") or 7200)
    max_limit = int(current_app.config.get("ADMIN_SESSION_MAX_SECONDS") or 43200)
    if now - seen > idle_limit or now - started > max_limit:
        session.clear()
        return
    if now - seen >= 60:
        session[SESSION_SEEN_KEY] = now


def get_current_user() -> User | None:
    user_id = session.get("admin_user_id")
    if not user_id:
        return None
    with db_session_factory()() as db:
        user = db.get(User, int(user_id))
        # Sesja sprzed wprowadzenia wersji nie ma klucza i odpowiada wersji 0.
        stale = user is not None and int(session.get(SESSION_VERSION_KEY, 0) or 0) != int(user.session_version or 0)
        if not user or user.is_blocked or not user.is_active or stale or is_revoked(db, session.get(SESSION_ID_KEY)):
            session.pop("admin_user_id", None)
            session.pop(SESSION_VERSION_KEY, None)
            return None
        return user


@bp.before_request
def load_current_user():
    _enforce_admin_session_timeouts()
    g.admin_user = get_current_user()
    if request.method == "POST":
        validate_csrf()


@bp.app_context_processor
def inject_admin_helpers():
    def template_has_permission(permission: str, form=None, submission=None) -> bool:
        from services.permission_service import PermissionService
        with db_session_factory()() as db:
            user = db.get(User, g.admin_user.id) if g.admin_user else None
            return PermissionService().has_permission(db, user, permission, form=form, submission=submission)

    return {
        "admin_csrf_token": csrf_token,
        "admin_is_active": admin_is_active,
        "has_permission": template_has_permission,
    }


def admin_is_active(*endpoints: str) -> bool:
    return request.endpoint in endpoints


def safe_local_redirect_target(value: str | None) -> str | None:
    target = str(value or "").strip()
    if not target or any(ord(char) < 32 for char in target) or "\\" in target:
        return None
    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc or not parsed.path.startswith("/") or parsed.path.startswith("//"):
        return None
    return urlunsplit(("", "", parsed.path, parsed.query, parsed.fragment))


_DUMMY_PASSWORD_HASH: str | None = None


def _dummy_password_hash() -> str:
    global _DUMMY_PASSWORD_HASH
    if _DUMMY_PASSWORD_HASH is None:
        _DUMMY_PASSWORD_HASH = generate_password_hash(secrets.token_urlsafe(16))
    return _DUMMY_PASSWORD_HASH


@bp.get("/")
def admin_index():
    if session.get("admin_user_id"):
        return redirect(url_for("admin.dashboard"))
    return render_template("admin/login.html")


@bp.post("/")
def login():
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    client_address = str(request.remote_addr or "unknown")
    limiter = current_app.extensions["services"].admin_login_rate_limit_service
    with db_session_factory()() as db:
        if limiter.is_limited(db, client_address=client_address, email=email):
            flash("Nieprawidlowy login lub haslo.", "error")
            return (
                render_template("admin/login.html", email=email),
                429,
                {"Retry-After": str(limiter.policy.short_window_seconds)},
            )
        user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
        # Ten sam koszt weryfikacji hasła dla nieistniejącego konta (bez enumeracji po czasie).
        password_ok = check_password_hash(user.password_hash if user else _dummy_password_hash(), password)
        if not user or user.is_blocked or not user.is_active or not password_ok:
            limited = limiter.record_failure(
                db,
                client_address=client_address,
                email=email,
            )
            db.commit()
            flash("Nieprawidlowy login lub haslo.", "error")
            status_code = 429 if limited else 401
            if limited:
                return (
                    render_template("admin/login.html", email=email),
                    status_code,
                    {"Retry-After": str(limiter.policy.short_window_seconds)},
                )
            return render_template("admin/login.html", email=email), status_code
        limiter.clear_failures(db, client_address=client_address, email=email)
        db.commit()
        user_id, session_version = user.id, user.session_version
    start_admin_session(user_id, session_version)
    return redirect(safe_local_redirect_target(request.args.get("next")) or url_for("admin.dashboard"))


@bp.post("/logout")
@login_required
def logout():
    # The session lives in a signed cookie, so clearing it here does not stop a copied one (CWE-613).
    with db_session_factory()() as db:
        revoke_session(db, user_id=g.admin_user.id, session_id=session.get(SESSION_ID_KEY),
                       max_seconds=int(current_app.config.get("ADMIN_SESSION_MAX_SECONDS") or 43200))
    session.clear()
    flash("Wylogowano.", "success")
    return redirect(url_for("admin.admin_index"))
