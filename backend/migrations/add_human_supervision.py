"""Add tenant-scoped human takeover and durable human-reply metadata.

The migration is additive and idempotent. Existing customers remain in AI
mode and existing conversation rows are labelled as AI responses.
"""

from sqlalchemy import inspect, text


def upgrade(engine):
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    required = {"customer", "conversation", "user"}
    missing = required - tables
    if missing:
        raise RuntimeError(
            "Cannot add human supervision; missing tables: " + ", ".join(sorted(missing))
        )

    additions = {
        "customer": {
            "human_takeover": "BOOLEAN NOT NULL DEFAULT FALSE",
            "human_takeover_updated_at": "TIMESTAMP",
            "human_takeover_updated_by": 'INTEGER REFERENCES "user"(id) ON DELETE SET NULL',
        },
        "conversation": {
            "response_source": "VARCHAR(30) NOT NULL DEFAULT 'ai'",
            "whatsapp_message_id": "VARCHAR(255)",
        },
    }

    changes = []
    with engine.begin() as connection:
        for table, columns in additions.items():
            existing = {column["name"] for column in inspect(connection).get_columns(table)}
            for name, sql_type in columns.items():
                if name in existing:
                    continue
                connection.execute(text(
                    f'ALTER TABLE "{table}" ADD COLUMN "{name}" {sql_type}'
                ))
                changes.append(f"{table}.{name}")

        customer_indexes = {index.get("name") for index in inspect(connection).get_indexes("customer")}
        if "ix_customer_human_takeover" not in customer_indexes:
            connection.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_customer_human_takeover "
                'ON "customer" (business_id, human_takeover)'
            ))
            changes.append("index:ix_customer_human_takeover")

        conversation_indexes = {index.get("name") for index in inspect(connection).get_indexes("conversation")}
        if "ix_conversation_whatsapp_message_id" not in conversation_indexes:
            connection.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_conversation_whatsapp_message_id "
                'ON "conversation" (whatsapp_message_id)'
            ))
            changes.append("index:ix_conversation_whatsapp_message_id")

    return changes
