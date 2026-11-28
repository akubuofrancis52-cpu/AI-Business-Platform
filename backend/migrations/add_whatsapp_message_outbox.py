"""Add the durable WhatsApp response-outbox fields.

Run through the guarded staging launcher:
    python run_staging.py --migrate-whatsapp-message-outbox

The migration is idempotent and does not modify existing message records.
"""

from sqlalchemy import inspect, text


def upgrade(engine):
    inspector = inspect(engine)
    if "whatsapp_message" not in inspector.get_table_names():
        raise RuntimeError(
            "Cannot migrate WhatsApp message outbox: whatsapp_message table is missing."
        )

    existing = {
        column["name"]
        for column in inspector.get_columns("whatsapp_message")
    }
    additions = {
        "response_text": "TEXT",
        "delivery_attempts": "INTEGER NOT NULL DEFAULT 0",
        "last_error": "TEXT",
        "processing_started_at": "TIMESTAMP",
    }

    added = []
    with engine.begin() as connection:
        for name, sql_type in additions.items():
            if name in existing:
                continue
            connection.execute(
                text(
                    f'ALTER TABLE whatsapp_message ADD COLUMN "{name}" {sql_type}'
                )
            )
            added.append(name)

        if engine.dialect.name == "postgresql":
            connection.execute(
                text(
                    "ALTER TABLE whatsapp_message "
                    "ALTER COLUMN status TYPE VARCHAR(32)"
                )
            )

    return added
