"""
Phase 1.5 schema migration: manual-create idempotency.

Adds, idempotently, to `order`:

  idempotency_key    a nullable VARCHAR(64) holding the random,
                     single-use key a manual create form carries.

and one unique index over (business_id, idempotency_key).

Nothing is dropped, nothing is renamed, no existing row is rewritten,
and no row is seeded. The column is nullable, so every existing order
keeps working with no data migration at all; because NULLs are distinct
in both SQLite and PostgreSQL, any number of key-less orders — every
order written before this migration, and every order written by the AI
or the order station afterwards — coexist under the unique index.

The index is scoped to the business on purpose: the same key presented
to a different restaurant is a different order, so one tenant's row can
never collide with another's, and a forged key can only ever affect the
business that would have accepted the write anyway.

Both backends are supported (PostgreSQL and SQLite), following the same
pattern as upgrade_password_recovery_schema.py. The migration refuses to
run when `order` does not exist rather than creating it, so it cannot
paper over an uninitialised database.
"""

import os
import sys

from sqlalchemy import create_engine, inspect, text


ORDER_COLUMNS = {
    "idempotency_key": {
        "postgresql": "VARCHAR(64)",
        "sqlite": "VARCHAR(64)",
    },
}

#: (index name, table, columns, unique). One entry, mirroring the
#: index the ORM declares in models/order.py, so a fresh database
#: created from the model and a migrated database end up with the
#: same object under the same name.
INDEX = (
    "uq_order_business_idempotency_key",
    "order",
    ("business_id", "idempotency_key"),
)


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
    print("BOTIFY AI — PHASE 1.5 ORDER IDEMPOTENCY MIGRATION")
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

    if "order" not in tables:
        raise RuntimeError(
            'The "order" table does not exist. Initialise the '
            "schema before running this migration."
        )

    # ----------------------------------------------------
    # column
    # ----------------------------------------------------

    with engine.begin() as conn:
        _add_columns(
            conn,
            "order",
            ORDER_COLUMNS,
            backend,
            inspector,
        )

    # ----------------------------------------------------
    # unique index (both backends support IF NOT EXISTS)
    # ----------------------------------------------------

    name, table, columns = INDEX

    with engine.begin() as conn:
        quoted_columns = ", ".join(
            _quote(conn, column) for column in columns
        )

        conn.execute(
            text(
                f"CREATE UNIQUE INDEX IF NOT EXISTS "
                f"{_quote(conn, name)} ON {_quote(conn, table)} "
                f"({quoted_columns})"
            )
        )

    print(f"  ✓ index {name} ensured")

    # ----------------------------------------------------
    # verify
    # ----------------------------------------------------

    print()
    print("=== VERIFYING SCHEMA ===")

    inspector = inspect(engine)

    order_columns = {
        column["name"]
        for column in inspector.get_columns("order")
    }

    still_missing = set(ORDER_COLUMNS) - order_columns

    if still_missing:
        raise RuntimeError(
            "Verification failed: order is still missing "
            + ", ".join(sorted(still_missing))
        )

    print(
        f"✓ order has all {len(ORDER_COLUMNS)} idempotency column(s)."
    )

    index_names = {
        index["name"]
        for index in inspector.get_indexes(table)
    }

    if name not in index_names:
        raise RuntimeError(
            "Verification failed: unique index "
            f"{name} is missing."
        )

    print(f"✓ unique index {name} present.")
    print()
    print("Phase 1.5 order idempotency migration completed.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(migrate())
    except Exception as exc:  # noqa: BLE001
        print()
        print(f"MIGRATION FAILED: {exc}")
        sys.exit(1)
