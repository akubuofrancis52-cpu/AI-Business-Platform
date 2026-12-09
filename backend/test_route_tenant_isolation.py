from uuid import uuid4

from app import app
from database.db import db
from models.business import Business
from models.customer import Customer
from models.menu import Menu
from models.user import User


def _two_tenants():
    suffix = uuid4().hex
    owner_a = User(
        username=f"route-owner-a-{suffix}",
        email=f"route-owner-a-{suffix}@example.test",
        password="test-only-hash",
    )
    owner_b = User(
        username=f"route-owner-b-{suffix}",
        email=f"route-owner-b-{suffix}@example.test",
        password="test-only-hash",
    )
    db.session.add_all([owner_a, owner_b])
    db.session.flush()
    business_a = Business(
        name=f"Route Tenant A {suffix}",
        business_type="restaurant",
        owner_id=owner_a.id,
    )
    business_b = Business(
        name=f"Route Tenant B {suffix}",
        business_type="restaurant",
        owner_id=owner_b.id,
    )
    db.session.add_all([business_a, business_b])
    db.session.flush()
    customer_b = Customer(
        name="Private Tenant B Customer",
        phone=f"+229{suffix[:8]}",
        business_id=business_b.id,
    )
    menu_b = Menu(
        name="Private Tenant B Menu Item",
        description="Must not be editable by tenant A",
        price=1500,
        category="Main",
        available=True,
        business_id=business_b.id,
    )
    db.session.add_all([customer_b, menu_b])
    db.session.commit()
    return owner_a.id, business_b.id, customer_b.id, menu_b.id


def test_business_routes_reject_cross_tenant_owner_access():
    with app.app_context():
        owner_a_id, business_b_id, customer_b_id, _menu_b_id = _two_tenants()

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_a_id

    get_paths = [
        f"/business/{business_b_id}",
        f"/business/{business_b_id}/orders",
        f"/business/{business_b_id}/menu/search",
        f"/business/{business_b_id}/customers",
        f"/business/{business_b_id}/settings",
        f"/business/{business_b_id}/ai",
        f"/business/{business_b_id}/ai-order",
        f"/business/{business_b_id}/orders/create",
        f"/business/{business_b_id}/menu/create",
        f"/business/{business_b_id}/inbox",
        f"/business/{business_b_id}/customer/{customer_b_id}",
        f"/api/business/{business_b_id}/live-order-alerts",
        f"/business/{business_b_id}/orders/999999/paydunya/status",
    ]
    for path in get_paths:
        response = client.get(path)
        assert response.status_code == 404, (path, response.status_code)

    # Every dashboard/API route in this matrix must also reject an anonymous
    # browser, rather than relying on an obscured business ID.
    anonymous = app.test_client()
    assert anonymous.get(f"/business/{business_b_id}").status_code == 302
    assert anonymous.get(
        f"/api/business/{business_b_id}/live-order-alerts"
    ).status_code == 401

    cross_tenant_mutations = [
        (f"/business/{business_b_id}/orders/999999/modify", {"items": "[]"}),
        (f"/business/{business_b_id}/orders/999999/cancel", {}),
        (f"/business/{business_b_id}/orders/999999/status", {"status": "Accepted"}),
        (f"/business/{business_b_id}/orders/999999/pay", {"payment_method": "cash"}),
        (f"/business/{business_b_id}/orders/999999/unpay", {}),
        (f"/business/{business_b_id}/orders/999999/paydunya", {}),
        (f"/business/{business_b_id}/ai-order/modify", {"message": "change it"}),
    ]
    for path, payload in cross_tenant_mutations:
        response = client.post(path, data=payload)
        assert response.status_code == 404, (path, response.status_code)

    takeover = client.post(
        f"/business/{business_b_id}/customer/{customer_b_id}/human-takeover",
        data={"enabled": "true"},
    )
    assert takeover.status_code == 404

    order_status = client.post(
        f"/business/{business_b_id}/orders/999999/status",
        data={"status": "Accepted"},
    )
    assert order_status.status_code == 404


def test_menu_edit_and_delete_reject_cross_tenant_owner_access():
    with app.app_context():
        owner_a_id, _business_b_id, _customer_b_id, menu_b_id = _two_tenants()

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_a_id

    edit = client.get(f"/menu/{menu_b_id}/edit")
    assert edit.status_code == 403
    assert b"Unauthorized" in edit.data

    delete = client.post(f"/menu/{menu_b_id}/delete")
    assert delete.status_code == 403

    with app.app_context():
        assert db.session.get(Menu, menu_b_id) is not None


def test_foreign_resource_ids_are_rejected_even_when_business_id_is_owned():
    """Exercise IDOR attempts with real foreign IDs, not nonexistent IDs."""
    from models.order import Order
    from models.order_item import OrderItem
    from models.conversation import Conversation

    with app.app_context():
        suffix = uuid4().hex
        owner_a = User(username=f"idor-a-{suffix}", email=f"idor-a-{suffix}@example.test", password="x")
        owner_b = User(username=f"idor-b-{suffix}", email=f"idor-b-{suffix}@example.test", password="x")
        db.session.add_all([owner_a, owner_b])
        db.session.flush()
        business_a = Business(name=f"IDOR A {suffix}", business_type="restaurant", owner_id=owner_a.id)
        business_b = Business(name=f"IDOR B {suffix}", business_type="restaurant", owner_id=owner_b.id)
        db.session.add_all([business_a, business_b])
        db.session.flush()
        customer_a = Customer(name="A Customer", phone=f"+229A{suffix[:8]}", business_id=business_a.id)
        customer_b = Customer(name="B Private Customer", phone=f"+229B{suffix[:8]}", business_id=business_b.id)
        db.session.add_all([customer_a, customer_b])
        db.session.flush()
        foreign_order = Order(
            customer_name="B Private Customer", customer_phone=customer_b.phone,
            total_price=7500, status="Pending", payment_status="Unpaid",
            business_id=business_b.id, customer_id=customer_b.id,
        )
        db.session.add(foreign_order)
        db.session.flush()
        foreign_item = OrderItem(name="B Private Dish", quantity=1, price=7500, subtotal=7500, order_id=foreign_order.id)
        foreign_conversation = Conversation(
            customer_id=customer_b.id, message="B private message", response="B private response",
        )
        db.session.add_all([foreign_item, foreign_conversation])
        db.session.commit()
        ids = (owner_a.id, business_a.id, business_b.id, customer_a.id, customer_b.id, foreign_order.id, foreign_item.id, foreign_conversation.id)

    owner_a_id, business_a_id, business_b_id, customer_a_id, customer_b_id, foreign_order_id, foreign_item_id, foreign_conversation_id = ids
    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_a_id

    # Business A is legitimately owned, but the resource IDs belong to B.
    foreign_order_paths = [
        (f"/business/{business_a_id}/orders/{foreign_order_id}/modify", {"item_id": str(foreign_item_id), "action": "update", "quantity": "2"}),
        (f"/business/{business_a_id}/orders/{foreign_order_id}/cancel", {}),
        (f"/business/{business_a_id}/orders/{foreign_order_id}/status", {"status": "Accepted"}),
        (f"/business/{business_a_id}/orders/{foreign_order_id}/pay", {"payment_method": "Cash"}),
        (f"/business/{business_a_id}/orders/{foreign_order_id}/unpay", {}),
    ]
    for path, payload in foreign_order_paths:
        response = client.post(path, data=payload)
        assert response.status_code == 404, (path, response.status_code)

    assert client.get(f"/business/{business_a_id}/customer/{customer_b_id}").status_code == 404
    assert client.post(
        f"/business/{business_a_id}/customer/{customer_a_id}/conversation/{foreign_conversation_id}/reply",
        data={"reply": "attempted data access"},
    ).status_code == 404

    # The other tenant's business ID must not be usable by either AI API.
    assert client.post("/api/agent/chat", json={
        "business_id": business_b_id, "phone": "+22960000000", "message": "hello",
    }).status_code == 404
    assert client.post("/api/agent/playground", json={
        "business_id": business_b_id, "message": "hello",
    }).status_code == 404

    with app.app_context():
        order = db.session.get(Order, foreign_order_id)
        item = db.session.get(OrderItem, foreign_item_id)
        assert order.status == "Pending"
        assert order.payment_status == "Unpaid"
        assert item.quantity == 1
