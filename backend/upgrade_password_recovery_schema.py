"""
Phase 1.6A schema migration: password recovery.

Adds, idempotently, four nullable columns to `user`:

  password_reset_token_hash    salted PBKDF2 digest of the outstanding
                               reset token. Never the token itself.
  password_reset_token_salt    per-token salt for the digest above.
  password_reset_issued_at     when the current link was issued.
  password_reset_expires_at    when the current link stops working.

Nothing is dropped, nothing is renamed, no existing row is rewritten,
and no row is seeded. Every column is nullable, so every existing
account - including the demo account - keeps working with no data
migration at all: an account with four NULLs is exactly the state that
refuses a reset token, which is the correct state for an account nobody
has asked to recover.

Single-use invalidation comes from these columns rather than from a new
table. Only one reset link is ever outstanding per account, so a single
row of state is enough; see services/auth/password_reset.py.

Both backends are supported (PostgreSQL and SQLite), following the same
pattern as upgrade_onboarding_schema.py. The migration refuses to run
when `user` does not exist rather than creating it, so it cannot paper
over an uninitialised database.
"""

import os
import sys

from sqlalchemy import create_engine, inspect, text


USER_COLUMNS = {
    "password_reset_token_hash": {
        "postgresql": "VARCHAR(255)",
        "sqlite": "VARCHAR(255)",
    },
    "password_reset_token_salt": {
        "postgresql": "VARCHAR(255)",
        "sqlite": "VARCHAR(255)",
    },
    "password_reset_issued_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
    "password_reset_expires_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
}


def get_database_url():
    url = os.environ.get("DATABASE_URL")

    if not url:
        raise RuntimeError(
            "DATABASE_URL is not set. Refusing to run migration."
        )

    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]

    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]

    return url


def is_postgres(database_url):
    return database_url.startswith(
        ("postgresql://", "postgresql+")
    )


def _quote(conn, identifier):
    return conn.dialect.identifier_preparer.quote(identifier)


def _add_columns(conn, table, definitions, backend, inspector):
    existing = {
        column["name"]
        for column in inspector.get_columns(table)
    }

    missing = [
        name
        for name in definitions
        if name not in existing
    ]

    if not missing:
        print(f"✓ {table} already has all columns.")
        return 0

    print(
        f"Adding {len(missing)} column(s) to {table}: "
        + ", ".join(missing)
    )

    quoted_table = _quote(conn, table)

    for name in missing:
        conn.execute(
            text(
                f"ALTER TABLE {quoted_table} "
                f"ADD COLUMN {_quote(conn, name)} "
                f"{definitions[name][backend]}"
            )
        )
        print(f"  ✓ {name}")

    return len(missing)


def migrate():
    database_url = get_database_url()

    if is_postgres(database_url):
        backend = "postgresql"
    elif database_url.startswith("sqlite"):
        backend = "sqlite"
    else:
        raise RuntimeError(
            "Refusing to run this migration against an "
            f"unrecognised database: "
            f"{database_url.split(':', 1)[0]}"
        )

    print("=" * 64)
    print("BOTIFY AI — PHASE 1.6A PASSWORD RECOVERY MIGRATION")
    print("=" * 64)
    print()
    print(f"Backend: {backend}")
    print()

    engine = create_engine(
        database_url,
        pool_pre_ping=True,
    )

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())

    if "user" not in tables:
        raise RuntimeError(
            'The "user" table does not exist. Initialise the '
            "schema before running this migration."
        )

    with engine.begin() as conn:
        _add_columns(
            conn,
            "user",
            USER_COLUMNS,
            backend,
            inspector,
        )

    # ----------------------------------------------------
    # verify
    # ----------------------------------------------------

    print()
    print("=== VERIFYING SCHEMA ===")

    inspector = inspect(engine)

    user_columns = {
        column["name"]
        for column in inspector.get_columns("user")
    }

    still_missing = set(USER_COLUMNS) - user_columns

    if still_missing:
        raise RuntimeError(
            "Verification failed: user is still missing "
            + ", ".join(sorted(still_missing))
        )

    print(
        f"✓ user has all {len(USER_COLUMNS)} password recovery "
        "columns."
    )
    print()
    print("Phase 1.6A password recovery migration completed.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(migrate())
    except Exception as exc:  # noqa: BLE001
        print()
        print(f"MIGRATION FAILED: {exc}")
        sys.exit(1)
