from datetime import datetime, timezone
from uuid import uuid4

from app import app
from database.db import db
from models.business import Business
from models.business_settings import BusinessSettings
from models.menu import Menu
from models.user import User


def _csrf_headers(client):
    import re
    page = client.get("/login")
    match = re.search(rb'name="csrf_token" value="([^"]+)"', page.data)
    assert match, "login page must provide a CSRF token for browser API writes"
    return {"X-CSRFToken": match.group(1).decode()}


def _create_two_owners_and_businesses():
    suffix = uuid4().hex
    owner_a = User(
        username=f"api-v1-owner-a-{suffix}",
        email=f"api-v1-a-{suffix}@example.test",
        password="test-hash-only",
        language="French",
    )
    owner_b = User(
        username=f"api-v1-owner-b-{suffix}",
        email=f"api-v1-b-{suffix}@example.test",
        password="test-hash-only",
    )
    db.session.add_all([owner_a, owner_b])
    db.session.flush()
    business_a = Business(
        name=f"API Tenant A {suffix}",
        business_type="restaurant",
        address="Test address A",
        owner_id=owner_a.id,
    )
    business_b = Business(
        name=f"API Tenant B {suffix}",
        business_type="restaurant",
        owner_id=owner_b.id,
    )
    db.session.add_all([business_a, business_b])
    db.session.flush()
    settings_a = BusinessSettings(
        business_id=business_a.id,
        currency_code="XOF",
        currency_symbol="FCFA",
        locale="fr",
        timezone="Africa/Porto-Novo",
        accepting_orders=True,
    )
    db.session.add(settings_a)
    db.session.commit()
    return owner_a.id, owner_b.id, business_a.id, business_b.id


def test_api_v1_me_rejects_anonymous_and_returns_safe_profile():
    anonymous = app.test_client().get("/api/v1/me")
    assert anonymous.status_code == 401
    assert anonymous.get_json()["success"] is False

    with app.app_context():
        owner_id, _, _, _ = _create_two_owners_and_businesses()
        user = db.session.get(User, owner_id)
        expected_email = user.email

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id

    response = client.get("/api/v1/me")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["success"] is True
    assert payload["user"]["email"] == expected_email
    assert payload["user"]["language"] == "French"
    assert "password" not in payload["user"]
    assert "password_hash" not in payload["user"]


def test_api_v1_business_list_is_authenticated_and_tenant_scoped():
    with app.app_context():
        owner_a_id, owner_b_id, business_a_id, business_b_id = _create_two_owners_and_businesses()

    anonymous = app.test_client().get("/api/v1/businesses")
    assert anonymous.status_code == 401

    client_a = app.test_client()
    with client_a.session_transaction() as current:
        current["user_id"] = owner_a_id
    response_a = client_a.get("/api/v1/businesses")
    assert response_a.status_code == 200
    data_a = response_a.get_json()
    assert [row["id"] for row in data_a["businesses"]] == [business_a_id]
    assert data_a["businesses"][0]["settings"]["currency_code"] == "XOF"
    assert business_b_id not in [row["id"] for row in data_a["businesses"]]

    client_b = app.test_client()
    with client_b.session_transaction() as current:
        current["user_id"] = owner_b_id
    response_b = client_b.get("/api/v1/businesses")
    assert response_b.status_code == 200
    assert [row["id"] for row in response_b.get_json()["businesses"]] == [business_b_id]


def test_api_v1_dashboard_and_orders_are_tenant_scoped_and_revenue_is_paid_only():
    from models.order import Order
    from models.order_item import OrderItem

    with app.app_context():
        owner_a_id, _, business_a_id, business_b_id = _create_two_owners_and_businesses()
        paid = Order(
            business_id=business_a_id,
            customer_name="Paid customer",
            customer_phone="000",
            total_price=3500,
            status="Delivered",
            payment_status="Paid",
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        unpaid = Order(
            business_id=business_a_id,
            customer_name="Unpaid customer",
            customer_phone="001",
            total_price=5000,
            status="Pending",
            payment_status="Unpaid",
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        other_tenant_order = Order(
            business_id=business_b_id,
            customer_name="Other tenant",
            customer_phone="002",
            total_price=9000,
            status="Delivered",
            payment_status="Paid",
        )
        db.session.add_all([paid, unpaid, other_tenant_order])
        db.session.flush()
        db.session.add(OrderItem(name="Paid dish", quantity=2, price=1750, subtotal=3500, order_id=paid.id))
        db.session.commit()
        paid_id = paid.id
        unpaid_id = unpaid.id

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_a_id

    dashboard = client.get(f"/api/v1/businesses/{business_a_id}/dashboard")
    assert dashboard.status_code == 200
    metrics = dashboard.get_json()["metrics"]
    assert metrics["total_orders"] == 2
    assert metrics["paid_orders"] == 1
    assert metrics["total_revenue"] == 3500
    assert metrics["active_orders"] == 1

    orders = client.get(f"/api/v1/businesses/{business_a_id}/orders?per_page=1")
    assert orders.status_code == 200
    assert orders.get_json()["total"] == 2
    assert len(orders.get_json()["orders"]) == 1

    filtered = client.get(f"/api/v1/businesses/{business_a_id}/orders?status=Pending")
    assert filtered.status_code == 200
    assert [row["id"] for row in filtered.get_json()["orders"]] == [unpaid_id]

    assert client.get(f"/api/v1/businesses/{business_b_id}/dashboard").status_code == 404
    assert client.get(f"/api/v1/businesses/{business_b_id}/orders").status_code == 404


def test_api_v1_business_detail_and_menu_are_tenant_scoped():
    with app.app_context():
        owner_a_id, _, business_a_id, business_b_id = _create_two_owners_and_businesses()
        menu_a = Menu(
            business_id=business_a_id,
            name="Tenant A dish",
            description="Visible to owner A",
            price=1200,
            category="Test",
            available=True,
        )
        menu_b = Menu(
            business_id=business_b_id,
            name="Tenant B dish",
            description="Must not leak",
            price=2400,
            category="Test",
            available=True,
        )
        db.session.add_all([menu_a, menu_b])
        db.session.commit()
        menu_a_id = menu_a.id

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_a_id

    detail = client.get(f"/api/v1/businesses/{business_a_id}")
    assert detail.status_code == 200
    assert detail.get_json()["business"]["id"] == business_a_id

    forbidden_detail = client.get(f"/api/v1/businesses/{business_b_id}")
    assert forbidden_detail.status_code == 404

    menu_response = client.get(f"/api/v1/businesses/{business_a_id}/menu")
    assert menu_response.status_code == 200
    assert [item["id"] for item in menu_response.get_json()["menu"]] == [menu_a_id]
    assert menu_response.get_json()["menu"][0]["price"] == 1200

    forbidden_menu = client.get(f"/api/v1/businesses/{business_b_id}/menu")
    assert forbidden_menu.status_code == 404


def test_api_v1_revenue_chart_groups_orders_by_business_local_date():
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    from models.order import Order

    with app.app_context():
        owner_id, _, business_id, _ = _create_two_owners_and_businesses()
        settings = BusinessSettings.query.filter_by(business_id=business_id).first()
        settings.timezone = "Africa/Porto-Novo"
        business_tz = ZoneInfo(settings.timezone)
        local_today = datetime.now(timezone.utc).astimezone(business_tz).date()

        # 00:30 local is on the previous UTC calendar day in Porto-Novo.
        local_early_order = datetime.combine(
            local_today, datetime.min.time(), tzinfo=business_tz
        ) + timedelta(minutes=30)
        utc_early_order = local_early_order.astimezone(timezone.utc).replace(tzinfo=None)
        order = Order(
            business_id=business_id,
            customer_name="Local-date chart customer",
            customer_phone="003",
            total_price=4200,
            status="Delivered",
            payment_status="Paid",
            created_at=utc_early_order,
        )
        db.session.add(order)
        db.session.commit()

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id

    response = client.get(f"/api/v1/businesses/{business_id}/dashboard")
    assert response.status_code == 200
    chart = response.get_json()["revenue_chart"]
    today_row = next(row for row in chart if row["full_date"] == local_today.strftime("%d %b"))
    assert today_row["revenue"] == 4200


def test_api_v1_expired_or_deleted_user_session_fails_closed():
    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = 999999999

    response = client.get("/api/v1/me")
    assert response.status_code == 401
    with client.session_transaction() as current:
        assert "user_id" not in current


def test_api_v1_menu_create_update_delete_and_modifiers_are_validated():
    import json

    with app.app_context():
        owner_id, _, business_id, _ = _create_two_owners_and_businesses()

    client = app.test_client()
    csrf_headers = _csrf_headers(client)
    with client.session_transaction() as current:
        current["user_id"] = owner_id

    created = client.post(f"/api/v1/businesses/{business_id}/menu", json={
        "name": "Burger",
        "description": "Fresh burger",
        "category": "Mains",
        "price": 2500,
        "available": True,
        "modifiers": [{"name": "Extra cheese", "price": 500, "max_quantity": 2}],
    }, headers=csrf_headers)
    assert created.status_code == 201
    item = created.get_json()["menu_item"]
    assert item["name"] == "Burger"
    assert item["price"] == 2500
    assert item["modifiers"] == [{"name": "Extra cheese", "price": 500.0, "max_quantity": 2}]
    menu_id = item["id"]

    updated = client.patch(f"/api/v1/businesses/{business_id}/menu/{menu_id}", json={
        "price": 2750,
        "available": False,
    }, headers=csrf_headers)
    assert updated.status_code == 200
    updated_item = updated.get_json()["menu_item"]
    assert updated_item["name"] == "Burger"  # omitted PATCH field preserved
    assert updated_item["price"] == 2750
    assert updated_item["available"] is False
    assert updated_item["modifiers"] == item["modifiers"]

    listed = client.get(f"/api/v1/businesses/{business_id}/menu")
    assert listed.status_code == 200
    assert listed.get_json()["menu"][0]["modifiers"] == item["modifiers"]

    deleted = client.delete(f"/api/v1/businesses/{business_id}/menu/{menu_id}", headers=csrf_headers)
    assert deleted.status_code == 200
    assert deleted.get_json()["deleted_id"] == menu_id
    assert client.patch(f"/api/v1/businesses/{business_id}/menu/{menu_id}", json={"name": "Gone"}, headers=csrf_headers).status_code == 404


def test_api_v1_json_write_rejects_oversized_body_before_parsing():
    with app.app_context():
        owner_id, _, business_id, _ = _create_two_owners_and_businesses()
    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id
    response = client.post(
        f"/api/v1/businesses/{business_id}/menu",
        data='{"name":"' + ('x' * (65 * 1024)) + '","price":100}',
        content_type="application/json",
    )
    assert response.status_code == 413
    assert "64 KiB" in response.get_json()["error"]


def test_api_v1_menu_mutations_require_auth_and_hide_cross_tenant_resources():
    with app.app_context():
        owner_a_id, _, business_a_id, business_b_id = _create_two_owners_and_businesses()
        foreign_item = Menu(business_id=business_b_id, name="Other tenant item", price=1000, available=True)
        db.session.add(foreign_item)
        db.session.commit()
        foreign_menu_id = foreign_item.id

    anonymous = app.test_client()
    assert anonymous.post(f"/api/v1/businesses/{business_a_id}/menu", json={"name": "Dish", "price": 100}).status_code == 401
    assert anonymous.patch(f"/api/v1/businesses/{business_a_id}/menu/{foreign_menu_id}", json={"name": "Hijack"}).status_code == 401
    assert anonymous.delete(f"/api/v1/businesses/{business_a_id}/menu/{foreign_menu_id}").status_code == 401

    client = app.test_client()
    csrf_headers = _csrf_headers(client)
    with client.session_transaction() as current:
        current["user_id"] = owner_a_id
    assert client.post(f"/api/v1/businesses/{business_b_id}/menu", json={"name": "Leak", "price": 100}, headers=csrf_headers).status_code == 404
    assert client.patch(f"/api/v1/businesses/{business_a_id}/menu/{foreign_menu_id}", json={"name": "Hijack"}, headers=csrf_headers).status_code == 404
    assert client.delete(f"/api/v1/businesses/{business_a_id}/menu/{foreign_menu_id}", headers=csrf_headers).status_code == 404

    with app.app_context():
        still_exists = db.session.get(Menu, foreign_menu_id)
        assert still_exists is not None
        assert still_exists.name == "Other tenant item"


def test_api_v1_menu_write_rejects_invalid_fields_prices_json_and_types():
    with app.app_context():
        owner_id, _, business_id, _ = _create_two_owners_and_businesses()

    client = app.test_client()
    csrf_headers = _csrf_headers(client)
    with client.session_transaction() as current:
        current["user_id"] = owner_id

    invalid_payloads = [
        {"name": "", "price": 100},
        {"name": "Dish", "price": -1},
        {"name": "Dish", "price": float("inf")},
        {"name": "Dish", "price": True},
        {"name": "Dish", "price": 100, "available": "yes"},
        {"name": "Dish", "price": 100, "unexpected": "field"},
        {"name": "Dish", "price": 100, "modifiers": "not json"},
        {"name": "Dish", "price": 100, "modifiers": [{"name": "X", "price": -1}]},
    ]
    for payload in invalid_payloads:
        response = client.post(f"/api/v1/businesses/{business_id}/menu", json=payload, headers=csrf_headers)
        assert response.status_code == 400, payload
        assert response.get_json()["success"] is False

    no_json = client.post(f"/api/v1/businesses/{business_id}/menu", data="name=Dish&price=100", headers=csrf_headers)
    assert no_json.status_code == 415
    non_object = client.post(f"/api/v1/businesses/{business_id}/menu", json=["Dish", 100], headers=csrf_headers)
    assert non_object.status_code == 400

    created = client.post(f"/api/v1/businesses/{business_id}/menu", json={"name": "Valid dish", "price": 100}, headers=csrf_headers)
    assert created.status_code == 201
    menu_id = created.get_json()["menu_item"]["id"]
    bad_patch = client.patch(f"/api/v1/businesses/{business_id}/menu/{menu_id}", json={"price": -4}, headers=csrf_headers)
    assert bad_patch.status_code == 400
    with app.app_context():
        assert db.session.get(Menu, menu_id).price == 100


def _seed_api_order(business_id, *, status="Pending", fulfillment_type="delivery"):
    from models.order import Order
    order = Order(
        business_id=business_id,
        customer_name="API order customer",
        customer_phone="+22960000000",
        total_price=2400,
        status=status,
        payment_status="Unpaid",
        fulfillment_type=fulfillment_type,
    )
    db.session.add(order)
    db.session.commit()
    return order.id


def test_api_v1_order_detail_status_transition_and_acknowledgement_reuse_lifecycle():
    with app.app_context():
        owner_id, _, business_id, _ = _create_two_owners_and_businesses()
        order_id = _seed_api_order(business_id)

    client = app.test_client()
    csrf_headers = _csrf_headers(client)
    with client.session_transaction() as current:
        current["user_id"] = owner_id

    detail = client.get(f"/api/v1/businesses/{business_id}/orders/{order_id}")
    assert detail.status_code == 200
    assert detail.get_json()["order"]["status"] == "Pending"

    first_ack = client.post(
        f"/api/v1/businesses/{business_id}/orders/{order_id}/acknowledge",
        headers=csrf_headers,
    )
    assert first_ack.status_code == 200
    assert first_ack.get_json()["already_acknowledged"] is False
    second_ack = client.post(
        f"/api/v1/businesses/{business_id}/orders/{order_id}/acknowledge",
        headers=csrf_headers,
    )
    assert second_ack.status_code == 200
    assert second_ack.get_json()["already_acknowledged"] is True

    accepted = client.patch(
        f"/api/v1/businesses/{business_id}/orders/{order_id}/status",
        json={"status": "Accepted"},
        headers=csrf_headers,
    )
    assert accepted.status_code == 200
    assert accepted.get_json()["order"]["status"] == "Accepted"
    assert accepted.get_json()["transition"]["changed"] is True

    invalid_transition = client.patch(
        f"/api/v1/businesses/{business_id}/orders/{order_id}/status",
        json={"status": "Delivered"},
        headers=csrf_headers,
    )
    assert invalid_transition.status_code == 400
    with app.app_context():
        assert db.session.get(__import__("models.order", fromlist=["Order"]).Order, order_id).status == "Accepted"


def test_api_v1_order_mutations_require_csrf_auth_and_tenant_scope():
    with app.app_context():
        owner_id, _, business_a_id, business_b_id = _create_two_owners_and_businesses()
        order_a_id = _seed_api_order(business_a_id)
        order_b_id = _seed_api_order(business_b_id)

    anonymous = app.test_client()
    assert anonymous.patch(f"/api/v1/businesses/{business_a_id}/orders/{order_a_id}/status", json={"status": "Accepted"}).status_code == 401
    assert anonymous.post(f"/api/v1/businesses/{business_a_id}/orders/{order_a_id}/acknowledge").status_code == 401

    client = app.test_client()
    csrf_headers = _csrf_headers(client)
    with client.session_transaction() as current:
        current["user_id"] = owner_id
    assert client.get(f"/api/v1/businesses/{business_b_id}/orders/{order_b_id}").status_code == 404
    assert client.patch(f"/api/v1/businesses/{business_a_id}/orders/{order_b_id}/status", json={"status": "Accepted"}, headers=csrf_headers).status_code == 404
    assert client.post(f"/api/v1/businesses/{business_a_id}/orders/{order_b_id}/acknowledge", headers=csrf_headers).status_code == 404



def test_api_v1_order_status_rejects_invalid_payload_and_legacy_completion():
    with app.app_context():
        owner_id, _, business_id, _ = _create_two_owners_and_businesses()
        order_id = _seed_api_order(business_id)

    client = app.test_client()
    csrf_headers = _csrf_headers(client)
    with client.session_transaction() as current:
        current["user_id"] = owner_id
    endpoint = f"/api/v1/businesses/{business_id}/orders/{order_id}/status"
    assert client.patch(endpoint, json={"status": "Not a status"}, headers=csrf_headers).status_code == 400
    assert client.patch(endpoint, json={"status": "Completed"}, headers=csrf_headers).status_code == 400
    assert client.patch(endpoint, json={"status": "Accepted", "paid": True}, headers=csrf_headers).status_code == 400
    assert client.patch(endpoint, json={"status": "Accepted", "reason": 123}, headers=csrf_headers).status_code == 400


def _seed_api_customer(business_id, *, phone="+22961000001", name="API Customer", takeover=False):
    from models.customer import Customer
    customer = Customer(name=name, phone=phone, language="French", business_id=business_id, human_takeover=takeover)
    db.session.add(customer)
    db.session.commit()
    return customer.id


def test_api_v1_customer_list_detail_are_paginated_tenant_scoped_and_safe():
    from models.conversation import Conversation
    from models.customer_preference import CustomerPreference
    from models.order import Order

    with app.app_context():
        owner_id, _, business_a_id, business_b_id = _create_two_owners_and_businesses()
        customer_a_id = _seed_api_customer(business_a_id)
        customer_b_id = _seed_api_customer(business_b_id, phone="+22962000002", name="Foreign Customer")
        order = Order(business_id=business_a_id, customer_id=customer_a_id, customer_name="API Customer", customer_phone="+22961000001", total_price=3200, payment_status="Paid", status="Delivered")
        db.session.add(order)
        db.session.add(Conversation(customer_id=customer_a_id, message="Hi", response="Bonjour", response_source="ai"))
        db.session.add(CustomerPreference(customer_id=customer_a_id, business_id=business_a_id, preference_type="explicit_like", preference_value="Burger", strength=2, source="test"))
        db.session.commit()

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id
    listing = client.get(f"/api/v1/businesses/{business_a_id}/customers?search=API&per_page=1")
    assert listing.status_code == 200
    assert listing.get_json()["total"] == 1
    customer = listing.get_json()["customers"][0]
    assert customer["id"] == customer_a_id
    assert customer["order_count"] == 1
    assert customer["paid_spent"] == 3200
    assert customer["conversation_count"] == 1
    assert customer["human_takeover"] is False

    detail = client.get(f"/api/v1/businesses/{business_a_id}/customers/{customer_a_id}")
    assert detail.status_code == 200
    payload = detail.get_json()
    assert payload["customer"]["phone"] == "+22961000001"
    assert payload["orders"][0]["payment_status"] == "Paid"
    assert payload["conversations"][0]["message"] == "Hi"
    assert payload["preferences"][0]["value"] == "Burger"
    assert client.get(f"/api/v1/businesses/{business_b_id}/customers/{customer_b_id}").status_code == 404


def test_api_v1_customer_takeover_requires_csrf_boolean_and_tenant_scope():
    with app.app_context():
        owner_id, _, business_a_id, business_b_id = _create_two_owners_and_businesses()
        customer_a_id = _seed_api_customer(business_a_id)
        customer_b_id = _seed_api_customer(business_b_id, phone="+22962000003")

    client = app.test_client()
    csrf_headers = _csrf_headers(client)
    with client.session_transaction() as current:
        current["user_id"] = owner_id
    endpoint = f"/api/v1/businesses/{business_a_id}/customers/{customer_a_id}/human-takeover"
    enabled = client.patch(endpoint, json={"enabled": True}, headers=csrf_headers)
    assert enabled.status_code == 200
    assert enabled.get_json()["customer"]["human_takeover"] is True
    assert client.patch(endpoint, json={"enabled": "true"}, headers=csrf_headers).status_code == 400
    assert client.patch(f"/api/v1/businesses/{business_a_id}/customers/{customer_b_id}/human-takeover", json={"enabled": False}, headers=csrf_headers).status_code == 404

    anonymous = app.test_client()
    assert anonymous.patch(endpoint, json={"enabled": False}).status_code == 401


def test_api_v1_human_inbox_only_returns_pending_messages_for_owned_tenant():
    from models.conversation import Conversation

    with app.app_context():
        owner_id, _, business_a_id, business_b_id = _create_two_owners_and_businesses()
        customer_a_id = _seed_api_customer(business_a_id)
        customer_b_id = _seed_api_customer(business_b_id, phone="+22962000004")
        pending = Conversation(customer_id=customer_a_id, message="Need staff", response="", response_source="human_pending", whatsapp_message_id="wamid.api.pending")
        resolved = Conversation(customer_id=customer_a_id, message="Done", response="Handled", response_source="human", whatsapp_message_id="wamid.api.resolved")
        foreign = Conversation(customer_id=customer_b_id, message="Foreign pending", response="", response_source="human_pending", whatsapp_message_id="wamid.api.foreign")
        db.session.add_all([pending, resolved, foreign])
        db.session.commit()
        pending_id = pending.id

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id
    inbox = client.get(f"/api/v1/businesses/{business_a_id}/inbox")
    assert inbox.status_code == 200
    rows = inbox.get_json()["inbox"]
    assert [row["conversation"]["id"] for row in rows] == [pending_id]
    assert rows[0]["customer"]["id"] == customer_a_id
    assert client.get(f"/api/v1/businesses/{business_b_id}/inbox").status_code == 404


def test_api_v1_human_reply_uses_outbox_and_does_not_fake_delivery(monkeypatch):
    import app as app_module
    from models.conversation import Conversation
    from models.whatsapp_message import WhatsAppMessage

    with app.app_context():
        owner_id, _, business_id, _ = _create_two_owners_and_businesses()
        customer_id = _seed_api_customer(business_id)
        message_id = "wamid.api.human.reply"
        record = WhatsAppMessage(message_id=message_id, business_id=business_id, from_phone="+22961000001", status="human_pending", attempts=1)
        conversation = Conversation(customer_id=customer_id, message="Please help", response="", response_source="human_pending", whatsapp_message_id=message_id)
        db.session.add_all([record, conversation])
        db.session.commit()
        conversation_id = conversation.id

    # Existing outbound sender is stubbed at the boundary, never payment state or DB logic.
    monkeypatch.setattr(app_module, "send_whatsapp_message", lambda *args: {"provider_message_id": "wamid.outbound.api.test"})
    client = app.test_client()
    csrf_headers = _csrf_headers(client)
    with client.session_transaction() as current:
        current["user_id"] = owner_id
    endpoint = f"/api/v1/businesses/{business_id}/customers/{customer_id}/conversations/{conversation_id}/reply"
    response = client.post(endpoint, json={"reply": "I am checking now."}, headers=csrf_headers)
    assert response.status_code == 200
    assert response.get_json()["delivery_status"] == "sent"
    with app.app_context():
        updated = db.session.get(Conversation, conversation_id)
        message_record = WhatsAppMessage.query.filter_by(message_id=message_id).one()
        assert updated.response_source == "human"
        assert updated.response == "I am checking now."
        assert message_record.status == "completed"
        assert message_record.provider_message_id == "wamid.outbound.api.test"


def test_api_v1_human_reply_rejects_wrong_tenant_missing_reference_and_bad_payload():
    from models.conversation import Conversation

    with app.app_context():
        owner_id, _, business_a_id, business_b_id = _create_two_owners_and_businesses()
        customer_a_id = _seed_api_customer(business_a_id)
        customer_b_id = _seed_api_customer(business_b_id, phone="+22962000005")
        foreign_conversation = Conversation(customer_id=customer_b_id, message="Foreign", response="", response_source="human_pending", whatsapp_message_id="wamid.foreign.api")
        no_reference = Conversation(customer_id=customer_a_id, message="No WAMID", response="", response_source="human_pending")
        db.session.add_all([foreign_conversation, no_reference])
        db.session.commit()
        foreign_id = foreign_conversation.id
        no_reference_id = no_reference.id

    client = app.test_client()
    csrf_headers = _csrf_headers(client)
    with client.session_transaction() as current:
        current["user_id"] = owner_id
    assert client.post(f"/api/v1/businesses/{business_a_id}/customers/{customer_b_id}/conversations/{foreign_id}/reply", json={"reply": "wrong"}, headers=csrf_headers).status_code == 404
    assert client.post(f"/api/v1/businesses/{business_a_id}/customers/{customer_a_id}/conversations/{no_reference_id}/reply", json={"reply": "No ref"}, headers=csrf_headers).status_code == 409
    assert client.post(f"/api/v1/businesses/{business_a_id}/customers/{customer_a_id}/conversations/{no_reference_id}/reply", json={"reply": ""}, headers=csrf_headers).status_code == 400
    assert client.post(f"/api/v1/businesses/{business_a_id}/customers/{customer_a_id}/conversations/{no_reference_id}/reply", json={"reply": "x" * 4001}, headers=csrf_headers).status_code == 400


def test_api_v1_settings_read_masks_secrets_and_update_preserves_omitted_fields():
    with app.app_context():
        owner_id, _, business_id, _ = _create_two_owners_and_businesses()
        settings = BusinessSettings.query.filter_by(business_id=business_id).one()
        settings.tax_enabled = True
        settings.tax_rate = 12
        settings.delivery_enabled = True
        settings.pickup_enabled = True
        settings.accepting_orders = True
        settings.brand_primary_color = "#112233"
        db.session.commit()

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id
    read = client.get(f"/api/v1/businesses/{business_id}/settings")
    assert read.status_code == 200
    payload = read.get_json()
    assert payload["settings"]["tax_enabled"] is True
    assert payload["settings"]["tax_rate"] == 12
    assert payload["settings"]["brand_primary_color"] == "#112233"
    assert "PAYDUNYA_MASTER_KEY" not in str(payload)
    assert "WHATSAPP_TOKEN" not in str(payload)

    csrf_headers = _csrf_headers(client)
    updated = client.patch(f"/api/v1/businesses/{business_id}/settings", json={"tax_rate": 18, "brand_primary_color": "#AABBCC"}, headers=csrf_headers)
    assert updated.status_code == 200
    settings_payload = updated.get_json()["settings"]
    assert settings_payload["tax_rate"] == 18
    assert settings_payload["tax_enabled"] is True
    assert settings_payload["delivery_enabled"] is True
    assert settings_payload["pickup_enabled"] is True
    assert settings_payload["brand_primary_color"] == "#AABBCC"

    with app.app_context():
        saved = BusinessSettings.query.filter_by(business_id=business_id).one()
        assert float(saved.tax_rate) == 18
        assert saved.tax_enabled is True
        assert saved.brand_primary_color == "#AABBCC"


def test_api_v1_settings_reject_invalid_values_and_protect_currency_history():
    from models.order import Order

    with app.app_context():
        owner_id, _, business_id, _ = _create_two_owners_and_businesses()
        db.session.add(Order(business_id=business_id, customer_name="History", customer_phone="+22960000000", total_price=100, currency_code="XOF"))
        db.session.commit()

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id
    csrf_headers = _csrf_headers(client)
    endpoint = f"/api/v1/businesses/{business_id}/settings"
    assert client.patch(endpoint, json={"tax_rate": 101}, headers=csrf_headers).status_code == 400
    assert client.patch(endpoint, json={"timezone": "Not/A_Timezone"}, headers=csrf_headers).status_code == 400
    assert client.patch(endpoint, json={"brand_primary_color": "red"}, headers=csrf_headers).status_code == 400
    assert client.patch(endpoint, json={"delivery_enabled": False, "pickup_enabled": False}, headers=csrf_headers).status_code == 400
    assert client.patch(endpoint, json={"currency_code": "EUR"}, headers=csrf_headers).status_code == 409
    assert client.patch(endpoint, json={"whatsapp_token": "secret"}, headers=csrf_headers).status_code == 400
    assert client.patch(endpoint, json={"brand_logo_url": "javascript:alert(1)"}, headers=csrf_headers).status_code == 400


def test_api_v1_integrations_report_config_status_without_credentials(monkeypatch):
    import app as app_module

    with app.app_context():
        owner_id, _, business_id, _ = _create_two_owners_and_businesses()
        business = db.session.get(Business, business_id)
        business.whatsapp_phone_number_id = "tenant-meta-number-987"
        db.session.commit()

    monkeypatch.setattr(app_module, "WHATSAPP_TOKEN", "secret-whatsapp-token")
    monkeypatch.setattr(app_module, "WHATSAPP_APP_SECRET", "secret-app-signing-key")
    monkeypatch.setattr(app_module, "WHATSAPP_VERIFY_TOKEN", "secret-verify-token")
    monkeypatch.setattr(app_module, "PAYDUNYA_MASTER_KEY", "secret-master")
    monkeypatch.setattr(app_module, "PAYDUNYA_PRIVATE_KEY", "secret-private")
    monkeypatch.setattr(app_module, "PAYDUNYA_TOKEN", "secret-pay-token")

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id
    response = client.get(f"/api/v1/businesses/{business_id}/integrations")
    assert response.status_code == 200
    payload = response.get_json()["integrations"]
    assert payload["whatsapp"]["ready_for_outbound"] is True
    assert payload["whatsapp"]["ready_for_inbound"] is True
    assert payload["whatsapp"]["phone_number_id"] == "tenant-meta-number-987"
    monkeypatch.setattr(app_module, "WHATSAPP_VERIFY_TOKEN", "")
    incomplete = client.get(f"/api/v1/businesses/{business_id}/integrations").get_json()["integrations"]
    assert incomplete["whatsapp"]["ready_for_inbound"] is False
    assert payload["paydunya"]["credentials_configured"] is True
    assert payload["paydunya"]["dashboard_can_change_paid_state"] is False
    for secret in ("secret-whatsapp-token", "secret-app-signing-key", "secret-verify-token", "secret-master", "secret-private", "secret-pay-token"):
        assert secret not in str(payload)


def test_api_v1_settings_and_integrations_are_auth_and_tenant_scoped():
    with app.app_context():
        owner_a_id, _, business_a_id, business_b_id = _create_two_owners_and_businesses()

    anonymous = app.test_client()
    assert anonymous.get(f"/api/v1/businesses/{business_a_id}/settings").status_code == 401
    assert anonymous.get(f"/api/v1/businesses/{business_a_id}/integrations").status_code == 401

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_a_id
    assert client.get(f"/api/v1/businesses/{business_b_id}/settings").status_code == 404
    assert client.get(f"/api/v1/businesses/{business_b_id}/integrations").status_code == 404
    fresh = app.test_client()
    with fresh.session_transaction() as current:
        current["user_id"] = owner_a_id
    assert fresh.patch(f"/api/v1/businesses/{business_a_id}/settings", json={"tax_rate": 5}).status_code == 200


def test_api_v1_invalid_settings_patch_does_not_create_missing_settings_row():
    with app.app_context():
        owner_id, _, business_id, _ = _create_two_owners_and_businesses()
        db.session.delete(BusinessSettings.query.filter_by(business_id=business_id).one())
        db.session.commit()

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id
    invalid = client.patch(f"/api/v1/businesses/{business_id}/settings", json={"tax_rate": 999})
    assert invalid.status_code == 400
    with app.app_context():
        assert BusinessSettings.query.filter_by(business_id=business_id).first() is None

    valid = client.patch(f"/api/v1/businesses/{business_id}/settings", json={"tax_rate": 5})
    assert valid.status_code == 200
    with app.app_context():
        settings = BusinessSettings.query.filter_by(business_id=business_id).one()
        assert settings.tax_rate == 5


def test_api_v1_analytics_paid_only_local_dates_and_bounded_period():
    from models.order import Order
    from models.order_item import OrderItem

    with app.app_context():
        owner_id, _, business_id, _ = _create_two_owners_and_businesses()
        settings = BusinessSettings.query.filter_by(business_id=business_id).one()
        settings.timezone = "Africa/Porto-Novo"
        today = datetime.now(timezone.utc).astimezone(__import__("zoneinfo").ZoneInfo(settings.timezone)).date()
        local_midnight = datetime.combine(today, datetime.min.time(), tzinfo=__import__("zoneinfo").ZoneInfo(settings.timezone))
        near_midnight_utc_naive = (local_midnight + __import__("datetime").timedelta(minutes=30)).astimezone(timezone.utc).replace(tzinfo=None)
        paid = Order(business_id=business_id, customer_name="Paid", customer_phone="+2291", total_price=3500, payment_status="Paid", status="Delivered", created_at=near_midnight_utc_naive)
        unpaid = Order(business_id=business_id, customer_name="Unpaid", customer_phone="+2292", total_price=9000, payment_status="Unpaid", status="Pending", created_at=near_midnight_utc_naive)
        old = Order(business_id=business_id, customer_name="Old paid", customer_phone="+2293", total_price=1200, payment_status="Paid", status="Delivered", created_at=near_midnight_utc_naive - __import__("datetime").timedelta(days=50))
        db.session.add_all([paid, unpaid, old])
        db.session.flush()
        db.session.add(OrderItem(name="Pasta", quantity=2, price=1750, subtotal=3500, order_id=paid.id))
        db.session.commit()
        paid_id = paid.id

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id
    response = client.get(f"/api/v1/businesses/{business_id}/analytics?days=30")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["period"]["days"] == 30
    assert payload["metrics"]["orders"] == 2
    assert payload["metrics"]["paid_orders"] == 1
    assert payload["metrics"]["paid_revenue"] == 3500
    assert payload["top_items"][0]["name"] == "Pasta"
    assert len(payload["revenue_chart"]) == 30
    assert payload["revenue_chart"][-1]["date"] == payload["period"]["end_date"]
    assert payload["revenue_chart"][-1]["revenue"] == 3500
    assert client.get(f"/api/v1/businesses/{business_id}/analytics?days=9999").get_json()["period"]["days"] == 365


def test_api_v1_analytics_is_authenticated_and_tenant_scoped():
    with app.app_context():
        owner_a_id, _, business_a_id, business_b_id = _create_two_owners_and_businesses()
    assert app.test_client().get(f"/api/v1/businesses/{business_a_id}/analytics").status_code == 401
    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_a_id
    assert client.get(f"/api/v1/businesses/{business_b_id}/analytics").status_code == 404


def test_api_v1_agent_playground_reuses_safe_existing_agent_and_persists_test_history(monkeypatch):
    import app as app_module
    from models.customer import Customer
    from models.conversation import Conversation
    from services.ai.execution_context import order_mutations_enabled

    with app.app_context():
        owner_id, _, business_id, foreign_business_id = _create_two_owners_and_businesses()

    observed = {}
    def fake_run_agent(*args, **kwargs):
        observed["mutation_guard"] = order_mutations_enabled()
        observed["business_id"] = args[0]
        observed["history"] = args[4]
        return {"type": "response", "message": "Mocked agent reply for API test."}
    monkeypatch.setattr(app_module, "run_agent", fake_run_agent)

    client = app.test_client()
    assert client.post(f"/api/v1/businesses/{business_id}/agent/playground", json={"message": "Hello"}).status_code == 401
    with client.session_transaction() as current:
        current["user_id"] = owner_id
    assert client.post(f"/api/v1/businesses/{foreign_business_id}/agent/playground", json={"message": "Hello"}).status_code == 404
    assert client.post(f"/api/v1/businesses/{business_id}/agent/playground", json={"message": 123}).status_code == 400

    csrf_headers = _csrf_headers(client)
    response = client.post(
        f"/api/v1/businesses/{business_id}/agent/playground",
        json={"message": "Hello from API playground"},
        headers=csrf_headers,
    )
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["success"] is True
    assert payload["order_actions_enabled"] is False
    assert payload["message"] == "Mocked agent reply for API test."
    assert observed["mutation_guard"] is False
    assert observed["business_id"] == business_id
    with app.app_context():
        customer = Customer.query.filter_by(business_id=business_id, name="Botify Playground Test Customer").one()
        saved = Conversation.query.filter_by(customer_id=customer.id, message="Hello from API playground").one()
        assert saved.response == "Mocked agent reply for API test."


def test_api_v1_allergen_read_reports_unknown_as_incomplete_and_is_tenant_scoped():
    from models.allergen import Allergen, MenuAllergenAssessment

    with app.app_context():
        owner_id, _, business_a_id, business_b_id = _create_two_owners_and_businesses()
        menu = Menu(business_id=business_a_id, name="Pancake", price=1000, available=True)
        db.session.add(menu)
        db.session.flush()
        allergen = Allergen(business_id=business_a_id, code="milk", name="Milk", name_fr="Lait", aliases_json='["dairy"]', active=True)
        db.session.add(allergen)
        db.session.flush()
        db.session.add(MenuAllergenAssessment(business_id=business_a_id, menu_id=menu.id, allergen_id=allergen.id, modifier_key="", presence_status="unknown", cross_contact_status="unknown"))
        db.session.commit()

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id
    response = client.get(f"/api/v1/businesses/{business_a_id}/allergens")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["allergens"][0]["name_fr"] == "Lait"
    assert payload["coverage"]["configured"] is True
    assert payload["coverage"]["totals"]["incomplete"] == 1
    assert payload["coverage"]["coverage_percent"] == 0
    assert payload["assessments"][0]["presence_status"] == "unknown"
    assert client.get(f"/api/v1/businesses/{business_b_id}/allergens").status_code == 404
    assert app.test_client().get(f"/api/v1/businesses/{business_a_id}/allergens").status_code == 401
