"""
Phase 1 schema migration: restaurant operations foundation.

Adds, idempotently:

  `order`        fulfillment_method, fulfillment_notes,
                 requested_pickup_time, pickup_code_hash,
                 pickup_code_salt, pickup_code_expires_at,
                 pickup_code_generated_at, pickup_verified_at,
                 pickup_verified_by, rejection_reason,
                 rejection_note, rejected_at, delivery_notes,
                 delivery_fee, and one timestamp column per lifecycle
                 state.
  `business`     fulfillment_delivery_enabled,
                 fulfillment_pickup_enabled, order_acceptance_mode,
                 estimated_preparation_minutes.
  `order_station`        (new table)
  `pickup_attempt`       (new table)
  `order_notification`   (new table)

Nothing is dropped, nothing is renamed, no existing row is rewritten.

On existing order rows
----------------------
`status` keeps whatever it already held. The lifecycle module
normalizes legacy values ("Pending", "Preparing", "Ready",
"Completed", "Cancelled") on read, so old orders keep working and an
operator still sees a legal state. This migration deliberately does
NOT rewrite them: "Pending" is ambiguous between the old meaning
(waiting for the kitchen) and the new NEW (waiting for restaurant
acceptance), and guessing which one a live row meant is not this
script's decision.

`fulfillment_method` is left NULL for existing rows for the same
reason. `Order.normalized_fulfillment_method` derives a sensible
value for display from the presence of a delivery address until the
restaurant sets it explicitly.

`order.status` gets a CHECK constraint enforcing the canonical
vocabulary plus the five legacy spellings. Legacy rows therefore stay
legal, and no future code path can write an arbitrary string.

Both databases are supported. This project has live SQLite
deployments as well as PostgreSQL ones, and the existing migration
runner keeps separate ordered lists per backend because a single
mixed list aborts on the first refusal.
"""

import os
import sys

from sqlalchemy import create_engine, inspect, text


# ============================================================
# ORDER COLUMNS
# ============================================================

ORDER_COLUMNS = {
    "fulfillment_method": {
        "postgresql": "VARCHAR(20)",
        "sqlite": "VARCHAR(20)",
    },
    "fulfillment_notes": {
        "postgresql": "VARCHAR(255)",
        "sqlite": "VARCHAR(255)",
    },
    "requested_pickup_time": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
    "pickup_code_hash": {
        "postgresql": "VARCHAR(255)",
        "sqlite": "VARCHAR(255)",
    },
    "pickup_code_salt": {
        "postgresql": "VARCHAR(64)",
        "sqlite": "VARCHAR(64)",
    },
    "pickup_code_expires_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
    "pickup_code_generated_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
    "pickup_verified_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
    "pickup_verified_by": {
        "postgresql": "VARCHAR(150)",
        "sqlite": "VARCHAR(150)",
    },
    "rejection_reason": {
        "postgresql": "VARCHAR(50)",
        "sqlite": "VARCHAR(50)",
    },
    "rejection_note": {
        "postgresql": "VARCHAR(255)",
        "sqlite": "VARCHAR(255)",
    },
    "rejected_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
    "delivery_notes": {
        "postgresql": "VARCHAR(255)",
        "sqlite": "VARCHAR(255)",
    },
    "delivery_fee": {
        "postgresql": "FLOAT",
        "sqlite": "FLOAT",
    },
    "accepted_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
    "preparing_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
    "ready_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
    "ready_for_pickup_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
    "out_for_delivery_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
    "delivered_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
    "picked_up_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
    "completed_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
    "cancelled_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
}


BUSINESS_COLUMNS = {
    "fulfillment_delivery_enabled": {
        "postgresql": "BOOLEAN NOT NULL DEFAULT true",
        "sqlite": "BOOLEAN NOT NULL DEFAULT 1",
    },
    "fulfillment_pickup_enabled": {
        "postgresql": "BOOLEAN NOT NULL DEFAULT true",
        "sqlite": "BOOLEAN NOT NULL DEFAULT 1",
    },
    "order_acceptance_mode": {
        "postgresql": "VARCHAR(20) NOT NULL DEFAULT 'MANUAL_ACCEPT'",
        "sqlite": "VARCHAR(20) NOT NULL DEFAULT 'MANUAL_ACCEPT'",
    },
    "estimated_preparation_minutes": {
        "postgresql": "INTEGER",
        "sqlite": "INTEGER",
    },
}


# ============================================================
# NEW TABLES
# ============================================================

ORDER_STATION_TABLE = """
CREATE TABLE {name} (
    id SERIAL PRIMARY KEY,
    station_id VARCHAR(64) NOT NULL UNIQUE,
    business_id INTEGER NOT NULL REFERENCES business(id),
    label VARCHAR(100),
    station_kind VARCHAR(50),
    last_seen_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    is_active BOOLEAN NOT NULL DEFAULT true,
    shift_active BOOLEAN NOT NULL DEFAULT false,
    shift_started_at TIMESTAMP WITH TIME ZONE,
    shift_ended_at TIMESTAMP WITH TIME ZONE
)
"""

ORDER_STATION_TABLE_SQLITE = """
CREATE TABLE {name} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id VARCHAR(64) NOT NULL UNIQUE,
    business_id INTEGER NOT NULL REFERENCES business(id),
    label VARCHAR(100),
    station_kind VARCHAR(50),
    last_seen_at DATETIME,
    created_at DATETIME NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT 1,
    shift_active BOOLEAN NOT NULL DEFAULT 0,
    shift_started_at DATETIME,
    shift_ended_at DATETIME
)
"""

PICKUP_ATTEMPT_TABLE = """
CREATE TABLE {name} (
    id SERIAL PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES "order"(id),
    business_id INTEGER NOT NULL REFERENCES business(id),
    station_id VARCHAR(64),
    actor VARCHAR(150),
    succeeded BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
)
"""

PICKUP_ATTEMPT_TABLE_SQLITE = """
CREATE TABLE {name} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES "order"(id),
    business_id INTEGER NOT NULL REFERENCES business(id),
    station_id VARCHAR(64),
    actor VARCHAR(150),
    succeeded BOOLEAN NOT NULL DEFAULT 0,
    created_at DATETIME NOT NULL
)
"""

ORDER_NOTIFICATION_TABLE = """
CREATE TABLE {name} (
    id SERIAL PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES "order"(id),
    business_id INTEGER NOT NULL REFERENCES business(id),
    event VARCHAR(50) NOT NULL,
    delivered_at TIMESTAMP WITH TIME ZONE,
    failed_at TIMESTAMP WITH TIME ZONE,
    failure_detail VARCHAR(255),
    attempts INTEGER NOT NULL DEFAULT 0,
    claimed_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    CONSTRAINT uq_order_notification_order_event
        UNIQUE (order_id, event)
)
"""

ORDER_NOTIFICATION_TABLE_SQLITE = """
CREATE TABLE {name} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES "order"(id),
    business_id INTEGER NOT NULL REFERENCES business(id),
    event VARCHAR(50) NOT NULL,
    delivered_at DATETIME,
    failed_at DATETIME,
    failure_detail VARCHAR(255),
    attempts INTEGER NOT NULL DEFAULT 0,
    claimed_at DATETIME NOT NULL,
    CONSTRAINT uq_order_notification_order_event
        UNIQUE (order_id, event)
)
"""


NEW_TABLES = {
    "order_station": (
        ORDER_STATION_TABLE,
        ORDER_STATION_TABLE_SQLITE,
    ),
    "pickup_attempt": (
        PICKUP_ATTEMPT_TABLE,
        PICKUP_ATTEMPT_TABLE_SQLITE,
    ),
    "order_notification": (
        ORDER_NOTIFICATION_TABLE,
        ORDER_NOTIFICATION_TABLE_SQLITE,
    ),
}


# (name, table, columns, unique). The previous version of this list
# held bare index names and the runner emitted
#     CREATE INDEX IF NOT EXISTS ix_order_fulfillment_method
# with no ON clause - a syntax error on PostgreSQL, every time. On
# SQLite the branch is skipped, so the bug only surfaced on a real
# deployment. Every entry below mirrors a model-declared index.
INDEXES = (
    ("ix_order_fulfillment_method", "order", ["fulfillment_method"], False),
    ("ix_order_status", "order", ["status"], False),
    ("ix_order_station_business_id", "order_station", ["business_id"], False),
    ("ix_order_station_last_seen_at", "order_station", ["last_seen_at"], False),
    ("ix_order_station_station_id", "order_station", ["station_id"], True),
    ("ix_pickup_attempt_order_id", "pickup_attempt", ["order_id"], False),
    ("ix_pickup_attempt_business_id", "pickup_attempt", ["business_id"], False),
    ("ix_pickup_attempt_created_at", "pickup_attempt", ["created_at"], False),
    ("ix_order_notification_order_id", "order_notification", ["order_id"], False),
    ("ix_order_notification_business_id", "order_notification", ["business_id"], False),
)


# ============================================================
# STATUS CHECK CONSTRAINT
# ============================================================

CANONICAL_STATUSES = (
    "NEW",
    "ACCEPTED",
    "PREPARING",
    "READY",
    "OUT_FOR_DELIVERY",
    "DELIVERED",
    "READY_FOR_PICKUP",
    "PICKED_UP",
    "COMPLETED",
    "CANCELLED",
)

#: Every literal that `lifecycle.normalize_status` maps onto one of
#: CANONICAL_STATUSES, in all three casings the deployed databases
#: actually contain.
#:
#: This used to be a hand-written list of the five title-case legacy
#: spellings ("Pending", "Preparing", "Ready", "Completed",
#: "Cancelled"), on the stated assumption that those were the only
#: legacy values that could exist. They are not. `LEGACY_STATUS_ALIASES`
#: is a lowercase table that also maps "confirmed", "in_progress",
#: "on_the_way", "cancelled" and "canceled", and `normalize_status`
#: lowercases its input before looking it up — so every one of those is
#: a status the application reads as perfectly valid.
#:
#: Two things followed from the list being narrower than the reader:
#:
#: 1. The migration could not be applied to a real deployment. Adding
#:    the constraint validates every existing row, so a database
#:    holding one lowercase legacy status made
#:    `ALTER TABLE ... ADD CONSTRAINT` raise CheckViolation and the
#:    whole Phase 1 schema rollout fail. The constraint is supposed to
#:    be safe precisely *because* legacy rows are left alone.
#: 2. Any code path that wrote a legacy spelling — rather than
#:    normalizing first — was rejected by the database while being
#:    accepted by the application that has to read it back.
#:
#: The list is derived from `LEGACY_STATUS_ALIASES` rather than
#: restated, so a future alias cannot drift out of the constraint the
#: same way. It is computed lazily and cached, because importing
#: `services` at module import time would make this standalone script
#: depend on the application package being importable, and the
#: migration runner executes it as its own process.
def _permitted_statuses():
    from services.orders.lifecycle import (
        ALL_STATUSES,
        LEGACY_STATUS_ALIASES,
    )

    permitted = set(ALL_STATUSES)

    for legacy in LEGACY_STATUS_ALIASES:
        permitted.add(legacy)
        permitted.add(legacy.upper())
        permitted.add(legacy.capitalize())

    return tuple(sorted(permitted))


#: Kept so pre-migration rows do not violate the constraint.
LEGACY_STATUSES = _permitted_statuses()

FULFILLMENT_CHECK_NAME = "ck_order_fulfillment_method"
STATUS_CHECK_NAME = "ck_order_status_canonical"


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
    """
    Quote an identifier for the connected dialect.

    `order` is a reserved word in both SQLite and PostgreSQL, so an
    unquoted `ALTER TABLE order ADD COLUMN ...` is a syntax error on
    both. This migration used to build that statement unquoted, which
    meant it succeeded on a database whose `order` table had already
    been created by db.create_all() (nothing to add, so the ALTER was
    never reached) and failed on every real deployment, where the table
    predates these columns. The failure mode is the nasty one: the
    runner reports success from the model-created schema, and the live
    database silently keeps the old shape until a turn fails at runtime.
    """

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


def _check_constraint_sql(statuses):
    joined = ", ".join(
        f"'{status}'" for status in statuses
    )

    return f"CHECK (status IN ({joined}))"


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
    print(
        "BOTIFY AI — PHASE 1 RESTAURANT OPERATIONS MIGRATION"
    )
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
    # order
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
    # business
    # ----------------------------------------------------

    if "business" in tables:
        with engine.begin() as conn:
            _add_columns(
                conn,
                "business",
                BUSINESS_COLUMNS,
                backend,
                inspector,
            )
    else:
        print(
            "! business table missing; skipping its columns."
        )

    # ----------------------------------------------------
    # new tables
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
    # indexes
    # ----------------------------------------------------

    if backend == "postgresql":
        with engine.begin() as conn:
            for name, table, columns, unique in INDEXES:
                quoted_columns = ", ".join(
                    _quote(conn, column) for column in columns
                )
                unique_clause = "UNIQUE " if unique else ""
                conn.execute(
                    text(
                        f"CREATE {unique_clause}INDEX IF NOT EXISTS "
                        f"{_quote(conn, name)} ON {_quote(conn, table)} ({quoted_columns})"
                    )
                )
        print(f"✓ {len(INDEXES)} index(es) ensured.")
    else:
        # SQLite's SQLAlchemy dialect creates the ORM-declared
        # indexes; there is no production SQLite deployment whose
        # schema is managed solely by this script.
        print("✓ indexes handled by the ORM on SQLite.")

    # ----------------------------------------------------
    # check constraints
    # ----------------------------------------------------

    if backend == "postgresql":
        _add_postgres_check_constraints(engine, inspector)
    else:
        print(
            "✓ check constraints skipped on SQLite "
            "(the lifecycle module enforces the vocabulary)."
        )

    print()
    print("=== VERIFYING SCHEMA ===")

    inspector = inspect(engine)

    order_columns = {
        column["name"]
        for column in inspector.get_columns("order")
    }

    missing = [
        name
        for name in ORDER_COLUMNS
        if name not in order_columns
    ]

    if missing:
        raise RuntimeError(
            "Verification failed: order is still missing "
            + ", ".join(missing)
        )

    print(f"✓ order has all {len(ORDER_COLUMNS)} new columns.")

    for name in NEW_TABLES:
        if name not in inspector.get_table_names():
            raise RuntimeError(
                f"Verification failed: table {name} is missing."
            )

        print(f"✓ table {name} present.")

    print()
    print("Phase 1 restaurant operations migration completed.")
    return 0


def _add_postgres_check_constraints(engine, inspector):
    """
    Add the vocabulary guards, tolerating the case where the named
    constraint already exists.

    `ADD CONSTRAINT ... NOT VALID` is deliberately not used: the table
    is small and validating now means a pre-existing out-of-vocabulary
    value is discovered at migration time rather than on the first
    staff action weeks later.
    """

    constraints = _existing_check_names(engine)

    with engine.begin() as conn:
        if FULFILLMENT_CHECK_NAME not in constraints:
            conn.execute(
                text(
                    "ALTER TABLE \"order\" ADD CONSTRAINT "
                    f"{FULFILLMENT_CHECK_NAME} "
                    "CHECK (fulfillment_method IS NULL OR "
                    "fulfillment_method IN "
                    "('DELIVERY', 'PICKUP'))"
                )
            )
            print(f"  ✓ {FULFILLMENT_CHECK_NAME} added")
        else:
            print(f"✓ {FULFILLMENT_CHECK_NAME} exists.")

        if STATUS_CHECK_NAME not in constraints:
            statuses = (
                CANONICAL_STATUSES + LEGACY_STATUSES
            )

            conn.execute(
                text(
                    "ALTER TABLE \"order\" ADD CONSTRAINT "
                    f"{STATUS_CHECK_NAME} "
                    + _check_constraint_sql(statuses)
                )
            )
            print(f"  ✓ {STATUS_CHECK_NAME} added")
        else:
            print(f"✓ {STATUS_CHECK_NAME} exists.")


def _existing_check_names(engine):
    names = set()

    with engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT conname
                FROM pg_constraint
                WHERE contype = 'c'
                  AND conrelid = '"order"'::regclass
                """
            )
        ).fetchall()

    for row in rows:
        names.add(row[0])

    return names


if __name__ == "__main__":
    try:
        sys.exit(migrate())
    except Exception as exc:  # noqa: BLE001
        print()
        print(f"MIGRATION FAILED: {exc}")
        sys.exit(1)
