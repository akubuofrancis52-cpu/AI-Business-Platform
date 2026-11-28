"""Create the inbound-turn effect ledger and unique conversation identity."""

from sqlalchemy import inspect, text


def upgrade(engine):
    tables = set(inspect(engine).get_table_names())
    if "conversation" not in tables:
        raise RuntimeError("Cannot add turn idempotency: conversation table is missing.")

    columns = {c["name"] for c in inspect(engine).get_columns("conversation")}
    if "whatsapp_message_id" not in columns:
        raise RuntimeError("Cannot add turn idempotency: whatsapp_message_id is missing.")

    changes = []
    with engine.begin() as connection:
        duplicates = connection.execute(text(
            "SELECT whatsapp_message_id FROM conversation "
            "WHERE whatsapp_message_id IS NOT NULL "
            "GROUP BY whatsapp_message_id HAVING COUNT(*) > 1 LIMIT 1"
        )).first()
        if duplicates:
            raise RuntimeError(
                "Cannot enforce unique WhatsApp conversation IDs: duplicate values exist; "
                "review and reconcile those rows before retrying."
            )

        timestamp_type = "TIMESTAMPTZ" if engine.dialect.name == "postgresql" else "DATETIME"
        id_type = "SERIAL" if engine.dialect.name == "postgresql" else "INTEGER"
        table_existed = "turn_effects" in tables
        connection.execute(text(f"""
            CREATE TABLE IF NOT EXISTS turn_effects (
                id {id_type} PRIMARY KEY,
                message_id VARCHAR(255) NOT NULL,
                effect_key VARCHAR(255) NOT NULL,
                created_at {timestamp_type} NOT NULL,
                CONSTRAINT uq_turn_effects_message_id_effect_key
                    UNIQUE (message_id, effect_key)
            )
        """))
        if not table_existed:
            changes.append("turn_effects")
        index_existed = any(
            index["name"] == "uq_conversation_whatsapp_message_id"
            for index in inspect(engine).get_indexes("conversation")
        )
        connection.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_conversation_whatsapp_message_id "
            "ON conversation (whatsapp_message_id)"
        ))
        if not index_existed:
            changes.append("uq_conversation_whatsapp_message_id")

    return changes
