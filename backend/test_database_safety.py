import os

import pytest

from conftest import _validate_test_database_url


def test_pytest_database_is_an_isolated_sqlite_database():
    database_url = os.environ["DATABASE_URL"]
    assert database_url == os.environ["BOTIFY_TEST_DATABASE_URL"]
    assert database_url.startswith("sqlite:")


def test_test_database_guard_rejects_default_application_sqlite_database():
    with pytest.raises(RuntimeError, match="isolated files under /tmp"):
        _validate_test_database_url(
            "sqlite:///business.db",
            set(),
        )


def test_test_database_guard_rejects_sqlite_path_outside_test_directory():
    with pytest.raises(RuntimeError, match="isolated files under /tmp"):
        _validate_test_database_url(
            "sqlite:////var/tmp/not-a-pytest-database.db",
            set(),
        )


def test_test_database_guard_rejects_remote_database():
    with pytest.raises(RuntimeError, match="restricted to SQLite"):
        _validate_test_database_url(
            "postgresql://test-user:test-password@db.example.invalid/test_db",
            set(),
        )


def test_test_database_guard_rejects_application_database_identity():
    application_url = "sqlite:////tmp/botify-app.db"
    with pytest.raises(RuntimeError, match="matches an application database"):
        _validate_test_database_url(
            application_url,
            {application_url},
        )


from database_safety import validate_development_database_target


def test_development_database_guard_allows_explicit_development_host():
    validate_development_database_target(
        "development",
        "postgresql://user:password@dev-db.example.invalid/app",
        "dev-db.example.invalid",
    )


def test_development_database_guard_rejects_unlisted_production_host():
    with pytest.raises(RuntimeError, match="not in DEVELOPMENT_DATABASE_ALLOWED_HOSTS"):
        validate_development_database_target(
            "development",
            "postgresql://user:password@prod-db.example.invalid/app",
            "dev-db.example.invalid",
        )


def test_development_database_guard_rejects_remote_postgres_without_allowlist():
    with pytest.raises(RuntimeError, match="requires DEVELOPMENT_DATABASE_ALLOWED_HOSTS"):
        validate_development_database_target(
            "development",
            "postgresql://user:password@prod-db.example.invalid/app",
            "",
        )


def test_development_database_guard_allows_local_sqlite_without_allowlist():
    validate_development_database_target(
        "development",
        "sqlite:///business.db",
        "",
    )


def test_development_database_guard_does_not_override_staging_or_production():
    validate_development_database_target(
        "staging",
        "postgresql://user:password@staging-db.example.invalid/app",
        "",
    )
    validate_development_database_target(
        "production",
        "postgresql://user:password@prod-db.example.invalid/app",
        "",
    )
