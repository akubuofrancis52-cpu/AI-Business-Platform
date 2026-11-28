from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, inspect

from migrations.add_whatsapp_message_outbox import upgrade


def test_whatsapp_message_outbox_migration_is_idempotent():
    engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    Table(
        "whatsapp_message",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("status", String(20), nullable=False),
    )
    metadata.create_all(engine)

    added = upgrade(engine)
    assert set(added) == {
        "response_text",
        "delivery_attempts",
        "last_error",
        "processing_started_at",
    }

    columns = {
        column["name"]
        for column in inspect(engine).get_columns("whatsapp_message")
    }
    assert {
        "response_text",
        "delivery_attempts",
        "last_error",
        "processing_started_at",
    }.issubset(columns)

    assert upgrade(engine) == []
    engine.dispose()
