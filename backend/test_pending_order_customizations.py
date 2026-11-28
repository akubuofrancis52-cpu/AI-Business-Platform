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
