from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, inspect, text

from app import app
from database.db import db
from models.turn_effect import TurnEffect
from services.turn_idempotency import claim_turn_effect, build_order_action_effect_key
from migrations.add_whatsapp_turn_effects import upgrade


def test_turn_effect_claim_is_unique_and_replay_safe():
    with app.app_context():
        message_id = "wamid.test-turn-effect-unique"
        assert claim_turn_effect(message_id, "order_preview") is True
        assert claim_turn_effect(message_id, "order_preview") is False
        assert claim_turn_effect(message_id, "different_effect") is True
        db.session.commit()
        assert TurnEffect.query.filter_by(message_id=message_id).count() == 2


def test_turn_effect_claim_rolls_back_with_business_transaction():
    with app.app_context():
        message_id = "wamid.test-turn-effect-rollback"
        assert claim_turn_effect(message_id, "create_order") is True
        db.session.rollback()
        assert claim_turn_effect(message_id, "create_order") is True
        db.session.commit()


def test_missing_turn_identity_preserves_non_whatsapp_behavior():
    assert claim_turn_effect(None, "create_order") is True
    assert claim_turn_effect("wamid.test", None) is True


def test_turn_effect_migration_is_idempotent_and_creates_unique_identity():
    engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    Table(
        "conversation", metadata,
        Column("id", Integer, primary_key=True),
        Column("whatsapp_message_id", String(255), nullable=True),
    )
    metadata.create_all(engine)

    assert set(upgrade(engine)) == {"turn_effects", "uq_conversation_whatsapp_message_id"}
    assert upgrade(engine) == []
    assert "turn_effects" in inspect(engine).get_table_names()
    indexes = {x["name"] for x in inspect(engine).get_indexes("conversation")}
    assert "uq_conversation_whatsapp_message_id" in indexes
    engine.dispose()


def test_turn_effect_migration_refuses_existing_duplicate_conversation_ids():
    engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    conversation = Table(
        "conversation", metadata,
        Column("id", Integer, primary_key=True),
        Column("whatsapp_message_id", String(255), nullable=True),
    )
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(conversation.insert(), [
            {"whatsapp_message_id": "wamid.duplicate"},
            {"whatsapp_message_id": "wamid.duplicate"},
        ])

    import pytest
    with pytest.raises(RuntimeError, match="duplicate values exist"):
        upgrade(engine)
    assert "turn_effects" not in inspect(engine).get_table_names()
    engine.dispose()


def test_order_action_effect_key_is_stable_and_scoped_to_target_and_payload():
    first = build_order_action_effect_key(
        42, "set_quantity", target={"item_id": 7}, payload={"quantity": 3}
    )
    same = build_order_action_effect_key(
        42, "set_quantity", target={"item_id": 7}, payload={"quantity": 3}
    )
    different_quantity = build_order_action_effect_key(
        42, "set_quantity", target={"item_id": 7}, payload={"quantity": 4}
    )
    different_order = build_order_action_effect_key(
        43, "set_quantity", target={"item_id": 7}, payload={"quantity": 3}
    )
    assert first == same
    assert first != different_quantity
    assert first != different_order
