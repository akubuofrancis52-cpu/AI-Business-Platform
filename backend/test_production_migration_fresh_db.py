"""
Fresh-database production migration.

Railway provisions an empty PostgreSQL database, and the pre-deploy
step failed there: the very first migration aborts because the tables
it upgrades do not exist yet.

    The "order" table does not exist. Initialise the database schema first.

That message was always printed by upgrade_phase1_operations_schema.py,
and it was always correct. What was missing was anything that would
create the base schema on a fresh database, so the fix is to run the
idempotent initializer first.

These tests cover two separate things:

    * the runner's plan  - the base initializer is first, for both
      backends, and the existing order is untouched
    * the runner's effect - against a real empty PostgreSQL database,
      the whole plan runs and produces the final schema, twice

The effect test needs a real PostgreSQL. When none is reachable it
skips loudly instead of passing quietly: a skipped test must never be
read as proof that a deployment works.
"""

import os
import subprocess
import sys

import pytest


def _postgres_url():
    """
    A PostgreSQL URL to test against, or None.

    BOTIFY_MIGRATION_TEST_DATABASE_URL is an opt-in: it is a throwaway
    database that the test is allowed to create tables in. The Railway
    production database is never read from this module.
    """

    url = os.environ.get(
        "BOTIFY_MIGRATION_TEST_DATABASE_URL", ""
    ).strip()

    if not url:
        return None

    # This project installs psycopg 3 only, so SQLAlchemy needs the
    # driver named explicitly. The application does the same rewrite
    # for the same reason; a caller may pass either form.
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]

    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[
            len("postgresql://"):
        ]

    return url


def _run(script, database_url, timeout=600):
    environment = dict(os.environ)
    environment["DATABASE_URL"] = database_url

    return subprocess.run(
        [sys.executable, script],
        cwd=str(_BACKEND_DIR),
        env=environment,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parent


# ============================================================
# THE PLAN
# ============================================================

class TestMigrationPlan:

    def test_the_base_schema_initializer_runs_first_on_postgres(self):
        """
        The initializer must be step one. Anywhere else and the first
        upgrade script aborts on a fresh database, exactly as Railway
        reported.
        """

        import run_production_migrations as runner

        postgresql = runner.migrations_for_backend(
            "postgresql"
        )

        assert postgresql[0] == "init_db.py", (
            "the base schema must be created before any migration "
            f"that upgrades it; got {postgresql[:2]}"
        )

    def test_the_base_schema_initializer_runs_first_on_sqlite(self):

        import run_production_migrations as runner

        sqlite_migrations = runner.migrations_for_backend(
            "sqlite"
        )

        assert sqlite_migrations[0] == "init_db.py"

    def test_the_existing_migration_order_is_preserved(self):
        """
        Only the initializer is added. Nothing else moved, and no
        upgrade script was dropped.
        """

        import run_production_migrations as runner

        expected_shared = [
            "upgrade_payment_schema.py",
            "upgrade_phase1_operations_schema.py",
            "upgrade_onboarding_schema.py",
            "upgrade_menu_schema.py",
            "upgrade_menu_import_schema.py",
            "upgrade_password_recovery_schema.py",
            "upgrade_account_recovery_schema.py",
            "upgrade_order_idempotency_schema.py",
        ]

        for backend in ("sqlite", "postgresql"):

            plan = runner.migrations_for_backend(backend)

            assert plan[1:] == (
                expected_shared
                + (
                    runner.SQLITE_MIGRATIONS
                    if backend == "sqlite"
                    else runner.POSTGRESQL_MIGRATIONS
                )
            ), backend

    def test_the_initializer_only_creates_schema_and_seeds_nothing(self):
        """
        A production initializer that also inserted demo rows would
        put fake businesses and fake orders into a live database.
        """

        source = (
            _BACKEND_DIR / "init_db.py"
        ).read_text()

        forbidden = (
            "db.session.add",
            "create_all",
            "seed",
            "demo",
            "test_",
            "sample",
        )

        # create_all is allowed; it is the whole point of the file.
        for token in forbidden:

            if token == "create_all":
                assert token in source, token
                continue

            assert token not in source, (
                f"init_db.py must not contain {token!r}: a "
                f"production initializer inserts no rows"
            )

    def test_every_entry_in_the_plan_is_a_real_file(self):

        import run_production_migrations as runner

        for backend in ("sqlite", "postgresql"):

            for name in runner.migrations_for_backend(backend):

                assert (
                    runner.BACKEND_DIR / name
                ).exists(), f"{backend}: missing {name}"


# ============================================================
# THE EFFECT, ON A REAL EMPTY POSTGRESQL DATABASE
# ============================================================

class TestFreshPostgresDatabase:

    def test_a_completely_empty_database_converges_and_is_idempotent(
        self,
    ):
        """
        The Railway pre-deploy path, end to end:

            empty database -> init_db.py -> every migration -> schema

        run twice, because a deployment that repairs the schema once
        and fails on the next deploy is not a fixed deployment.
        """

        import sqlalchemy

        database_url = _postgres_url()

        if not database_url:
            pytest.skip(
                "BOTIFY_MIGRATION_TEST_DATABASE_URL is not set; "
                "PostgreSQL fresh-database migration NOT VERIFIED "
                "in this run"
            )

        engine = sqlalchemy.create_engine(database_url)
        admin_url = database_url

        try:

            # A genuinely empty database: the schema this test is
            # about must be built from nothing.
            with engine.begin() as connection:

                connection.execute(
                    sqlalchemy.text(
                        "DROP SCHEMA public CASCADE"
                    )
                )
                connection.execute(
                    sqlalchemy.text(
                        "CREATE SCHEMA public"
                    )
                )

            with engine.connect() as connection:

                existing = connection.execute(
                    sqlalchemy.text(
                        "select count(*) from "
                        "information_schema.tables "
                        "where table_schema = 'public'"
                    )
                ).scalar()

            assert existing == 0, (
                "the test database was not empty"
            )

            # ----------------------------------------------------
            # FIRST RUN
            # ----------------------------------------------------

            first = _run(
                "run_production_migrations.py",
                admin_url,
            )

            assert first.returncode == 0, (
                "a fresh database did not converge:\n"
                f"--- stdout ---\n{first.stdout}\n"
                f"--- stderr ---\n{first.stderr}"
            )

            assert "init_db.py completed" in first.stdout

            inspector = sqlalchemy.inspect(engine)
            tables = set(inspector.get_table_names())

            for table in ("business", "order", "payment"):
                assert table in tables, (
                    f"base table {table!r} missing after a fresh "
                    f"migration"
                )

            for table in (
                "order_station",
                "pickup_attempt",
                "order_notification",
            ):
                assert table in tables, table

            order_columns = {
                column["name"]
                for column in inspector.get_columns("order")
            }

            for column in (
                "fulfillment_method",
                "pickup_code_hash",
                "pickup_verified_at",
                "picked_up_at",
            ):
                assert column in order_columns, column

            indexes = {
                index["name"]
                for name in tables
                for index in inspector.get_indexes(name)
            }

            assert "ix_order_fulfillment_method" in indexes

            # The initializer must not have invented business data.
            with engine.connect() as connection:

                for table in ("business", "order", "menu"):
                    count = connection.execute(
                        sqlalchemy.text(
                            f'select count(*) from "{table}"'
                        )
                    ).scalar()

                    assert count == 0, (
                        f"init_db.py inserted rows into {table}"
                    )

            # ----------------------------------------------------
            # SECOND RUN - IDEMPOTENCE
            # ----------------------------------------------------

            second = _run(
                "run_production_migrations.py",
                admin_url,
            )

            assert second.returncode == 0, (
                "running the migrations a second time failed, so "
                "this is not a repeatable deployment:\n"
                f"--- stdout ---\n{second.stdout}\n"
                f"--- stderr ---\n{second.stderr}"
            )

            inspector_after = sqlalchemy.inspect(engine)
            tables_after = set(
                inspector_after.get_table_names()
            )

            assert tables_after == tables, (
                "the second run changed the set of tables"
            )

            with engine.connect() as connection:

                still_empty = connection.execute(
                    sqlalchemy.text(
                        'select count(*) from "order"'
                    )
                ).scalar()

            assert still_empty == 0

        finally:
            engine.dispose()