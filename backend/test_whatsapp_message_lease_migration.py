from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, inspect

from migrations.add_whatsapp_message_leases import upgrade


def test_whatsapp_message_lease_migration_is_idempotent():
    engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    Table(
        "whatsapp_message",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("message_id", String(255), nullable=False),
        Column("status", String(32), nullable=False),
    )
    metadata.create_all(engine)

    assert set(upgrade(engine)) == {"owner_token", "lease_expires_at"}
    columns = {
        column["name"]
        for column in inspect(engine).get_columns("whatsapp_message")
    }
    assert {"owner_token", "lease_expires_at"}.issubset(columns)
    assert upgrade(engine) == []

    indexes = {
        index["name"]
        for index in inspect(engine).get_indexes("whatsapp_message")
    }
    assert "ix_whatsapp_message_owner_token" in indexes
    assert "ix_whatsapp_message_lease_expires_at" in indexes
    engine.dispose()
