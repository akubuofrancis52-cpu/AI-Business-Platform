import pytest
from uuid import uuid4

from app import app
from database.db import db
from models.business import Business
from models.customer import Customer
from models.ingredient import Ingredient
from models.inventory_reservation import InventoryReservation
from models.menu import Menu
from models.menu_ingredient import MenuIngredient
from models.order import Order
from models.order_item import OrderItem
from models.user import User
from services import inventory


def _inventory_context(*, stock_a=100, stock_b=100, order_items=None):
    suffix = uuid4().hex
    owner = User(
        username=f"inventory-owner-{suffix}",
        email=f"inventory-owner-{suffix}@example.test",
        password="test-only-hash",
    )
    db.session.add(owner)
    db.session.flush()
    business = Business(
        name=f"Inventory Test {suffix[:6]}",
        business_type="restaurant",
        owner_id=owner.id,
    )
    db.session.add(business)
    db.session.flush()
    customer = Customer(
        name="Inventory Customer",
        phone=f"+229{suffix[:8]}",
        business_id=business.id,
    )
    db.session.add(customer)

    ingredient_a = Ingredient(
        name="Flour",
        unit="g",
        business_id=business.id,
        active=True,
        stock_quantity=stock_a,
    )
    ingredient_b = Ingredient(
        name="Cheese",
        unit="g",
        business_id=business.id,
        active=True,
        stock_quantity=stock_b,
    )
    db.session.add_all([ingredient_a, ingredient_b])
    db.session.flush()

    burger = Menu(
        name="Burger",
        price=3000,
        available=True,
        business_id=business.id,
    )
    pizza = Menu(
        name="Pizza",
        price=5000,
        available=True,
        business_id=business.id,
    )
    db.session.add_all([burger, pizza])
    db.session.flush()
    db.session.add_all([
        MenuIngredient(menu_id=burger.id, ingredient_id=ingredient_a.id, quantity_required=2),
        MenuIngredient(menu_id=pizza.id, ingredient_id=ingredient_a.id, quantity_required=1),
        MenuIngredient(menu_id=pizza.id, ingredient_id=ingredient_b.id, quantity_required=3),
    ])

    order = Order(
        customer_name=customer.name,
        customer_phone=customer.phone,
        total_price=0,
        status="Pending",
        payment_status="Unpaid",
        business_id=business.id,
        customer_id=customer.id,
    )
    db.session.add(order)
    db.session.flush()

    lines = order_items if order_items is not None else [
        {"name": "Burger", "quantity": 1, "price": 3000}
    ]
    for line in lines:
        db.session.add(OrderItem(
            name=line["name"],
            quantity=line["quantity"],
            price=line.get("price", 3000),
            base_price=line.get("price", 3000),
            subtotal=line.get("price", 3000) * line["quantity"],
            order_id=order.id,
        ))
    db.session.commit()
    return business, customer, ingredient_a, ingredient_b, burger, pizza, order


def test_reservation_aggregates_shared_ingredients_and_is_idempotent():
    with app.app_context():
        _business, _customer, ingredient_a, _ingredient_b, _burger, _pizza, order = _inventory_context(
            order_items=[
                {"name": "Burger", "quantity": 2, "price": 3000},
                {"name": "Pizza", "quantity": 3, "price": 5000},
            ]
        )

        first = inventory.reserve_inventory_for_order(order)
        second = inventory.reserve_inventory_for_order(order)

        rows = InventoryReservation.query.filter_by(order_id=order.id).all()
        assert first["success"] is True
        assert second["success"] is True
        assert second["already_reserved"] is True
        assert len(rows) == 2
        flour = next(row for row in rows if row.ingredient_id == ingredient_a.id)
        assert flour.quantity_reserved == 7
        assert inventory.get_reserved_quantity(ingredient_a.id) == 7


def test_reservation_preflights_all_ingredients_without_partial_writes():
    with app.app_context():
        _business, _customer, _ingredient_a, ingredient_b, _burger, _pizza, order = _inventory_context(
            stock_a=100,
            stock_b=2,
            order_items=[
                {"name": "Burger", "quantity": 1, "price": 3000},
                {"name": "Pizza", "quantity": 1, "price": 5000},
            ],
        )

        result = inventory.reserve_inventory_for_order(order)

        assert result["success"] is False
        assert result["reason"] == "insufficient_inventory"
        assert result["ingredient_id"] == ingredient_b.id
        assert InventoryReservation.query.filter_by(order_id=order.id).count() == 0


def test_cross_tenant_recipe_is_rejected_by_check_filter_and_reservation():
    with app.app_context():
        business, _customer, _ingredient_a, _ingredient_b, burger, _pizza, order = _inventory_context()
        other_suffix = uuid4().hex
        other_owner = User(
            username=f"inventory-other-owner-{other_suffix}",
            email=f"inventory-other-owner-{other_suffix}@example.test",
            password="test-only-hash",
        )
        db.session.add(other_owner)
        db.session.flush()
        other_business = Business(
            name=f"Other Inventory Tenant {other_suffix[:6]}",
            business_type="restaurant",
            owner_id=other_owner.id,
        )
        db.session.add(other_business)
        db.session.flush()
        foreign_ingredient = Ingredient(
            name="Foreign flour",
            unit="g",
            business_id=other_business.id,
            active=True,
            stock_quantity=100,
        )
        db.session.add(foreign_ingredient)
        db.session.flush()
        db.session.add(MenuIngredient(
            menu_id=burger.id,
            ingredient_id=foreign_ingredient.id,
            quantity_required=1,
        ))
        db.session.commit()

        stock = inventory.check_menu_item_stock(burger.id, 1)
        filtered = inventory.filter_inventory_available_menu_items([burger])
        reserved = inventory.reserve_inventory_for_order(order)

        assert stock["available"] is False
        assert stock["reason"] == "insufficient_or_invalid_inventory"
        assert filtered == []
        assert reserved["success"] is False
        assert reserved["reason"] == "ingredient_missing_or_wrong_tenant"
        assert InventoryReservation.query.filter_by(order_id=order.id).count() == 0


def test_consume_inventory_decrements_exactly_once():
    with app.app_context():
        _business, _customer, ingredient_a, _ingredient_b, _burger, _pizza, order = _inventory_context(stock_a=20)
        reserved = inventory.reserve_inventory_for_order(order)
        assert reserved["success"] is True

        consumed = inventory.consume_inventory_for_order(order.id)
        consumed_again = inventory.consume_inventory_for_order(order.id)
        db.session.refresh(ingredient_a)

        assert consumed == 1
        assert consumed_again == 0
        assert ingredient_a.stock_quantity == 18
        row = InventoryReservation.query.filter_by(
            order_id=order.id,
            ingredient_id=ingredient_a.id,
        ).one()
        assert row.status == "consumed"


def test_consume_inventory_fails_closed_if_physical_stock_falls_below_reservation():
    with app.app_context():
        _business, _customer, ingredient_a, _ingredient_b, _burger, _pizza, order = _inventory_context(stock_a=20)
        inventory.reserve_inventory_for_order(order)
        ingredient_a.stock_quantity = 1
        db.session.commit()

        with pytest.raises(RuntimeError, match="below its reserved quantity"):
            inventory.consume_inventory_for_order(order.id)

        db.session.refresh(ingredient_a)
        row = InventoryReservation.query.filter_by(
            order_id=order.id,
            ingredient_id=ingredient_a.id,
        ).one()
        assert ingredient_a.stock_quantity == 1
        assert row.status == "reserved"


def test_reconcile_updates_reservations_after_active_order_edits(monkeypatch):
    from services.ai import order_executor

    with app.app_context():
        business, _customer, ingredient_a, _ingredient_b, _burger, _pizza, order = _inventory_context(stock_a=20)
        inventory.reserve_inventory_for_order(order)
        monkeypatch.setattr(order_executor, "order_mutations_enabled", lambda: True)

        added = order_executor.execute_order_action(
            business.id,
            order,
            {"action": "add_item", "item_name": "Burger", "quantity": 1},
        )
        db.session.refresh(ingredient_a)
        reservation = InventoryReservation.query.filter_by(
            order_id=order.id,
            ingredient_id=ingredient_a.id,
        ).one()
        assert added["success"] is True
        assert reservation.quantity_reserved == 4
        assert ingredient_a.stock_quantity == 20

        removed = order_executor.execute_order_action(
            business.id,
            order,
            {"action": "remove_item", "item_name": "Burger"},
        )
        db.session.refresh(reservation)
        assert removed["success"] is True
        assert reservation.status == "released"
        assert inventory.get_reserved_quantity(ingredient_a.id) == 0


def test_inventory_migration_adds_unique_index_and_is_idempotent():
    from sqlalchemy import create_engine, inspect, text
    from migrations.add_inventory_reservation_unique import upgrade

    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("""
            CREATE TABLE inventory_reservations (
                id INTEGER PRIMARY KEY,
                order_id INTEGER NOT NULL,
                ingredient_id INTEGER NOT NULL,
                quantity_reserved FLOAT NOT NULL,
                status VARCHAR(20) NOT NULL
            )
        """))

    assert upgrade(engine) == "uq_inventory_reservation_order_ingredient"
    assert upgrade(engine) == "uq_inventory_reservation_order_ingredient"
    indexes = inspect(engine).get_indexes("inventory_reservations")
    unique = next(index for index in indexes if index["name"] == "uq_inventory_reservation_order_ingredient")
    assert bool(unique["unique"]) is True
    engine.dispose()


def test_inventory_migration_refuses_existing_duplicate_reservations():
    from sqlalchemy import create_engine, text
    from migrations.add_inventory_reservation_unique import upgrade

    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("""
            CREATE TABLE inventory_reservations (
                id INTEGER PRIMARY KEY,
                order_id INTEGER NOT NULL,
                ingredient_id INTEGER NOT NULL,
                quantity_reserved FLOAT NOT NULL,
                status VARCHAR(20) NOT NULL
            )
        """))
        connection.execute(text("""
            INSERT INTO inventory_reservations
                (id, order_id, ingredient_id, quantity_reserved, status)
            VALUES (1, 10, 20, 2, 'reserved'), (2, 10, 20, 3, 'reserved')
        """))

    with pytest.raises(RuntimeError, match="duplicate rows must be reconciled"):
        upgrade(engine)
    engine.dispose()


def test_dashboard_order_quantity_edit_reconciles_inventory_atomically():
    from models.order_item import OrderItem

    with app.app_context():
        business, _customer, ingredient_a, _ingredient_b, _burger, _pizza, order = _inventory_context(
            stock_a=4,
            order_items=[{"name": "Burger", "quantity": 1, "price": 3000}],
        )
        line = OrderItem.query.filter_by(order_id=order.id).one()
        reserved = inventory.reserve_inventory_for_order(order)
        assert reserved["success"] is True
        owner_id = business.owner_id
        order_id = order.id
        item_id = line.id
        ingredient_id = ingredient_a.id
        business_id = business.id

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id

    rejected = client.post(
        f"/business/{business_id}/orders/{order_id}/modify",
        data={"item_id": item_id, "action": "update", "quantity": "3"},
    )
    assert rejected.status_code == 409

    with app.app_context():
        saved_line = db.session.get(OrderItem, item_id)
        saved_ingredient = db.session.get(Ingredient, ingredient_id)
        reservation = InventoryReservation.query.filter_by(
            order_id=order_id, ingredient_id=ingredient_id
        ).one()
        assert saved_line.quantity == 1
        assert reservation.quantity_reserved == 2
        saved_ingredient.stock_quantity = 10
        db.session.commit()

    accepted = client.post(
        f"/business/{business_id}/orders/{order_id}/modify",
        data={"item_id": item_id, "action": "update", "quantity": "3"},
    )
    assert accepted.status_code == 302

    with app.app_context():
        saved_line = db.session.get(OrderItem, item_id)
        reservation = InventoryReservation.query.filter_by(
            order_id=order_id, ingredient_id=ingredient_id
        ).one()
        assert saved_line.quantity == 3
        assert reservation.quantity_reserved == 6
