from sqlalchemy import Column, Integer, MetaData, String, create_engine, inspect
from sqlalchemy.schema import Table

from migrations.add_human_supervision import upgrade


def test_human_supervision_migration_is_idempotent():
    engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    Table("user", metadata, Column("id", Integer, primary_key=True))
    Table("customer", metadata, Column("id", Integer, primary_key=True), Column("business_id", Integer))
    Table("conversation", metadata, Column("id", Integer, primary_key=True), Column("customer_id", Integer))
    metadata.create_all(engine)

    first = upgrade(engine)
    assert "customer.human_takeover" in first
    assert "conversation.response_source" in first
    assert upgrade(engine) == []

    inspector = inspect(engine)
    customer_columns = {column["name"] for column in inspector.get_columns("customer")}
    conversation_columns = {column["name"] for column in inspector.get_columns("conversation")}
    assert {"human_takeover", "human_takeover_updated_at", "human_takeover_updated_by"}.issubset(customer_columns)
    assert {"response_source", "whatsapp_message_id"}.issubset(conversation_columns)
    assert "ix_customer_human_takeover" in {index["name"] for index in inspector.get_indexes("customer")}
    assert "ix_conversation_whatsapp_message_id" in {index["name"] for index in inspector.get_indexes("conversation")}
    engine.dispose()
