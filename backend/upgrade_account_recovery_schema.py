"""
Phase 1.6B schema migration: account recovery (forgotten email).

Adds, idempotently, two things:

1. Five nullable columns to `user` — the staged email-change state,
   shaped exactly like Phase 1.6A's reset columns:

     pending_email              the proposed address (never live here
                                until confirmed)
     email_change_token_hash    salted PBKDF2 digest of the outstanding
                                confirmation token. Never the token.
     email_change_token_salt    per-token salt for the digest above.
     email_change_expires_at    when the outstanding link stops working.
     email_updated_at           when the address last changed (audit).

2. One table, `account_recovery_request` — the auditable record of the
   manual fallback for an owner who has lost the address AND the
   password (see models/account_recovery_request.py for why no
   self-service channel can serve that case).

Nothing is dropped, nothing is renamed, no existing row is rewritten,
and no row is seeded. Every column is nullable, so every existing
account keeps working unchanged: five NULLs are exactly the state that
refuses an email-change token, the correct state for an account that
has not asked to change anything.

Both backends are supported, following upgrade_password_recovery_schema.py
exactly. The migration refuses to run when `user` does not exist rather
than creating it, and it never creates `user`'s columns implicitly.
"""

import os
import sys

from sqlalchemy import create_engine, inspect, text


USER_COLUMNS = {
    "pending_email": {
        "postgresql": "VARCHAR(120)",
        "sqlite": "VARCHAR(120)",
    },
    "email_change_token_hash": {
        "postgresql": "VARCHAR(255)",
        "sqlite": "VARCHAR(255)",
    },
    "email_change_token_salt": {
        "postgresql": "VARCHAR(255)",
        "sqlite": "VARCHAR(255)",
    },
    "email_change_expires_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
    "email_updated_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
}


# DDL for the one new table. `{quoted_user}` is substituted with the
# dialect-quoted `user` identifier, because `user` is reserved on
# PostgreSQL (the same problem upgrade_onboarding_schema.py solves for
# `order`, and upgrade_password_recovery_schema.py solves for the
# columns on `user` itself).
RECOVERY_REQUEST_TABLE = """
CREATE TABLE IF NOT EXISTS account_recovery_request (
    id {serial} PRIMARY KEY,
    reference VARCHAR(40) NOT NULL UNIQUE,
    user_id INTEGER REFERENCES {quoted_user}(id),
    name VARCHAR(100),
    contact_hint VARCHAR(200),
    restaurant_hint VARCHAR(150),
    details TEXT,
    status VARCHAR(20) NOT NULL DEFAULT 'open',
    resolution_note TEXT,
    handled_by INTEGER REFERENCES {quoted_user}(id),
    handled_at {timestamptz},
    request_ip VARCHAR(60),
    created_at {timestamptz} NOT NULL,
    updated_at {timestamptz} NOT NULL
)
"""

RECOVERY_REQUEST_INDEXES = (
    "ix_account_recovery_request_reference",
    "ix_account_recovery_request_user_id",
    "ix_account_recovery_request_status",
    "ix_account_recovery_request_created_at",
)

# The reference index is UNIQUE (it mirrors the column constraint, so
# lookups on the public reference code are indexed too); the rest are
# plain.
INDEX_DDL = {
    "ix_account_recovery_request_reference": (
        "CREATE UNIQUE INDEX IF NOT EXISTS "
        "ix_account_recovery_request_reference "
        "ON account_recovery_request (reference)"
    ),
    "ix_account_recovery_request_user_id": (
        "CREATE INDEX IF NOT EXISTS "
        "ix_account_recovery_request_user_id "
        "ON account_recovery_request (user_id)"
    ),
    "ix_account_recovery_request_status": (
        "CREATE INDEX IF NOT EXISTS "
        "ix_account_recovery_request_status "
        "ON account_recovery_request (status)"
    ),
    "ix_account_recovery_request_created_at": (
        "CREATE INDEX IF NOT EXISTS "
        "ix_account_recovery_request_created_at "
        "ON account_recovery_request (created_at)"
    ),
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


def _create_recovery_request_table(conn, backend, inspector):
    tables = set(inspector.get_table_names())

    if "account_recovery_request" in tables:
        print("✓ table account_recovery_request already exists.")
    else:

        ddl = RECOVERY_REQUEST_TABLE.format(
            serial=(
                "SERIAL"
                if backend == "postgresql"
                else "INTEGER"
            ),
            quoted_user=_quote(conn, "user"),
            timestamptz=(
                "TIMESTAMP WITH TIME ZONE"
                if backend == "postgresql"
                else "DATETIME"
            ),
        )

        # SQLite needs the autoincrement form: INTEGER PRIMARY KEY
        # without AUTOINCREMENT still autoincrements, so plain INTEGER
        # PRIMARY KEY is sufficient and portable here.
        conn.execute(text(ddl))
        print("  ✓ table account_recovery_request created")

    existing_indexes = {
        row[0]
        for row in conn.execute(
            text(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'index'"
                if backend == "sqlite"
                else "SELECT indexname FROM pg_indexes "
                "WHERE tablename = 'account_recovery_request'"
            )
        ).fetchall()
    }

    for index in RECOVERY_REQUEST_INDEXES:
        if index in existing_indexes:
            print(f"  ✓ index {index} already exists.")
            continue

        conn.execute(text(INDEX_DDL[index]))
        print(f"  ✓ index {index} created")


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
    print("BOTIFY AI — PHASE 1.6B ACCOUNT RECOVERY MIGRATION")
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

        _create_recovery_request_table(
            conn,
            backend,
            inspect(engine),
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
        f"✓ user has all {len(USER_COLUMNS)} account recovery "
        "columns."
    )

    if "account_recovery_request" not in set(
        inspector.get_table_names()
    ):
        raise RuntimeError(
            "Verification failed: account_recovery_request table "
            "is missing."
        )

    table_columns = {
        column["name"]
        for column in inspector.get_columns(
            "account_recovery_request"
        )
    }

    required_columns = {
        "id",
        "reference",
        "user_id",
        "name",
        "contact_hint",
        "restaurant_hint",
        "details",
        "status",
        "resolution_note",
        "handled_by",
        "handled_at",
        "request_ip",
        "created_at",
        "updated_at",
    }

    table_missing = required_columns - table_columns

    if table_missing:
        raise RuntimeError(
            "Verification failed: account_recovery_request is "
            "missing " + ", ".join(sorted(table_missing))
        )

    print(
        "✓ table account_recovery_request present with all "
        f"{len(required_columns)} columns."
    )
    print()
    print("Phase 1.6B account recovery migration completed.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(migrate())
    except Exception as exc:  # noqa: BLE001
        print()
        print(f"MIGRATION FAILED: {exc}")
        sys.exit(1)
