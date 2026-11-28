"""Fail-closed safeguards for environment-to-database targeting.

Development may use local SQLite without an allowlist. If development is
configured with PostgreSQL, its hostname must be explicitly allowlisted via
DEVELOPMENT_DATABASE_ALLOWED_HOSTS. This prevents a stale or accidentally
replaced DATABASE_URL from silently targeting staging/production.
"""

from __future__ import annotations

from urllib.parse import urlsplit


_DEVELOPMENT_ENVIRONMENTS = {"development", "dev", "local"}
_POSTGRES_SCHEMES = {"postgres", "postgresql", "postgresql+psycopg"}


def validate_development_database_target(
    app_env: str,
    database_url: str,
    allowed_hosts: str | None,
) -> None:
    """Reject non-allowlisted remote PostgreSQL targets in development."""
    environment = (app_env or "").strip().lower()
    if environment not in _DEVELOPMENT_ENVIRONMENTS:
        return

    parsed = urlsplit((database_url or "").strip())
    scheme = (parsed.scheme or "").lower()
    if scheme not in _POSTGRES_SCHEMES:
        return

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    allowed = {
        item.strip().lower().rstrip(".")
        for item in (allowed_hosts or "").split(",")
        if item.strip()
    }

    if not host:
        raise RuntimeError(
            "DATABASE SAFETY FAILURE: development PostgreSQL URL has no valid host."
        )
    if not allowed:
        raise RuntimeError(
            "DATABASE SAFETY FAILURE: development PostgreSQL requires "
            "DEVELOPMENT_DATABASE_ALLOWED_HOSTS; refusing an unverified database."
        )
    if host not in allowed:
        raise RuntimeError(
            "DATABASE SAFETY FAILURE: development database host is not in "
            "DEVELOPMENT_DATABASE_ALLOWED_HOSTS; refusing to connect."
        )
