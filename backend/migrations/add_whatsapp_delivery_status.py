"""Add outbound WhatsApp provider IDs and delivery receipt fields.

Run through the guarded staging launcher:
    python run_staging.py --migrate-whatsapp-delivery-status

The migration is additive and idempotent. Existing outbox rows remain valid.
"""

from sqlalchemy import inspect, text


def upgrade(engine):
    inspector = inspect(engine)
    if "whatsapp_message" not in inspector.get_table_names():
        raise RuntimeError(
            "Cannot add WhatsApp delivery status: whatsapp_message table is missing."
        )

    existing = {
        column["name"]
        for column in inspector.get_columns("whatsapp_message")
    }
    additions = {
        "provider_message_id": "VARCHAR(255)",
        "delivery_status": "VARCHAR(20)",
        "delivery_status_at": (
            "TIMESTAMP WITH TIME ZONE"
            if engine.dialect.name == "postgresql"
            else "DATETIME"
        ),
        "delivery_error_code": "VARCHAR(32)",
        "delivery_error_title": "VARCHAR(255)",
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

        connection.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "ix_whatsapp_message_provider_message_id "
            "ON whatsapp_message (provider_message_id) "
            "WHERE provider_message_id IS NOT NULL"
        ))

    return added
