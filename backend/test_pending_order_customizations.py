import json
from uuid import uuid4

from app import app
from database.db import db
from models.business import Business
from models.business_settings import BusinessSettings
from models.customer import Customer
from models.menu import Menu
from models.pending_order import PendingOrder
from models.user import User
from services.ai import agent, order_extractor


def _pending_context(items=None):
    suffix = uuid4().hex
    owner = User(
        username=f"pending-custom-owner-{suffix}",
        email=f"pending-custom-owner-{suffix}@example.test",
        password="test-only-hash",
    )
    db.session.add(owner)
    db.session.flush()
    business = Business(
        name=f"Pending Customizations {suffix[:6]}",
        business_type="restaurant",
        owner_id=owner.id,
    )
    db.session.add(business)
    db.session.flush()
    db.session.add(BusinessSettings(
        business_id=business.id,
        currency_code="XOF",
        currency_symbol="FCFA",
        tax_enabled=True,
        tax_rate=10,
        tax_inclusive=False,
    ))
    customer = Customer(
        name="Pending Custom Customer",
        phone=f"+229{suffix[:8]}",
        business_id=business.id,
    )
    db.session.add(customer)
    menu = Menu(
        name="Chicken Burger",
        price=3000,
        available=True,
        modifiers_json=json.dumps([
            {"name": "Extra cheese", "price": 500, "max_quantity": 2},
            {"name": "Extra chicken", "price": 1000, "max_quantity": 1},
        ]),
        business_id=business.id,
    )
    db.session.add(menu)
    db.session.flush()

    pending = PendingOrder(
        business_id=business.id,
        customer_id=customer.id,
        items_json=json.dumps(items or [
            {
                "name": "Chicken Burger",
                "quantity": 1,
                "price": 3000,
                "base_price": 3000,
                "modifiers": [],
                "special_instructions": "",
                "subtotal": 3000,
            }
        ]),
        items_subtotal=3000,
        tax_amount=300,
        tax_rate=10,
        tax_enabled=True,
        tax_inclusive=False,
        currency_code="XOF",
        currency_symbol="FCFA",
        total_price=3300,
        status="pending",
    )
    db.session.add(pending)
    db.session.commit()
    return business, customer, menu, pending


def test_pending_add_item_preserves_configured_addons_and_recalculates_tax(monkeypatch):
    with app.app_context():
        business, customer, _menu, pending = _pending_context()
        monkeypatch.setattr(agent, "order_mutations_enabled", lambda: True)
        monkeypatch.setattr(
            order_extractor,
            "extract_order",
            lambda business_id, message: {
                "items": [{
                    "name": "Chicken Burger",
                    "quantity": 2,
                    "price": 3500,
                    "base_price": 3000,
                    "modifiers": [
                        {"name": "Extra cheese", "price": 500, "quantity": 1}
                    ],
                    "special_instructions": "No onions",
                    "subtotal": 7000,
                }],
                "unmatched": [],
                "total": 7000,
            },
        )

        result = agent.modify_pending_order(
            business.id,
            customer.phone,
            "add 2 chicken burgers with extra cheese, no onions",
            "English",
        )

        saved = db.session.get(PendingOrder, pending.id)
        items = json.loads(saved.items_json)
        assert result["type"] == "response"
        assert len(items) == 2
        assert items[1]["modifiers"] == [
            {"name": "Extra cheese", "price": 500, "quantity": 1}
        ]
        assert items[1]["special_instructions"] == "No onions"
        assert saved.items_subtotal == 10000
        assert saved.tax_amount == 1000
        assert saved.total_price == 11000


def test_quantity_only_pending_followup_asks_when_multiple_lines_exist():
    with app.app_context():
        business, customer, _menu, pending = _pending_context(items=[
            {"name": "Chicken Burger", "quantity": 1, "price": 3000, "subtotal": 3000},
            {"name": "Lemonade", "quantity": 1, "price": 1000, "subtotal": 1000},
        ])

        result = agent.update_pending_order_quantity(
            business.id,
            customer.phone,
            "make it 2",
        )

        assert result["type"] == "response"
        assert "Which item" in result["message"]
        saved = db.session.get(PendingOrder, pending.id)
        items = json.loads(saved.items_json)
        assert [item["quantity"] for item in items] == [1, 1]


def test_pending_remove_does_not_guess_between_customized_variants(monkeypatch):
    with app.app_context():
        items = [
            {
                "name": "Chicken Burger",
                "quantity": 1,
                "price": 3500,
                "base_price": 3000,
                "modifiers": [{"name": "Extra cheese", "price": 500, "quantity": 1}],
                "special_instructions": "",
                "subtotal": 3500,
            },
            {
                "name": "Chicken Burger",
                "quantity": 1,
                "price": 4000,
                "base_price": 3000,
                "modifiers": [{"name": "Extra chicken", "price": 1000, "quantity": 1}],
                "special_instructions": "",
                "subtotal": 4000,
            },
        ]
        business, customer, _menu, pending = _pending_context(items=items)
        monkeypatch.setattr(agent, "order_mutations_enabled", lambda: True)
        monkeypatch.setattr(
            order_extractor,
            "extract_order",
            lambda business_id, message: {
                "items": [{
                    "name": "Chicken Burger",
                    "quantity": 1,
                    "price": 3000,
                    "base_price": 3000,
                    "modifiers": [],
                    "special_instructions": "",
                    "subtotal": 3000,
                }],
                "unmatched": [],
                "total": 3000,
            },
        )

        result = agent.modify_pending_order(
            business.id,
            customer.phone,
            "remove chicken burger",
            "English",
        )

        assert result["type"] == "response"
        assert "multiple customized versions" in result["message"].lower()
        saved = db.session.get(PendingOrder, pending.id)
        assert len(json.loads(saved.items_json)) == 2


def test_pending_preview_message_displays_addons_instructions_and_tax():
    with app.app_context():
        items = [{
            "name": "Chicken Burger",
            "quantity": 1,
            "price": 3500,
            "base_price": 3000,
            "modifiers": [
                {"name": "Extra cheese", "price": 500, "quantity": 1}
            ],
            "special_instructions": "No onions",
            "subtotal": 3500,
        }]
        _business, _customer, _menu, pending = _pending_context(items=items)
        message = agent.build_pending_fulfillment_preview(pending, "English")

        assert "Extra cheese" in message
        assert "No onions" in message
        assert "Tax (10%)" in message
        assert "Total:" in message

def test_quantity_followup_respects_read_only_playground_context():
    from services.ai.execution_context import ORDER_MUTATIONS_ALLOWED

    with app.app_context():
        business, customer, _menu, pending = _pending_context()
        before_items = pending.items_json
        before_total = pending.total_price

        permission_token = ORDER_MUTATIONS_ALLOWED.set(False)
        try:
            result = agent.update_pending_order_quantity(
                business.id, customer.phone, "make it 2"
            )
        finally:
            ORDER_MUTATIONS_ALLOWED.reset(permission_token)

        assert result is None
        db.session.refresh(pending)
        assert pending.items_json == before_items
        assert pending.total_price == before_total

def test_pending_edit_does_not_overwrite_newer_preview_after_extraction(monkeypatch):
    with app.app_context():
        business, customer, _menu, pending = _pending_context()

        def competing_edit(business_id, message):
            current = db.session.get(PendingOrder, pending.id)
            newer_items = json.loads(current.items_json)
            newer_items[0]["quantity"] = 2
            newer_items[0]["subtotal"] = 6000
            current.items_json = json.dumps(newer_items)
            from services.order_pricing import recalculate_record_totals
            recalculate_record_totals(current, 6000)
            db.session.commit()
            return {
                "items": [{
                    "name": "Chicken Burger", "quantity": 1,
                    "price": 3000, "base_price": 3000,
                    "modifiers": [], "special_instructions": "",
                    "subtotal": 3000,
                }],
                "unmatched": [], "total": 3000,
            }

        monkeypatch.setattr(order_extractor, "extract_order", competing_edit)
        result = agent.modify_pending_order(
            business.id, customer.phone, "add chicken burger", "English"
        )

        assert result["type"] == "response"
        assert "changed while" in result["message"].lower()
        db.session.refresh(pending)
        saved_items = json.loads(pending.items_json)
        assert len(saved_items) == 1
        assert saved_items[0]["quantity"] == 2


def test_quantity_edit_does_not_overwrite_newer_preview_after_extraction(monkeypatch):
    with app.app_context():
        business, customer, _menu, pending = _pending_context()

        def competing_edit(business_id, message):
            current = db.session.get(PendingOrder, pending.id)
            newer_items = json.loads(current.items_json)
            newer_items[0]["quantity"] = 2
            newer_items[0]["subtotal"] = 6000
            current.items_json = json.dumps(newer_items)
            from services.order_pricing import recalculate_record_totals
            recalculate_record_totals(current, 6000)
            db.session.commit()
            return {
                "items": [{
                    "name": "Chicken Burger", "quantity": 3,
                    "price": 3000, "base_price": 3000,
                    "modifiers": [], "special_instructions": "",
                    "subtotal": 9000,
                }],
                "unmatched": [], "total": 9000,
            }

        monkeypatch.setattr(order_extractor, "extract_order", competing_edit)
        result = agent.update_pending_order_quantity(
            business.id, customer.phone, "make it 3 Chicken Burger"
        )

        assert result["type"] == "response"
        assert "changed while" in result["message"].lower()
        db.session.refresh(pending)
        saved_items = json.loads(pending.items_json)
        assert len(saved_items) == 1
        assert saved_items[0]["quantity"] == 2
