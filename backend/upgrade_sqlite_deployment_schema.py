"""
Idempotent deployment migration for SQLite databases.

Safe to run multiple times.

Why this exists
---------------
upgrade_whatsapp_message_schema.py and upgrade_turn_effect_schema.py
refuse to run against anything but PostgreSQL, on the stated
assumption that "SQLite test databases get the same schema from
db.create_all() through the SQLAlchemy models".

That assumption is false for a deployed SQLite database. Such a
database is a file that was created once, long before the models grew
`turn_effects`, `conversation.whatsapp_message_id`, `order.revision`
and `pending_order.revision`, and nothing ever runs create_all()
against it again. The result is a live database that silently lacks
schema the running code depends on:

    OperationalError: no such table: turn_effects

raised inside add_conversation_once() on every turn, and

    OperationalError: no such column: pending_order.revision

raised the moment a customer modifies a pending order. Both are
reachable from an ordinary WhatsApp message, including a voice note,
so they are not theoretical.

This migration performs the same schema convergence with SQLite
compatible DDL only. It is additive: it creates what is missing and
never drops or rewrites anything.

  * turn_effects                          table + unique index on
                                           (message_id, effect_key)
  * conversation.whatsapp_message_id      column + unique index
  * order.revision                        INTEGER NOT NULL DEFAULT 0
  * pending_order.revision                INTEGER NOT NULL DEFAULT 0

SQLite has no `ALTER TABLE ... ADD CONSTRAINT`, so the two unique
guarantees are created as UNIQUE INDEXes. Enforcement, and therefore
the turn-level idempotency guarantee, is identical; only the
catalog-level spelling differs from the PostgreSQL migration.
"""

import os
import sys

from sqlalchemy import (
    create_engine,
    inspect,
    text,
)


TURN_EFFECT_TABLE_NAME = "turn_effects"

TURN_EFFECT_UNIQUE_INDEX = (
    "uq_turn_effects_message_id_effect_key"
)

CONVERSATION_TABLE_NAME = "conversation"

CONVERSATION_COLUMN_NAME = "whatsapp_message_id"

CONVERSATION_UNIQUE_INDEX = (
    "uq_conversations_whatsapp_message_id"
)

REVISION_TARGETS = (
    ("order", "revision"),
    ("pending_order", "revision"),
)

UNROUTABLE_TABLE_NAME = "unroutable_whatsapp_messages"

BUSINESS_TABLE_NAME = "business"

MAPPING_CONFIRMATION_COLUMN = (
    "whatsapp_phone_number_id_confirmed_at"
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


def _quote(engine, identifier):
    """
    Quote an identifier for the connected dialect.

    `order` is a reserved word, so an unquoted
    `ALTER TABLE order ADD COLUMN ...` is a syntax error in SQLite.
    """

    return engine.dialect.identifier_preparer.quote(identifier)


def _columns(engine, inspector, table_name):
    return {
        column["name"]
        for column in inspector.get_columns(table_name)
    }


def ensure_turn_effects_table(engine, inspector):
    table = _quote(engine, TURN_EFFECT_TABLE_NAME)

    if TURN_EFFECT_TABLE_NAME not in inspector.get_table_names():

        with engine.begin() as connection:

            connection.execute(
                text(
                    f"""
                    CREATE TABLE {table} (
                        id INTEGER NOT NULL PRIMARY KEY
                            AUTOINCREMENT,
                        message_id VARCHAR(255) NOT NULL,
                        effect_key VARCHAR(255) NOT NULL,
                        created_at DATETIME NOT NULL
                    )
                    """
                )
            )

        print(f"✓ Created table {TURN_EFFECT_TABLE_NAME}.")

    else:

        print(f"Table {TURN_EFFECT_TABLE_NAME} already exists.")

    existing = _columns(engine, inspector, TURN_EFFECT_TABLE_NAME)

    for column in ("message_id", "effect_key", "created_at"):

        if column in existing:

            continue

        with engine.begin() as connection:

            connection.execute(
                text(
                    f"ALTER TABLE {table} "
                    f"ADD COLUMN {_quote(engine, column)}"
                )
            )

        print(f"✓ Added {TURN_EFFECT_TABLE_NAME}.{column}.")

    index = _quote(engine, TURN_EFFECT_UNIQUE_INDEX)

    existing_indexes = {
        row["name"] if isinstance(row, dict) else row[0]
        for row in inspector.get_indexes(TURN_EFFECT_TABLE_NAME)
    }

    if TURN_EFFECT_UNIQUE_INDEX not in existing_indexes:

        with engine.begin() as connection:

            connection.execute(
                text(
                    f"CREATE UNIQUE INDEX {index} "
                    f"ON {table} (message_id, effect_key)"
                )
            )

        print(f"✓ Created unique index {TURN_EFFECT_UNIQUE_INDEX}.")

    else:

        print(
            f"Unique index {TURN_EFFECT_UNIQUE_INDEX} already exists."
        )


def ensure_conversation_message_identity(engine, inspector):
    tables = inspector.get_table_names()

    if CONVERSATION_TABLE_NAME not in tables:
        raise RuntimeError(
            f"{CONVERSATION_TABLE_NAME} table does not exist. "
            "Initialize the database schema first."
        )

    table = _quote(engine, CONVERSATION_TABLE_NAME)
    column = _quote(engine, CONVERSATION_COLUMN_NAME)

    if CONVERSATION_COLUMN_NAME not in _columns(
        engine,
        inspector,
        CONVERSATION_TABLE_NAME,
    ):

        with engine.begin() as connection:

            connection.execute(
                text(
                    f"ALTER TABLE {table} "
                    f"ADD COLUMN {column} VARCHAR(255)"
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

    # NULL never conflicts, so non-WhatsApp conversation rows are
    # unaffected by the unique index.
    with engine.connect() as connection:

        duplicate = connection.execute(
            text(
                f"""
                SELECT {column}, COUNT(*)
                FROM {table}
                WHERE {column} IS NOT NULL
                GROUP BY {column}
                HAVING COUNT(*) > 1
                LIMIT 1
                """
            )
        ).first()

    if duplicate:
        raise RuntimeError(
            f"Duplicate {CONVERSATION_COLUMN_NAME} detected: "
            f"{duplicate[0]!r} appears {duplicate[1]} times. "
            f"{CONVERSATION_UNIQUE_INDEX} was NOT created."
        )

    index = _quote(engine, CONVERSATION_UNIQUE_INDEX)

    existing_indexes = {
        row["name"] if isinstance(row, dict) else row[0]
        for row in inspector.get_indexes(CONVERSATION_TABLE_NAME)
    }

    if CONVERSATION_UNIQUE_INDEX not in existing_indexes:

        with engine.begin() as connection:

            connection.execute(
                text(
                    f"CREATE UNIQUE INDEX {index} "
                    f"ON {table} ({column})"
                )
            )

        print(f"✓ Created unique index {CONVERSATION_UNIQUE_INDEX}.")

    else:

        print(f"Unique index {CONVERSATION_UNIQUE_INDEX} already exists.")


def ensure_revision_columns(engine, inspector):
    for table_name, column_name in REVISION_TARGETS:

        if table_name not in inspector.get_table_names():
            print(
                f"skipped {table_name}.{column_name}: "
                f"table {table_name} does not exist"
            )
            continue

        if column_name in _columns(engine, inspector, table_name):

            print(f"ok {table_name}.{column_name} already present")
            continue

        with engine.begin() as connection:

            connection.execute(
                text(
                    f"ALTER TABLE {_quote(engine, table_name)} "
                    f"ADD COLUMN {_quote(engine, column_name)} "
                    f"INTEGER NOT NULL DEFAULT 0"
                )
            )

        print(f"✓ Added {table_name}.{column_name}.")


def ensure_mapping_confirmation_column(engine, inspector):
    """
    Record that a human confirmed which tenant owns a WhatsApp number.

    The mapping is an operational fact, not a derived one, so it needs
    a place to live that a later operator can read. The column is
    nullable on purpose: NULL means nobody has confirmed this mapping
    yet.
    """

    table_name = BUSINESS_TABLE_NAME

    if table_name not in inspector.get_table_names():

        print(
            f"Table {table_name} is absent; skipped the mapping "
            "confirmation column."
        )

        return

    if MAPPING_CONFIRMATION_COLUMN in _columns(
        engine, inspector, table_name
    ):

        print(
            f"ok {table_name}.{MAPPING_CONFIRMATION_COLUMN} "
            "already present"
        )

        return

    with engine.begin() as connection:

        connection.execute(
            text(
                f"ALTER TABLE "
                f"{_quote(engine, table_name)} "
                f"ADD COLUMN "
                f"{_quote(engine, MAPPING_CONFIRMATION_COLUMN)} "
                f"DATETIME"
            )
        )

    print(
        f"✓ Added {table_name}.{MAPPING_CONFIRMATION_COLUMN}."
    )


def ensure_unroutable_messages_table(engine, inspector):
    """
    Create the durable record for inbound messages no tenant owns.

    Kept out of `whatsapp_messages` because a claimed turn belongs to
    exactly one tenant, and `business_id` there is NOT NULL for that
    reason.
    """

    table = _quote(engine, UNROUTABLE_TABLE_NAME)

    if UNROUTABLE_TABLE_NAME not in inspector.get_table_names():

        with engine.begin() as connection:

            connection.execute(
                text(
                    f"""
                    CREATE TABLE {table} (
                        id INTEGER NOT NULL PRIMARY KEY
                            AUTOINCREMENT,
                        message_id VARCHAR(255) NOT NULL,
                        business_id INTEGER,
                        phone_number_id VARCHAR(64),
                        from_phone VARCHAR(255),
                        message_type VARCHAR(64),
                        status VARCHAR(32) NOT NULL,
                        error TEXT,
                        created_at DATETIME NOT NULL
                    )
                    """
                )
            )

        print(f"✓ Created table {UNROUTABLE_TABLE_NAME}.")

    else:

        print(
            f"Table {UNROUTABLE_TABLE_NAME} already exists."
        )

    existing_indexes = {
        row["name"] if isinstance(row, dict) else row[0]
        for row in inspector.get_indexes(UNROUTABLE_TABLE_NAME)
    }

    for index_name in (
        "ix_unroutable_whatsapp_messages_message_id",
        "ix_unroutable_whatsapp_messages_phone_number_id",
        "ix_unroutable_whatsapp_messages_status",
    ):

        if index_name in existing_indexes:
            continue

        column_name = index_name[len("ix_unroutable_whatsapp_messages_"):]

        with engine.begin() as connection:

            connection.execute(
                text(
                    f"CREATE UNIQUE INDEX "
                    f"{_quote(engine, index_name)} "
                    f"ON {table} ({_quote(engine, column_name)})"
                )
            )

        print(f"✓ Created index {index_name}.")


def migrate():
    database_url = get_database_url()

    print("=" * 64)
    print("BOTIFY AI — SQLITE DEPLOYMENT SCHEMA MIGRATION")
    print("=" * 64)

    engine = create_engine(database_url)

    try:

        inspector = inspect(engine)

        print(f"Database backend: {engine.url.get_backend_name()}")
        print()

        ensure_turn_effects_table(engine, inspector)
        ensure_conversation_message_identity(engine, inspector)
        ensure_revision_columns(engine, inspector)
        ensure_unroutable_messages_table(engine, inspector)
        ensure_mapping_confirmation_column(engine, inspector)

        # Re-inspect: the committed DDL is the only acceptable proof.
        inspector = inspect(engine)

        problems = []

        if TURN_EFFECT_TABLE_NAME not in inspector.get_table_names():
            problems.append(f"missing table {TURN_EFFECT_TABLE_NAME}")

        if UNROUTABLE_TABLE_NAME not in inspector.get_table_names():
            problems.append(
                f"missing table {UNROUTABLE_TABLE_NAME}"
            )

        if (
            BUSINESS_TABLE_NAME in inspector.get_table_names()
            and MAPPING_CONFIRMATION_COLUMN not in _columns(
                engine,
                inspector,
                BUSINESS_TABLE_NAME,
            )
        ):
            problems.append(
                f"missing column {BUSINESS_TABLE_NAME}."
                f"{MAPPING_CONFIRMATION_COLUMN}"
            )

        if (
            CONVERSATION_COLUMN_NAME not in _columns(
                engine,
                inspector,
                CONVERSATION_TABLE_NAME,
            )
        ):
            problems.append(
                f"missing column {CONVERSATION_TABLE_NAME}."
                f"{CONVERSATION_COLUMN_NAME}"
            )

        for table_name, column_name in REVISION_TARGETS:

            if (
                table_name in inspector.get_table_names()
                and column_name not in _columns(
                    engine,
                    inspector,
                    table_name,
                )
            ):
                problems.append(
                    f"missing column {table_name}.{column_name}"
                )

        if problems:
            raise SystemExit(
                "Migration incomplete: " + "; ".join(problems)
            )

        print()
        print("=" * 64)
        print("✓ SQLITE DEPLOYMENT SCHEMA MIGRATION COMPLETED")
        print("=" * 64)

    finally:

        engine.dispose()


if __name__ == "__main__":
    migrate()
