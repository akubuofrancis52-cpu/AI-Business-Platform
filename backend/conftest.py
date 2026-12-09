"""Fail-closed pytest configuration for the Botify backend.

All ordinary tests use a per-run SQLite database under /tmp. The normal
application DATABASE_URL and both configured .env database URLs are never
used for tests. Remote test databases are intentionally disallowed here;
run production-like concurrency checks only in a separately designed,
explicit integration workflow.
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

BACKEND_DIR = Path(__file__).resolve().parent


def _normalise_database_identity(url: str) -> tuple[str, str, str, str]:
    parsed = urlsplit(url)
    scheme = (parsed.scheme or "").lower()

    if scheme in {"sqlite", "sqlite+pysqlite"}:
        raw_path = parsed.path or ""
        if raw_path in {"", "/:memory:", ":memory:"}:
            database = raw_path
        elif raw_path.startswith("//"):
            # Four-slash SQLite URLs represent an absolute filesystem path.
            database = str(Path(raw_path).resolve())
        else:
            # Three-slash SQLite URLs represent a path relative to cwd.
            database = str((Path.cwd() / raw_path.lstrip("/")).resolve())
    else:
        database = parsed.path.lstrip("/")

    return (
        scheme,
        (parsed.hostname or "").lower(),
        database,
        parsed.username or "",
    )


def _configured_application_database_urls() -> set[str]:
    urls = set()
    for filename in (".env", ".env.staging"):
        values = dotenv_values(BACKEND_DIR / filename)
        value = values.get("DATABASE_URL")
        if value:
            urls.add(str(value).strip())
    inherited = os.environ.get("DATABASE_URL")
    if inherited:
        urls.add(inherited.strip())
    return urls


def _validate_test_database_url(test_url: str, forbidden_urls: set[str]) -> None:
    if not test_url:
        raise RuntimeError("TEST SAFETY FAILURE: test database URL is empty.")

    parsed = urlsplit(test_url)
    if parsed.scheme not in {"sqlite", "sqlite+pysqlite"}:
        raise RuntimeError(
            "TEST SAFETY FAILURE: ordinary pytest runs are restricted to SQLite. "
            "Remote databases must never be used by the unit-test suite."
        )

    test_identity = _normalise_database_identity(test_url)
    for forbidden_url in forbidden_urls:
        if test_url == forbidden_url or test_identity == _normalise_database_identity(forbidden_url):
            raise RuntimeError(
                "TEST SAFETY FAILURE: test database matches an application database."
            )

    database_path = Path(test_identity[2])
    if (
        not database_path.is_absolute()
        or database_path.parent != Path("/tmp")
        or not database_path.name.startswith("botify-pytest-")
    ):
        raise RuntimeError(
            "TEST SAFETY FAILURE: test SQLite files must be isolated files "
            "under /tmp with the 'botify-pytest-' filename prefix."
        )


_application_database_urls = _configured_application_database_urls()
_test_database_url = os.environ.get("BOTIFY_TEST_DATABASE_URL", "").strip()
_DELETE_TEST_DATABASE_ON_EXIT = not bool(_test_database_url)
if not _test_database_url:
    _test_database_url = f"sqlite:////tmp/botify-pytest-{os.getpid()}.db"

_validate_test_database_url(_test_database_url, _application_database_urls)

# Override any inherited production/staging DATABASE_URL before app.py or
# any test module can import Flask-SQLAlchemy.
os.environ["DATABASE_URL"] = _test_database_url
os.environ["BOTIFY_TEST_DATABASE_URL"] = _test_database_url
os.environ["APP_ENV"] = "test"
os.environ["SECRET_KEY"] = "botify-test-only-secret-key-0123456789abcdef0123456789abcdef"
os.environ["WTF_CSRF_ENABLED"] = "false"
os.environ["PAYDUNYA_MODE"] = "sandbox"

# Disable all outbound integrations by default. Tests that need a provider
# must explicitly monkeypatch the provider boundary and never use real keys.
for _key in (
    "PAYDUNYA_MASTER_KEY",
    "PAYDUNYA_PRIVATE_KEY",
    "PAYDUNYA_TOKEN",
    "PAYDUNYA_PUBLIC_KEY",
    "PAYDUNA_PUBLIC_KEY",
    "PAYDUNYA_RETURN_URL",
    "PAYDUNYA_CALLBACK_URL",
    "PAYDUNYA_CANCEL_URL",
    "WHATSAPP_TOKEN",
    "WHATSAPP_PHONE_NUMBER_ID",
    "WHATSAPP_VERIFY_TOKEN",
    "WHATSAPP_APP_SECRET",
    "N8N_WEBHOOK_URL",
    "STRIPE_SECRET_KEY",
    "STRIPE_WEBHOOK_SECRET",
    "GROQ_API_KEY",
    "OPENAI_API_KEY",
    "OPENROUTER_API_KEY",
    "SMTP_HOST",
    "SMTP_USERNAME",
    "SMTP_PASSWORD",
    "TWILIO_ACCOUNT_SID",
    "TWILIO_AUTH_TOKEN",
    "TWILIO_API_KEY_SID",
    "TWILIO_API_KEY_SECRET",
    "TWILIO_MESSAGING_SERVICE_SID",
    "TWILIO_FROM_NUMBER",
):
    os.environ[_key] = ""


def pytest_configure(config):
    current_url = os.environ.get("DATABASE_URL", "")
    expected_url = os.environ.get("BOTIFY_TEST_DATABASE_URL", "")
    _validate_test_database_url(current_url, _application_database_urls)
    if current_url != expected_url:
        raise RuntimeError(
            "TEST SAFETY FAILURE: DATABASE_URL changed after test isolation."
        )


def pytest_sessionstart(session):
    # Fail before test collection/import if another plugin or shell wrapper
    # changed the database target. Revalidate the URL as well as comparing
    # it with the expected value: a wrapper must not be able to change both
    # environment variables to the same remote database.
    current_url = os.environ.get("DATABASE_URL", "")
    expected_url = os.environ.get("BOTIFY_TEST_DATABASE_URL", "")
    _validate_test_database_url(current_url, _application_database_urls)
    _validate_test_database_url(expected_url, _application_database_urls)
    if current_url != expected_url:
        raise RuntimeError(
            "TEST SAFETY FAILURE: pytest is not using its isolated database."
        )


import pytest


@pytest.fixture(scope="session", autouse=True)
def isolated_database():
    from app import app
    from database.db import db

    # Import all current model modules before create_all().
    import models.user  # noqa: F401
    import models.auth_otp  # noqa: F401
    import models.business  # noqa: F401
    import models.business_settings  # noqa: F401
    import models.menu  # noqa: F401
    import models.customer  # noqa: F401
    import models.customer_preference  # noqa: F401
    import models.customer_interaction  # noqa: F401
    import models.ingredient  # noqa: F401
    import models.menu_ingredient  # noqa: F401
    import models.allergen  # noqa: F401
    import models.order  # noqa: F401
    import models.order_item  # noqa: F401
    import models.pending_order  # noqa: F401
    import models.payment  # noqa: F401
    import models.conversation  # noqa: F401
    import models.support_ticket  # noqa: F401
    import models.inventory_reservation  # noqa: F401
    import models.whatsapp_message  # noqa: F401

    with app.app_context():
        actual_url = str(db.engine.url)
        expected_url = os.environ.get("BOTIFY_TEST_DATABASE_URL", "")
        _validate_test_database_url(actual_url, _application_database_urls)
        if actual_url != expected_url:
            raise RuntimeError(
                "TEST SAFETY FAILURE: Flask-SQLAlchemy is connected to a "
                "database other than the isolated pytest database."
            )
        if db.engine.dialect.name != "sqlite":
            raise RuntimeError(
                "TEST SAFETY FAILURE: isolated test engine is not SQLite."
            )
        db.create_all()
        yield
        db.session.remove()
        db.drop_all()
        db.engine.dispose()

    # Only remove the per-process database created by this conftest.
    # Never delete a caller-supplied BOTIFY_TEST_DATABASE_URL file.
    if _DELETE_TEST_DATABASE_ON_EXIT:
        database_path = Path(urlsplit(_test_database_url).path)
        if database_path.exists():
            database_path.unlink()
