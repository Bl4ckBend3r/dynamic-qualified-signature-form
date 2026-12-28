"""Content-Security-Policy of the HTML pages (CWE-1021, defence in depth against CWE-79)."""
from __future__ import annotations

import re
import secrets

from flask import g

_COMMON = {
    "default-src": "'self'",
    "base-uri": "'none'",
    "object-src": "'none'",
    "frame-ancestors": "'self'",
    "form-action": "'self'",
    "connect-src": "'self'",
    "font-src": "'self'",
}
# No <style> elements; style attributes come from form colours, aligned text and editors.
_PAGE = {
    "style-src": "'self'",
    "style-src-attr": "'unsafe-inline'",
    "img-src": "'self' data:",
    "frame-src": "'none'",
}
_HOST = re.compile(r"\.?[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*(:\d+)?")


def csp_nonce() -> str:
    """Nonce of this response for inline scripts: ``<script nonce="{{ csp_nonce() }}">``."""
    if "csp_nonce" not in g:
        g.csp_nonce = secrets.token_urlsafe(18)
    return g.csp_nonce


def csp_allow_previews() -> str:
    """Called by templates with a ``srcdoc`` preview: it inherits the policy and has its own <style>."""
    g.csp_previews = True
    return ""


def _own_addresses(trusted_hosts) -> str:
    """Saved e-mails show logos from the library under any address of this application."""
    hosts = [host for host in map(str, trusted_hosts or []) if _HOST.fullmatch(host)]
    return "".join(f" https://{'*' if host.startswith('.') else ''}{host}" for host in hosts)


def content_security_policy(*, admin: bool, trusted_hosts=None) -> str:
    directives = {**_COMMON, "script-src": f"'self' 'nonce-{csp_nonce()}'", **_PAGE}
    if admin:
        directives["img-src"] += _own_addresses(trusted_hosts)
        directives["frame-src"] = "'self'"
        if g.get("csp_previews"):
            del directives["style-src-attr"]
            directives["style-src"] = "'self' 'unsafe-inline'"
    return "; ".join(f"{name} {value}" for name, value in directives.items())
