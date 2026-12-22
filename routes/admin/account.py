"""Konto zalogowanego użytkownika: samodzielna zmiana hasła (wszystkie role z lokalnym kontem)."""
from __future__ import annotations

from flask import current_app, flash, g, redirect, render_template, request, url_for

from models import User
from services.password_policy_service import MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH

from . import bp, db_session_factory, login_required
from .auth import start_admin_session

TEMPLATE = "admin/account/password.html"


def _render(errors: dict[str, str] | None = None, message: str = "", status: int = 200, headers=None):
    body = render_template(
        TEMPLATE,
        errors=errors or {},
        form_message=message,
        min_length=MIN_PASSWORD_LENGTH,
        max_length=MAX_PASSWORD_LENGTH,
    )
    return (body, status, headers) if headers else (body, status)


@bp.route("/account/password", methods=["GET", "POST"])
@login_required
def account_password():
    if request.method == "GET":
        return _render()
    service = current_app.extensions["services"].account_password_service
    with db_session_factory()() as db:
        # Konto wyłącznie z uwierzytelnionej sesji; parametry formularza nie wskazują użytkownika.
        user = db.get(User, g.admin_user.id)
        result = service.change_own_password(
            db,
            user,
            current_password=request.form.get("current_password", ""),
            new_password=request.form.get("new_password", ""),
            new_password_confirm=request.form.get("new_password_confirm", ""),
        )
        user_id = user.id
    if not result.ok:
        headers = None
        if result.status == 429:
            headers = {"Retry-After": str(service.limiter.policy.short_window_seconds)}
        return _render(result.errors, result.message, result.status, headers)
    # Pozostałe sesje wygasły razem ze zmianą wersji; bieżąca dostaje nowy identyfikator i token CSRF.
    start_admin_session(user_id, result.session_version)
    flash(result.message, "success")
    return redirect(url_for("admin.account_password"))
