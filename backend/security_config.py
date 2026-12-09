"""Fail-closed application secret and session-cookie configuration."""

from __future__ import annotations

import os
from collections.abc import Mapping


class SecurityConfigurationError(RuntimeError):
    """Raised when the application cannot start with safe session settings."""


def load_required_secret_key(environ: Mapping[str, str] | None = None) -> str:
    """Return a configured secret key; never invent a fallback secret."""
    source = os.environ if environ is None else environ
    secret = str(source.get("SECRET_KEY", "")).strip()
    if len(secret) < 32:
        raise SecurityConfigurationError(
            "SECRET_KEY must be configured with at least 32 characters; "
            "the application will not start with a development fallback."
        )
    return secret


def resolve_session_cookie_secure(
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Resolve Secure cookies safely, requiring HTTPS cookies in production."""
    source = os.environ if environ is None else environ
    app_env = str(source.get("APP_ENV", "development")).strip().lower()
    production_like = app_env in {"production", "prod", "staging"}
    raw = source.get("SESSION_COOKIE_SECURE")

    if raw is None or not str(raw).strip():
        secure = production_like
    else:
        value = str(raw).strip().lower()
        if value in {"1", "true", "yes", "on"}:
            secure = True
        elif value in {"0", "false", "no", "off"}:
            secure = False
        else:
            raise SecurityConfigurationError(
                "SESSION_COOKIE_SECURE must be set to true or false."
            )

    if production_like and not secure:
        local_staging_exception = (
            app_env == "staging"
            and str(source.get("ALLOW_INSECURE_STAGING_COOKIE", "")).strip().lower()
            in {"1", "true", "yes", "on"}
        )
        if not local_staging_exception:
            raise SecurityConfigurationError(
                "SESSION_COOKIE_SECURE must be true in production/staging; "
                "only the loopback staging launcher may explicitly opt out."
            )
    return secure


def resolve_csrf_enabled(
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Resolve CSRF protection, refusing to disable it outside tests."""
    source = os.environ if environ is None else environ
    app_env = str(source.get("APP_ENV", "development")).strip().lower()
    raw = source.get("WTF_CSRF_ENABLED")

    if raw is None or not str(raw).strip():
        enabled = True
    else:
        value = str(raw).strip().lower()
        if value in {"1", "true", "yes", "on"}:
            enabled = True
        elif value in {"0", "false", "no", "off"}:
            enabled = False
        else:
            raise SecurityConfigurationError(
                "WTF_CSRF_ENABLED must be set to true or false."
            )

    if app_env in {"production", "prod", "staging"} and not enabled:
        raise SecurityConfigurationError(
            "CSRF protection cannot be disabled in production/staging."
        )
    return enabled


def resolve_rate_limits_enabled(
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Resolve public rate limiting, requiring it in staging and production."""
    source = os.environ if environ is None else environ
    app_env = str(source.get("APP_ENV", "development")).strip().lower()
    raw = source.get("RATE_LIMITS_ENABLED")

    if raw is None or not str(raw).strip():
        enabled = True
    else:
        value = str(raw).strip().lower()
        if value in {"1", "true", "yes", "on"}:
            enabled = True
        elif value in {"0", "false", "no", "off"}:
            enabled = False
        else:
            raise SecurityConfigurationError(
                "RATE_LIMITS_ENABLED must be set to true or false."
            )

    if app_env in {"production", "prod", "staging"} and not enabled:
        raise SecurityConfigurationError(
            "RATE_LIMITS_ENABLED cannot be disabled in production/staging."
        )
    return enabled
