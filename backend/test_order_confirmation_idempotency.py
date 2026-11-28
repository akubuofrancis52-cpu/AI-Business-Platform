from uuid import uuid4

from app import app
from database.db import db
from services.ai import agent_tools


def _seed_confirmed_preview(*, preview_status="confirmed"):
    from models.business import Business
    from models.customer import Customer
    from models.menu import Menu
    from models.order import Order
    from models.pending_order import PendingOrder
    from models.user import User

    with app.app_context():
        suffix = uuid4().hex
        owner = User(
            username=f"idempotency-owner-{suffix}",
            email=f"idempotency-owner-{suffix}@example.test",
            password="test-only-hash",
        )
        db.session.add(owner)
        db.session.flush()

        business = Business(
            name="Idempotency Restaurant",
            business_type="restaurant",
            owner_id=owner.id,
        )
        db.session.add(business)
        db.session.flush()

        customer = Customer(
            name="Test Customer",
            phone=f"+229{suffix[:8]}",
            business_id=business.id,
        )
        db.session.add(customer)
        db.session.flush()

        menu_item = Menu(
            name="Test Burger",
            price=2500,
            available=True,
            business_id=business.id,
        )
        db.session.add(menu_item)
        db.session.flush()

        preview = PendingOrder(
            business_id=business.id,
            customer_id=customer.id,
            items_json='[{"name":"Test Burger","quantity":1}]',
            total_price=2500,
            status=preview_status,
            fulfillment_type="pickup",
        )
        db.session.add(preview)
        db.session.flush()

        existing_order = Order(
            customer_name=customer.name,
            customer_phone=customer.phone,
            fulfillment_type="pickup",
            total_price=2500,
            status="Pending",
            payment_status="Unpaid",
            payment_method="PayDunya",
            payment_token="existing-provider-token",
            business_id=business.id,
            customer_id=customer.id,
            pending_order_id=preview.id,
        )
        db.session.add(existing_order)
        db.session.commit()

        return business.id, customer.phone, preview.id, existing_order.id


def _forbid_new_checkout(*args, **kwargs):
    raise AssertionError(
        "A duplicate confirmation must not create another PayDunya invoice."
    )


def test_repeated_confirmation_returns_existing_order_without_new_order_or_invoice(
    monkeypatch
):
    from models.order import Order
    from models.pending_order import PendingOrder

    business_id, phone, preview_id, order_id = _seed_confirmed_preview(
        preview_status="confirmed"
    )
    monkeypatch.setattr(agent_tools, "order_mutations_enabled", lambda: True)
    monkeypatch.setattr(
        agent_tools, "create_checkout_invoice", _forbid_new_checkout
    )

    with app.app_context():
        result = agent_tools.confirm_pending_order(business_id, phone)

        assert result["success"] is True
        assert result["already_confirmed"] is True
        assert result["order"]["id"] == order_id
        assert result["order"]["payment_status"] == "Unpaid"
        assert result["payment"]["token"] == "existing-provider-token"
        assert Order.query.filter_by(
            business_id=business_id,
            pending_order_id=preview_id,
        ).count() == 1
        assert db.session.get(PendingOrder, preview_id).status == "confirmed"


def test_unique_constraint_conflict_recovers_existing_order_without_new_invoice(
    monkeypatch
):
    from models.order import Order
    from models.pending_order import PendingOrder

    business_id, phone, preview_id, order_id = _seed_confirmed_preview(
        preview_status="pending"
    )
    monkeypatch.setattr(agent_tools, "order_mutations_enabled", lambda: True)
    monkeypatch.setattr(
        agent_tools, "create_checkout_invoice", _forbid_new_checkout
    )

    with app.app_context():
        result = agent_tools.confirm_pending_order(business_id, phone)

        assert result["success"] is True
        assert result["already_confirmed"] is True
        assert result["order"]["id"] == order_id
        assert result["order"]["payment_status"] == "Unpaid"
        assert Order.query.filter_by(
            business_id=business_id,
            pending_order_id=preview_id,
        ).count() == 1
        # The competing transaction's preview state is not overwritten by
        # this rolled-back attempt; the existing order remains authoritative.
        assert db.session.get(PendingOrder, preview_id).status == "pending"


def test_order_pending_order_id_unique_index_rejects_second_order():
    from sqlalchemy.exc import IntegrityError
    from models.order import Order

    business_id, phone, preview_id, _ = _seed_confirmed_preview(
        preview_status="confirmed"
    )

    with app.app_context():
        duplicate = Order(
            customer_name="Test Customer",
            customer_phone=phone,
            fulfillment_type="pickup",
            total_price=2500,
            status="Pending",
            payment_status="Unpaid",
            business_id=business_id,
            pending_order_id=preview_id,
        )
        db.session.add(duplicate)

        try:
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
        else:
            db.session.rollback()
            raise AssertionError(
                "The database accepted two orders for one pending order."
            )

        assert Order.query.filter_by(
            business_id=business_id,
            pending_order_id=preview_id,
        ).count() == 1


def test_whatsapp_confirmation_revalidates_delivery_fee_and_snapshots_it(monkeypatch):
    import json
    from models.business_settings import BusinessSettings
    from models.menu import Menu
    from models.order_item import OrderItem
    from models.pending_order import PendingOrder
    from models.customer import Customer
    from models.business import Business
    from models.user import User
    from services.ai import agent_tools

    with app.app_context():
        suffix = uuid4().hex
        owner = User(
            username=f"fulfillment-confirm-owner-{suffix}",
            email=f"fulfillment-confirm-owner-{suffix}@example.test",
            password="test-only-hash",
        )
        db.session.add(owner)
        db.session.flush()
        business = Business(
            name="Fulfillment Confirmation", business_type="restaurant",
            owner_id=owner.id,
        )
        db.session.add(business)
        db.session.flush()
        settings = BusinessSettings(
            business_id=business.id, delivery_enabled=True, pickup_enabled=True,
            minimum_order_amount=1000, delivery_zones_text="Cadjehoun|500",
            estimated_prep_time_minutes=35,
        )
        customer = Customer(
            name="Fulfillment Customer", phone=f"+229{suffix[:8]}",
            business_id=business.id,
        )
        menu = Menu(
            name="Burger", price=3000, available=True, business_id=business.id,
        )
        db.session.add_all([settings, customer, menu])
        db.session.flush()
        preview = PendingOrder(
            business_id=business.id, customer_id=customer.id,
            items_json=json.dumps([{"name": "Burger", "quantity": 1}]),
            total_price=3000, items_subtotal=3000, currency_code="XOF",
            currency_symbol="FCFA", status="pending",
            fulfillment_type="delivery",
            delivery_address="Rue 12, Cadjehoun, Cotonou",
            delivery_instructions="Ring bell",
        )
        db.session.add(preview)
        db.session.commit()
        business_id, phone, preview_id = business.id, customer.phone, preview.id

    captured = {}
    def fake_checkout_invoice(*, order, business, customer, items):
        captured["total"] = order.total_price
        captured["delivery_fee"] = order.delivery_fee
        return {"success": True, "token": "sandbox-token", "checkout_url": "https://checkout.invalid/pay"}

    monkeypatch.setattr(agent_tools, "order_mutations_enabled", lambda: True)
    monkeypatch.setattr(agent_tools, "create_checkout_invoice", fake_checkout_invoice)
    with app.app_context():
        result = agent_tools.confirm_pending_order(business_id, phone)
        order_id = result["order"]["id"]
        order = db.session.get(__import__("models.order", fromlist=["Order"]).Order, order_id)
        stored_preview = db.session.get(PendingOrder, preview_id)
        assert result["success"] is True
        assert result["order"]["total"] == 3500
        assert result["order"]["delivery_fee"] == 500
        assert captured == {"total": 3500, "delivery_fee": 500}
        assert order.payment_status == "Unpaid"
        assert order.delivery_zone == "Cadjehoun"
        assert order.estimated_prep_time_minutes == 35
        assert stored_preview.status == "confirmed"
        assert OrderItem.query.filter_by(order_id=order_id).count() == 1
