"""
Regression tests for the P0/P1 defects found in the one-hour audit.

Every test here fails against the pre-fix source and passes after.
Each test names the defect in its docstring and points at the exact
production function that carried it.

Grouped by area:

  A. Payment integrity (idempotent replay, paid_at stability,
     tenant/order cross-check against the authoritative provider
     response, unique transaction_id collision).
  B. Simulated-payment environment gate.
  C. Inventory (double consumption race, reservation release on every
     cancel path, no negative/stale leaks).
  D. Order executor tool safety (unbounded quantity, missing stock
     check on set_quantity, ILIKE wildcard injection, ambiguous item
     resolution).
  E. Pending-order helper tenant scoping.
  F. Webhook robustness (text dispatch must not depend on the contacts
     array).

No test contacts Meta, PayDunya or any network service.
"""

import itertools
import json
import os

import pytest

from app import app, mark_order_as_paid, process_paydunya_payment
from database.db import db

from models.business import Business
from models.customer import Customer
from models.ingredient import Ingredient
from models.inventory_reservation import InventoryReservation
from models.menu import Menu
from models.menu_ingredient import MenuIngredient
from models.order import Order
from models.order_item import OrderItem
from models.pending_order import PendingOrder
from models.payment import Payment
from models.user import User

from services.ai import agent_tools
from services.ai.order_executor import (
    MAX_ITEM_QUANTITY,
    escape_like,
    execute_order_action,
    find_available_menu_item,
)
from services.inventory import (
    consume_inventory_for_order,
    get_available_ingredient_quantity,
    release_inventory_for_order,
    reserve_inventory_for_order,
)


SEQUENCE = itertools.count(1)


def _suffix():
    return f"{next(SEQUENCE):04d}"


# ============================================================
# SEEDING
# ============================================================

def _seed_tenant(prefix):
    with db.session.no_autoflush:

        username = f"audit_{prefix}_{_suffix()}"

        user = User(
            username=username,
            email=f"{username}@example.com",
        )
        user.set_password("test-password")
        db.session.add(user)
        db.session.flush()

        business = Business(
            name=f"AUDIT {prefix} Restaurant {_suffix()}",
            business_type="Restaurant",
            owner_id=user.id,
        )
        db.session.add(business)
        db.session.flush()

        db.session.commit()

        return business.id


def _seed_menu_item(business_id, name, price=2500.0, available=True):
    item = Menu.query.filter_by(
        business_id=business_id,
        name=name,
    ).first()

    if not item:
        item = Menu(
            name=name,
            description=f"Audit item {name}",
            price=price,
            category="Main",
            available=available,
            business_id=business_id,
        )
        db.session.add(item)
        db.session.commit()

    return item


def _seed_customer(business_id, phone, name="Audit Customer"):
    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=phone,
    ).first()

    if not customer:
        customer = Customer(
            name=name,
            phone=phone,
            business_id=business_id,
        )
        db.session.add(customer)
        db.session.commit()

    return customer


def _seed_stocked_item(business_id, stock=10.0, per_unit=1.0):
    """
    A menu item backed by real ingredient stock.
    """

    tag = _suffix()

    item = _seed_menu_item(
        business_id,
        f"Audit Stocked {tag}",
    )

    ingredient = Ingredient(
        name=f"Audit Ingredient {tag}",
        unit="unit",
        business_id=business_id,
        active=True,
        stock_quantity=stock,
        low_stock_threshold=0,
    )
    db.session.add(ingredient)
    db.session.flush()

    db.session.add(
        MenuIngredient(
            menu_id=item.id,
            ingredient_id=ingredient.id,
            quantity_required=per_unit,
        )
    )
    db.session.commit()

    return item, ingredient


def _seed_order(business_id, customer, item, quantity=2, price=2500.0):
    order = Order(
        customer_name=customer.name,
        customer_phone=customer.phone,
        delivery_address="Unknown",
        total_price=price * quantity,
        status="Pending",
        payment_status="Unpaid",
        business_id=business_id,
        customer_id=customer.id,
    )
    db.session.add(order)
    db.session.flush()

    db.session.add(
        OrderItem(
            name=item.name,
            quantity=quantity,
            price=price,
            subtotal=price * quantity,
            order_id=order.id,
        )
    )
    db.session.commit()

    return order


# ============================================================
# A. PAYMENT INTEGRITY
# ============================================================

class TestPaymentIntegrity:
    """
    process_paydunya_payment() is the single authoritative transition
    to "paid", and it is reachable from an unauthenticated callback
    that providers redeliver and customers reload. It must be safe to
    run any number of times for one payment.
    """

    def _paid_verification(self, business_id, order, token, transaction_id):
        """
        Stand in for confirm_paydunya_payment() returning an
        authoritative "completed" response that echoes our custom_data.
        """

        return {
            "success": True,
            "status": "completed",
            "transaction_id": transaction_id,
            "payment_method": "card",
            "data": {
                "response_code": "00",
                "invoice": {
                    "status": "completed",
                    "custom_data": {
                        "order_id": str(order.id),
                        "business_id": str(business_id),
                    },
                },
            },
        }

    def _run(self, monkeypatch, token, verification):
        monkeypatch.setattr(
            "app.confirm_paydunya_payment",
            lambda t: verification,
        )
        return process_paydunya_payment(token)

    def test_mark_order_as_paid_does_not_restamp_paid_at(
        self,
        monkeypatch,
    ):
        """
        mark_order_as_paid() assigned paid_at unconditionally, so every
        replayed callback rewrote the authoritative revenue timestamp.
        """

        business_id = _seed_tenant("paidat")
        customer = _seed_customer(
            business_id,
            f"221000{_suffix()}",
        )
        item = _seed_menu_item(business_id, f"Audit Paid {_suffix()}")

        order = _seed_order(business_id, customer, item)
        token = f"audit-token-{_suffix()}"

        order.payment_token = token
        db.session.commit()

        verification = {
            "success": True,
            "status": "completed",
            "transaction_id": f"txn-{_suffix()}",
            "payment_method": "card",
            "data": {
                "response_code": "00",
                "invoice": {
                    "status": "completed",
                    "custom_data": {
                        "order_id": str(order.id),
                        "business_id": str(business_id),
                    },
                },
            },
        }

        assert self._run(
            monkeypatch, token, verification
        ).get("paid") is True

        db.session.expire_all()

        first_paid_at = Order.query.get(order.id).paid_at

        assert first_paid_at is not None

        for _ in range(3):
            replay = self._run(
                monkeypatch, token, verification
            )
            assert replay.get("success") is True
            assert replay.get("paid") is True

        db.session.expire_all()

        final_order = Order.query.get(order.id)

        assert final_order.paid_at == first_paid_at
        assert final_order.payment_status == "Paid"

    def test_duplicate_callbacks_create_one_payment_and_no_error(
        self,
        monkeypatch,
    ):
        """
        A duplicate callback re-marked the existing Payment row. That
        row has UNIQUE(transaction_id), so a second capture of the same
        transaction raised IntegrityError out of process_paydunya_payment
        and the request 500'd after the order had already been mutated.
        """

        business_id = _seed_tenant("dupcb")
        customer = _seed_customer(
            business_id,
            f"221000{_suffix()}",
        )
        item = _seed_menu_item(
            business_id,
            f"Audit Dup {_suffix()}",
        )

        order = _seed_order(business_id, customer, item)
        token = f"audit-token-{_suffix()}"
        transaction_id = f"txn-dup-{_suffix()}"

        order.payment_token = token
        db.session.commit()

        verification = {
            "success": True,
            "status": "completed",
            "transaction_id": transaction_id,
            "payment_method": "card",
            "data": {
                "response_code": "00",
                "invoice": {
                    "status": "completed",
                    "custom_data": {
                        "order_id": str(order.id),
                        "business_id": str(business_id),
                    },
                },
            },
        }

        for _ in range(4):
            result = self._run(
                monkeypatch, token, verification
            )
            assert result.get("success") is True, result

        db.session.expire_all()

        payments = Payment.query.filter_by(
            order_id=order.id
        ).all()

        assert len(payments) == 1
        assert payments[0].status == "Paid"
        assert payments[0].transaction_id == transaction_id
        assert payments[0].business_id == business_id

    def test_verified_invoice_for_another_tenant_is_refused(
        self,
        monkeypatch,
    ):
        """
        The callback payload was never checked, and the tenant from the
        AUTHORITATIVE PayDunya response was never cross-checked against
        the locally resolved order. A token whose verified invoice
        belongs to another business marked this order paid.
        """

        business_id = _seed_tenant("tenantA")
        other_business_id = _seed_tenant("tenantB")

        customer = _seed_customer(
            business_id,
            f"221000{_suffix()}",
        )
        item = _seed_menu_item(business_id, f"Audit Tenant {_suffix()}")

        order = _seed_order(business_id, customer, item)
        token = f"audit-token-{_suffix()}"

        order.payment_token = token
        db.session.commit()

        verification = {
            "success": True,
            "status": "completed",
            "transaction_id": f"txn-{_suffix()}",
            "payment_method": "card",
            "data": {
                "response_code": "00",
                "invoice": {
                    "status": "completed",
                    "custom_data": {
                        "order_id": str(order.id),
                        # The verified invoice belongs to a DIFFERENT
                        # tenant than the order it would mark paid.
                        "business_id": str(other_business_id),
                    },
                },
            },
        }

        result = self._run(monkeypatch, token, verification)

        assert result.get("paid") is False

        db.session.expire_all()

        assert Order.query.get(order.id).payment_status == "Unpaid"
        assert Order.query.get(order.id).paid_at is None
        assert Payment.query.filter_by(
            order_id=order.id
        ).count() == 0

    def test_verified_invoice_for_another_order_is_refused(
        self,
        monkeypatch,
    ):
        """
        Same cross-check for the order dimension: a verified invoice
        that names a different order_id must not pay this order.
        """

        business_id = _seed_tenant("orderA")

        customer = _seed_customer(
            business_id,
            f"221000{_suffix()}",
        )
        item = _seed_menu_item(business_id, f"Audit Order {_suffix()}")

        order = _seed_order(business_id, customer, item)
        token = f"audit-token-{_suffix()}"

        order.payment_token = token
        db.session.commit()

        verification = {
            "success": True,
            "status": "completed",
            "transaction_id": f"txn-{_suffix()}",
            "payment_method": "card",
            "data": {
                "response_code": "00",
                "invoice": {
                    "status": "completed",
                    "custom_data": {
                        "order_id": str(order.id + 9999),
                        "business_id": str(business_id),
                    },
                },
            },
        }

        result = self._run(monkeypatch, token, verification)

        assert result.get("paid") is False
        assert Order.query.get(order.id).payment_status == "Unpaid"

    def test_failed_payment_never_marks_the_order_paid(
        self,
        monkeypatch,
    ):
        business_id = _seed_tenant("failed")
        customer = _seed_customer(
            business_id,
            f"221000{_suffix()}",
        )
        item = _seed_menu_item(business_id, f"Audit Fail {_suffix()}")

        order = _seed_order(business_id, customer, item)
        token = f"audit-token-{_suffix()}"

        order.payment_token = token
        db.session.commit()

        verification = {
            "success": True,
            "status": "failed",
            "transaction_id": None,
            "payment_method": None,
            "data": {"response_code": "00", "invoice": {}},
        }

        result = self._run(monkeypatch, token, verification)

        assert result.get("paid") is False
        assert Order.query.get(order.id).payment_status == "Unpaid"
        assert Order.query.get(order.id).paid_at is None

    def test_cancelled_order_cannot_be_marked_paid(
        self,
        monkeypatch,
    ):
        business_id = _seed_tenant("cancelled")
        customer = _seed_customer(
            business_id,
            f"221000{_suffix()}",
        )
        item = _seed_menu_item(business_id, f"Audit Canc {_suffix()}")

        order = _seed_order(business_id, customer, item)
        token = f"audit-token-{_suffix()}"

        order.payment_token = token
        order.status = "Cancelled"
        db.session.commit()

        verification = {
            "success": True,
            "status": "completed",
            "transaction_id": f"txn-{_suffix()}",
            "payment_method": "card",
            "data": {
                "response_code": "00",
                "invoice": {
                    "status": "completed",
                    "custom_data": {
                        "order_id": str(order.id),
                        "business_id": str(business_id),
                    },
                },
            },
        }

        result = self._run(monkeypatch, token, verification)

        assert result.get("paid") is False
        assert Order.query.get(order.id).payment_status == "Unpaid"


# ============================================================
# B. SIMULATED PAYMENT MUST NOT EXIST IN PRODUCTION
# ============================================================

class TestDemoPaymentGate:
    """
    confirm_pending_order() marked an order Paid AND consumed physical
    stock for any customer phone beginning "DEMO-", with no environment
    check. The phone string is caller-controlled on the dashboard and
    playground routes, so that was an unconditional free-order and
    stock-drain path.
    """

    def test_demo_payments_are_allowed_outside_production(self):
        original = agent_tools.APP_ENV

        try:
            agent_tools.APP_ENV = "development"
            assert agent_tools.demo_payments_allowed() is True

            agent_tools.APP_ENV = "sandbox"
            assert agent_tools.demo_payments_allowed() is True
        finally:
            agent_tools.APP_ENV = original

    def test_demo_payments_are_refused_in_production(self):
        original = agent_tools.APP_ENV

        try:
            agent_tools.APP_ENV = "production"

            assert agent_tools.demo_payments_allowed() is False
        finally:
            agent_tools.APP_ENV = original

    def test_production_demo_phone_does_not_get_a_paid_order(
        self,
        monkeypatch,
    ):
        business_id = _seed_tenant("demogate")
        phone = f"DEMO-GATE-{_suffix()}"

        customer = _seed_customer(business_id, phone)
        item = _seed_menu_item(
            business_id,
            f"Audit Gate {_suffix()}",
        )

        preview = PendingOrder(
            business_id=business_id,
            customer_id=customer.id,
            items_json=json.dumps([
                {
                    "name": item.name,
                    "quantity": 1,
                    "price": float(item.price),
                    "subtotal": float(item.price),
                },
            ]),
            total_price=float(item.price),
            status="pending",
        )
        db.session.add(preview)
        db.session.commit()

        monkeypatch.setattr(
            agent_tools,
            "APP_ENV",
            "production",
        )

        # Any real checkout attempt must fail rather than silently
        # succeed with no provider call.
        def _explode(*args, **kwargs):
            raise AssertionError(
                "A payment provider was contacted for a "
                "simulated production order."
            )

        monkeypatch.setattr(
            agent_tools,
            "create_checkout_invoice",
            _explode,
        )

        result = agent_tools.confirm_pending_order(
            business_id,
            phone,
        )

        db.session.rollback()

        assert result.get("success") is False
        assert result.get("paid") is not True

        orders = Order.query.filter_by(
            customer_phone=phone
        ).all()

        for order in orders:
            assert order.payment_status != "Paid"


# ============================================================
# C. INVENTORY INTEGRITY
# ============================================================

class TestInventoryIntegrity:
    """
    consume_inventory_for_order() read its reservation rows UNLOCKED
    and locked only the ingredient row. Two concurrent completions both
    read "reserved", both blocked on the ingredient lock, and the
    second then decremented again against freshly re-read stock.
    """

    def test_repeated_completion_consumes_stock_exactly_once(self):
        business_id = _seed_tenant("consume")
        phone = f"221000{_suffix()}"

        customer = _seed_customer(business_id, phone)
        item, ingredient = _seed_stocked_item(
            business_id,
            stock=10.0,
            per_unit=1.0,
        )

        order = _seed_order(
            business_id,
            customer,
            item,
            quantity=3,
        )

        reservation = reserve_inventory_for_order(order)

        assert reservation["success"] is True

        db.session.commit()

        first = consume_inventory_for_order(order.id)
        db.session.commit()

        assert first == 1

        db.session.expire_all()

        assert float(Ingredient.query.get(
            ingredient.id
        ).stock_quantity) == pytest.approx(7.0)

        # A replayed "order completed" event must be a no-op.
        second = consume_inventory_for_order(order.id)
        db.session.commit()

        assert second == 0

        db.session.expire_all()

        assert float(Ingredient.query.get(
            ingredient.id
        ).stock_quantity) == pytest.approx(7.0)

        assert InventoryReservation.query.filter_by(
            order_id=order.id,
            status="reserved",
        ).count() == 0

    def test_cancel_releases_reserved_stock(self):
        """
        release_inventory_for_order() existed but was wired into only
        one of four cancel paths, so a cancelled order's ingredients
        stayed reserved forever and became permanently unavailable.
        """

        business_id = _seed_tenant("release")
        phone = f"221000{_suffix()}"

        customer = _seed_customer(business_id, phone)
        item, ingredient = _seed_stocked_item(
            business_id,
            stock=5.0,
        )

        order = _seed_order(
            business_id,
            customer,
            item,
            quantity=2,
        )

        reserve_inventory_for_order(order)
        db.session.commit()

        db.session.expire_all()

        assert get_available_ingredient_quantity(
            Ingredient.query.get(ingredient.id)
        ) == pytest.approx(3.0)

        released = release_inventory_for_order(order.id)
        db.session.commit()

        assert released == 1

        db.session.expire_all()

        assert get_available_ingredient_quantity(
            Ingredient.query.get(ingredient.id)
        ) == pytest.approx(5.0)

    def test_agent_cancel_releases_reserved_stock(self):
        """
        agent_tools.cancel_active_order() cancelled the order with a CAS
        UPDATE and committed without releasing the reservation.
        """

        business_id = _seed_tenant("agentcancel")
        phone = f"221000{_suffix()}"

        customer = _seed_customer(business_id, phone)
        item, ingredient = _seed_stocked_item(
            business_id,
            stock=8.0,
        )

        order = _seed_order(
            business_id,
            customer,
            item,
            quantity=4,
        )

        reserve_inventory_for_order(order)
        db.session.commit()

        result = agent_tools.cancel_active_order(
            business_id,
            phone,
        )

        assert result["success"] is True

        db.session.expire_all()

        assert Order.query.get(order.id).canonical_status == "CANCELLED"
        assert get_available_ingredient_quantity(
            Ingredient.query.get(ingredient.id)
        ) == pytest.approx(8.0)

    def test_executor_cancel_releases_reserved_stock(self):
        """
        services.ai.order_executor.execute_order_action(action="cancel")
        had the same leak.
        """

        business_id = _seed_tenant("execcancel")
        phone = f"221000{_suffix()}"

        customer = _seed_customer(business_id, phone)
        item, ingredient = _seed_stocked_item(
            business_id,
            stock=6.0,
        )

        order = _seed_order(
            business_id,
            customer,
            item,
            quantity=2,
        )

        reserve_inventory_for_order(order)
        db.session.commit()

        fresh_order = Order.query.get(order.id)

        result = execute_order_action(
            business_id,
            fresh_order,
            {"action": "cancel"},
        )

        assert result["success"] is True

        db.session.expire_all()

        assert get_available_ingredient_quantity(
            Ingredient.query.get(ingredient.id)
        ) == pytest.approx(6.0)

    def test_reserve_is_idempotent_and_does_not_double_reserve(self):
        business_id = _seed_tenant("reservetwice")
        phone = f"221000{_suffix()}"

        customer = _seed_customer(business_id, phone)
        item, ingredient = _seed_stocked_item(
            business_id,
            stock=10.0,
        )

        order = _seed_order(
            business_id,
            customer,
            item,
            quantity=2,
        )

        first = reserve_inventory_for_order(order)
        db.session.commit()

        second = reserve_inventory_for_order(order)
        db.session.commit()

        assert first["success"] is True
        assert second["success"] is True
        assert second.get("already_reserved") is True

        db.session.expire_all()

        assert InventoryReservation.query.filter_by(
            order_id=order.id,
            status="reserved",
        ).count() == 1

        assert get_available_ingredient_quantity(
            Ingredient.query.get(ingredient.id)
        ) == pytest.approx(8.0)

    def test_oversell_is_refused_when_stock_is_insufficient(self):
        business_id = _seed_tenant("oversell")
        phone = f"221000{_suffix()}"

        customer = _seed_customer(business_id, phone)
        item, ingredient = _seed_stocked_item(
            business_id,
            stock=2.0,
        )

        order = _seed_order(
            business_id,
            customer,
            item,
            quantity=5,
        )

        result = reserve_inventory_for_order(order)

        db.session.rollback()

        assert result["success"] is False
        assert result["reason"] == "insufficient_inventory"

    def test_inventory_is_tenant_scoped(self):
        """
        reserve_inventory_for_order() resolves each order line's recipe
        with Menu.query.filter_by(business_id=order.business_id, ...).
        An order in tenant B must never reserve against tenant A's menu
        row or tenant A's ingredient stock, even when the item NAME
        collides.
        """

        business_a = _seed_tenant("stockA")
        business_b = _seed_tenant("stockB")

        shared_name = f"Audit Collide {_suffix()}"

        # Tenant A has a heavily stocked dish under a known name.
        item_a, ingredient_a = _seed_stocked_item(
            business_a,
            stock=50.0,
        )

        # Tenant B has a DIFFERENT dish under the exact same name, but
        # it carries no inventory recipe at all.
        item_b = _seed_menu_item(
            business_b,
            item_a.name,
            price=1800.0,
        )

        phone = f"221000{_suffix()}"

        customer_b = _seed_customer(business_b, phone)

        order = Order(
            customer_name=customer_b.name,
            customer_phone=phone,
            delivery_address="Unknown",
            total_price=1800.0,
            status="Pending",
            payment_status="Unpaid",
            business_id=business_b,
            customer_id=customer_b.id,
        )
        db.session.add(order)
        db.session.flush()

        db.session.add(
            OrderItem(
                name=item_a.name,
                quantity=1,
                price=1800.0,
                subtotal=1800.0,
                order_id=order.id,
            )
        )
        db.session.commit()

        reserve_inventory_for_order(order)
        db.session.commit()

        db.session.expire_all()

        # Tenant A's stock is completely untouched.
        assert float(Ingredient.query.get(
            ingredient_a.id
        ).stock_quantity) == pytest.approx(50.0)

        # Tenant A's ingredient was never reserved.
        assert InventoryReservation.query.filter_by(
            ingredient_id=ingredient_a.id,
        ).count() == 0


# ============================================================
# D. ORDER EXECUTOR TOOL SAFETY
# ============================================================

class TestOrderExecutorToolSafety:
    """
    The LLM chooses the tool and supplies item_name / quantity as free
    text. None of it may be trusted without deterministic validation.
    """

    def test_escape_like_neutralises_wildcards(self):
        assert escape_like("%") == "\\%"
        assert escape_like("_") == "\\_"
        assert escape_like("a%b_c") == "a\\%b\\_c"
        assert escape_like(None) is None

    def test_wildcard_item_name_cannot_resolve_a_menu_item(self):
        """
        Menu.name.ilike(item_name) with item_name == "%" matched an
        arbitrary available menu item and silently added it.
        """

        business_id = _seed_tenant("wildcard")

        _seed_menu_item(business_id, f"Audit Pizza {_suffix()}")
        _seed_menu_item(business_id, f"Audit Salad {_suffix()}")

        assert find_available_menu_item(
            business_id,
            "%",
        ) is None

        assert find_available_menu_item(
            business_id,
            "_",
        ) is None

    def test_wildcard_item_name_is_refused_on_add(self):
        business_id = _seed_tenant("wildadd")
        phone = f"221000{_suffix()}"

        customer = _seed_customer(business_id, phone)
        item = _seed_menu_item(business_id, f"Audit Real {_suffix()}")

        order = _seed_order(business_id, customer, item, quantity=1)

        db.session.delete(
            OrderItem.query.filter_by(order_id=order.id).first()
        )
        db.session.commit()

        fresh = Order.query.get(order.id)

        result = execute_order_action(
            business_id,
            fresh,
            {
                "action": "add_item",
                "item_name": "%",
                "quantity": 1,
            },
        )

        assert result["success"] is False
        assert OrderItem.query.filter_by(
            order_id=order.id
        ).count() == 0

    def test_menu_lookup_cannot_cross_tenants(self):
        business_a = _seed_tenant("crossA")
        business_b = _seed_tenant("crossB")

        name = f"Audit Exclusive {_suffix()}"

        item_a = _seed_menu_item(business_a, name)

        assert find_available_menu_item(
            business_b,
            name,
        ) is None

        assert find_available_menu_item(
            business_a,
            name,
        ).id == item_a.id

    def test_unavailable_menu_item_is_refused(self):
        business_id = _seed_tenant("unavail")
        name = f"Audit Sold Out {_suffix()}"

        _seed_menu_item(
            business_id,
            name,
            available=False,
        )

        assert find_available_menu_item(
            business_id,
            name,
        ) is None

    def test_set_quantity_is_bounded(self):
        """
        set_quantity had no upper bound and no stock check, so a
        customer could set a stock-limited item to an arbitrary
        quantity.
        """

        business_id = _seed_tenant("qtybound")
        phone = f"221000{_suffix()}"

        customer = _seed_customer(business_id, phone)
        item, _ = _seed_stocked_item(business_id, stock=1000.0)

        order = _seed_order(business_id, customer, item, quantity=1)

        result = execute_order_action(
            business_id,
            Order.query.get(order.id),
            {
                "action": "set_quantity",
                "item_name": item.name,
                "quantity": MAX_ITEM_QUANTITY + 50,
            },
        )

        assert result["success"] is False
        assert "maximum" in result["message"].lower()

        db.session.expire_all()

        assert OrderItem.query.filter_by(
            order_id=order.id
        ).first().quantity == 1

    def test_set_quantity_respects_stock(self):
        business_id = _seed_tenant("qtystock")
        phone = f"221000{_suffix()}"

        customer = _seed_customer(business_id, phone)
        item, _ = _seed_stocked_item(
            business_id,
            stock=3.0,
            per_unit=1.0,
        )

        order = _seed_order(
            business_id,
            customer,
            item,
            quantity=1,
        )

        result = execute_order_action(
            business_id,
            Order.query.get(order.id),
            {
                "action": "set_quantity",
                "item_name": item.name,
                "quantity": 50,
            },
        )

        assert result["success"] is False
        assert result.get("inventory") is not None

        db.session.expire_all()

        assert OrderItem.query.filter_by(
            order_id=order.id
        ).first().quantity == 1

    def test_set_quantity_within_stock_succeeds(self):
        business_id = _seed_tenant("qtyok")
        phone = f"221000{_suffix()}"

        customer = _seed_customer(business_id, phone)
        item, _ = _seed_stocked_item(
            business_id,
            stock=10.0,
            per_unit=1.0,
        )

        order = _seed_order(
            business_id,
            customer,
            item,
            quantity=1,
        )

        result = execute_order_action(
            business_id,
            Order.query.get(order.id),
            {
                "action": "set_quantity",
                "item_name": item.name,
                "quantity": 4,
            },
        )

        assert result["success"] is True

        db.session.expire_all()

        line = OrderItem.query.filter_by(
            order_id=order.id
        ).first()

        assert line.quantity == 4
        assert float(Order.query.get(order.id).total_price) == (
            pytest.approx(4 * float(item.price))
        )

    def test_ambiguous_partial_item_name_is_refused(self):
        """
        _find_item() fell back to "first line whose name CONTAINS the
        string", so an LLM-supplied short or partial name silently
        removed, re-priced or re-quantified a DIFFERENT line than the
        customer asked for, then reported the LLM's own name back.
        """

        business_id = _seed_tenant("ambig")
        phone = f"221000{_suffix()}"

        customer = _seed_customer(business_id, phone)

        pizza = _seed_menu_item(
            business_id,
            f"Audit Pizza {_suffix()}",
            price=3000.0,
        )
        special = _seed_menu_item(
            business_id,
            f"Audit Pizza Special {_suffix()}",
            price=4500.0,
        )

        order = Order(
            customer_name=customer.name,
            customer_phone=phone,
            delivery_address="Unknown",
            total_price=7500.0,
            status="Pending",
            payment_status="Unpaid",
            business_id=business_id,
            customer_id=customer.id,
        )
        db.session.add(order)
        db.session.flush()

        db.session.add(
            OrderItem(
                name=pizza.name,
                quantity=1,
                price=3000.0,
                subtotal=3000.0,
                order_id=order.id,
            )
        )
        db.session.add(
            OrderItem(
                name=special.name,
                quantity=1,
                price=4500.0,
                subtotal=4500.0,
                order_id=order.id,
            )
        )
        db.session.commit()

        # "Pizza" is a substring of BOTH lines. Nothing may change.
        result = execute_order_action(
            business_id,
            Order.query.get(order.id),
            {
                "action": "set_quantity",
                "item_name": "Pizza",
                "quantity": 7,
            },
        )

        assert result["success"] is False

        db.session.expire_all()

        quantities = sorted(
            line.quantity
            for line in OrderItem.query.filter_by(
                order_id=order.id
            ).all()
        )

        assert quantities == [1, 1]

    def test_unambiguous_partial_item_name_still_works(self):
        """
        The tightening must not break the ordinary case where exactly
        one line matches.
        """

        business_id = _seed_tenant("partial")
        phone = f"221000{_suffix()}"

        customer = _seed_customer(business_id, phone)

        item = _seed_menu_item(
            business_id,
            f"Audit Unique Burger {_suffix()}",
            price=2500.0,
        )

        order = _seed_order(
            business_id,
            customer,
            item,
            quantity=1,
        )

        result = execute_order_action(
            business_id,
            Order.query.get(order.id),
            {
                "action": "set_quantity",
                "item_name": "Burger",
                "quantity": 3,
            },
        )

        assert result["success"] is True

        db.session.expire_all()

        assert OrderItem.query.filter_by(
            order_id=order.id
        ).first().quantity == 3

    def test_remove_of_unknown_item_changes_nothing(self):
        business_id = _seed_tenant("removeunk")
        phone = f"221000{_suffix()}"

        customer = _seed_customer(business_id, phone)
        item = _seed_menu_item(
            business_id,
            f"Audit Keep {_suffix()}",
        )

        order = _seed_order(business_id, customer, item, quantity=2)

        result = execute_order_action(
            business_id,
            Order.query.get(order.id),
            {
                "action": "remove_item",
                "item_name": "Sushi",
            },
        )

        assert result["success"] is False

        db.session.expire_all()

        assert OrderItem.query.filter_by(
            order_id=order.id
        ).count() == 1


# ============================================================
# E. PENDING ORDER HELPERS ARE TENANT SCOPED
# ============================================================

class TestPendingOrderHelperTenantScope:
    """
    _claim_pending_order() and _release_pending_order() addressed rows
    by primary key alone. Any future caller passing an untrusted
    preview_id could move another tenant's pending order.
    """

    def test_claim_refuses_another_tenants_preview(self):
        business_a = _seed_tenant("claimA")
        business_b = _seed_tenant("claimB")

        phone = f"221000{_suffix()}"

        customer_a = _seed_customer(business_a, phone)

        preview = PendingOrder(
            business_id=business_a,
            customer_id=customer_a.id,
            items_json="[]",
            total_price=0,
            status="pending",
        )
        db.session.add(preview)
        db.session.commit()

        claimed = agent_tools._claim_pending_order(
            business_b,
            preview.id,
            "pending",
            "confirming",
        )

        assert claimed is False

        db.session.expire_all()

        assert PendingOrder.query.get(
            preview.id
        ).status == "pending"

    def test_release_refuses_another_tenants_preview(self):
        business_a = _seed_tenant("relA")
        business_b = _seed_tenant("relB")

        phone = f"221000{_suffix()}"

        customer_a = _seed_customer(business_a, phone)

        preview = PendingOrder(
            business_id=business_a,
            customer_id=customer_a.id,
            items_json="[]",
            total_price=0,
            status="confirming",
        )
        db.session.add(preview)
        db.session.commit()

        agent_tools._release_pending_order(
            business_b,
            preview.id,
            "pending",
        )

        db.session.expire_all()

        assert PendingOrder.query.get(
            preview.id
        ).status == "confirming"

    def test_owning_tenant_can_still_claim(self):
        business_id = _seed_tenant("claimown")
        phone = f"221000{_suffix()}"

        customer = _seed_customer(business_id, phone)

        preview = PendingOrder(
            business_id=business_id,
            customer_id=customer.id,
            items_json="[]",
            total_price=0,
            status="pending",
        )
        db.session.add(preview)
        db.session.commit()

        claimed = agent_tools._claim_pending_order(
            business_id,
            preview.id,
            "pending",
            "confirming",
        )

        assert claimed is True

        db.session.expire_all()

        assert PendingOrder.query.get(
            preview.id
        ).status == "confirming"


# ============================================================
# F. WEBHOOK ROBUSTNESS
# ============================================================

WEBHOOK_SECRET = "audit-app-secret"

# Set per test by the `webhook` fixture. business.whatsapp_phone_number_id
# is UNIQUE, so each test needs its own mapping value.
_ACTIVE_PNID = None


def _webhook_body(from_phone, body="Bonjour", message_id=None,
                  phone_number_id=None, contacts="match",
                  message_type="text"):
    """
    A single inbound text message, shaped like Meta's payload.

    contacts: "match"    -> contacts array present and wa_id == from
               "differ"   -> contacts present, wa_id != from
               "absent"   -> no contacts array at all
    """

    message = {
        "id": (
            message_id
            or f"wamid.AUDIT{_suffix()}"
        ),
        "from": from_phone,
        "timestamp": "1700000000",
        "type": message_type,
    }

    if message_type == "text":
        message["text"] = {"body": body}

    value = {
        "messaging_product": "whatsapp",
        "metadata": {
            "display_phone_number": "15550000000",
            "phone_number_id": (
                phone_number_id
                if phone_number_id is not None
                else _ACTIVE_PNID
            ),
        },
        "messages": [message],
    }

    if contacts == "match":
        value["contacts"] = [
            {"wa_id": from_phone, "profile": {"name": "Audit Customer"}}
        ]
    elif contacts == "differ":
        value["contacts"] = [
            {"wa_id": "1999999999", "profile": {"name": "Audit Customer"}}
        ]

    return {
        "entry": [{"changes": [{"value": value}]}]
    }


def _post_webhook(payload, secret=WEBHOOK_SECRET):
    import hashlib
    import hmac as hmac_module

    import app as app_module

    body = json.dumps(payload).encode()

    digest = hmac_module.new(
        secret.encode(),
        body,
        hashlib.sha256,
    ).hexdigest()

    return app_module.app.test_client().post(
        "/webhook/whatsapp",
        data=body,
        content_type="application/json",
        headers={"X-Hub-Signature-256": f"sha256={digest}"},
    )


@pytest.fixture
def webhook(monkeypatch):
    """
    The real application, the real signature check and the real durable
    claim, with only the text worker body replaced so no LLM, Meta or
    TTS call is ever made.

    Dispatch runs inline: the suite database is SQLite in-memory, so a
    real background thread would get a private copy of the database and
    could not observe the durable row at all.
    """

    import app as module

    monkeypatch.setattr(
        module,
        "META_APP_SECRET",
        WEBHOOK_SECRET,
    )

    submitted = []

    def _record(business_id, from_phone, text_body, contact_name,
                message_id, owner_token=None):
        submitted.append({
            "business_id": business_id,
            "from_phone": from_phone,
            "text_body": text_body,
            "contact_name": contact_name,
            "message_id": message_id,
            "owner_token": owner_token,
        })

    monkeypatch.setattr(
        module,
        "process_whatsapp_message_async",
        _record,
    )

    class _InlineExecutor:
        def submit(self, fn, *args, **kwargs):
            return fn(*args, **kwargs)

    monkeypatch.setattr(
        module,
        "WHATSAPP_EXECUTOR",
        _InlineExecutor(),
    )

    module.audit_submitted = submitted

    global _ACTIVE_PNID

    _ACTIVE_PNID = f"AUDIT-PNID-{_suffix()}"

    with module.app.app_context():
        business_id = _seed_tenant("webhook")

        business = Business.query.get(business_id)
        business.whatsapp_phone_number_id = _ACTIVE_PNID
        db.session.commit()

    yield {
        "business_id": business_id,
        "submitted": submitted,
        "module": module,
    }

    with module.app.app_context():
        module.WHATSAPP_IN_FLIGHT.clear()

        from models.whatsapp_message import WhatsAppMessage

        for row in WhatsAppMessage.query.filter(
            WhatsAppMessage.message_id.like("wamid.AUDIT%")
        ).all():
            db.session.delete(row)

        db.session.commit()

        _ACTIVE_PNID = None


class TestWebhookRobustness:
    """
    The text worker submission was nested INSIDE the "contact wa_id
    matches from" branch of the contacts loop. A payload with no
    contacts array, or a wa_id formatted differently from `from`,
    submitted no worker at all: the claimed row stayed `processing`
    with a 10 minute lease and no heartbeat, and the customer received
    nothing at all.
    """

    def test_text_is_dispatched_without_a_contacts_array(
        self,
        webhook,
    ):
        response = _post_webhook(
            _webhook_body("2210009999", contacts="absent")
        )

        assert response.status_code == 200
        assert len(webhook["submitted"]) == 1

        assert webhook["submitted"][0]["business_id"] == (
            webhook["business_id"]
        )
        assert webhook["submitted"][0]["from_phone"] == "2210009999"
        assert webhook["submitted"][0]["text_body"] == "Bonjour"

    def test_text_is_dispatched_when_wa_id_formatting_differs(
        self,
        webhook,
    ):
        response = _post_webhook(
            _webhook_body("2210008888", contacts="differ")
        )

        assert response.status_code == 200
        assert len(webhook["submitted"]) == 1
        assert webhook["submitted"][0]["from_phone"] == "2210008888"

    def test_matching_contact_still_resolves_the_display_name(
        self,
        webhook,
    ):
        response = _post_webhook(
            _webhook_body("2210007777", contacts="match")
        )

        assert response.status_code == 200
        assert len(webhook["submitted"]) == 1
        assert webhook["submitted"][0]["contact_name"] == (
            "Audit Customer"
        )

    def test_contact_name_defaults_when_profile_has_none(
        self,
        webhook,
    ):
        payload = _webhook_body("2210006666", contacts="match")

        payload["entry"][0]["changes"][0]["value"]["contacts"] = [
            {"wa_id": "2210006666", "profile": {}}
        ]

        response = _post_webhook(payload)

        assert response.status_code == 200
        assert len(webhook["submitted"]) == 1
        assert webhook["submitted"][0]["contact_name"] == (
            "New Customer"
        )

    def test_duplicate_wamid_dispatches_exactly_once(
        self,
        webhook,
    ):
        """
        The durable claim is the authority on ownership. A second
        delivery of the SAME wamid must be acked with 200 and must not
        run a second business turn.
        """

        payload = _webhook_body(
            "2210005555",
            message_id="wamid.AUDIT-DUPLICATE-DELIVERY",
        )

        first = _post_webhook(payload)
        second = _post_webhook(payload)
        third = _post_webhook(payload)

        assert first.status_code == 200
        assert second.status_code == 200
        assert third.status_code == 200

        assert len(webhook["submitted"]) == 1

    def test_distinct_wamids_from_the_same_sender_both_dispatch(
        self,
        webhook,
    ):
        """
        Deduplication must be per message, not per customer: two
        genuinely different messages from one phone are two turns.
        """

        first = _post_webhook(
            _webhook_body(
                "2210004444",
                body="Bonjour",
                message_id="wamid.AUDIT-DISTINCT-1",
            )
        )
        second = _post_webhook(
            _webhook_body(
                "2210004444",
                body="Menu svp",
                message_id="wamid.AUDIT-DISTINCT-2",
            )
        )

        assert first.status_code == 200
        assert second.status_code == 200
        assert len(webhook["submitted"]) == 2

    def test_unmapped_phone_number_id_routes_to_no_tenant(
        self,
        webhook,
    ):
        """
        A number that maps to no tenant must never be answered by some
        other tenant. The other tenant here is deliberately the
        webhook's own mapped business.
        """

        before = len(webhook["submitted"])

        response = _post_webhook(
            _webhook_body(
                "2210003333",
                phone_number_id="UNKNOWN-PNID-NOBODY-OWNS",
            )
        )

        assert response.status_code == 200
        assert len(webhook["submitted"]) == before

    def test_malformed_payloads_never_crash_the_worker(
        self,
        webhook,
    ):
        """
        A customer sending something unexpected must never take the
        worker down.
        """

        payloads = [
            {},
            {"entry": None},
            {"entry": [None]},
            {"entry": [{"changes": None}]},
            {"entry": [{"changes": [{"value": None}]}]},
            {"entry": [{"changes": [{"value": {"messages": None}}]}]},
            {"entry": [{"changes": [{"value": {"messages": [None]}}]}]},
            {"entry": [{"changes": [{"value": {"messages": [{}]}}]}]},
            {"entry": [{"changes": [{"value": {"messages": []}}]}]},
            # No message id.
            {
                "entry": [
                    {
                        "changes": [
                            {
                                "value": {
                                    "messages": [
                                        {"type": "text", "from": "1"}
                                    ]
                                }
                            }
                        ]
                    }
                ]
            },
            # Audio with no media id.
            {
                "entry": [
                    {
                        "changes": [
                            {
                                "value": {
                                    "messages": [
                                        {
                                            "id": "wamid.AUDIT-NOMEDIA",
                                            "from": "2210000000",
                                            "type": "audio",
                                            "audio": {},
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                ]
            },
            # Image with no media id.
            {
                "entry": [
                    {
                        "changes": [
                            {
                                "value": {
                                    "messages": [
                                        {
                                            "id": "wamid.AUDIT-NOIMG",
                                            "from": "2210000000",
                                            "type": "image",
                                            "image": {},
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                ]
            },
            # Unknown type.
            _webhook_body(
                "2210000000",
                message_type="sticker",
                message_id="wamid.AUDIT-STICKER",
            ),
            # Text with a null body.
            {
                "entry": [
                    {
                        "changes": [
                            {
                                "value": {
                                    "messages": [
                                        {
                                            "id": "wamid.AUDIT-NULLBODY",
                                            "from": "2210000000",
                                            "type": "text",
                                            "text": None,
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                ]
            },
            # contacts present but not a list of dicts.
            {
                "entry": [
                    {
                        "changes": [
                            {
                                "value": {
                                    "contacts": ["not-a-dict"],
                                    "messages": [
                                        {
                                            "id": "wamid.AUDIT-BADCONTACT",
                                            "from": "2210002222",
                                            "type": "text",
                                            "text": {"body": "hi"},
                                        }
                                    ],
                                }
                            }
                        ]
                    }
                ]
            },
        ]

        for payload in payloads:
            response = _post_webhook(payload)

            assert response.status_code == 200, payload

    def test_unsigned_webhook_is_rejected(
        self,
        webhook,
    ):
        """
        Signature verification fails closed.
        """

        import app as module

        before = len(webhook["submitted"])

        response = module.app.test_client().post(
            "/webhook/whatsapp",
            json=_webhook_body(
                "2210001111",
                message_id="wamid.AUDIT-UNSIGNED",
            ),
        )

        assert response.status_code == 403
        assert len(webhook["submitted"]) == before

    def test_wrong_signature_is_rejected(
        self,
        webhook,
    ):
        import app as module

        before = len(webhook["submitted"])

        response = module.app.test_client().post(
            "/webhook/whatsapp",
            json=_webhook_body(
                "2210001110",
                message_id="wamid.AUDIT-BADSIG",
            ),
            headers={
                "X-Hub-Signature-256": "sha256=" + ("0" * 64)
            },
        )

        assert response.status_code == 403
        assert len(webhook["submitted"]) == before

    def test_status_webhook_is_acked_without_dispatch(
        self,
        webhook,
    ):
        before = len(webhook["submitted"])

        payload = {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "metadata": {
                                    "phone_number_id": _ACTIVE_PNID,
                                },
                                "statuses": [
                                    {
                                        "id": "wamid.AUDIT-STATUS",
                                        "status": "delivered",
                                        "recipient_id": "2210000000",
                                    }
                                ],
                            }
                        }
                    ]
                }
            ]
        }

        response = _post_webhook(payload)

        assert response.status_code == 200
        assert len(webhook["submitted"]) == before


# ============================================================
# G. OUTBOUND TENANT IDENTITY
# ============================================================

class _GraphRecorder:
    """
    Records every outbound Graph call the production code makes.

    `requests` is imported inside the send functions, so the stub has
    to replace the attribute on the real `requests` module, exactly
    like test_whatsapp_voice_note.py does.
    """

    def __init__(self):
        self.calls = []

    def __call__(self, url, headers=None, json=None, data=None,
                 files=None, timeout=None):
        self.calls.append({
            "url": url,
            "json": json,
            "data": data,
            "files": files,
        })

        import types

        return types.SimpleNamespace(
            status_code=200,
            ok=True,
            text='{"messages":[{"id":"wamid.AUDIT-OUT"}]}',
            json=lambda: {"id": "media-audit-out"},
        )

    @property
    def sends(self):
        return [
            call
            for call in self.calls
            if call["url"].endswith("/messages")
        ]

    @property
    def uploads(self):
        return [
            call
            for call in self.calls
            if call["url"].endswith("/media")
        ]


@pytest.fixture
def outbound(monkeypatch):
    """
    Two mapped tenants and a Graph API that records what was sent.

    `WHATSAPP_PHONE_NUMBER_ID` stays configured, because the defect was
    that it was the ONLY thing outbound ever used.
    """

    import app as module
    import requests

    recorder = _GraphRecorder()

    monkeypatch.setattr(module, "WHATSAPP_TOKEN", "audit-token")
    monkeypatch.setattr(
        module, "WHATSAPP_PHONE_NUMBER_ID", "ENV-CONFIGURED-PNID"
    )
    monkeypatch.setattr(requests, "post", recorder)

    with module.app.app_context():
        first = _seed_tenant("outbound_first")
        second = _seed_tenant("outbound_second")

        first_pnid = f"AUDIT-PNID-FIRST-{_suffix()}"
        second_pnid = f"AUDIT-PNID-SECOND-{_suffix()}"

        for business_id, pnid in (
            (first, first_pnid),
            (second, second_pnid),
        ):
            business = Business.query.get(business_id)
            business.whatsapp_phone_number_id = pnid
            db.session.commit()

        yield {
            "recorder": recorder,
            "first": first,
            "second": second,
            "first_pnid": first_pnid,
            "second_pnid": second_pnid,
        }


class TestOutboundTenantIdentity:
    """
    Inbound resolution was per tenant: find_whatsapp_business() maps the
    inbound phone_number_id to exactly one Business, and an unmapped
    number is answered by nobody.

    Outbound ignored that mapping entirely. send_whatsapp_message(),
    upload_whatsapp_media(), send_whatsapp_voice_note() and
    send_whatsapp_audio() all called whatsapp_graph_base_url() with no
    argument, which fell back to the single env-configured
    WHATSAPP_PHONE_NUMBER_ID. A tenant whose own number differed was
    therefore answered from another restaurant's WhatsApp identity:
    the customer saw another business's name and number, while every
    database read and write stayed correctly tenant-scoped.

    The same defect applied to audio: a clip uploaded against the env
    number was sent against the env number, and the failure paths that
    fall back to text used the env number too.
    """

    def test_text_reply_uses_the_replying_tenants_own_number(
        self,
        outbound,
    ):
        import app as module

        assert module.send_whatsapp_message(
            "2210001234",
            "Bonjour",
            business_id=outbound["first"],
        ) is True

        sends = outbound["recorder"].sends

        assert len(sends) == 1
        assert outbound["first_pnid"] in sends[0]["url"]
        assert "ENV-CONFIGURED-PNID" not in sends[0]["url"]

    def test_two_tenants_never_share_an_outbound_identity(
        self,
        outbound,
    ):
        """
        The whole point of the mapping: tenant A's customer is not
        answered by tenant B's number, in either direction.
        """

        import app as module

        module.send_whatsapp_message(
            "2210001234",
            "Bonjour",
            business_id=outbound["first"],
        )
        module.send_whatsapp_message(
            "2210009999",
            "Bonjour",
            business_id=outbound["second"],
        )

        urls = [
            call["url"]
            for call in outbound["recorder"].sends
        ]

        assert len(urls) == 2

        assert outbound["first_pnid"] in urls[0]
        assert outbound["second_pnid"] in urls[1]

        for pnid in (
            outbound["first_pnid"],
            outbound["second_pnid"],
        ):
            matching = [
                url for url in urls if pnid in url
            ]
            assert len(matching) == 1

    def test_unmapped_tenant_falls_back_to_configuration(
        self,
        outbound,
        monkeypatch,
    ):
        """
        A tenant that has never been mapped keeps the previous
        single-tenant behaviour instead of losing the ability to send.
        """

        import app as module

        unmapped = _seed_tenant("outbound_unmapped")

        assert module.resolve_outbound_phone_number_id(
            unmapped
        ) == "ENV-CONFIGURED-PNID"

        module.send_whatsapp_message(
            "2210005555",
            "Bonjour",
            business_id=unmapped,
        )

        sends = outbound["recorder"].sends

        assert len(sends) == 1
        assert "ENV-CONFIGURED-PNID" in sends[0]["url"]

    def test_whitespace_only_mapping_is_treated_as_unmapped(
        self,
        outbound,
    ):
        """
        The column is nullable and operator-editable, so a value that
        is only whitespace must not become an outbound URL segment.
        """

        import app as module

        business_id = _seed_tenant("outbound_blank")

        business = Business.query.get(business_id)
        business.whatsapp_phone_number_id = "   "
        db.session.commit()

        assert module.resolve_outbound_phone_number_id(
            business_id
        ) == "ENV-CONFIGURED-PNID"

    def test_audio_upload_and_send_use_the_same_tenant_number(
        self,
        outbound,
    ):
        """
        Upload and send must agree. A clip uploaded against one number
        is not necessarily sendable from another, and this was the
        case for every tenant that was not the env-configured one.
        """

        import app as module

        module.send_whatsapp_voice_note(
            "2210001234",
            "media-audit-out",
            business_id=outbound["second"],
        )

        sends = outbound["recorder"].sends

        assert len(sends) == 1
        assert outbound["second_pnid"] in sends[0]["url"]

        assert sends[0]["json"]["audio"]["id"] == "media-audit-out"
        assert sends[0]["json"]["audio"]["voice"] is True

    def test_response_dispatch_forwards_the_tenant(
        self,
        outbound,
    ):
        """
        send_whatsapp_response() is the single response dispatch for
        every turn, so the tenant has to reach the transport through
        it rather than being dropped at the boundary.
        """

        import app as module

        module.send_whatsapp_response(
            "2210001234",
            "Votre commande est confirmee.",
            prefer_audio=False,
            business_id=outbound["first"],
        )

        sends = outbound["recorder"].sends

        assert len(sends) == 1
        assert outbound["first_pnid"] in sends[0]["url"]
        assert sends[0]["json"]["text"]["body"] == (
            "Votre commande est confirmee."
        )

    def test_text_fallback_after_speech_preparation_keeps_the_tenant(
        self,
        outbound,
    ):
        """
        A reply that is not speakable (emoji only) falls back to text.
        That fallback is a different code path and must use the same
        number as the rest of the reply.
        """

        import app as module

        assert module.send_whatsapp_response(
            "2210001234",
            "\U0001f600",
            prefer_audio=True,
            business_id=outbound["second"],
        ) is True

        sends = outbound["recorder"].sends

        assert len(sends) == 1
        assert outbound["second_pnid"] in sends[0]["url"]

    def test_lookup_failure_fails_closed_rather_than_guessing(
        self,
        outbound,
        monkeypatch,
    ):
        """
        A failed lookup and an absent mapping must NOT behave the same.

        A tenant that never configured a number legitimately uses the
        documented env fallback. A tenant whose mapping cannot be READ
        is a different situation: the value exists, we simply cannot
        see it, and the deployment-global number may belong to another
        restaurant. Guessing there answers a mapped tenant under
        someone else's WhatsApp identity.
        """

        import app as module

        def _explode(*args, **kwargs):
            raise RuntimeError("database is unavailable")

        monkeypatch.setattr(
            module.db.session, "get", _explode
        )

        assert module.resolve_outbound_phone_number_id(
            outbound["first"]
        ) is None

    def test_unknown_tenant_id_fails_closed(
        self,
        outbound,
    ):
        """
        No Business matches this id, so there is no tenant whose
        identity could be used.
        """

        import app as module

        assert module.resolve_outbound_phone_number_id(
            99999999
        ) is None

    def test_no_tenant_context_keeps_the_documented_fallback(
        self,
        outbound,
    ):
        """
        `business_id=None` means single-tenant operation or tooling
        with no tenant context. That is an intentional fallback, not a
        failure, and it is the only path that may send without a
        tenant.
        """

        import app as module

        assert module.resolve_outbound_phone_number_id(
            None
        ) == "ENV-CONFIGURED-PNID"

    def test_failed_lookup_refuses_to_send_text(
        self,
        outbound,
        monkeypatch,
    ):
        """
        The refusal must reach the transport: nothing is sent, and no
        Graph call is made under any identity.
        """

        import app as module

        monkeypatch.setattr(
            module.db.session,
            "get",
            lambda *a, **k: (_ for _ in ()).throw(
                RuntimeError("database is unavailable")
            ),
        )

        assert module.send_whatsapp_message(
            "2210001234",
            "Votre commande est confirmee.",
            business_id=outbound["first"],
        ) is False

        assert outbound["recorder"].calls == []

    def test_failed_lookup_refuses_to_send_a_voice_note(
        self,
        outbound,
        monkeypatch,
    ):
        """
        Audio must fail closed exactly like text. The voice-note
        transport raises rather than returning False, so this also
        pins that it raises for the right reason.
        """

        import app as module

        monkeypatch.setattr(
            module.db.session,
            "get",
            lambda *a, **k: (_ for _ in ()).throw(
                RuntimeError("database is unavailable")
            ),
        )

        with pytest.raises(
            module.WhatsAppCredentialsError
        ):
            module.send_whatsapp_voice_note(
                "2210001234",
                "media-audit-out",
                business_id=outbound["first"],
            )

        assert outbound["recorder"].calls == []

    def test_failed_lookup_refuses_the_whole_response_dispatch(
        self,
        outbound,
        monkeypatch,
    ):
        """
        send_whatsapp_response() is the single dispatch for every turn.
        A failed lookup there must not degrade into a text send under
        the global number, which is exactly the leak this guards.
        """

        import app as module

        monkeypatch.setattr(
            module.db.session,
            "get",
            lambda *a, **k: (_ for _ in ()).throw(
                RuntimeError("database is unavailable")
            ),
        )

        assert module.send_whatsapp_response(
            "2210001234",
            "Bonjour, votre commande est confirmee.",
            prefer_audio=False,
            business_id=outbound["first"],
        ) is False

        assert outbound["recorder"].calls == []

    def test_unmapped_tenant_still_sends(
        self,
        outbound,
    ):
        """
        The legitimate fallback must keep working. Failing closed on
        every unmapped tenant would break single-tenant deployments and
        turn a configuration gap into a total outage.
        """

        import app as module

        unmapped = _seed_tenant("outbound_legit_fallback")

        assert module.send_whatsapp_message(
            "2210007777",
            "Bonjour",
            business_id=unmapped,
        ) is True

        sends = outbound["recorder"].sends

        assert len(sends) == 1
        assert "ENV-CONFIGURED-PNID" in sends[0]["url"]


class TestNoCommittedCredentials:
    """
    services/whatsapp.py carried a literal WhatsApp Cloud API bearer
    token and a literal phone_number_id in source:

        token = EAALlEdzZCF0wB...

    Anyone with the repository could read it and send messages as this
    business on Meta's infrastructure, and no code change could
    invalidate it, because the token was not read from configuration
    at all. It is now read from the environment like every other
    WhatsApp call.
    """

    def test_no_long_literal_bearer_token_in_source(self):
        import re
        import pathlib

        root = pathlib.Path(__file__).resolve().parent

        pattern = re.compile(r"EA[A-Za-z0-9]{60,}")

        offenders = []

        for path in root.rglob("*.py"):
            if ".venv" in path.parts:
                continue

            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue

            if pattern.search(text):
                offenders.append(path.name)

        assert offenders == []

    def test_helper_reads_credentials_from_the_environment(
        self,
        monkeypatch,
    ):
        """
        Both credentials come from the environment. With neither set
        there is no way to send at all, which is the intended
        behaviour: a missing credential must be visible, not silently
        replaced by a committed secret.
        """

        import services.whatsapp as helper

        monkeypatch.delenv(
            "WHATSAPP_TOKEN", raising=False
        )
        monkeypatch.delenv(
            "WHATSAPP_PHONE_NUMBER_ID", raising=False
        )

        with pytest.raises(RuntimeError):
            helper.send_whatsapp_message(
                "2210007777", "Bonjour"
            )

    def test_helper_sends_through_the_configured_number_id(
        self,
        monkeypatch,
    ):
        import types

        import services.whatsapp as helper

        recorded = {}

        class _Response:
            status_code = 200
            text = '{"messages":[{"id":"wamid.HELPER"}]}'

        def _post(url, json=None, headers=None, timeout=None):
            recorded["url"] = url
            recorded["json"] = json
            recorded["headers"] = headers
            return _Response()

        monkeypatch.setenv(
            "WHATSAPP_TOKEN", "helper-env-token"
        )
        monkeypatch.setenv(
            "WHATSAPP_PHONE_NUMBER_ID", "HELPER-ENV-PNID"
        )
        monkeypatch.setattr(helper.requests, "post", _post)

        assert helper.send_whatsapp_message(
            "2210007777", "Bonjour"
        ) is True

        assert "HELPER-ENV-PNID" in recorded["url"]
        assert (
            recorded["headers"]["Authorization"]
            == "Bearer helper-env-token"
        )

    def test_helper_raises_without_credentials(
        self,
        monkeypatch,
    ):
        import services.whatsapp as helper

        monkeypatch.delenv(
            "WHATSAPP_TOKEN", raising=False
        )
        monkeypatch.delenv(
            "WHATSAPP_PHONE_NUMBER_ID", raising=False
        )

        with pytest.raises(RuntimeError):
            helper.send_whatsapp_message(
                "2210007777", "Bonjour"
            )
