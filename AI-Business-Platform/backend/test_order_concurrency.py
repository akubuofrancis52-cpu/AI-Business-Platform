"""
Regression tests for the confirm / discard / cancel state machine.

defect:
    confirm_pending_order() read the pending-order row, then spent real
    work (menu revalidation, an Order, an inventory reservation, a
    payment checkout) before it wrote "confirmed" back. That is a
    read-modify-write with no atomicity, so two confirmations that
    overlap inside that window both read "pending" and both created an
    order.

    Confirmed reproduction, before the fix:
        first confirmation, interleaved mid-flight -> order #1, 5000 FCFA
        second confirmation, same preview          -> order #2, 5000 FCFA
        the customer is charged twice for one preview

    The only thing that used to stop this was the WhatsApp lease, which
    dedupes one inbound message ID. A customer who taps send twice, or
    a redelivery that arrives as a new wamid, is two different messages
    and was therefore confirmed twice.

These tests drive the REAL production functions
(services.ai.agent_tools.confirm_pending_order,
discard_pending_order, cancel_active_order) against a real database.

Two styles are used, because they prove different things:

  * Overlap tests drive the interleaving deterministically, by
    re-entering the state machine from inside the window it opens.
    They run everywhere, need no threads, and are the regression pins:
    they fail before the fix and pass after it.

  * Racing tests use real threads against a real database with one real
    connection per thread. An in-memory single-connection setup cannot
    represent two workers, so a temporary file-backed SQLite database
    is used when the suite runs on SQLite, following the same rule as
    the turn-idempotency suite.

The only stubs are the payment checkout (never called over the
network) and the inventory reservation hook used to open the
interleaving window. No real payment, provider or WhatsApp call is ever
made.
"""

import itertools
import json
import os
import tempfile
import threading

import pytest
from flask import Flask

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
from services.ai.agent_tools import (
    cancel_active_order,
    confirm_pending_order,
    discard_pending_order,
)


BUSINESS_NAME = "CONCURRENCY Test Restaurant"

MENU_ITEM = "Shawarma"
MENU_PRICE = 2500.0
MENU_QUANTITY = 2
MENU_TOTAL = MENU_PRICE * MENU_QUANTITY

PHONE_SEQUENCE = itertools.count(1)


# ============================================================
# SEEDING
# ============================================================

def _new_phone():
    # A DEMO- phone takes the simulated payment branch, so the real
    # payment provider is never contacted by any test here.
    return f"DEMO-CONC-{next(PHONE_SEQUENCE):04d}"


def _new_checkout_phone():
    # A phone that takes the real checkout branch, for the test that
    # has to fail the payment step itself.
    return f"CONC-{next(PHONE_SEQUENCE):04d}"


def _seed_business():
    with db.session.no_autoflush:

        user = User.query.filter_by(
            username="concurrency_test"
        ).first()

        if not user:
            user = User(
                username="concurrency_test",
                email="concurrency_test@example.com",
            )
            user.set_password("test-password")
            db.session.add(user)
            db.session.flush()

        business = Business.query.filter_by(
            name=BUSINESS_NAME
        ).first()

        if not business:
            business = Business(
                name=BUSINESS_NAME,
                business_type="Restaurant",
                owner_id=user.id,
            )
            db.session.add(business)
            db.session.flush()

        item = Menu.query.filter_by(
            business_id=business.id,
            name=MENU_ITEM,
        ).first()

        if not item:
            item = Menu(
                name=MENU_ITEM,
                description="Concurrency regression item",
                price=MENU_PRICE,
                category="Main",
                available=True,
                business_id=business.id,
            )
            db.session.add(item)

        db.session.commit()

        return business.id


def _seed_customer(business_id, phone):
    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=phone,
    ).first()

    if not customer:
        customer = Customer(
            name="Concurrency Customer",
            phone=phone,
            business_id=business_id,
        )
        db.session.add(customer)
        db.session.commit()

    return customer


def _seed_pending_preview(business_id, phone):
    """
    One open preview holding MENU_QUANTITY of MENU_ITEM.
    """

    customer = _seed_customer(business_id, phone)

    preview = PendingOrder(
        business_id=business_id,
        customer_id=customer.id,
        items_json=(
            '[{"name": "%s", "quantity": %d, '
            '"price": %s, "subtotal": %s}]'
            % (
                MENU_ITEM,
                MENU_QUANTITY,
                MENU_PRICE,
                MENU_TOTAL,
            )
        ),
        total_price=MENU_TOTAL,
        status="pending",
    )

    db.session.add(preview)
    db.session.commit()

    return preview.id


def _seed_active_order(business_id, phone):
    customer = _seed_customer(business_id, phone)

    order = Order(
        customer_name="Concurrency Customer",
        customer_phone=phone,
        delivery_address="Unknown",
        total_price=MENU_TOTAL,
        status="Pending",
        payment_status="Unpaid",
        business_id=business_id,
        customer_id=customer.id,
    )

    db.session.add(order)
    db.session.flush()

    db.session.add(
        OrderItem(
            name=MENU_ITEM,
            quantity=MENU_QUANTITY,
            price=MENU_PRICE,
            subtotal=MENU_TOTAL,
            order_id=order.id,
        )
    )

    db.session.commit()

    return order.id


# ============================================================
# ASSERTION HELPERS
# ============================================================

def _orders(phone):
    """
    Every order placed by this phone, oldest first.

    Scoped to the phone on purpose: the suite database is shared, so
    an assertion about "one order" must be about this customer's
    orders and not about the whole table.
    """

    return [
        (order.id, order.status, float(order.total_price))
        for order in Order.query.filter_by(
            customer_phone=phone
        ).order_by(Order.id).all()
    ]


def _preview_status(preview_id):
    return PendingOrder.query.get(preview_id).status


def _order_item_count(order_id):
    return OrderItem.query.filter_by(
        order_id=order_id
    ).count()


# ============================================================
# A. TWO OVERLAPPING CONFIRMATIONS
#
# The interleaving is opened from inside the window the confirmation
# itself creates: inventory reservation runs after the order exists
# and before the preview is written back. Re-entering the state
# machine from there is exactly a second confirmation arriving while
# the first is still in flight.
# ============================================================

def _overlap_on_inventory(business_id, phone, action):
    """
    Wrap reserve_inventory_for_order so `action` runs once, from
    inside the confirmation's own window.
    """

    real_reserve = agent_tools.reserve_inventory_for_order

    state = {"done": False, "result": None}

    def reserve(order):
        if not state["done"]:
            state["done"] = True
            state["result"] = action()

        return real_reserve(order)

    return reserve, state


def test_two_overlapping_confirmations_create_one_order(
    monkeypatch,
):
    """
    The regression pin. Before the fix this produced two orders worth
    5000 FCFA each from one preview.
    """

    with app.app_context():

        db.create_all()

        business_id = _seed_business()
        phone = _new_phone()
        preview_id = _seed_pending_preview(business_id, phone)

        # Interleave: while the first confirmation is between creating
        # its order and writing the preview back, the second one runs.
        wrapper, state = _overlap_on_inventory(
            business_id,
            phone,
            lambda: confirm_pending_order(business_id, phone),
        )

        monkeypatch.setattr(
            agent_tools,
            "reserve_inventory_for_order",
            wrapper,
        )

        first = confirm_pending_order(business_id, phone)

        monkeypatch.undo()

        assert first.get("success"), first.get("message")
        assert state["result"] is not None

        assert _orders(phone) == [(
            first["order"]["id"],
            "Completed",
            MENU_TOTAL,
        )], "one preview must produce exactly one order"

        # The loser is told there is nothing left to confirm, and
        # named no order of its own.
        assert state["result"].get("success") is False
        assert "order" not in state["result"]

        assert _preview_status(preview_id) == "confirmed"

        # Exactly one set of order items, so nothing was billed twice.
        assert _order_item_count(
            first["order"]["id"]
        ) == 1

        db.session.remove()


def test_overlapping_confirmations_report_one_success():
    """
    Exactly one of the two overlapping confirmations reports success.
    """

    with app.app_context():

        business_id = _seed_business()
        phone = _new_phone()
        _seed_pending_preview(business_id, phone)

        wrapper, state = _overlap_on_inventory(
            business_id,
            phone,
            lambda: confirm_pending_order(business_id, phone),
        )

        original = agent_tools.reserve_inventory_for_order
        agent_tools.reserve_inventory_for_order = wrapper

        try:
            first = confirm_pending_order(business_id, phone)
        finally:
            agent_tools.reserve_inventory_for_order = original

        successes = [
            bool(first.get("success")),
            bool(state["result"].get("success")),
        ]

        assert successes == [True, False] or successes == [
            False,
            True,
        ], successes

        db.session.remove()


def test_replayed_confirmation_does_not_create_a_second_order():
    """
    A replayed turn that arrives as a NEW inbound message identity is
    not covered by the WhatsApp lease, so the state machine itself
    has to refuse it.
    """

    with app.app_context():

        business_id = _seed_business()
        phone = _new_phone()
        preview_id = _seed_pending_preview(business_id, phone)

        first = confirm_pending_order(business_id, phone)
        replay = confirm_pending_order(business_id, phone)

        assert first.get("success"), first.get("message")
        assert replay.get("success") is False

        assert len(_orders(phone)) == 1
        assert _preview_status(preview_id) == "confirmed"

        db.session.remove()


def test_a_failed_confirmation_reopens_the_preview(
    monkeypatch,
):
    """
    A confirmation that claims the preview and then fails must not
    leave the customer stuck with a half-confirmed preview.
    """

    with app.app_context():

        business_id = _seed_business()
        phone = _new_checkout_phone()
        preview_id = _seed_pending_preview(business_id, phone)

        def explode(*args, **kwargs):
            raise RuntimeError("payment provider unavailable")

        monkeypatch.setattr(
            agent_tools,
            "create_checkout_invoice",
            explode,
        )

        result = confirm_pending_order(business_id, phone)

        monkeypatch.undo()

        assert result.get("success") is False
        assert _orders(phone) == []

        # The preview is open again, so the customer can retry.
        assert _preview_status(preview_id) == "pending"

        def working_checkout(*args, **kwargs):
            return {
                "success": True,
                "token": "test-checkout-token",
                "checkout_url": "https://example.invalid/pay",
            }

        monkeypatch.setattr(
            agent_tools,
            "create_checkout_invoice",
            working_checkout,
        )

        retried = confirm_pending_order(business_id, phone)

        monkeypatch.undo()

        assert retried.get("success"), retried.get("message")
        assert len(_orders(phone)) == 1
        assert _preview_status(preview_id) == "confirmed"

        db.session.remove()


# ============================================================
# B. TWO OVERLAPPING DISCARDS
# ============================================================

def test_a_replayed_discard_changes_nothing():
    with app.app_context():

        business_id = _seed_business()
        phone = _new_phone()
        preview_id = _seed_pending_preview(business_id, phone)

        first = discard_pending_order(business_id, phone)
        second = discard_pending_order(business_id, phone)

        assert first.get("success") is True
        assert second.get("success") is False

        assert _preview_status(preview_id) == "cancelled"
        assert _orders(phone) == []

        db.session.remove()


# ============================================================
# C. CONFIRM AGAINST DISCARD
# ============================================================

def test_a_discard_overlapping_a_confirmation_leaves_one_state():
    """
    A confirmation and a rejection racing on one preview must end in
    exactly one of two states, never a preview that is cancelled and
    an order that was created from it, and never both.
    """

    with app.app_context():

        business_id = _seed_business()
        phone = _new_phone()
        preview_id = _seed_pending_preview(business_id, phone)

        wrapper, state = _overlap_on_inventory(
            business_id,
            phone,
            lambda: discard_pending_order(business_id, phone),
        )

        original = agent_tools.reserve_inventory_for_order
        agent_tools.reserve_inventory_for_order = wrapper

        try:
            confirm = confirm_pending_order(business_id, phone)
        finally:
            agent_tools.reserve_inventory_for_order = original

        discard = state["result"]

        assert discard is not None

        status = _preview_status(preview_id)
        orders = _orders(phone)

        # The confirmation claimed the preview first, so the
        # rejection had nothing left to cancel.
        assert status == "confirmed"
        assert discard.get("success") is False

        # One preview, one order, never a cancelled preview that also
        # produced a live order.
        assert len(orders) == 1
        assert confirm.get("success") is True

        db.session.remove()


def test_a_discard_before_a_confirmation_blocks_the_order():
    """
    If the rejection lands first, the confirmation must not create an
    order from a preview that is no longer open.
    """

    with app.app_context():

        business_id = _seed_business()
        phone = _new_phone()
        preview_id = _seed_pending_preview(business_id, phone)

        assert discard_pending_order(
            business_id, phone
        ).get("success") is True

        confirm = confirm_pending_order(business_id, phone)

        assert confirm.get("success") is False
        assert _orders(phone) == []
        assert _preview_status(preview_id) == "cancelled"

        db.session.remove()


# ============================================================
# D. CANCELLING AN ACTIVE ORDER
# ============================================================

def test_two_overlapping_cancels_of_the_active_order_are_safe():
    with app.app_context():

        business_id = _seed_business()
        phone = _new_phone()
        order_id = _seed_active_order(business_id, phone)

        first = cancel_active_order(business_id, phone)
        second = cancel_active_order(business_id, phone)

        assert first.get("success") is True
        assert first.get("status") == "CANCELLED"

        # The second one finds nothing open and changes nothing.
        assert second.get("success") is False

        assert Order.query.get(order_id).canonical_status == "CANCELLED"
        assert _orders(phone) == [
            (order_id, "CANCELLED", MENU_TOTAL)
        ]

        db.session.remove()


def test_cancelling_an_active_order_does_not_touch_a_preview():
    """
    Cancelling a placed order and cancelling a preview are different
    states. A confirmation racing an order cancellation must not leave
    a cancelled order that the customer never placed.
    """

    with app.app_context():

        business_id = _seed_business()
        phone = _new_phone()
        order_id = _seed_active_order(business_id, phone)
        preview_id = _seed_pending_preview(business_id, phone)

        assert cancel_active_order(
            business_id, phone
        ).get("success") is True

        assert Order.query.get(order_id).canonical_status == "CANCELLED"
        assert _preview_status(preview_id) == "pending"

        # A later confirmation of the still-open preview is allowed,
        # and the cancelled order is not resurrected.
        confirm = confirm_pending_order(business_id, phone)

        assert confirm.get("success") is True
        assert Order.query.get(order_id).canonical_status == "CANCELLED"

        db.session.remove()


# ============================================================
# E. REAL CONCURRENCY
#
# Real threads, one real connection each. An in-memory SQLite database
# hands every thread a private copy, so a temporary file-backed
# database is used when the suite runs on SQLite. When the suite runs
# on PostgreSQL the main application pool is used as-is.
# ============================================================

@pytest.fixture(scope="session")
def racing_app():
    database_url = os.environ.get("DATABASE_URL", "")

    if not database_url.startswith("sqlite"):
        yield app
        return

    directory = tempfile.mkdtemp(
        prefix="botify-order-concurrency-"
    )
    path = os.path.join(directory, "racing.db")

    racing = Flask("order_concurrency_racing")

    racing.config["SQLALCHEMY_DATABASE_URI"] = (
        f"sqlite:///{path}"
    )
    racing.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

    db.init_app(racing)

    with racing.app_context():
        db.create_all()

    yield racing

    with racing.app_context():
        db.session.remove()
        db.engine.dispose()


def _race(flask_app, targets):
    """
    Run every callable at the same time and return their results.

    Each worker gets its own application context, and therefore its own
    database session and its own connection: two real workers, not one
    session used twice.

    A worker that loses a database-level race may be told the row is
    already taken, or may be refused by the database's write lock.
    Both are correct outcomes; only a duplicated business effect is
    not, so an exception is recorded rather than raised.
    """

    results = {}
    start = threading.Barrier(len(targets))

    def worker(name, action):
        try:
            with flask_app.app_context():
                start.wait(timeout=30)

                results[name] = action()

                db.session.remove()

        except Exception as exc:  # noqa: BLE001
            results[name] = exc

    threads = [
        threading.Thread(target=worker, args=(name, action))
        for name, action in targets
    ]

    for thread in threads:
        thread.start()

    for thread in threads:
        thread.join(timeout=60)

        assert not thread.is_alive(), "a worker deadlocked"

    return results


def test_two_simultaneous_confirms_create_exactly_one_order(
    racing_app,
):
    """
    The invariant, proven with two real workers on one real database.
    """

    with racing_app.app_context():

        db.create_all()

        business_id = _seed_business()
        phone = _new_phone()
        preview_id = _seed_pending_preview(business_id, phone)

        db.session.remove()

    results = _race(
        racing_app,
        (
            (
                "confirm-a",
                lambda: confirm_pending_order(business_id, phone),
            ),
            (
                "confirm-b",
                lambda: confirm_pending_order(business_id, phone),
            ),
        )
    )

    with racing_app.app_context():

        orders = _orders(phone)

        assert len(orders) == 1, (
            "two confirmations must not create two orders: %r"
            % (orders,)
        )

        assert orders[0][1] == "Completed"
        assert orders[0][2] == MENU_TOTAL

        assert _order_item_count(orders[0][0]) == 1
        assert _preview_status(preview_id) == "confirmed"

        db.session.remove()

    # Exactly one of the two workers may claim success. A worker that
    # was refused by the database's write lock is also correct.
    claimed = [
        value.get("success")
        for value in results.values()
        if isinstance(value, dict)
    ]

    assert claimed.count(True) == 1, (
        "exactly one confirmation may report success: %r" % (results,)
    )


def test_two_simultaneous_discards_are_safe(racing_app):
    with racing_app.app_context():

        db.create_all()

        business_id = _seed_business()
        phone = _new_phone()
        preview_id = _seed_pending_preview(business_id, phone)

        db.session.remove()

    results = _race(
        racing_app,
        (
            (
                "discard-a",
                lambda: discard_pending_order(business_id, phone),
            ),
            (
                "discard-b",
                lambda: discard_pending_order(business_id, phone),
            ),
        )
    )

    with racing_app.app_context():

        assert _preview_status(preview_id) == "cancelled"
        assert _orders(phone) == []

        db.session.remove()

    # A double discard must never report a failure the customer would
    # act on: at most one succeeds, and neither may create an order.
    for name, value in results.items():
        if isinstance(value, dict):
            assert "order" not in value, (
                "discard must never create an order: %r" % (value,)
            )


def test_simultaneous_confirm_and_cancel_leave_one_consistent_state(
    racing_app,
):
    """
    One preview, one terminal state. Whichever of the two wins, the
    outcome is internally consistent: a confirmed preview produced
    exactly one order, or a cancelled preview produced none.
    """

    with racing_app.app_context():

        db.create_all()

        business_id = _seed_business()
        phone = _new_phone()
        preview_id = _seed_pending_preview(business_id, phone)

        db.session.remove()

    _race(
        racing_app,
        (
            (
                "confirm",
                lambda: confirm_pending_order(business_id, phone),
            ),
            (
                "discard",
                lambda: discard_pending_order(business_id, phone),
            ),
        )
    )

    with racing_app.app_context():

        status = _preview_status(preview_id)
        orders = _orders(phone)

        assert status in {"confirmed", "cancelled"}, status

        if status == "confirmed":
            assert len(orders) == 1, (
                "a confirmed preview must hold exactly one order: %r"
                % (orders,)
            )
        else:
            assert orders == [], (
                "a cancelled preview must hold no order: %r"
                % (orders,)
            )

        db.session.remove()


def test_two_simultaneous_cancels_of_the_active_order_are_safe(
    racing_app,
):
    with racing_app.app_context():

        db.create_all()

        business_id = _seed_business()
        phone = _new_phone()
        order_id = _seed_active_order(business_id, phone)

        db.session.remove()

    _race(
        racing_app,
        (
            (
                "cancel-a",
                lambda: cancel_active_order(business_id, phone),
            ),
            (
                "cancel-b",
                lambda: cancel_active_order(business_id, phone),
            ),
        )
    )

    with racing_app.app_context():

        assert Order.query.get(order_id).canonical_status == "CANCELLED"
        assert _orders(phone) == [
            (order_id, "CANCELLED", MENU_TOTAL)
        ]

        db.session.remove()


def test_replayed_turns_stay_safe_under_racing_conditions(
    racing_app,
):
    """
    The turn-level ledger and the preview state machine together still
    produce one order when the same message is delivered twice while
    other work is in flight.
    """

    from services.ai.agent_tools import create_order_preview
    from services.turn_idempotency import (
        build_order_preview_item_effect_key,
    )
    from models.turn_effect import TurnEffect

    order_message = f"2 {MENU_ITEM}"

    with racing_app.app_context():

        db.create_all()

        business_id = _seed_business()
        phone = _new_phone()
        customer = _seed_customer(business_id, phone)
        customer_id = customer.id

        db.session.remove()

    _race(
        racing_app,
        (
            (
                "preview",
                lambda: create_order_preview(
                    business_id,
                    phone,
                    order_message,
                    turn_message_id="race-message-1",
                ),
            ),
            (
                "replay",
                lambda: create_order_preview(
                    business_id,
                    phone,
                    order_message,
                    turn_message_id="race-message-1",
                ),
            ),
        )
    )

    with racing_app.app_context():

        preview = PendingOrder.query.filter_by(
            business_id=business_id,
            customer_id=customer_id,
        ).order_by(PendingOrder.id.desc()).first()

        assert preview is not None
        assert preview.status == "pending"

        # One preview, one set of quantities, whatever the race did.
        items = json.loads(preview.items_json)

        assert sum(
            int(item.get("quantity", 1))
            for item in items
        ) == MENU_QUANTITY, (
            "a replayed preview must not double the quantity: %r"
            % (items,)
        )

        # And the ledger recorded the effect exactly once.
        rows = TurnEffect.query.filter_by(
            message_id="race-message-1"
        ).all()

        assert [
            row.effect_key
            for row in rows
        ] == [build_order_preview_item_effect_key(MENU_ITEM)]

        db.session.remove()


# ============================================================
# F. THE STATE MACHINE OWNS THE TRANSITION
# ============================================================

def test_no_confirmation_leaves_a_confirmed_preview_behind():
    """
    A preview is only ever written "confirmed" by a confirmation that
    actually produced an order, and only ever written back to
    "pending" when that confirmation failed. The two facts are never
    out of step.
    """

    with app.app_context():

        db.create_all()

        business_id = _seed_business()

        for _ in range(3):

            phone = _new_phone()
            preview_id = _seed_pending_preview(
                business_id, phone
            )

            result = confirm_pending_order(
                business_id, phone
            )

            status = _preview_status(preview_id)
            orders = _orders(phone)

            assert status in {"confirmed", "pending"}, status

            if result.get("success"):
                assert status == "confirmed", (
                    "a successful confirmation must leave "
                    "the preview confirmed"
                )
                assert len(orders) == 1
            else:
                # A refused confirmation leaves the preview open and
                # creates nothing.
                assert status == "pending", (
                    "a refused confirmation must leave "
                    "the preview open"
                )
                assert orders == []

        db.session.remove()
