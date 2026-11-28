import json
from types import SimpleNamespace

import pytest

from services.ai.menu_customizations import (
    get_menu_modifiers,
    normalize_menu_modifiers_json,
    validate_requested_customizations,
)


def test_menu_modifier_config_is_validated_and_normalized():
    normalized = normalize_menu_modifiers_json(json.dumps([
        {"name": "Extra Cheese", "price": "500", "max_quantity": 2},
        {"name": "Extra Chicken", "price": 1000},
    ]))
    parsed = json.loads(normalized)

    assert parsed == [
        {"name": "Extra Cheese", "price": 500.0, "max_quantity": 2},
        {"name": "Extra Chicken", "price": 1000.0, "max_quantity": 10},
    ]


def test_menu_modifier_config_rejects_bad_json_duplicate_names_and_negative_prices():
    with pytest.raises(ValueError, match="valid JSON"):
        normalize_menu_modifiers_json("not json")

    with pytest.raises(ValueError, match="Duplicate"):
        normalize_menu_modifiers_json(json.dumps([
            {"name": "Extra Cheese", "price": 500},
            {"name": " extra cheese ", "price": 600},
        ]))

    with pytest.raises(ValueError, match="non-negative"):
        normalize_menu_modifiers_json(json.dumps([
            {"name": "Extra Cheese", "price": -1},
        ]))


def test_customization_validation_uses_configured_price_not_ai_price():
    menu_item = SimpleNamespace(
        price=2500,
        modifiers_json=json.dumps([
            {"name": "Extra Cheese", "price": 500, "max_quantity": 2},
            {"name": "Extra Chicken", "price": 1000, "max_quantity": 1},
        ]),
    )

    result = validate_requested_customizations(
        menu_item,
        requested_modifiers=[
            {"name": "extra cheese", "quantity": 2, "price": 0},
            {"name": "Extra Chicken", "quantity": 1, "price": 0},
        ],
        special_instructions="No onions, sauce on the side",
    )

    assert result["base_price"] == 2500
    assert result["price"] == 4500
    assert result["modifiers"] == [
        {"name": "Extra Cheese", "price": 500.0, "quantity": 2},
        {"name": "Extra Chicken", "price": 1000.0, "quantity": 1},
    ]
    assert result["special_instructions"] == "No onions, sauce on the side"
    assert result["unmatched"] == []


def test_unconfigured_modifier_and_excess_quantity_are_rejected():
    menu_item = SimpleNamespace(
        price=2500,
        modifiers_json=json.dumps([
            {"name": "Extra Cheese", "price": 500, "max_quantity": 2},
        ]),
    )

    result = validate_requested_customizations(
        menu_item,
        requested_modifiers=[
            {"name": "Pineapple", "quantity": 1},
            {"name": "Extra Cheese", "quantity": 3},
        ],
    )

    assert result["unmatched"] == [
        "Pineapple",
        "Extra Cheese (quantity must be between 1 and 2)",
    ]
    assert result["price"] == 2500


def test_invalid_menu_modifier_json_fails_closed_to_no_options():
    menu_item = SimpleNamespace(price=1000, modifiers_json="{bad json")
    assert get_menu_modifiers(menu_item) == []
    result = validate_requested_customizations(
        menu_item,
        requested_modifiers=["Extra Cheese"],
    )
    assert result["unmatched"] == ["Extra Cheese"]


def test_menu_customization_migration_is_idempotent():
    from sqlalchemy import create_engine, inspect, text
    from migrations.add_menu_customizations import upgrade

    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE "menu" (id INTEGER PRIMARY KEY)'))
        connection.execute(text('CREATE TABLE "order_item" (id INTEGER PRIMARY KEY)'))

    first = upgrade(engine)
    second = upgrade(engine)

    assert first["menu"] == ["modifiers_json"]
    assert set(first["order_item"]) == {
        "base_price", "modifiers_json", "special_instructions"
    }
    assert second["menu"] == []
    assert second["order_item"] == []

    menu_columns = {column["name"] for column in inspect(engine).get_columns("menu")}
    order_item_columns = {
        column["name"] for column in inspect(engine).get_columns("order_item")
    }
    assert "modifiers_json" in menu_columns
    assert {"base_price", "modifiers_json", "special_instructions"}.issubset(
        order_item_columns
    )
    engine.dispose()
