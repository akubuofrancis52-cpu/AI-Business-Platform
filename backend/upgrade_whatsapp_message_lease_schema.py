"""
Idempotent production migration for the WhatsApp message lease (D-04).

Safe to run multiple times.

Adds to the existing `whatsapp_messages` table:
    owner_token       VARCHAR(64)  NULL  (indexed)
    lease_expires_at  TIMESTAMPTZ  NULL

Why no new table
----------------
`whatsapp_messages` already exists, is already unique on `message_id`,
and is already consulted on every inbound delivery. The lease belongs
on that row: ownership and the message record must change in the same
statement, or the two can disagree.

Why nothing is rewritten
------------------------
The lease columns are nullable and are only consulted for rows in
status='processing'. Pre-D-04 `processing` rows have
lease_expires_at IS NULL, which the reclaim rule treats as
"reclaimable". That is the intended reading: a row written by an older
build has no worker refreshing a lease, so it must not stay locked
forever. No existing row is deleted, updated or rewritten by this
migration.

A running worker from the previous build holds no owner_token, so it
cannot heartbeat and cannot write a terminal state. Deploy this
migration together with the new code, and expect any turn that was
already in flight at the moment of the swap to be redelivered once.
That is safe by construction: turn-level business effects are
idempotent (see OPENCODE_REPORTS/TURN_LEVEL_IDEMPOTENCY_COMPLETION.md).
"""

import os
import sys

from sqlalchemy import (
    create_engine,
    inspect,
    text,
)


TABLE_NAME = "whatsapp_messages"

LEASE_COLUMNS = {
    "owner_token": {
        "postgresql": "VARCHAR(64)",
        "sqlite": "VARCHAR(64)",
    },
    "lease_expires_at": {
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

    # Render may expose postgres:// while SQLAlchemy expects postgresql://.
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]

    # This project uses psycopg v3, not psycopg2.
    # Explicitly select the installed PostgreSQL driver.
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]

    return url


def migrate():
    database_url = get_database_url()

    if not database_url.startswith(("postgresql://", "postgresql+")):
        raise RuntimeError(
            "Refusing to run production migration against a non-PostgreSQL "
            f"database: {database_url.split(':', 1)[0]}"
        )

    print("=" * 64)
    print("BOTIFY AI — WHATSAPP MESSAGE LEASE MIGRATION (D-04)")
    print("=" * 64)
    print()

    engine = create_engine(
        database_url,
        pool_pre_ping=True,
    )

    inspector = inspect(engine)

    print("Database:")
    print(f"  {engine.url.get_backend_name()}")
    print()

    existing_tables = inspector.get_table_names()

    if TABLE_NAME not in existing_tables:
        raise RuntimeError(
            f"{TABLE_NAME} does not exist. Run "
            "upgrade_whatsapp_message_schema.py first."
        )

    columns = {
        column["name"]
        for column in inspector.get_columns(TABLE_NAME)
    }

    missing = [
        name
        for name in LEASE_COLUMNS
        if name not in columns
    ]

    if missing:

        print(
            f"Adding {len(missing)} column(s) to {TABLE_NAME}: "
            + ", ".join(missing)
        )

        with engine.begin() as conn:

            for name in missing:

                conn.execute(
                    text(
                        f"ALTER TABLE {TABLE_NAME} "
                        f"ADD COLUMN {name} "
                        f"{LEASE_COLUMNS[name]['postgresql']}"
                    )
                )

                print(f"  ✓ {name} added")

        inspector = inspect(engine)
        columns = {
            column["name"]
            for column in inspector.get_columns(TABLE_NAME)
        }

    else:

        print(f"✓ Lease columns already present on {TABLE_NAME}.")

    # The index is what keeps a hot redelivery lookup cheap, and it is
    # only useful if it is not already there.
    with engine.connect() as conn:

        index_exists = conn.execute(
            text(
                """
                SELECT 1
                FROM pg_indexes
                WHERE tablename = :table_name
                  AND indexname = :index_name
                """
            ),
            {
                "table_name": TABLE_NAME,
                "index_name": "ix_whatsapp_messages_owner_token",
            },
        ).first()

    if index_exists is None:

        print("Creating owner_token index...")

        with engine.begin() as conn:

            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS "
                    "ix_whatsapp_messages_owner_token "
                    f"ON {TABLE_NAME} (owner_token)"
                )
            )

        print("  ✓ ix_whatsapp_messages_owner_token created")

    else:

        print("✓ ix_whatsapp_messages_owner_token already exists.")

    print()
    print("=== VERIFYING PRODUCTION SCHEMA ===")

    with engine.connect() as conn:

        rows = conn.execute(
            text(
                """
                SELECT column_name, data_type, is_nullable
                FROM information_schema.columns
                WHERE table_name = :table_name
                ORDER BY ordinal_position
                """
            ),
            {"table_name": TABLE_NAME},
        ).fetchall()

        if not rows:
            raise RuntimeError(
                f"Migration verification failed: {TABLE_NAME} not found."
            )

        for row in rows:
            print(
                f"  {row.column_name}: "
                f"{row.data_type}, nullable={row.is_nullable}"
            )

        still_missing = [
            name
            for name in LEASE_COLUMNS
            if name not in {row.column_name for row in rows}
        ]

        if still_missing:
            raise RuntimeError(
                "Lease columns missing after migration: "
                + ", ".join(still_missing)
            )

        print()

        # Confirm the pre-existing data was left exactly as it was:
        # the migration only ever issues ALTER TABLE ADD COLUMN and
        # CREATE INDEX.
        processing_rows = conn.execute(
            text(
                f"""
                SELECT
                    count(*) AS processing_total,
                    count(lease_expires_at) AS with_lease,
                    count(owner_token) AS with_owner
                FROM {TABLE_NAME}
                WHERE status = 'processing'
                """
            )
        ).fetchone()

        print(
            "Rows left in status='processing': "
            f"{processing_rows.processing_total} "
            f"(with lease: {processing_rows.with_lease}, "
            f"with owner: {processing_rows.with_owner})"
        )

        print()
        print(
            "Those rows are treated as reclaimable until a worker "
            "claims them, which is the safe direction."
        )

    engine.dispose()

    print()
    print("=" * 64)
    print("✓ WHATSAPP MESSAGE LEASE MIGRATION VERIFIED")
    print("=" * 64)


if __name__ == "__main__":
    try:
        migrate()
    except Exception as exc:
        print()
        print("!" * 64)
        print("MIGRATION FAILED")
        print("!" * 64)
        print(str(exc))
        sys.exit(1)
