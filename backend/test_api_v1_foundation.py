from datetime import datetime, timezone
from uuid import uuid4

from app import app
from database.db import db
from models.business import Business
from models.business_settings import BusinessSettings
from models.menu import Menu
from models.user import User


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
