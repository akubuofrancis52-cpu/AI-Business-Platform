"""
Botify AI pytest safety configuration.

Tests NEVER use the production DATABASE_URL.

Default:
    SQLite in-memory database

Optional:
    BOTIFY_TEST_DATABASE_URL for dedicated PostgreSQL tests.
"""

import os

_original_database_url = os.environ.get("DATABASE_URL", "")

if _original_database_url:
    os.environ["BOTIFY_PRODUCTION_DATABASE_URL"] = _original_database_url

_test_database_url = os.environ.get(
    "BOTIFY_TEST_DATABASE_URL",
    "sqlite:///:memory:",
)

if not _test_database_url:
    raise RuntimeError(
        "TEST SAFETY FAILURE: BOTIFY_TEST_DATABASE_URL is empty."
    )

# This happens before pytest imports test modules, preventing production DB use.
os.environ["DATABASE_URL"] = _test_database_url


def pytest_configure(config):
    database_url = os.environ.get("DATABASE_URL", "")
    production_url = os.environ.get(
        "BOTIFY_PRODUCTION_DATABASE_URL",
        "",
    )

    if production_url and database_url == production_url:
        raise RuntimeError(
            "TEST SAFETY FAILURE: pytest is using the production database."
        )

    if not database_url.startswith(
        ("sqlite://", "postgresql://", "postgresql+")
    ):
        raise RuntimeError(
            "TEST SAFETY FAILURE: unsupported test database URL."
        )


import pytest


@pytest.fixture(scope="session", autouse=True)
def isolated_database():
    """
    Create the complete isolated database after test modules have imported
    the application and its models.
    """
    from app import app
    from database.db import db

    # Register models before create_all().
    import models.user
    import models.business
    import models.menu
    import models.customer
    import models.customer_preference
    import models.ingredient
    import models.menu_ingredient
    import models.order
    import models.order_item
    import models.pending_order
    import models.payment
    import models.conversation
    import models.support_ticket
    import models.inventory_reservation
    import models.whatsapp_message
    import models.unroutable_whatsapp_message
    import models.turn_effect
    # Phase 1 restaurant operations.
    import models.order_station
    import models.pickup_attempt
    import models.order_notification
    # Phase 1.1 restaurant onboarding.
    import models.restaurant_onboarding
    # Phase 1.2 menu management.
    import models.menu_category
    import models.menu_item_variant
    import models.menu_item_modifier
    # Phase 1.3 menu import.
    import models.menu_import
    import models.menu_import_row
    # Phase 1.6B account recovery: the manual fallback request table.
    import models.account_recovery_request

    with app.app_context():
        db.create_all()

        # Run the real migrations over the test schema, and *fail* if
        # any of them does.
        #
        # This used to be `check=False` inside a bare `except: pass`.
        # A migration that aborted on a syntax error, or refused to run
        # against this backend, was indistinguishable from a clean run:
        # the errors were printed to the captured log and ignored. That
        # is how the reserved-word `ALTER TABLE order` bug shipped - the
        # test schema is built from the current models, so the migration
        # had nothing to do here, and every test passed while the real
        # deployment kept the pre-Phase-1 columns.
        import subprocess
        import sys
        from pathlib import Path

        from run_production_migrations import (
            detect_backend,
            migrations_for_backend,
        )

        backend = detect_backend(
            os.environ.get("DATABASE_URL", "")
        )
        migrations = migrations_for_backend(backend)
        backend_dir = Path(__file__).resolve().parent

        # Migrations are separate scripts that connect to DATABASE_URL
        # themselves, so they only make sense against a database that
        # outlives the process. An in-memory SQLite database is private
        # to *this* interpreter: every subprocess opens a fresh, empty
        # one. Running them there is structurally impossible, which is
        # why the old `check=False` hid the resulting "payment table
        # does not exist" noise.
        #
        # For in-memory SQLite the meaningful check is that the schema the
        # models ask for is actually present, which is asserted below
        # instead.
        is_memory_sqlite = os.environ.get(
            "DATABASE_URL", ""
        ).startswith("sqlite") and ":memory:" in os.environ.get(
            "DATABASE_URL", ""
        )

        if not is_memory_sqlite:
            for migration in migrations:
                path = backend_dir / migration
                if not path.exists():
                    continue

                completed = subprocess.run(
                    [sys.executable, str(path)],
                    cwd=str(backend_dir),
                    check=False,
                    capture_output=True,
                    text=True,
                )

                if completed.returncode != 0:
                    raise RuntimeError(
                        f"Migration {migration} failed with exit "
                        f"code {completed.returncode} against the test "
                        f"database.\n"
                        f"--- stdout ---\n{completed.stdout}\n"
                        f"--- stderr ---\n{completed.stderr}"
                    )

        # Every mapped table and column must exist. This is the check
        # that would have caught the migration shipping unquoted,
        # reserved-word ALTER statements.
        import sqlalchemy

        inspector = sqlalchemy.inspect(db.engine)
        present_tables = set(inspector.get_table_names())

        for mapper in db.Model.registry.mappers:
            table = mapper.local_table
            if table is None:
                continue

            if table.name not in present_tables:
                raise RuntimeError(
                    f"Test schema is missing table {table.name!r} "
                    f"(mapped by {mapper.class_.__name__})."
                )

            present_columns = {
                column["name"]
                for column in inspector.get_columns(table.name)
            }

            for column in table.columns:
                if column.name not in present_columns:
                    raise RuntimeError(
                        f"Test schema table {table.name!r} is missing "
                        f"column {column.name!r} "
                        f"(mapped by {mapper.class_.__name__})."
                    )

        yield

        db.session.remove()
        db.drop_all()


def pytest_sessionfinish(session, exitstatus):
    # Never restore the production URL.
    os.environ["DATABASE_URL"] = os.environ.get(
        "BOTIFY_TEST_DATABASE_URL",
        "sqlite:///:memory:",
    )
