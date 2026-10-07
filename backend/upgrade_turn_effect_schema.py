"""
Idempotent production migration for turn-level effect idempotency.

Safe to run multiple times.

Adds:
    turn_effects                    (id, message_id, effect_key, created_at)
    conversation.whatsapp_message_id

The migration intentionally uses SQLAlchemy inspection/DDL rather than
db.create_all(), so it can be run explicitly against production.

UNIQUE(message_id, effect_key) on turn_effects is the database
authority that stops a replayed WhatsApp turn from re-applying an
additive business effect. UNIQUE(whatsapp_message_id) on conversation
stops a replayed turn from appending a second equivalent history row.

The constraint names are fixed so they match the SQLAlchemy model
metadata exactly, which keeps create_all() and this migration
converging on the same schema.
"""

import os
import sys

from sqlalchemy import (
    Column,
    DateTime,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    create_engine,
    inspect,
    text,
)


TURN_EFFECT_TABLE_NAME = "turn_effects"

TURN_EFFECT_UNIQUE_CONSTRAINT = (
    "uq_turn_effects_message_id_effect_key"
)

CONVERSATION_TABLE_NAME = "conversation"

CONVERSATION_COLUMN_NAME = "whatsapp_message_id"

CONVERSATION_UNIQUE_CONSTRAINT = (
    "uq_conversations_whatsapp_message_id"
)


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


def ensure_turn_effects_table(engine, inspector):
    """Create turn_effects, or verify an existing table is complete."""

    existing_tables = inspector.get_table_names()

    if TURN_EFFECT_TABLE_NAME in existing_tables:
        print(f"✓ {TURN_EFFECT_TABLE_NAME} already exists.")

        columns = {
            column["name"]: column
            for column in inspector.get_columns(
                TURN_EFFECT_TABLE_NAME
            )
        }

        required_columns = {
            "id",
            "message_id",
            "effect_key",
            "created_at",
        }

        missing = required_columns - set(columns)

        if missing:
            raise RuntimeError(
                f"Existing {TURN_EFFECT_TABLE_NAME} table is "
                "missing columns: "
                + ", ".join(sorted(missing))
            )

        print("✓ Required columns verified.")
        return

    print(f"Creating {TURN_EFFECT_TABLE_NAME}...")

    metadata = MetaData()

    Table(
        TURN_EFFECT_TABLE_NAME,
        metadata,

        Column(
            "id",
            Integer,
            primary_key=True,
        ),

        Column(
            "message_id",
            String(255),
            nullable=False,
        ),

        Column(
            "effect_key",
            String(255),
            nullable=False,
        ),

        Column(
            "created_at",
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        ),

        # Declared explicitly so the constraint name matches the model.
        # The unique index is the final authority for a replayed turn.
        UniqueConstraint(
            "message_id",
            "effect_key",
            name=TURN_EFFECT_UNIQUE_CONSTRAINT,
        ),
    )

    metadata.create_all(engine)

    print(f"✓ Created {TURN_EFFECT_TABLE_NAME}.")


def ensure_turn_effect_unique_constraint(engine, inspector):
    """Add UNIQUE(message_id, effect_key) if the table lacks it."""

    unique_constraints = (
        inspector.get_unique_constraints(
            TURN_EFFECT_TABLE_NAME
        )
    )

    already_unique = any(
        set(constraint.get("column_names") or [])
        == {"message_id", "effect_key"}
        for constraint in unique_constraints
    )

    if already_unique:
        print(
            "Unique constraint on "
            f"{TURN_EFFECT_TABLE_NAME}"
            "(message_id, effect_key) already exists."
        )
        return

    print(
        "Creating unique constraint "
        f"{TURN_EFFECT_UNIQUE_CONSTRAINT}..."
    )

    with engine.begin() as connection:

        connection.execute(
            text(
                f"""
                ALTER TABLE {TURN_EFFECT_TABLE_NAME}
                ADD CONSTRAINT {TURN_EFFECT_UNIQUE_CONSTRAINT}
                UNIQUE (message_id, effect_key)
                """
            )
        )

    print(f"✓ Created {TURN_EFFECT_UNIQUE_CONSTRAINT}.")


def ensure_conversation_message_identity(
    engine,
    inspector
):
    """
    Add conversation.whatsapp_message_id and make it unique.

    NULL is allowed and never conflicts, so every conversation row
    created outside an inbound WhatsApp turn is unaffected.
    """

    tables = inspector.get_table_names()

    if CONVERSATION_TABLE_NAME not in tables:
        raise RuntimeError(
            f"{CONVERSATION_TABLE_NAME} table does not exist. "
            "Initialize the database schema first."
        )

    columns = {
        column["name"]
        for column in inspector.get_columns(
            CONVERSATION_TABLE_NAME
        )
    }

    if CONVERSATION_COLUMN_NAME not in columns:
        print(
            f"Adding {CONVERSATION_TABLE_NAME}."
            f"{CONVERSATION_COLUMN_NAME}..."
        )

        with engine.begin() as connection:

            connection.execute(
                text(
                    f"""
                    ALTER TABLE {CONVERSATION_TABLE_NAME}
                    ADD COLUMN {CONVERSATION_COLUMN_NAME}
                    VARCHAR(255)
                    """
                )
            )

        print(
            f"✓ Added {CONVERSATION_TABLE_NAME}."
            f"{CONVERSATION_COLUMN_NAME}."
        )
    else:
        print(
            f"{CONVERSATION_TABLE_NAME}."
            f"{CONVERSATION_COLUMN_NAME} already exists."
        )

    unique_constraints = (
        inspector.get_unique_constraints(
            CONVERSATION_TABLE_NAME
        )
    )

    already_unique = any(
        set(constraint.get("column_names") or [])
        == {CONVERSATION_COLUMN_NAME}
        for constraint in unique_constraints
    )

    if already_unique:
        print(
            "Unique constraint on "
            f"{CONVERSATION_TABLE_NAME}."
            f"{CONVERSATION_COLUMN_NAME} already exists."
        )
        return

    duplicate = None

    with engine.connect() as connection:

        duplicate = connection.execute(
            text(
                f"""
                SELECT {CONVERSATION_COLUMN_NAME}, COUNT(*)
                FROM {CONVERSATION_TABLE_NAME}
                WHERE {CONVERSATION_COLUMN_NAME} IS NOT NULL
                GROUP BY {CONVERSATION_COLUMN_NAME}
                HAVING COUNT(*) > 1
                LIMIT 1
                """
            )
        ).first()

    if duplicate:
        raise RuntimeError(
            f"Duplicate {CONVERSATION_COLUMN_NAME} detected: "
            f"{duplicate[0]!r} appears {duplicate[1]} times. "
            f"{CONVERSATION_UNIQUE_CONSTRAINT} was NOT created."
        )

    print(
        "Creating unique constraint "
        f"{CONVERSATION_UNIQUE_CONSTRAINT}..."
    )

    with engine.begin() as connection:

        connection.execute(
            text(
                f"""
                ALTER TABLE {CONVERSATION_TABLE_NAME}
                ADD CONSTRAINT {CONVERSATION_UNIQUE_CONSTRAINT}
                UNIQUE ({CONVERSATION_COLUMN_NAME})
                """
            )
        )

    print(f"✓ Created {CONVERSATION_UNIQUE_CONSTRAINT}.")


def migrate():
    database_url = get_database_url()

    # Same rule as upgrade_whatsapp_message_schema.py: this is a
    # production migration and it only runs against PostgreSQL, the
    # deployed database. SQLite test databases get the same schema from
    # db.create_all() through the SQLAlchemy models.
    if not database_url.startswith(("postgresql://", "postgresql+")):
        raise RuntimeError(
            "Refusing to run production migration against a "
            "non-PostgreSQL database: "
            f"{database_url.split(':', 1)[0]}"
        )

    print("=" * 64)
    print("BOTIFY AI — TURN-LEVEL IDEMPOTENCY MIGRATION")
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

    ensure_turn_effects_table(engine, inspector)

    # Refresh the inspector: a table created above is not visible to
    # the earlier inspection snapshot.
    inspector = inspect(engine)

    ensure_turn_effect_unique_constraint(
        engine,
        inspector,
    )

    ensure_conversation_message_identity(
        engine,
        inspector,
    )

    print()
    print("=== VERIFYING SCHEMA ===")

    inspector = inspect(engine)

    for column in inspector.get_columns(
        TURN_EFFECT_TABLE_NAME
    ):
        print(
            f"  {TURN_EFFECT_TABLE_NAME}."
            f"{column['name']}: {column['type']}, "
            f"nullable={column['nullable']}"
        )

    print()

    turn_effect_constraints = (
        inspector.get_unique_constraints(
            TURN_EFFECT_TABLE_NAME
        )
    )

    if not any(
        set(constraint.get("column_names") or [])
        == {"message_id", "effect_key"}
        for constraint in turn_effect_constraints
    ):
        raise RuntimeError(
            "Migration verification failed: "
            f"{TURN_EFFECT_TABLE_NAME} has no unique "
            "(message_id, effect_key) constraint."
        )

    print(
        "  ✓ "
        f"{TURN_EFFECT_UNIQUE_CONSTRAINT} "
        "(message_id, effect_key)"
    )

    conversation_constraints = (
        inspector.get_unique_constraints(
            CONVERSATION_TABLE_NAME
        )
    )

    if not any(
        set(constraint.get("column_names") or [])
        == {CONVERSATION_COLUMN_NAME}
        for constraint in conversation_constraints
    ):
        raise RuntimeError(
            "Migration verification failed: "
            f"{CONVERSATION_TABLE_NAME} has no unique "
            f"{CONVERSATION_COLUMN_NAME} constraint."
        )

    print(
        "  ✓ "
        f"{CONVERSATION_UNIQUE_CONSTRAINT} "
        f"({CONVERSATION_COLUMN_NAME})"
    )

    engine.dispose()

    print()
    print("=" * 64)
    print("✓ TURN-LEVEL IDEMPOTENCY MIGRATION VERIFIED")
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
