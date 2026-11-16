"""
Run all explicit production database migrations in order.

This script is intentionally separate from app startup so multiple
Gunicorn workers never race to perform schema migrations.

The list is per-backend on purpose. A single ordered list that mixes
PostgreSQL-only and SQLite migrations cannot work on either database:
the runner stops at the first migration that refuses the backend, so
on SQLite it aborted before reaching the SQLite migration, and on
PostgreSQL it would abort before reaching the PostgreSQL-only ones.
A deployment silently keeps its old schema and fails turns at runtime
instead of at migration time.
"""

import os
import subprocess
import sys
from pathlib import Path


BACKEND_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------
# BASE SCHEMA
# ---------------------------------------------------------
#
# Every upgrade_* script below is an *incremental* migration: they add
# columns, indexes and constraints to tables they expect to already
# exist, and they say so and refuse when the table is absent ("The
# 'order' table does not exist. Initialise the database schema
# first.").
#
# Against a brand new PostgreSQL database - which is what Railway
# provisions - none of those tables exist, so the very first migration
# aborted and the deployment failed with a schema error rather than a
# migration error. The base schema has to be created before anything
# can be upgraded.
#
# init_db.py is exactly that initializer and nothing more: it imports
# the app and calls db.create_all(). It seeds no data, inserts no demo
# rows and touches no business state. db.create_all() is create-if-
# missing, so running it against an existing deployment changes no
# column and no row, which is what makes it safe to put first on every
# deployment rather than only on empty ones.
BASE_SCHEMA_MIGRATION = "init_db.py"

SHARED_MIGRATIONS = [
    "upgrade_payment_schema.py",
    # Phase 1 restaurant operations: fulfillment, pickup verification,
    # order station, notification ledger. Supports both backends.
    "upgrade_phase1_operations_schema.py",
    # Phase 1.1 restaurant onboarding: profile/hours columns and the
    # onboarding pointer table. Supports both backends.
    "upgrade_onboarding_schema.py",
    # Phase 1.2 menu management: categories, variants, extras, item
    # availability/archive/order columns. Supports both backends.
    "upgrade_menu_schema.py",
    # Phase 1.3 menu import: staged import batches and their proposed
    # rows. Adds no column to `menu`; imports stage first and publish
    # through the Phase 1.2 menu service only after owner approval.
    "upgrade_menu_import_schema.py",
    # Phase 1.6A password recovery: the four nullable password-reset
    # columns on `user`. Supports both backends. Adds no table and
    # rewrites no row.
    "upgrade_password_recovery_schema.py",
    # Phase 1.6B account recovery: five nullable email-change columns
    # on `user` plus the `account_recovery_request` table for the
    # manual identity-verification fallback. Supports both backends.
    # Adds no column to an existing table other than `user`'s five
    # nullables, and rewrites no row.
    "upgrade_account_recovery_schema.py",
    # Phase 1.5 manual-create idempotency: one nullable key column on
    # `order` plus a business-scoped unique index. Supports both
    # backends. Adds no table and rewrites no row.
    "upgrade_order_idempotency_schema.py",
]

POSTGRESQL_MIGRATIONS = [
    "upgrade_whatsapp_message_schema.py",
    "upgrade_turn_effect_schema.py",
    "upgrade_whatsapp_message_lease_schema.py",
]

SQLITE_MIGRATIONS = [
    # db.create_all() never runs against a deployed file, so without
    # this step a live SQLite deployment keeps a stale schema and
    # fails ordinary (including voice) turns at runtime.
    "upgrade_sqlite_deployment_schema.py",
]

POSTGRESQL_URL_PREFIXES = (
    "postgres://",
    "postgresql://",
    "postgresql+",
)


def detect_backend(database_url):
    """
    Decide which migration set this database needs.

    An unset or unrecognised DATABASE_URL is treated as PostgreSQL,
    which is the historical behaviour of this script and the safer of
    the two: the PostgreSQL migrations are the ones that refuse to
    guess.
    """

    if not database_url:
        return "postgresql"

    if database_url.startswith("sqlite:"):
        return "sqlite"

    if database_url.startswith(POSTGRESQL_URL_PREFIXES):
        return "postgresql"

    raise SystemExit(
        "Refusing to run migrations: DATABASE_URL has an "
        f"unrecognised backend: {database_url!r}"
    )


def migrations_for_backend(backend):
    migrations = [BASE_SCHEMA_MIGRATION] + list(SHARED_MIGRATIONS)

    if backend == "sqlite":
        return migrations + SQLITE_MIGRATIONS

    return migrations + POSTGRESQL_MIGRATIONS


def main():
    backend = detect_backend(
        os.environ.get("DATABASE_URL", "")
    )

    migrations = migrations_for_backend(backend)

    print("=" * 64)
    print("BOTIFY AI — PRODUCTION DATABASE MIGRATIONS")
    print("=" * 64)
    print(f"Database backend: {backend}")
    print(f"Migrations to run: {len(migrations)}")

    for migration in migrations:
        path = BACKEND_DIR / migration

        if not path.exists():
            raise FileNotFoundError(
                f"Migration not found: {path}"
            )

        print()
        print(f">>> Running {migration}")

        result = subprocess.run(
            [sys.executable, str(path)],
            cwd=str(BACKEND_DIR),
            check=False,
        )

        if result.returncode != 0:
            raise SystemExit(
                f"Migration failed: {migration} "
                f"(exit code {result.returncode})"
            )

        print(f"✓ {migration} completed")

    print()
    print("=" * 64)
    print("✓ ALL PRODUCTION MIGRATIONS COMPLETED")
    print("=" * 64)


if __name__ == "__main__":
    main()
