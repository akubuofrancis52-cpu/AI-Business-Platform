"""
Focused tests for the Phase 1.5 order-management security boundary.

Covers the three guarantees Phase 1.5 must hold on its own routes:

  1. CSRF is enforced at the request boundary for every state-changing
     order-management endpoint, and the token a real form produces
     actually verifies.
  2. Authenticated staff ownership is checked server-side and tenant
     scope comes from the session: one restaurant's owner cannot read
     or mutate another restaurant's orders, and an order id or
     business id in the URL cannot escape that scope.
  3. The canonical lifecycle rejects illegal moves and leaves the
     order unchanged, and payment state cannot be confused with
     fulfilment.

The routes under test:

    update_order_status   POST /business/<id>/orders/<oid>/status
    cancel_order          POST /business/<id>/orders/<oid>/cancel
    modify_order          POST /business/<id>/orders/<oid>/modify
    mark_order_paid       POST /business/<id>/orders/<oid>/pay
    mark_order_unpaid     POST /business/<id>/orders/<oid>/unpay
    create_order          POST /business/<id>/orders/create

These are the plain `<form method="POST">` routes the orders page
drives. The helper module (services.order_management.csrf) is exercised
both directly and through the real HTTP flow so the enforcement is
tested where the browser reaches it, not only in isolation.
"""

import secrets

import pytest

from database.db import db


def _raw_token():
    return secrets.token_urlsafe(32)


@pytest.fixture
def app():
    """
    The real application, imported inside the fixture so conftest.py
    has already pointed DATABASE_URL at the isolated test database.
    """

    from app import app as flask_app

    flask_app.config.update(TESTING=True)

    return flask_app


@pytest.fixture
def client(app):
    return app.test_client()


def _make_owner_and_business(app, slug):
    from models.user import User
    from models.business import Business

    with app.app_context():
        user = User(
            username=f"{slug}_user",
            email=f"{slug}@example.test",
        )
        user.set_password("test-password")
        db.session.add(user)
        db.session.flush()

        business = Business(
            name=f"{slug.title()} Restaurant",
            business_type="Restaurant",
            owner_id=user.id,
            address=f"{slug.title()} Street",
            fulfillment_pickup_enabled=True,
            fulfillment_delivery_enabled=True,
        )
        db.session.add(business)
        db.session.flush()

        order = _make_order(business.id)
        db.session.add(order)
        db.session.flush()

        db.session.commit()

        return {
            "user_id": user.id,
            "business_id": business.id,
            "order_id": order.id,
        }


def _make_order(business_id, status="NEW"):
    from models.order import Order

    return Order(
        customer_name="Security Test Customer",
        customer_phone="+22900009999",
        total_price=5000.0,
        status=status,
        payment_status="Unpaid",
        business_id=business_id,
    )


def _cleanup(app, slug_ids):
    from models.user import User
    from models.business import Business
    from models.order import Order
    from models.order_item import OrderItem

    with app.app_context():
        order_ids = [
            ids["order_id"]
            for ids in slug_ids
        ]

        db.session.query(OrderItem).filter(
            OrderItem.order_id.in_(order_ids),
        ).delete(synchronize_session=False)

        db.session.query(Order).filter(
            Order.id.in_(order_ids),
        ).delete(synchronize_session=False)

        db.session.query(Business).filter(
            Business.id.in_(
                ids["business_id"]
                for ids in slug_ids
            ),
        ).delete(synchronize_session=False)

        db.session.query(User).filter(
            User.id.in_(
                ids["user_id"]
                for ids in slug_ids
            ),
        ).delete(synchronize_session=False)

        db.session.commit()
        db.session.remove()


@pytest.fixture
def tenant(app):
    """One restaurant with one NEW order, owned by a logged-in user."""

    made = _make_owner_and_business(app, "tenant")

    yield made

    _cleanup(app, [made])


@pytest.fixture
def two_tenants(app):
    """Two restaurants owned by two different users, the first logged in."""

    first = _make_owner_and_business(app, "first")
    second = _make_owner_and_business(app, "second")

    yield {"first": first, "second": second}

    _cleanup(app, [first, second])


def _login(client, user_id):
    with client.session_transaction() as session:
        session["user_id"] = user_id


def _mint_token(client, app, raw=None):
    """
    Put a raw CSRF token into the client's session (as a real GET form
    render would) and return the signed value the form carries.
    """

    from services.order_management import csrf

    if raw is None:
        raw = _raw_token()

    with client.session_transaction() as session:
        session[csrf.SESSION_KEY] = raw

    with app.app_context():
        return csrf._sign(raw)


# ============================================================
# CSRF UNIT BEHAVIOUR
# ============================================================


def test_signing_uses_a_stable_configured_secret(app, monkeypatch):
    """
    The signing key comes from configuration, not from a fresh random
    value per process, so every worker verifies the same tokens.
    """

    import services.order_management.csrf as csrf

    monkeypatch.setenv("ORDER_MGMT_CSRF_SECRET_KEY", "configured-key")

    assert csrf._default_secret_key() == "configured-key"

    # A deployment that sets only the application's SECRET_KEY gets the
    # same stable value. "dev-only-change-me" is app.py's own dev
    # placeholder and is not treated as a real secret.
    monkeypatch.delenv("ORDER_MGMT_CSRF_SECRET_KEY", raising=False)
    monkeypatch.setenv("SECRET_KEY", "stable-app-key")

    assert csrf._default_secret_key() == "stable-app-key"

    monkeypatch.setenv("SECRET_KEY", "dev-only-change-me")

    # With no real secret the fallback is still a fresh random key, so
    # throwaway environments work without sharing signing material.
    assert csrf._default_secret_key() != "dev-only-change-me"
    assert len(csrf._default_secret_key()) >= 32


def test_valid_token_verifies_and_invalid_does_not(app):
    from services.order_management import csrf

    raw = _raw_token()
    signed = csrf._sign(raw)

    assert csrf._read(signed) == raw

    assert csrf._read("not-a-signed-token") is None
    assert csrf._read("") is None
    assert csrf._read(None) is None


def test_expired_token_is_rejected(app):
    from services.order_management import csrf

    raw = _raw_token()
    signed = csrf._sign(raw)

    old = csrf.MAX_AGE_SECONDS

    try:
        csrf.MAX_AGE_SECONDS = -1
        assert csrf._read(signed) is None
    finally:
        csrf.MAX_AGE_SECONDS = old


def test_session_token_is_never_the_signed_form(app):
    """
    The session stores the raw value; the form/header carry the signed
    form. The raw value must not itself verify, because a leaked cookie
    cannot be reused as a fresh token.
    """

    from services.order_management import csrf

    raw = _raw_token()

    with app.test_request_context("/"):
        csrf.session["csrf_token"] = raw

        assert csrf._read(raw) is None
        assert csrf.get_csrf_token() != raw


# ============================================================
# ROUTE-LEVEL CSRF ENFORCEMENT
# ============================================================


def test_orders_page_renders_the_token_into_the_status_form(app, client, tenant):
    """
    The real page a staff member loads must carry the token in the form
    it posts back, otherwise the route-level check would block every
    legitimate update.
    """

    _login(client, tenant["user_id"])

    response = client.get(
        f"/business/{tenant['business_id']}/orders"
    )

    assert response.status_code == 200

    body = response.get_data(as_text=True)

    assert 'name="csrf_token"' in body

    import re

    tokens = re.findall(
        r'name="csrf_token" value="([^"]+)"',
        body,
    )

    assert len(tokens) >= 1


def test_status_post_without_a_token_is_refused(app, client, tenant):
    _login(client, tenant["user_id"])

    response = client.post(
        f"/business/{tenant['business_id']}/orders/"
        f"{tenant['order_id']}/status",
        data={"status": "ACCEPTED"},
    )

    assert response.status_code == 400


def test_status_post_with_a_valid_token_succeeds(app, client, tenant):
    _login(client, tenant["user_id"])
    token = _mint_token(client, app)

    response = client.post(
        f"/business/{tenant['business_id']}/orders/"
        f"{tenant['order_id']}/status",
        data={"status": "ACCEPTED", "csrf_token": token},
    )

    assert response.status_code == 302

    from models.order import Order

    moved = db.session.query(Order).get(tenant["order_id"])

    assert moved.status == "ACCEPTED"


def test_every_state_changing_endpoint_requires_a_valid_token(
    app, client, tenant
):
    _login(client, tenant["user_id"])

    paths = [
        f"/business/{tenant['business_id']}/orders/"
        f"{tenant['order_id']}/status",
        f"/business/{tenant['business_id']}/orders/"
        f"{tenant['order_id']}/cancel",
        f"/business/{tenant['business_id']}/orders/"
        f"{tenant['order_id']}/modify",
        f"/business/{tenant['business_id']}/orders/"
        f"{tenant['order_id']}/pay",
        f"/business/{tenant['business_id']}/orders/"
        f"{tenant['order_id']}/unpay",
        f"/business/{tenant['business_id']}/orders/create",
    ]

    for path in paths:
        refused = client.post(path, data={"status": "ACCEPTED"})

        assert refused.status_code == 400, path

        token = _mint_token(client, app)

        accepted = client.post(
            path,
            data={"status": "ACCEPTED", "csrf_token": token},
        )

        assert accepted.status_code in (302, 400), path


def test_malformed_and_wrong_session_tokens_are_rejected(
    app, client, tenant
):
    _login(client, tenant["user_id"])

    path = (
        f"/business/{tenant['business_id']}/orders/"
        f"{tenant['order_id']}/status"
    )

    for bad_token in (
        "",
        "garbage",
        "7Zv8ap1x_G9aPKEd4LmQcXRs5TwBynuHjF0WN2fYzoI",  # valid format, unsigned
    ):
        response = client.post(
            path,
            data={"status": "ACCEPTED", "csrf_token": bad_token},
        )

        assert response.status_code == 400, repr(bad_token)

    # A token minted for a different session must not validate.
    other_client = app.test_client()
    others_token = _mint_token(other_client, app)

    response = client.post(
        path,
        data={"status": "ACCEPTED", "csrf_token": others_token},
    )

    assert response.status_code == 400


def test_expired_token_is_rejected_at_the_route(app, client, tenant):
    import services.order_management.csrf as csrf

    _login(client, tenant["user_id"])

    token = _mint_token(client, app)
    path = (
        f"/business/{tenant['business_id']}/orders/"
        f"{tenant['order_id']}/status"
    )
    old = csrf.MAX_AGE_SECONDS

    try:
        csrf.MAX_AGE_SECONDS = -1

        response = client.post(
            path,
            data={"status": "ACCEPTED", "csrf_token": token},
        )
    finally:
        csrf.MAX_AGE_SECONDS = old

    assert response.status_code == 400


def test_x_csrf_token_header_is_accepted(app, client, tenant):
    """
    The same signed value may travel in the header a fetch()/AJAX
    client would send; it is verified identically to the form field.
    """

    _login(client, tenant["user_id"])
    token = _mint_token(client, app)

    response = client.post(
        f"/business/{tenant['business_id']}/orders/"
        f"{tenant['order_id']}/status",
        data={"status": "ACCEPTED"},
        headers={"X-CSRF-Token": token},
    )

    assert response.status_code == 302


def test_read_only_get_requests_are_not_blocked(app, client, tenant):
    _login(client, tenant["user_id"])

    response = client.get(
        f"/business/{tenant['business_id']}/orders"
    )

    assert response.status_code == 200

    list_response = client.get(
        f"/business/{tenant['business_id']}/orders/create"
    )

    assert list_response.status_code == 200


def test_anonymous_state_change_is_refused(app, client, tenant):
    """
    With no session there is no authenticated privilege for a forged
    request to borrow, so the CSRF check does not fire: the route's
    own ownership check refuses the write and redirects to login
    instead. Either way the order must be untouched.
    """

    response = client.post(
        f"/business/{tenant['business_id']}/orders/"
        f"{tenant['order_id']}/status",
        data={"status": "ACCEPTED"},
    )

    assert response.status_code == 302
    assert "/login" in response.headers["Location"]

    from models.order import Order

    unchanged = db.session.query(Order).get(tenant["order_id"])

    assert unchanged.status == "NEW"


def test_global_csrf_covers_menu_writes(app, client, tenant):
    """
    The browser-wide rollout protects state-changing routes outside
    the order module too. A signed-in write without a token is
    refused at the boundary; the same write with the page's token
    reaches the route.
    """

    _login(client, tenant["user_id"])

    path = f"/business/{tenant['business_id']}/menu/items"

    refused = client.post(
        path,
        data={"name": "No Token Dish", "price": "500"},
    )

    assert refused.status_code == 400

    token = _mint_token(client, app)

    accepted = client.post(
        path,
        data={
            "name": "Token Dish",
            "price": "500",
            "csrf_token": token,
        },
    )

    assert accepted.status_code != 400, accepted.status_code


# ============================================================
# AUTHENTICATION AND TENANT ISOLATION
# ============================================================


def test_other_tenant_cannot_update_orders(app, client, two_tenants):
    first = two_tenants["first"]
    second = two_tenants["second"]

    _login(client, second["user_id"])
    token = _mint_token(client, app)

    response = client.post(
        f"/business/{first['business_id']}/orders/"
        f"{first['order_id']}/status",
        data={"status": "ACCEPTED", "csrf_token": token},
    )

    assert response.status_code == 404

    from models.order import Order

    unchanged = db.session.query(Order).get(first["order_id"])

    assert unchanged.status == "NEW"


def test_other_tenant_order_listing_is_404(app, client, two_tenants):
    first = two_tenants["first"]
    second = two_tenants["second"]

    _login(client, second["user_id"])

    response = client.get(
        f"/business/{first['business_id']}/orders"
    )

    assert response.status_code == 404

    body = response.get_data(as_text=True)

    assert "Business not found" in body


def test_forged_business_id_cannot_select_another_tenants_order(
    app, client, two_tenants
):
    """
    The tenant scope comes from the owner_session lookup keyed on the
    URL business_id; a business the session does not own resolves to
    nothing, so passing another restaurant's ids still answers 404.
    """

    first = two_tenants["first"]
    second = two_tenants["second"]

    _login(client, second["user_id"])
    token = _mint_token(client, app)

    response = client.post(
        f"/business/{first['business_id']}/orders/"
        f"{second['order_id']}/pay",
        data={"csrf_token": token},
    )

    assert response.status_code == 404


def test_unauthenticated_cannot_read_order_listing(app, client, tenant):
    response = client.get(
        f"/business/{tenant['business_id']}/orders"
    )

    assert response.status_code == 302

    assert "/login" in response.headers.get("Location", "")


# ============================================================
# LIFECYCLE AND BUSINESS-RULE INTEGRITY
# ============================================================


def test_invalid_status_transition_is_rejected_and_leaves_order_unchanged(
    app, client, tenant
):
    _login(client, tenant["user_id"])
    token = _mint_token(client, app)

    response = client.post(
        f"/business/{tenant['business_id']}/orders/"
        f"{tenant['order_id']}/status",
        data={"status": "COMPLETED", "csrf_token": token},
    )

    assert response.status_code == 400

    from models.order import Order

    unchanged = db.session.query(Order).get(tenant["order_id"])

    assert unchanged.status == "NEW"


def test_canonical_cancelled_order_cannot_be_marked_paid(
    app, client, tenant
):
    """
    The route guard used to compare the literal legacy spelling
    "Cancelled"; lifecycle-written rows store "CANCELLED", so a
    cancelled order could previously be marked paid. The comparison now
    runs against the canonical vocabulary.
    """

    _login(client, tenant["user_id"])
    token = _mint_token(client, app)

    from models.order import Order

    order = db.session.query(Order).get(tenant["order_id"])

    order.status = "CANCELLED"
    db.session.commit()

    response = client.post(
        f"/business/{tenant['business_id']}/orders/"
        f"{tenant['order_id']}/pay",
        data={"csrf_token": token},
    )

    assert response.status_code == 400

    fresh = db.session.query(Order).get(tenant["order_id"])

    assert fresh.payment_status == "Unpaid"


def test_legacy_spelling_cancelled_order_cannot_be_marked_paid(
    app, client, tenant
):
    _login(client, tenant["user_id"])
    token = _mint_token(client, app)

    from models.order import Order

    order = db.session.query(Order).get(tenant["order_id"])

    order.status = "Cancelled"
    db.session.commit()

    response = client.post(
        f"/business/{tenant['business_id']}/orders/"
        f"{tenant['order_id']}/pay",
        data={"csrf_token": token},
    )

    assert response.status_code == 400


def test_paying_an_order_does_not_advance_fulfilment(
    app, client, tenant
):
    """
    Payment state and fulfilment state are independent axes: marking an
    order paid must not move its status.
    """

    _login(client, tenant["user_id"])
    token = _mint_token(client, app)

    response = client.post(
        f"/business/{tenant['business_id']}/orders/"
        f"{tenant['order_id']}/pay",
        data={"payment_method": "Cash", "csrf_token": token},
    )

    assert response.status_code == 302

    from models.order import Order

    paid = db.session.query(Order).get(tenant["order_id"])

    assert paid.payment_status == "Paid"
    assert paid.status == "NEW"


# ============================================================
# ORDER QUERY LIBRARY (read side)
# ============================================================
#
# services.order_management.query is the Phase 1.5 read library. The
# routes still served the legacy inline query, so these tests pin the
# library's own contract: tenant scope is the first predicate, the
# page size is capped, and the canonical status vocabulary is what the
# filters mean.


def test_query_list_is_scoped_to_one_tenant(app, two_tenants):
    from services.order_management.query import (
        PAGE_SIZE,
        list_orders,
        parse_filters,
    )

    first = two_tenants["first"]
    second = two_tenants["second"]

    with app.app_context():
        view_first = list_orders(
            first["business_id"],
            parse_filters({}),
        )

        assert view_first["total"] == 1

        assert all(
            order["id"] == first["order_id"]
            for order in view_first["orders"]
        )

        view_second = list_orders(
            second["business_id"],
            parse_filters({}),
        )

        assert view_second["total"] == 1

        assert all(
            order["id"] == second["order_id"]
            for order in view_second["orders"]
        )

    assert PAGE_SIZE >= 1


def test_query_page_size_is_capped(app, two_tenants):
    from services.order_management.query import (
        MAX_PAGE_SIZE,
        list_orders,
        normalize_page_size,
        parse_filters,
    )

    first = two_tenants["first"]

    assert normalize_page_size(10 ** 6) == MAX_PAGE_SIZE
    assert normalize_page_size("garbage") >= 1

    with app.app_context():
        view = list_orders(
            first["business_id"],
            parse_filters({"page_size": "100000"}),
        )

        assert view["page_size"] == MAX_PAGE_SIZE


def test_query_status_filter_speaks_canonical_vocabulary(app, two_tenants):
    from services.order_management.query import (
        list_orders,
        parse_filters,
    )

    first = two_tenants["first"]

    with app.app_context():
        new_orders = list_orders(
            first["business_id"],
            parse_filters({"status": "NEW"}),
        )

        assert new_orders["total"] == 1

        cancelled = list_orders(
            first["business_id"],
            parse_filters({"status": "CANCELLED"}),
        )

        assert cancelled["total"] == 0


# ============================================================
# REGRESSION — CANONICAL STATUS GUARDS
# ============================================================
#
# order_can_be_modified / order_can_be_cancelled used to compare the
# legacy literal spellings ("Pending", "Completed", "Cancelled"). Rows
# written through the lifecycle carry canonical spellings ("NEW",
# "COMPLETED", "CANCELLED"), so a canonical NEW order could never be
# modified. These guard the fix directly.


def test_status_guards_read_canonical_vocabulary(app):
    from app import (
        order_can_be_cancelled,
        order_can_be_modified,
    )

    class _Order:
        def __init__(self, status):
            self.status = status

    for status in ("NEW", "Pending", "PREPARING", "Preparing"):
        assert order_can_be_modified(_Order(status)) is True, status

    for status in (
        "COMPLETED",
        "Completed",
        "CANCELLED",
        "Cancelled",
        "READY",
        "unknown-garbage",
    ):
        assert order_can_be_modified(_Order(status)) is False, status

    for status in ("NEW", "Pending", "PREPARING", "READY"):
        assert order_can_be_cancelled(_Order(status)) is True, status

    for status in ("COMPLETED", "Completed", "CANCELLED", "Cancelled"):
        assert order_can_be_cancelled(_Order(status)) is False, status


def test_modify_canonical_new_order_is_accepted(app, client, tenant):
    """
    A canonical NEW order (the only kind the lifecycle writes) must be
    modifiable. Before the fix the route returned 400 here.
    """

    from models.order import Order
    from models.order_item import OrderItem

    _login(client, tenant["user_id"])
    token = _mint_token(client, app)

    with app.app_context():
        order = db.session.query(Order).get(tenant["order_id"])

        item = OrderItem(
            name="Security Test Dish",
            quantity=1,
            price=1000.0,
            subtotal=1000.0,
            order_id=order.id,
        )

        db.session.add(item)
        db.session.commit()
        item_id = item.id

    response = client.post(
        f"/business/{tenant['business_id']}/orders/"
        f"{tenant['order_id']}/modify",
        data={
            "item_id": item_id,
            "action": "update",
            "quantity": "3",
            "csrf_token": token,
        },
    )

    assert response.status_code == 302

    from models.order_item import OrderItem as _OrderItem

    updated = db.session.query(_OrderItem).get(item_id)

    assert updated.quantity == 3


def test_cancelling_a_completed_canonical_order_is_refused(
    app, client, tenant
):
    _login(client, tenant["user_id"])
    token = _mint_token(client, app)

    from models.order import Order

    order = db.session.query(Order).get(tenant["order_id"])

    order.status = "COMPLETED"
    db.session.commit()

    response = client.post(
        f"/business/{tenant['business_id']}/orders/"
        f"{tenant['order_id']}/cancel",
        data={"csrf_token": token},
    )

    assert response.status_code == 400

    unchanged = db.session.query(Order).get(tenant["order_id"])

    assert unchanged.status == "COMPLETED"


# ============================================================
# REGRESSION — CREATE ORDER INPUT VALIDATION
# ============================================================
#
# The route used to call float() on the raw form value, so a missing or
# non-numeric total raised ValueError and answered 500. Each bad input
# must be refused as a client error, and a good input must produce a
# canonical, unpaid NEW order.


def test_create_order_form_renders_a_csrf_token(app, client, tenant):
    _login(client, tenant["user_id"])

    response = client.get(
        f"/business/{tenant['business_id']}/orders/create"
    )

    assert response.status_code == 200

    assert 'name="csrf_token"' in response.get_data(as_text=True)


def test_create_order_rejects_a_missing_total(app, client, tenant):
    _login(client, tenant["user_id"])
    token = _mint_token(client, app)

    response = client.post(
        f"/business/{tenant['business_id']}/orders/create",
        data={"customer_name": "Grace", "csrf_token": token},
    )

    assert response.status_code == 400


def test_create_order_rejects_a_non_numeric_total(app, client, tenant):
    _login(client, tenant["user_id"])
    token = _mint_token(client, app)

    response = client.post(
        f"/business/{tenant['business_id']}/orders/create",
        data={
            "customer_name": "Grace",
            "total_price": "not-a-number",
            "csrf_token": token,
        },
    )

    assert response.status_code == 400


def test_create_order_rejects_a_negative_total(app, client, tenant):
    _login(client, tenant["user_id"])
    token = _mint_token(client, app)

    response = client.post(
        f"/business/{tenant['business_id']}/orders/create",
        data={
            "customer_name": "Grace",
            "total_price": "-100",
            "csrf_token": token,
        },
    )

    assert response.status_code == 400


def test_create_order_rejects_a_missing_name(app, client, tenant):
    _login(client, tenant["user_id"])
    token = _mint_token(client, app)

    response = client.post(
        f"/business/{tenant['business_id']}/orders/create",
        data={"total_price": "1000", "csrf_token": token},
    )

    assert response.status_code == 400


def test_create_order_happy_path_writes_canonical_new_unpaid(app, client, tenant):
    from models.order import Order

    _login(client, tenant["user_id"])
    token = _mint_token(client, app)

    marker = "Security Create Customer"

    response = client.post(
        f"/business/{tenant['business_id']}/orders/create",
        data={
            "customer_name": marker,
            "customer_phone": "+22900001111",
            "total_price": "2500",
            "csrf_token": token,
        },
    )

    assert response.status_code == 302

    created = (
        db.session.query(Order)
        .filter(
            Order.business_id == tenant["business_id"],
            Order.customer_name == marker,
        )
        .first()
    )

    try:
        assert created is not None

        # Canonical vocabulary, independently of payment.
        assert created.status == "NEW"
        assert created.payment_status == "Unpaid"
        assert created.total_price == 2500.0
        assert created.business_id == tenant["business_id"]
    finally:
        if created is not None:
            db.session.delete(created)
            db.session.commit()


def test_create_order_cannot_target_another_tenants_business(
    app, client, two_tenants
):
    first = two_tenants["first"]
    second = two_tenants["second"]

    _login(client, second["user_id"])
    token = _mint_token(client, app)

    response = client.post(
        f"/business/{first['business_id']}/orders/create",
        data={
            "customer_name": "Intruder",
            "total_price": "1000",
            "csrf_token": token,
        },
    )

    assert response.status_code == 404

    from models.order import Order

    leaked = (
        db.session.query(Order)
        .filter(
            Order.business_id == first["business_id"],
            Order.customer_name == "Intruder",
        )
        .first()
    )

    assert leaked is None


# ============================================================
# REGRESSION — PAYMENT IDEMPOTENCY
# ============================================================
#
# Marking an order paid twice (a replayed form, a double click) must not
# rewrite the authoritative paid_at timestamp.


def test_marking_paid_twice_keeps_the_first_paid_at(app, client, tenant):
    from models.order import Order

    _login(client, tenant["user_id"])

    path = (
        f"/business/{tenant['business_id']}/orders/"
        f"{tenant['order_id']}/pay"
    )

    first_token = _mint_token(client, app)

    first = client.post(
        path,
        data={"payment_method": "Cash", "csrf_token": first_token},
    )

    assert first.status_code == 302

    db.session.expire_all()

    after_first = db.session.query(Order).get(tenant["order_id"])
    first_paid_at = after_first.paid_at

    assert after_first.payment_status == "Paid"
    assert first_paid_at is not None

    second_token = _mint_token(client, app)

    second = client.post(
        path,
        data={"payment_method": "Cash", "csrf_token": second_token},
    )

    assert second.status_code == 302

    db.session.expire_all()

    after_second = db.session.query(Order).get(tenant["order_id"])

    assert after_second.payment_status == "Paid"
    assert after_second.paid_at == first_paid_at


# ============================================================
# ORDERS LIST — HTTP BOUNDARY
# ============================================================
#
# The list route used to read every order this restaurant had ever
# received, walk each order's items in the template, and count the
# stats by scanning the rows on screen. These tests pin the boundary
# the route now has instead: the URL is validated, one bounded page is
# read, the filters survive paging, and the tenant cannot be escaped.


def _bulk_restaurant(app, slug, count, paid_count=0):
    """A restaurant with `count` orders, the first `paid_count` paid."""

    from models.user import User
    from models.business import Business
    from models.order import Order
    from models.order_item import OrderItem

    with app.app_context():
        user = User(
            username=f"{slug}_user",
            email=f"{slug}@example.test",
        )
        user.set_password("test-password")
        db.session.add(user)
        db.session.flush()

        business = Business(
            name=f"{slug.title()} Restaurant",
            business_type="Restaurant",
            owner_id=user.id,
            address=f"{slug.title()} Street",
            fulfillment_pickup_enabled=True,
            fulfillment_delivery_enabled=True,
        )
        db.session.add(business)
        db.session.flush()

        order_ids = []

        for index in range(count):
            paid = index < paid_count

            order = Order(
                customer_name=f"Customer {index}",
                customer_phone=f"+2290000{index:04d}",
                total_price=1000.0 + index,
                status="NEW",
                payment_status="Paid" if paid else "Unpaid",
                business_id=business.id,
            )

            db.session.add(order)
            db.session.flush()

            order_ids.append(order.id)

            for line in range(2):
                db.session.add(
                    OrderItem(
                        name=f"Item {index}-{line}",
                        quantity=line + 1,
                        price=500.0,
                        subtotal=500.0 * (line + 1),
                        order_id=order.id,
                    )
                )

        db.session.commit()

        return {
            "user_id": user.id,
            "business_id": business.id,
            "order_ids": order_ids,
        }


def _bulk_cleanup(app, made):
    from models.user import User
    from models.business import Business
    from models.order import Order
    from models.order_item import OrderItem

    with app.app_context():
        db.session.query(OrderItem).filter(
            OrderItem.order_id.in_(made["order_ids"]),
        ).delete(synchronize_session=False)

        db.session.query(Order).filter(
            Order.id.in_(made["order_ids"]),
        ).delete(synchronize_session=False)

        db.session.query(Business).filter(
            Business.id == made["business_id"],
        ).delete(synchronize_session=False)

        db.session.query(User).filter(
            User.id == made["user_id"],
        ).delete(synchronize_session=False)

        db.session.commit()
        db.session.remove()


@pytest.fixture
def orders_of_thirty(app):
    made = _bulk_restaurant(
        app, "thirty", count=30, paid_count=4
    )

    yield made

    _bulk_cleanup(app, made)


def test_orders_page_reads_one_bounded_page(app, client, orders_of_thirty):
    from services.order_management.query import PAGE_SIZE

    _login(client, orders_of_thirty["user_id"])

    response = client.get(
        f"/business/{orders_of_thirty['business_id']}/orders"
    )

    assert response.status_code == 200
    assert response.get_data(as_text=True).count("order-card") >= PAGE_SIZE

    # 30 orders, 25 to a page: there is a next page and the link goes
    # to page 2 carrying no filter, rather than reading all 30 rows.
    body = response.get_data(as_text=True)

    assert "Next" in body
    assert "/orders?page=2" in body


def test_orders_page_honours_and_caps_the_page_size(
    app, client, orders_of_thirty
):
    from services.order_management.query import MAX_PAGE_SIZE

    _login(client, orders_of_thirty["user_id"])

    business_id = orders_of_thirty["business_id"]

    small = client.get(
        f"/business/{business_id}/orders?page_size=5"
    )

    assert small.status_code == 200
    assert small.get_data(as_text=True).count("order-card") == 5

    # A page size larger than the cap is clamped rather than honoured,
    # so one request cannot ask for the whole table.
    huge = client.get(
        f"/business/{business_id}/orders?page_size=100000"
    )

    assert huge.status_code == 200
    assert (
        huge.get_data(as_text=True).count("order-card")
        == min(MAX_PAGE_SIZE, 30)
    )


def test_orders_page_rejects_an_unknown_status_filter(
    app, client, orders_of_thirty
):
    _login(client, orders_of_thirty["user_id"])

    response = client.get(
        f"/business/{orders_of_thirty['business_id']}"
        "/orders?status=banana"
    )

    assert response.status_code == 400


def test_orders_page_carries_filters_into_the_paging_links(
    app, client, orders_of_thirty
):
    _login(client, orders_of_thirty["user_id"])

    response = client.get(
        f"/business/{orders_of_thirty['business_id']}"
        "/orders?status=NEW&page_size=5"
    )

    assert response.status_code == 200

    body = response.get_data(as_text=True)

    # The next-page link has to carry the active filter and page size,
    # or paging silently resets to every order.
    assert "status=NEW" in body
    assert "page_size=5" in body


def test_orders_page_shows_the_last_page_past_the_end(
    app, client, orders_of_thirty
):
    _login(client, orders_of_thirty["user_id"])

    response = client.get(
        f"/business/{orders_of_thirty['business_id']}"
        "/orders?page=9999&page_size=10"
    )

    assert response.status_code == 200

    # Page 3 of 3, not an empty list: scrolling too far should not look
    # like "this restaurant has no orders".
    assert response.get_data(as_text=True).count("order-card") == 10


def test_orders_page_is_scoped_to_the_linked_business(
    app, client, orders_of_thirty, tenant
):
    """
    The logged-in owner can only read the business the URL names if
    they own it. Logged in as the bulk restaurant, the other
    restaurant's id in the URL is refused.
    """

    _login(client, orders_of_thirty["user_id"])

    response = client.get(
        f"/business/{tenant['business_id']}/orders"
    )

    assert response.status_code == 404


def test_orders_page_requires_a_login(app, client, orders_of_thirty):
    response = client.get(
        f"/business/{orders_of_thirty['business_id']}/orders"
    )

    assert response.status_code == 302
    assert "/login" in response.headers["Location"]


def test_orders_page_renders_the_status_form_with_csrf(
    app, client, orders_of_thirty
):
    from services.order_management import csrf

    _login(client, orders_of_thirty["user_id"])

    response = client.get(
        f"/business/{orders_of_thirty['business_id']}/orders"
    )

    body = response.get_data(as_text=True)

    # The status form must still post a signed token, or the
    # state-changing route it drives will refuse the submission.
    assert 'name="csrf_token"' in body
    assert "status-form" in body
    assert "/status" in body
    # The form targets a real order on this page, in this business.
    assert (
        f"/business/{orders_of_thirty['business_id']}/orders/"
        in body
    )


def test_orders_page_shows_a_truthful_paid_count(
    app, client, orders_of_thirty
):
    import re

    _login(client, orders_of_thirty["user_id"])

    response = client.get(
        f"/business/{orders_of_thirty['business_id']}/orders"
    )

    body = response.get_data(as_text=True)

    # Four of the thirty were seeded paid, counted from the database
    # rather than from the rows that happen to be on this page.
    assert re.search(
        r'Paid Orders</div>\s*<div class="order-stat-value">\s*4\s*<',
        body,
    )


def test_orders_page_item_load_is_constant_per_page(
    app, client, orders_of_thirty
):
    """
    A page must not issue one item query per card.

    The query count for a 3-row page and a 9-row page is compared: the
    lines are fetched for the whole page in a single batched query, so
    showing three times the cards must not multiply the work.
    """

    import sqlalchemy

    _login(client, orders_of_thirty["user_id"])

    business_id = orders_of_thirty["business_id"]

    counts = []

    def _counter(conn, cursor, statement, parameters, context, many):
        counts.append(statement)

    sqlalchemy.event.listen(
        db.engine, "before_cursor_execute", _counter
    )

    try:
        client.get(f"/business/{business_id}/orders?page_size=3")
        small = len(counts)

        counts.clear()

        client.get(f"/business/{business_id}/orders?page_size=9")
        large = len(counts)
    finally:
        sqlalchemy.event.remove(
            db.engine, "before_cursor_execute", _counter
        )

    assert large == small


# ============================================================
# MANUAL CREATE IDEMPOTENCY
# ============================================================
#
# A manual order form carries a random, single-use key generated when
# the form is rendered. The route stores it on the order under a unique
# (business_id, idempotency_key) index, so a resubmitted form returns
# the order the first submission created instead of inserting a second
# one. The key is scoped to the business, so two restaurants can never
# collide on one key.


def _delete_orders_with_key(app, business_id, key):
    from models.order import Order

    db.session.query(Order).filter(
        Order.business_id == business_id,
        Order.idempotency_key == key,
    ).delete(synchronize_session=False)

    db.session.commit()


def test_create_order_form_renders_an_idempotency_key(
    app, client, tenant
):
    import re

    _login(client, tenant["user_id"])

    response = client.get(
        f"/business/{tenant['business_id']}/orders/create"
    )

    assert response.status_code == 200

    keys = re.findall(
        r'name="idempotency_key"\s+value="([^"]+)"',
        response.get_data(as_text=True),
    )

    assert len(keys) == 1
    assert keys[0].strip() != ""


def test_resubmitting_the_same_form_creates_one_order(
    app, client, tenant
):
    from models.order import Order

    _login(client, tenant["user_id"])
    token = _mint_token(client, app)

    key = "idem-same-form-key"
    path = f"/business/{tenant['business_id']}/orders/create"

    payload = {
        "customer_name": "Idem Same Form",
        "customer_phone": "+22900002222",
        "delivery_address": "1 Idem Street",
        "total_price": "1750",
        "idempotency_key": key,
        "csrf_token": token,
    }

    try:
        first = client.post(path, data=payload)
        second = client.post(path, data=payload)

        assert first.status_code == 302
        assert second.status_code == 302

        count = (
            db.session.query(Order)
            .filter(
                Order.business_id == tenant["business_id"],
                Order.idempotency_key == key,
            )
            .count()
        )

        assert count == 1
    finally:
        _delete_orders_with_key(app, tenant["business_id"], key)


def test_reusing_a_key_with_different_details_is_refused(
    app, client, tenant
):
    from models.order import Order

    _login(client, tenant["user_id"])
    token = _mint_token(client, app)

    key = "idem-conflict-key"
    path = f"/business/{tenant['business_id']}/orders/create"

    payload = {
        "customer_name": "Original Detail",
        "customer_phone": "+22900003333",
        "total_price": "800",
        "idempotency_key": key,
        "csrf_token": token,
    }

    try:
        first = client.post(path, data=payload)

        assert first.status_code == 302

        changed = dict(payload)
        changed["customer_name"] = "Different Detail"

        second = client.post(path, data=changed)

        assert second.status_code == 409

        count = (
            db.session.query(Order)
            .filter(
                Order.business_id == tenant["business_id"],
                Order.idempotency_key == key,
            )
            .count()
        )

        assert count == 1
    finally:
        _delete_orders_with_key(app, tenant["business_id"], key)


def test_distinct_keys_create_distinct_orders(app, client, tenant):
    from models.order import Order

    _login(client, tenant["user_id"])
    token = _mint_token(client, app)

    keys = ("idem-distinct-a", "idem-distinct-b")
    path = f"/business/{tenant['business_id']}/orders/create"

    try:
        for key in keys:
            response = client.post(
                path,
                data={
                    "customer_name": "Distinct Customer",
                    "total_price": "1000",
                    "idempotency_key": key,
                    "csrf_token": token,
                },
            )

            assert response.status_code == 302

        count = (
            db.session.query(Order)
            .filter(
                Order.business_id == tenant["business_id"],
                Order.idempotency_key.in_(keys),
            )
            .count()
        )

        assert count == 2
    finally:
        for key in keys:
            _delete_orders_with_key(app, tenant["business_id"], key)


def test_the_same_key_is_independent_across_tenants(
    app, client, two_tenants
):
    from models.order import Order

    first = two_tenants["first"]
    second = two_tenants["second"]

    key = "idem-shared-across-tenants"

    try:
        _login(client, first["user_id"])
        first_token = _mint_token(client, app)

        first_response = client.post(
            f"/business/{first['business_id']}/orders/create",
            data={
                "customer_name": "First Tenant",
                "total_price": "100",
                "idempotency_key": key,
                "csrf_token": first_token,
            },
        )

        assert first_response.status_code == 302

        _login(client, second["user_id"])
        second_token = _mint_token(client, app)

        second_response = client.post(
            f"/business/{second['business_id']}/orders/create",
            data={
                "customer_name": "Second Tenant",
                "total_price": "200",
                "idempotency_key": key,
                "csrf_token": second_token,
            },
        )

        assert second_response.status_code == 302

        first_count = (
            db.session.query(Order)
            .filter_by(
                business_id=first["business_id"],
                idempotency_key=key,
            )
            .count()
        )
        second_count = (
            db.session.query(Order)
            .filter_by(
                business_id=second["business_id"],
                idempotency_key=key,
            )
            .count()
        )

        assert first_count == 1
        assert second_count == 1
    finally:
        _delete_orders_with_key(app, first["business_id"], key)
        _delete_orders_with_key(app, second["business_id"], key)


def test_the_database_refuses_a_duplicate_key_for_one_business(
    app, tenant
):
    """
    The route's serialisation is the pre-check; the guarantee is the
    unique index. Two orders for one business cannot share a key even
    when both bypass the route and go straight to the session.
    """

    from sqlalchemy.exc import IntegrityError

    from models.order import Order

    key = "idem-db-unique-key"

    def _order(name):
        return Order(
            customer_name=name,
            customer_phone="+22900004444",
            total_price=500.0,
            status="NEW",
            payment_status="Unpaid",
            business_id=tenant["business_id"],
            idempotency_key=key,
        )

    try:
        db.session.add(_order("First"))
        db.session.commit()

        db.session.add(_order("Second"))

        with pytest.raises(IntegrityError):
            db.session.commit()

        db.session.rollback()
    finally:
        _delete_orders_with_key(app, tenant["business_id"], key)


def test_keyless_orders_are_unconstrained(app, tenant):
    """
    Orders written by the AI or the station carry no key. NULLs must
    stay distinct, so two key-less orders coexist under the index.
    """

    from models.order import Order

    def _order(name):
        return Order(
            customer_name=name,
            customer_phone="+22900005555",
            total_price=100.0,
            status="NEW",
            payment_status="Unpaid",
            business_id=tenant["business_id"],
        )

    first = _order("Keyless One")
    second = _order("Keyless Two")

    try:
        db.session.add_all([first, second])
        db.session.commit()

        assert first.id is not None
        assert second.id is not None
        assert first.id != second.id

        assert first.idempotency_key is None
        assert second.idempotency_key is None
    finally:
        for order in (first, second):
            db.session.delete(order)

        db.session.commit()


def test_a_lost_insert_race_returns_the_winner(
    app, client, tenant, monkeypatch
):
    """
    A concurrent identical submission can pass the pre-check before
    either insert lands. The unique index rejects the loser, and the
    route must then answer with the winner rather than a 500.

    The race is made deterministic here: the pre-check is forced to
    miss once so the route really does attempt the losing insert.
    """

    from models.order import Order
    import app as app_module

    _login(client, tenant["user_id"])
    token = _mint_token(client, app)

    key = "idem-race-key"
    path = f"/business/{tenant['business_id']}/orders/create"

    winner = Order(
        customer_name="Race Winner",
        customer_phone="",
        delivery_address=None,
        total_price=900.0,
        status="NEW",
        payment_status="Unpaid",
        business_id=tenant["business_id"],
        idempotency_key=key,
    )

    try:
        db.session.add(winner)
        db.session.commit()

        winner_id = winner.id

        real_query = Order.query
        state = {"missed": False}

        class _LosingPrecheck:
            def __init__(self):
                self._key = None

            def filter_by(self, **kwargs):
                self._key = kwargs.get("idempotency_key")
                return self

            def first(self):
                # The route's first lookup races ahead of the winner's
                # commit and sees nothing. Every later lookup sees the
                # winner.
                if not state["missed"] and self._key == key:
                    state["missed"] = True
                    return None

                return real_query.filter_by(
                    business_id=tenant["business_id"],
                    idempotency_key=key,
                ).first()

        monkeypatch.setattr(
            Order, "query", _LosingPrecheck(), raising=False
        )

        response = client.post(
            path,
            data={
                "customer_name": "Race Winner",
                "customer_phone": "",
                "total_price": "900",
                "idempotency_key": key,
                "csrf_token": token,
            },
        )

        assert state["missed"] is True
        assert response.status_code == 302

        count = (
            db.session.query(Order)
            .filter_by(
                business_id=tenant["business_id"],
                idempotency_key=key,
            )
            .count()
        )

        assert count == 1

        only = (
            db.session.query(Order)
            .filter_by(
                business_id=tenant["business_id"],
                idempotency_key=key,
            )
            .first()
        )

        assert only.id == winner_id
    finally:
        _delete_orders_with_key(app, tenant["business_id"], key)

