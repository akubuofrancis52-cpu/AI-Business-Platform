"""Add durable ownership leases to the active WhatsApp message table.

This migration targets the active singular table ``whatsapp_message``.
It is additive and idempotent. Existing rows are not rewritten; legacy
processing rows with a NULL lease are eligible for controlled recovery.
"""

from sqlalchemy import inspect, text


def upgrade(engine):
    inspector = inspect(engine)
    if "whatsapp_message" not in inspector.get_table_names():
        raise RuntimeError(
            "Cannot add WhatsApp leases: whatsapp_message table is missing."
        )

    columns = {
        column["name"]
        for column in inspector.get_columns("whatsapp_message")
    }
    additions = {
        "owner_token": "VARCHAR(64)",
        "lease_expires_at": (
            "TIMESTAMP WITH TIME ZONE"
            if engine.dialect.name == "postgresql"
            else "DATETIME"
        ),
    }
    added = []
    with engine.begin() as connection:
        for name, sql_type in additions.items():
            if name in columns:
                continue
            connection.execute(
                text(
                    f'ALTER TABLE whatsapp_message ADD COLUMN "{name}" {sql_type}'
                )
            )
            added.append(name)

        connection.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_whatsapp_message_owner_token "
            "ON whatsapp_message (owner_token)"
        ))
        connection.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_whatsapp_message_lease_expires_at "
            "ON whatsapp_message (lease_expires_at)"
        ))

    return added
