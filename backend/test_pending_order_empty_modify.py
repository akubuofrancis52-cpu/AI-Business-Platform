"""
Regression tests for D-02.

defect:
    modify_pending_order() answered "Your pending order is now empty."
    BEFORE persisting the removal. The PendingOrder row kept its
    original items_json and stayed status="pending", so the next
    "yes" turned the removed items back into a real, paid Order.

These tests drive the REAL production functions
(services.ai.agent.modify_pending_order, plus
services.ai.agent_tools.get_pending_order and
services.ai.agent_tools.confirm_pending_order) against the real
database. Neither the modifier nor the confirmation path is faked.

The only stubs are hard offline guards: they make an accidental
external call fail loudly instead of contacting a provider.
"""

import itertools
import json

import pytest

from app import app
from database.db import db
from models.business import Business
from models.customer import Customer
from models.menu import Menu
from models.order import Order
from models.order_item import OrderItem
from models.pending_order import PendingOrder
from models.user import User

from services.ai import agent_tools
from services.ai import order_extractor
from services.ai.agent import modify_pending_order
from services.ai.agent_tools import (
    confirm_pending_order,
    get_pending_order,
)


BUSINESS_NAME = "D02 Pending Order Test Restaurant"

LEMONADE = "Lemonade"
FRIES = "Fries"

MENU_PRICES = {
    LEMONADE: 900.0,
    FRIES: 1000.0,
}

PHONE_SEQUENCE = itertools.count(1)


def _item(name, quantity):
    """Build a pending-order item exactly like create_order_preview does."""

    price = MENU_PRICES[name]

    return {
        "name": name,
        "quantity": quantity,
        "price": price,
        "subtotal": float(price * quantity),
    }


def _seed_business_and_menu():
    user = User.query.filter_by(
        username="d02_regression_user",
    ).first()

    if not user:
        user = User(
            username="d02_regression_user",
            email="d02-regression@example.com",
        )
        user.set_password("test-password")
        db.session.add(user)
        db.session.flush()

    business = Business.query.filter_by(
        name=BUSINESS_NAME,
    ).first()

    if not business:
        business = Business(
            name=BUSINESS_NAME,
            business_type="Restaurant",
            owner_id=user.id,
        )
        db.session.add(business)
        db.session.flush()

    for name, price in MENU_PRICES.items():
        existing = Menu.query.filter_by(
            business_id=business.id,
            name=name,
        ).first()

        if not existing:
            db.session.add(
                Menu(
                    name=name,
                    description=f"D-02 test menu item: {name}",
                    price=price,
                    category="Test",
                    available=True,
                    business_id=business.id,
                )
            )

    db.session.commit()

    return business.id


def _seed_pending_order(items):
    """Create a customer with one confirmable pending-order preview."""

    business_id = _seed_business_and_menu()

    phone = f"DEMO-D02-{next(PHONE_SEQUENCE):04d}"

    customer = Customer(
        name="D02 Customer",
        phone=phone,
        business_id=business_id,
    )

    db.session.add(customer)
    db.session.flush()

    preview = PendingOrder(
        business_id=business_id,
        customer_id=customer.id,
        items_json=json.dumps(items),
        total_price=float(
            sum(
                item["subtotal"]
                for item in items
            )
        ),
        status="pending",
    )

    db.session.add(preview)
    db.session.commit()

    return {
        "business_id": business_id,
        "phone": phone,
        "preview_id": preview.id,
    }


def _read_preview(preview_id):
    """
    Read the PendingOrder row back from the database.

    The session is dropped first so this is persisted state and not
    the in-memory identity map of the call that wrote it.
    """

    db.session.expire_all()
    db.session.remove()

    return db.session.get(
        PendingOrder,
        preview_id,
    )


def _stored_items(preview_id):
    preview = _read_preview(preview_id)

    assert preview is not None

    return json.loads(preview.items_json)


def _orders_for_phone(phone):
    return Order.query.filter_by(
        customer_phone=phone,
    ).all()


def _order_items_for_phone(phone):
    items = []

    for order in _orders_for_phone(phone):
        items.extend(
            OrderItem.query.filter_by(
                order_id=order.id,
            ).all()
        )

    return items


@pytest.fixture(autouse=True)
def forbid_external_services(monkeypatch):
    """
    Hard offline guard.

    The extractor local fast path must satisfy these tests. If a
    message ever stopped resolving locally, this raises instead of
    silently reaching an LLM provider, and the same guard keeps the
    PayDunya checkout out of the test run.
    """

    def forbidden(*args, **kwargs):
        raise AssertionError(
            "D-02 regression tests must not contact "
            "any external service."
        )

    monkeypatch.setattr(
        order_extractor.OpenAIProvider,
        "generate",
        forbidden,
        raising=False,
    )

    monkeypatch.setattr(
        agent_tools,
        "create_checkout_invoice",
        forbidden,
        raising=False,
    )


@pytest.fixture(autouse=True)
def clean_test_rows():
    """Leave no rows behind, so each test starts from the same state."""

    yield

    with app.app_context():
        business = Business.query.filter_by(
            name=BUSINESS_NAME,
        ).first()

        if business:
            order_ids = [
                order.id
                for order in Order.query.filter_by(
                    business_id=business.id,
                ).all()
            ]

            if order_ids:
                OrderItem.query.filter(
                    OrderItem.order_id.in_(order_ids)
                ).delete(synchronize_session=False)

            Order.query.filter_by(
                business_id=business.id,
            ).delete(synchronize_session=False)

            PendingOrder.query.filter_by(
                business_id=business.id,
            ).delete(synchronize_session=False)

            Customer.query.filter_by(
                business_id=business.id,
            ).delete(synchronize_session=False)

            db.session.commit()

        db.session.remove()


# ============================================================
# A. SINGLE-ITEM REMOVAL (the D-02 trigger)
# ============================================================

def test_removing_the_only_item_persists_empty_state():
    with app.app_context():
        seeded = _seed_pending_order([
            _item(LEMONADE, 1),
        ])

        result = modify_pending_order(
            seeded["business_id"],
            seeded["phone"],
            "enleve lemonade",
            "English",
        )

        # The customer is told the pending order is empty.
        assert result is not None
        assert result["type"] == "response"
        assert "empty" in result["message"].lower()

        # The database must agree with that answer.
        stored = _read_preview(seeded["preview_id"])

        assert json.loads(stored.items_json) == []
        assert LEMONADE not in stored.items_json
        assert float(stored.total_price or 0) == 0.0

        # The preview left the confirmable "pending" state.
        assert stored.status != "pending"
        assert stored.status == "cancelled"


def test_emptied_preview_is_not_reported_as_pending():
    with app.app_context():
        seeded = _seed_pending_order([
            _item(LEMONADE, 1),
        ])

        modify_pending_order(
            seeded["business_id"],
            seeded["phone"],
            "enleve lemonade",
            "English",
        )

        # The lookup run_agent() uses before confirming finds nothing.
        pending = get_pending_order(
            seeded["business_id"],
            seeded["phone"],
        )

        assert pending.get("success") is False


def test_emptied_preview_cannot_be_confirmed():
    with app.app_context():
        seeded = _seed_pending_order([
            _item(LEMONADE, 1),
        ])

        modify_pending_order(
            seeded["business_id"],
            seeded["phone"],
            "enleve lemonade",
            "English",
        )

        # A later "yes" must not create an order.
        confirmation = confirm_pending_order(
            seeded["business_id"],
            seeded["phone"],
        )

        assert confirmation.get("success") is False

        assert _orders_for_phone(seeded["phone"]) == []

        assert _order_items_for_phone(
            seeded["phone"]
        ) == []


# ============================================================
# B. MULTI-QUANTITY FINAL REMOVAL
# ============================================================

def test_removing_every_unit_in_one_request_persists_empty_state():
    with app.app_context():
        seeded = _seed_pending_order([
            _item(LEMONADE, 2),
        ])

        result = modify_pending_order(
            seeded["business_id"],
            seeded["phone"],
            "enleve 2 lemonade",
            "English",
        )

        assert result is not None
        assert "empty" in result["message"].lower()

        stored = _read_preview(seeded["preview_id"])

        assert json.loads(stored.items_json) == []
        assert LEMONADE not in stored.items_json
        assert float(stored.total_price or 0) == 0.0
        assert stored.status == "cancelled"

        confirmation = confirm_pending_order(
            seeded["business_id"],
            seeded["phone"],
        )

        assert confirmation.get("success") is False
        assert _orders_for_phone(seeded["phone"]) == []
        assert _order_items_for_phone(seeded["phone"]) == []


def test_removing_every_distinct_item_persists_empty_state():
    with app.app_context():
        seeded = _seed_pending_order([
            _item(LEMONADE, 1),
            _item(FRIES, 1),
        ])

        result = modify_pending_order(
            seeded["business_id"],
            seeded["phone"],
            "enleve lemonade et fries",
            "English",
        )

        assert result is not None
        assert "empty" in result["message"].lower()

        stored = _read_preview(seeded["preview_id"])

        assert json.loads(stored.items_json) == []
        assert stored.status == "cancelled"

        confirmation = confirm_pending_order(
            seeded["business_id"],
            seeded["phone"],
        )

        assert confirmation.get("success") is False
        assert _orders_for_phone(seeded["phone"]) == []


# ============================================================
# C. CONTROL: PARTIAL REMOVAL
# ============================================================

def test_partial_removal_keeps_remaining_quantity():
    with app.app_context():
        seeded = _seed_pending_order([
            _item(LEMONADE, 2),
        ])

        result = modify_pending_order(
            seeded["business_id"],
            seeded["phone"],
            "enleve 1 lemonade",
            "English",
        )

        assert result is not None
        assert "updated order" in result["message"].lower()

        stored = _read_preview(seeded["preview_id"])

        items = json.loads(stored.items_json)

        assert len(items) == 1
        assert items[0]["name"] == LEMONADE
        assert items[0]["quantity"] == 1
        assert float(items[0]["subtotal"]) == 900.0
        assert float(stored.total_price) == 900.0
        assert stored.status == "pending"

        # A non-empty preview is still confirmable.
        confirmation = confirm_pending_order(
            seeded["business_id"],
            seeded["phone"],
        )

        assert confirmation.get("success") is True

        orders = _orders_for_phone(seeded["phone"])

        assert len(orders) == 1
        assert float(orders[0].total_price) == 900.0

        order_items = _order_items_for_phone(
            seeded["phone"]
        )

        assert len(order_items) == 1
        assert order_items[0].name == LEMONADE
        assert order_items[0].quantity == 1


# ============================================================
# D. CONTROL: MULTI-LINE ORDER
# ============================================================

def test_removing_one_line_keeps_the_other_line():
    with app.app_context():
        seeded = _seed_pending_order([
            _item(LEMONADE, 1),
            _item(FRIES, 1),
        ])

        result = modify_pending_order(
            seeded["business_id"],
            seeded["phone"],
            "enleve fries",
            "English",
        )

        assert result is not None
        assert "updated order" in result["message"].lower()

        items = _stored_items(seeded["preview_id"])

        assert len(items) == 1
        assert items[0]["name"] == LEMONADE
        assert items[0]["quantity"] == 1
        assert FRIES not in json.dumps(items)

        stored = _read_preview(seeded["preview_id"])

        assert stored.status == "pending"

        confirmation = confirm_pending_order(
            seeded["business_id"],
            seeded["phone"],
        )

        assert confirmation.get("success") is True

        order_items = _order_items_for_phone(
            seeded["phone"]
        )

        assert len(order_items) == 1
        assert order_items[0].name == LEMONADE
        assert order_items[0].quantity == 1


# ============================================================
# PRESERVED BEHAVIOUR: ADD AND SET QUANTITY
# ============================================================

def test_adding_an_item_still_persists_and_stays_confirmable():
    with app.app_context():
        seeded = _seed_pending_order([
            _item(LEMONADE, 1),
        ])

        result = modify_pending_order(
            seeded["business_id"],
            seeded["phone"],
            "ajoute 1 fries",
            "English",
        )

        assert result is not None
        assert "updated order" in result["message"].lower()

        items = _stored_items(seeded["preview_id"])

        assert len(items) == 2

        names = {
            item["name"]: item["quantity"]
            for item in items
        }

        assert names[LEMONADE] == 1
        assert names[FRIES] == 1

        stored = _read_preview(seeded["preview_id"])

        assert float(stored.total_price) == 1900.0
        assert stored.status == "pending"

        confirmation = confirm_pending_order(
            seeded["business_id"],
            seeded["phone"],
        )

        assert confirmation.get("success") is True
        assert len(
            _order_items_for_phone(seeded["phone"])
        ) == 2


def test_setting_a_quantity_still_persists():
    with app.app_context():
        seeded = _seed_pending_order([
            _item(LEMONADE, 1),
        ])

        result = modify_pending_order(
            seeded["business_id"],
            seeded["phone"],
            "mets 2 lemonade",
            "English",
        )

        assert result is not None
        assert "updated order" in result["message"].lower()

        items = _stored_items(seeded["preview_id"])

        assert len(items) == 1
        assert items[0]["name"] == LEMONADE
        assert items[0]["quantity"] == 2

        stored = _read_preview(seeded["preview_id"])

        assert float(stored.total_price) == 1800.0
        assert stored.status == "pending"
