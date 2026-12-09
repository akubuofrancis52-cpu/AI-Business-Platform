from datetime import datetime, timezone
from uuid import uuid4

from app import app
from database.db import db
from models.business import Business
from models.order import Order
from models.user import User


def _seed_business_and_orders():
    suffix = uuid4().hex
    owner = User(
        username=f"live-desk-{suffix}",
        email=f"live-desk-{suffix}@example.test",
        password="test-only-hash",
    )
    other_owner = User(
        username=f"live-desk-other-{suffix}",
        email=f"live-desk-other-{suffix}@example.test",
        password="test-only-hash",
    )
    db.session.add_all([owner, other_owner])
    db.session.flush()
    business = Business(name="Live Desk Test", business_type="restaurant", owner_id=owner.id)
    other_business = Business(name="Other Tenant", business_type="restaurant", owner_id=other_owner.id)
    db.session.add_all([business, other_business])
    db.session.flush()

    pending = Order(
        customer_name="Waiting Customer", customer_phone="+22960000001",
        total_price=2500, status="Pending", business_id=business.id,
        currency_symbol="FCFA", created_at=datetime.now(timezone.utc),
    )
    acknowledged = Order(
        customer_name="Already Seen", customer_phone="+22960000002",
        total_price=3000, status="Pending", business_id=business.id,
        staff_acknowledged_at=datetime.now(timezone.utc), staff_acknowledged_by=owner.id,
    )
    accepted = Order(
        customer_name="Accepted Customer", customer_phone="+22960000003",
        total_price=3500, status="Accepted", business_id=business.id,
    )
    foreign = Order(
        customer_name="Other Restaurant", customer_phone="+22960000004",
        total_price=4000, status="Pending", business_id=other_business.id,
    )
    db.session.add_all([pending, acknowledged, accepted, foreign])
    db.session.commit()
    return owner.id, business.id, other_business.id, pending.id, foreign.id, accepted.id


def test_live_order_alerts_are_pending_unacknowledged_and_tenant_scoped():
    with app.app_context():
        owner_id, business_id, _, pending_id, _, _ = _seed_business_and_orders()

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id

    response = client.get(f"/api/business/{business_id}/live-order-alerts")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["success"] is True
    assert [order["id"] for order in payload["orders"]] == [pending_id]
    assert payload["orders"][0]["currency"] == "FCFA"


def test_acknowledgement_is_persistent_and_idempotent():
    with app.app_context():
        owner_id, business_id, _, pending_id, _, _ = _seed_business_and_orders()

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id

    first = client.post(f"/api/business/{business_id}/orders/{pending_id}/acknowledge")
    assert first.status_code == 200
    assert first.get_json()["already_acknowledged"] is False

    second = client.post(f"/api/business/{business_id}/orders/{pending_id}/acknowledge")
    assert second.status_code == 200
    assert second.get_json()["already_acknowledged"] is True

    alerts = client.get(f"/api/business/{business_id}/live-order-alerts")
    assert alerts.get_json()["orders"] == []

    with app.app_context():
        order = db.session.get(Order, pending_id)
        assert order.staff_acknowledged_at is not None
        assert order.staff_acknowledged_by == owner_id


def test_live_order_desk_cannot_acknowledge_another_tenant_order():
    with app.app_context():
        owner_id, business_id, _, _, foreign_id, _ = _seed_business_and_orders()

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id

    response = client.post(f"/api/business/{business_id}/orders/{foreign_id}/acknowledge")
    assert response.status_code == 404


def test_live_order_desk_rejects_acknowledgement_after_order_leaves_pending():
    with app.app_context():
        owner_id, business_id, _, _, _, accepted_id = _seed_business_and_orders()

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id

    response = client.post(f"/api/business/{business_id}/orders/{accepted_id}/acknowledge")
    assert response.status_code == 409


def test_business_dashboard_renders_live_order_desk():
    with app.app_context():
        owner_id, business_id, _, _, _, _ = _seed_business_and_orders()
        db.session.add(Order(
            customer_name="Paid Today",
            customer_phone="+22960000005",
            total_price=5000,
            status="Completed",
            payment_status="Paid",
            business_id=business_id,
            created_at=datetime.now(timezone.utc),
        ))
        db.session.commit()

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id

    response = client.get(f"/business/{business_id}")
    assert response.status_code == 200
    assert b"Live Order Desk" in response.data
    assert b"Enable alert sound" in response.data
    assert b"acknowledge" in response.data.lower()
    # The restaurant-first workspace exposes real operational metrics and
    # navigation while preserving the existing live-order desk.
    assert b"RESTAURANT ADMIN" in response.data
    assert b"Orders Today" in response.data
    assert b"Paid Revenue Today" in response.data
    assert b"Awaiting Acknowledgement" in response.data
    assert b"Available Menu Items" in response.data
    assert b"WhatsApp inbox" in response.data
    assert b"Allergen safety" in response.data
    assert b"5,000" in response.data
    assert b"1 confirmed paid orders" in response.data
    assert b"Awaiting Acknowledgement" in response.data
