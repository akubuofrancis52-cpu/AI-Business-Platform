"""
Phase 1.1 schema migration: restaurant onboarding.

Adds, idempotently:

  `business`               description, opening_hours_json,
                           delivery_policy
  `restaurant_onboarding`  (new table) the per-restaurant onboarding
                           pointer: started/resumed step, payment
                           mode, AI test proof, go-live timestamp.

Nothing is dropped, nothing is renamed, no existing row is rewritten.
All new business columns are nullable, so every existing restaurant
keeps working unchanged and can walk through onboarding later.

`delivery_policy` is included here even though it is not a brand new
concept: it was declared on the Business model and created by
`db.create_all()` on a fresh database, but no incremental migration
ever added it to an existing `business` table. Phase 1.1's
pickup-and-delivery step is the first screen that reads *and writes*
that column, and a mapped column that is missing from the table makes
every SELECT of the row fail — so the whole wizard, not just that
step, would 500 on a deployment upgraded from before the column
existed. The onboarding migration is therefore the point at which it
has to be guaranteed.

`restaurant_onboarding.business_id` is UNIQUE so two concurrent
first visits cannot create two disagreeing pointers for one
restaurant.

Both backends are supported (PostgreSQL and SQLite), following the
same pattern as upgrade_phase1_operations_schema.py.
"""

import os
import sys

from sqlalchemy import create_engine, inspect, text


BUSINESS_COLUMNS = {
    "description": {
        "postgresql": "VARCHAR(500)",
        "sqlite": "VARCHAR(500)",
    },
    "opening_hours_json": {
        "postgresql": "TEXT",
        "sqlite": "TEXT",
    },
    "delivery_policy": {
        "postgresql": "TEXT",
        "sqlite": "TEXT",
    },
}


RESTAURANT_ONBOARDING_TABLE = """
CREATE TABLE {name} (
    id SERIAL PRIMARY KEY,
    business_id INTEGER NOT NULL UNIQUE REFERENCES business(id),
    started_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    current_step VARCHAR(40) NOT NULL DEFAULT 'restaurant-info',
    payment_mode VARCHAR(20),
    ai_test_passed_at TIMESTAMP WITH TIME ZONE,
    went_live_at TIMESTAMP WITH TIME ZONE
)
"""

RESTAURANT_ONBOARDING_TABLE_SQLITE = """
CREATE TABLE {name} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id INTEGER NOT NULL UNIQUE REFERENCES business(id),
    started_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    current_step VARCHAR(40) NOT NULL DEFAULT 'restaurant-info',
    payment_mode VARCHAR(20),
    ai_test_passed_at DATETIME,
    went_live_at DATETIME
)
"""

NEW_TABLES = {
    "restaurant_onboarding": (
        RESTAURANT_ONBOARDING_TABLE,
        RESTAURANT_ONBOARDING_TABLE_SQLITE,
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
    print("BOTIFY AI — PHASE 1.1 RESTAURANT ONBOARDING MIGRATION")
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

    if "business" not in tables:
        raise RuntimeError(
            'The "business" table does not exist. Initialise the '
            "schema before running this migration."
        )

    # ----------------------------------------------------
    # business
    # ----------------------------------------------------

    with engine.begin() as conn:
        _add_columns(
            conn,
            "business",
            BUSINESS_COLUMNS,
            backend,
            inspector,
        )

    # ----------------------------------------------------
    # new table
    # ----------------------------------------------------

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())

    with engine.begin() as conn:
        for name, (pg_ddl, sqlite_ddl) in NEW_TABLES.items():
            if name in tables:
                print(f"✓ table {name} already exists.")
                continue

            ddl = pg_ddl if backend == "postgresql" else sqlite_ddl

            conn.execute(
                text(ddl.format(name=name))
            )
            print(f"  ✓ table {name} created")

    # ----------------------------------------------------
    # verify
    # ----------------------------------------------------

    print()
    print("=== VERIFYING SCHEMA ===")

    inspector = inspect(engine)

    business_columns = {
        column["name"]
        for column in inspector.get_columns("business")
    }

    missing = [
        name
        for name in BUSINESS_COLUMNS
        if name not in business_columns
    ]

    if missing:
        raise RuntimeError(
            "Verification failed: business is still missing "
            + ", ".join(missing)
        )

    print(
        f"✓ business has all {len(BUSINESS_COLUMNS)} new columns."
    )

    for name in NEW_TABLES:
        if name not in inspector.get_table_names():
            raise RuntimeError(
                f"Verification failed: table {name} is missing."
            )

        onboarding_columns = {
            column["name"]
            for column in inspector.get_columns(name)
        }

        expected = {
            "id",
            "business_id",
            "started_at",
            "updated_at",
            "current_step",
            "payment_mode",
            "ai_test_passed_at",
            "went_live_at",
        }

        still_missing = expected - onboarding_columns

        if still_missing:
            raise RuntimeError(
                f"Verification failed: table {name} is missing "
                + ", ".join(sorted(still_missing))
            )

        print(f"✓ table {name} present with all columns.")

    print()
    print("Phase 1.1 restaurant onboarding migration completed.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(migrate())
    except Exception as exc:  # noqa: BLE001
        print()
        print(f"MIGRATION FAILED: {exc}")
        sys.exit(1)
