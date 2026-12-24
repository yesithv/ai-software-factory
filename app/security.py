"""Request-level protections: Host allow-list, CSRF tokens and security headers."""

from __future__ import annotations

import hmac
import secrets
from pathlib import Path

from flask import Flask, abort, request, session

from .config import is_loopback_host

CSRF_SESSION_KEY = "_csrf_token"
CSRF_FORM_FIELD = "csrf_token"
CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
)


def load_or_create_secret_key(instance_path: Path, configured: str | None) -> str:
    if configured:
        return configured
    instance_path.mkdir(parents=True, exist_ok=True)
    key_file = instance_path / ".secret_key"
    if key_file.exists():
        value = key_file.read_text(encoding="utf-8").strip()
        if value:
            return value
    value = secrets.token_hex(32)
    key_file.write_text(value, encoding="utf-8")
    return value


def get_csrf_token() -> str:
    token = session.get(CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        session[CSRF_SESSION_KEY] = token
    return token


def request_hostname(host_header: str) -> str:
    """Return the hostname part of a Host header (handles IPv6 literals and ports)."""
    host_header = (host_header or "").strip()
    if host_header.startswith("["):
        return host_header[1:].split("]", 1)[0]
    if host_header.count(":") == 1:
        return host_header.split(":", 1)[0]
    return host_header


def init_security(app: Flask) -> None:
    app.jinja_env.globals["csrf_token"] = get_csrf_token

    @app.before_request
    def _check_host_and_csrf():
        if not is_loopback_host(request_hostname(request.host)):
            abort(400, description="Invalid Host header. The AI Factory only accepts requests addressed to localhost.")
        if request.method in SAFE_METHODS:
            return None
        expected = session.get(CSRF_SESSION_KEY)
        provided = request.form.get(CSRF_FORM_FIELD) or request.headers.get(CSRF_HEADER)
        if not expected or not provided or not hmac.compare_digest(str(expected), str(provided)):
            abort(400, description="Your session expired or the form is no longer valid. Reload the page and try again.")
        return None

    @app.after_request
    def _security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        return response
