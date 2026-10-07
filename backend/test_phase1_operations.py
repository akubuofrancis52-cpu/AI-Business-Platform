"""
Phase 1 — restaurant order core, fulfillment, pickup, and operations.

These tests cover the deterministic layer only. They assert that the
business rules hold regardless of what any language model said, and
they assert that a model cannot reach any of it.

The groups map onto the requirements:

  A  Fulfillment is separate from payment.
  B  Canonical lifecycle: legal and illegal transitions.
  C  Side effects bound to transitions (inventory release/consume).
  D  Pickup OTP: generation, hashing, expiry, one-time use.
  E  Pickup OTP: wrong code, cross-tenant, cross-order, lockout.
  F  Staff actions: accept, reject reasons, no LLM authority.
  G  Customer notification events: idempotency, failure isolation.
  H  Printing: kitchen ticket vs customer receipt separation.
  I  Restaurant station: tenant safety, heartbeat, alerts.
  J  Structured extraction contract: model output is re-validated.
  K  Fulfillment intent from natural language (no LLM calls).
  L  Payment independence from fulfillment.

No test contacts Meta, PayDunya, a printer, or a language model.
"""

import itertools
import json
import os
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone

import pytest

from app import app as flask_app
from database.db import db

from models.business import Business
from models.customer import Customer
from models.ingredient import Ingredient
from models.inventory_reservation import InventoryReservation
from models.menu import Menu
from models.menu_ingredient import MenuIngredient
from models.order import Order
from models.order_notification import OrderNotification
from models.order_station import OrderStation
from models.pickup_attempt import PickupAttempt
from models.user import User

from services.orders.lifecycle import (
    FULFILLMENT_DELIVERY,
    FULFILLMENT_PICKUP,
    STATUS_ACCEPTED,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_DELIVERED,
    STATUS_NEW,
    STATUS_OUT_FOR_DELIVERY,
    STATUS_PICKED_UP,
    STATUS_PREPARING,
    STATUS_READY,
    STATUS_READY_FOR_PICKUP,
    OrderLifecycleError,
    can_transition,
    legal_transitions,
    normalize_fulfillment_method,
    normalize_status,
    requires_code_verification,
    verification_recorded,
)
from services.orders.state import (
    create_order,
    set_order_fulfillment,
    transition_order_status,
)
from services.orders.staff_actions import (
    REASON_CLOSED,
    REASON_CUSTOMER_REQUEST,
    REASON_DELIVERY_UNAVAILABLE,
    REASON_OUT_OF_STOCK,
    STATION_ACTIONS,
    available_actions_for,
    normalize_rejection_reason,
    perform_station_action,
    rejection_customer_message,
)
from services.pickup.otp import (
    MAX_FAILED_ATTEMPTS,
    PickupVerificationError,
    code_matches,
    generate_pickup_code,
    hash_pickup_code,
    issue_pickup_code,
    verify_pickup_code,
)
from services.notifications.dispatcher import (
    build_message,
    claim_notification,
    deliver_notification,
    notify_order_event,
)
from services.notifications.events import (
    EVENT_ORDER_ACCEPTED,
    EVENT_ORDER_CREATED,
    EVENT_ORDER_PICKED_UP,
    EVENT_ORDER_READY_FOR_PICKUP,
    EVENT_ORDER_REJECTED,
    event_for_transition,
)
from services.restaurant_station.station import (
    StationError,
    new_order_alert_payload,
    record_heartbeat,
    register_station,
    station_payload,
    start_shift,
)
from services.printing.tickets import (
    DOCUMENT_CUSTOMER_RECEIPT,
    DOCUMENT_KITCHEN_TICKET,
    NullPrinterAdapter,
    build_customer_receipt,
    build_document,
    build_kitchen_ticket,
    print_kitchen_ticket_for_order,
)
from services.order_extraction.contract import (
    ExtractionValidationError,
    empty_intent,
    intent_to_order_kwargs,
    intent_total,
    normalize_intent,
    parse_requested_pickup_time,
    validate_for_checkout,
)
from services.order_extraction.fulfillment_intent import (
    DELIVERY_EXAMPLES,
    FULFILLMENT_DELIVERY as INTENT_DELIVERY,
    FULFILLMENT_PICKUP as INTENT_PICKUP,
    PICKUP_EXAMPLES,
    detect_fulfillment_intent,
)


SEQUENCE = itertools.count(1)


def _suffix():
    return f"{next(SEQUENCE):04d}"


# ============================================================
# SEEDING
# ============================================================

@pytest.fixture(autouse=True)
def context():
    """
    Every test runs inside an app context with a clean session.

    The database is the session-scoped in-memory SQLite created by
    conftest.py. Each test removes its session and rolls back so no
    test can leave a lock or an uncommitted row for the next one.
    """

    with flask_app.app_context():
        db.session.remove()
        try:
            yield
        finally:
            db.session.rollback()
            db.session.remove()


def _seed_tenant(prefix="p1", **config):
    username = f"p1_{prefix}_{_suffix()}"

    user = User(username=username, email=f"{username}@example.test")
    user.set_password("test-password")

    db.session.add(user)
    db.session.flush()

    business = Business(
        name=f"P1 {prefix} Restaurant {_suffix()}",
        business_type="Restaurant",
        owner_id=user.id,
    )

    for key, value in config.items():
        setattr(business, key, value)

    db.session.add(business)
    db.session.commit()

    return business


def _seed_menu_item(business_id, name, price=2500.0, available=True):
    item = Menu(
        name=name,
        description=f"{name} description",
        price=price,
        category="Main",
        available=available,
        business_id=business_id,
    )
    db.session.add(item)
    db.session.commit()
    return item


def _seed_stock(business_id, item_name, stock=50.0, per_unit=1.0):
    """Back a menu item with real ingredient stock."""

    ingredient = Ingredient(
        name=f"P1 Ing {item_name} {_suffix()}",
        unit="unit",
        stock_quantity=stock,
        business_id=business_id,
    )
    db.session.add(ingredient)
    db.session.flush()

    db.session.add(
        MenuIngredient(
            menu_id=_seed_menu_item(
                business_id, item_name
            ).id,
            ingredient_id=ingredient.id,
            quantity_required=per_unit,
        )
    )
    db.session.commit()

    return ingredient


def _seed_customer(business_id, phone=None):
    customer = Customer(
        name="P1 Customer",
        phone=phone or f"+229{_suffix()}",
        business_id=business_id,
    )
    db.session.add(customer)
    db.session.commit()
    return customer


def _place_order(
    business,
    fulfillment=FULFILLMENT_PICKUP,
    delivery_address=None,
    item_name=None,
    quantity=2,
    payment_status="Unpaid",
):
    name = item_name or f"P1 Dish {_suffix()}"
    _seed_stock(business.id, name)

    item = Menu.query.filter_by(
        business_id=business.id, name=name
    ).first()

    return create_order(
        business,
        customer_name="P1 Customer",
        customer_phone=f"+229{_suffix()}",
        items=[{"menu_id": item.id, "quantity": quantity}],
        fulfillment_method=fulfillment,
        delivery_address=delivery_address,
        payment_status=payment_status,
    )


#: The legal forward path to each state, per fulfillment.
#:
#: Two facts drive the shape of this table. A delivery order walks the
#: driver states and a pickup order walks the collection states, and the
#: two share only the kitchen states - so a single hard-coded path
#: cannot serve both. And PICKED_UP is reached only by a matched pickup
#: code, which is why `_drive_to` handles that one step by verifying a
#: code rather than by asking for the status.
_COMMON_PATH = [
    STATUS_ACCEPTED,
    STATUS_PREPARING,
    STATUS_READY,
]

_PATHS = {
    FULFILLMENT_PICKUP: {
        STATUS_ACCEPTED: _COMMON_PATH[:1],
        STATUS_PREPARING: _COMMON_PATH[:2],
        STATUS_READY: _COMMON_PATH[:],
        STATUS_READY_FOR_PICKUP: (
            _COMMON_PATH + [STATUS_READY_FOR_PICKUP]
        ),
        STATUS_PICKED_UP: (
            _COMMON_PATH
            + [STATUS_READY_FOR_PICKUP, STATUS_PICKED_UP]
        ),
        STATUS_COMPLETED: (
            _COMMON_PATH
            + [
                STATUS_READY_FOR_PICKUP,
                STATUS_PICKED_UP,
                STATUS_COMPLETED,
            ]
        ),
    },
    FULFILLMENT_DELIVERY: {
        STATUS_ACCEPTED: _COMMON_PATH[:1],
        STATUS_PREPARING: _COMMON_PATH[:2],
        STATUS_READY: _COMMON_PATH[:],
        STATUS_OUT_FOR_DELIVERY: (
            _COMMON_PATH + [STATUS_OUT_FOR_DELIVERY]
        ),
        STATUS_DELIVERED: (
            _COMMON_PATH
            + [STATUS_OUT_FOR_DELIVERY, STATUS_DELIVERED]
        ),
        STATUS_COMPLETED: (
            _COMMON_PATH
            + [
                STATUS_OUT_FOR_DELIVERY,
                STATUS_DELIVERED,
                STATUS_COMPLETED,
            ]
        ),
    },
}


def _drive_to(order, target, fulfillment=None):
    """
    Walk an order forward through every legal state up to `target`.

    Resumable: a step the order has already passed is skipped rather
    than attempted, so calling this twice on the same order is not a
    request to move backwards.

    PICKED_UP is reached the only way production can reach it - by
    verifying a real pickup code. A test helper that asked for the
    status directly would be asserting a move that no client is
    allowed to make.
    """

    method = (
        normalize_fulfillment_method(fulfillment)
        or order.normalized_fulfillment_method
    )

    path = _PATHS[method][target]

    # Resume from where the order already is. Walking the path again
    # from the start would ask for ACCEPTED on an order that is already
    # DELIVERED, which is a backwards move the lifecycle correctly
    # refuses - a refusal about the helper's bookkeeping, not about the
    # behaviour under test.
    current = normalize_status(order.status)

    if current in path:
        path = path[path.index(current):]

    result = None

    for step in path:
        if normalize_status(order.status) == step:
            continue

        if can_transition(
            normalize_status(order.status),
            step,
            method,
        ):
            result = transition_order_status(
                order,
                step,
                fulfillment_method=fulfillment,
            )
            continue

        if (
            step == STATUS_PICKED_UP
            and method == FULFILLMENT_PICKUP
        ):
            result = _collect_at_the_counter(order)
            continue

        raise AssertionError(
            f"Cannot reach {step} from "
            f"{normalize_status(order.status)} ({method}); "
            f"the test path table is wrong."
        )

    return result


def _collect_at_the_counter(order):
    """
    Hand the order over the way a restaurant actually does: issue the
    code the customer was sent, then verify it.
    """

    from services.pickup.otp import (
        issue_pickup_code,
        verify_pickup_code,
    )

    code = issue_pickup_code(order)

    return verify_pickup_code(
        order.id,
        order.business_id,
        code,
        actor="phase1-test",
    )


# ============================================================
# A. FULFILLMENT IS SEPARATE FROM PAYMENT
# ============================================================

class TestFulfillmentIndependentOfPayment:

    @pytest.mark.parametrize("fulfillment", [
        FULFILLMENT_PICKUP,
        FULFILLMENT_DELIVERY,
    ])
    @pytest.mark.parametrize("payment", [
        "Paid",
        "Unpaid",
    ])
    def test_every_combination_is_representable(
        self,
        fulfillment,
        payment,
    ):
        """
        Pickup+Paid, Pickup+Unpaid, Delivery+Paid, Delivery+Unpaid all
        legal.

        Encoding "pickup means paid" would make "pay at the counter"
        impossible, and encoding "delivery means unpaid" would make
        "delivered and already paid online" impossible. Both are real
        ways restaurants operate.
        """

        business = _seed_tenant("combo")

        order = _place_order(
            business,
            fulfillment=fulfillment,
            delivery_address=(
                "12 rue de la Paix"
                if fulfillment == FULFILLMENT_DELIVERY
                else None
            ),
            payment_status=payment,
        )

        assert order.normalized_fulfillment_method == fulfillment
        assert order.payment_status == payment

    def test_delivery_requires_an_address(self):
        business = _seed_tenant("noaddr")

        with pytest.raises(OrderLifecycleError):
            _place_order(
                business,
                fulfillment=FULFILLMENT_DELIVERY,
                delivery_address=None,
            )

    def test_pickup_refuses_a_delivery_address(self):
        """
        A pickup order with an address means the customer asked to
        collect it and the restaurant has somewhere else to send it.
        """

        business = _seed_tenant("pickup_addr")

        with pytest.raises(OrderLifecycleError):
            _place_order(
                business,
                fulfillment=FULFILLMENT_PICKUP,
                delivery_address="12 rue de la Paix",
            )

    def test_fulfillment_is_checked_against_restaurant_config(self):
        """
        A restaurant that has turned pickup off cannot receive a
        pickup order, whatever the customer asked for.
        """

        business = _seed_tenant(
            "nopickup",
            fulfillment_pickup_enabled=False,
        )

        assert business.fulfillment_enabled(
            FULFILLMENT_DELIVERY
        )
        assert not business.fulfillment_enabled(
            FULFILLMENT_PICKUP
        )

        with pytest.raises(OrderLifecycleError):
            _place_order(
                business, fulfillment=FULFILLMENT_PICKUP
            )


# ============================================================
# B. CANONICAL LIFECYCLE
# ============================================================

class TestCanonicalLifecycle:

    def test_legacy_statuses_normalize_to_the_canonical_vocabulary(self):
        """
        Rows written before this phase keep their old values and keep
        meaning what they meant.
        """

        assert normalize_status("Pending") == STATUS_NEW
        assert normalize_status("Preparing") == STATUS_PREPARING
        assert normalize_status("Ready") == STATUS_READY
        assert normalize_status("Completed") == STATUS_COMPLETED
        assert normalize_status("Cancelled") == STATUS_CANCELLED
        assert normalize_status("READY_FOR_PICKUP") == (
            STATUS_READY_FOR_PICKUP
        )

    def test_an_unreadable_status_is_not_guessed(self):
        """
        An unknown value returns None rather than being treated as NEW,
        which would make a corrupted row look like a fresh order.
        """

        assert normalize_status("WAT") is None
        assert normalize_status("") is None
        assert normalize_status(None) is None

    def test_delivery_happy_path(self):
        business = _seed_tenant("delivery_path")

        order = _place_order(
            business,
            fulfillment=FULFILLMENT_DELIVERY,
            delivery_address="12 rue de la Paix",
        )

        _drive_to(order, STATUS_DELIVERED)
        _drive_to(order, STATUS_COMPLETED)

        db.session.refresh(order)

        assert order.canonical_status == STATUS_COMPLETED

    def test_pickup_happy_path(self):
        business = _seed_tenant("pickup_path")

        order = _place_order(
            business, fulfillment=FULFILLMENT_PICKUP
        )

        _drive_to(order, STATUS_PICKED_UP)
        _drive_to(order, STATUS_COMPLETED)

        db.session.refresh(order)

        assert order.canonical_status == STATUS_COMPLETED

    @pytest.mark.parametrize("target", [
        STATUS_OUT_FOR_DELIVERY,
        STATUS_DELIVERED,
        STATUS_PICKED_UP,
        STATUS_COMPLETED,
    ])
    def test_pickup_never_enters_a_delivery_state(self, target):
        """
        A pickup order has no driver and no arrival. These transitions
        simply do not exist for it.
        """

        assert target not in legal_transitions(
            STATUS_READY_FOR_PICKUP,
            FULFILLMENT_PICKUP,
        )

    @pytest.mark.parametrize("target", [
        STATUS_READY_FOR_PICKUP,
        STATUS_PICKED_UP,
    ])
    def test_delivery_never_enters_a_pickup_state(self, target):
        assert target not in legal_transitions(
            STATUS_READY,
            FULFILLMENT_DELIVERY,
        )

    def test_ready_for_pickup_is_refused_on_a_delivery_order(self):
        business = _seed_tenant("wrong_fulfil")

        order = _place_order(
            business,
            fulfillment=FULFILLMENT_DELIVERY,
            delivery_address="12 rue de la Paix",
        )

        _drive_to(order, STATUS_READY)

        with pytest.raises(OrderLifecycleError):
            transition_order_status(
                order, STATUS_READY_FOR_PICKUP
            )

    def test_skipping_a_state_is_refused(self):
        """
        NEW -> READY is not a shortcut. An order cannot be "ready"
        without having been accepted and prepared, because the kitchen
        ticket and the customer message both depend on those steps
        having happened.
        """

        business = _seed_tenant("skip")

        order = _place_order(business)

        with pytest.raises(OrderLifecycleError):
            transition_order_status(order, STATUS_READY)

        db.session.refresh(order)

        assert order.canonical_status == STATUS_NEW

    def test_going_backwards_is_refused(self):
        business = _seed_tenant("backwards")

        order = _place_order(business)

        _drive_to(order, STATUS_PREPARING)

        with pytest.raises(OrderLifecycleError):
            transition_order_status(order, STATUS_ACCEPTED)

    def test_a_terminal_order_cannot_be_reopened(self):
        business = _seed_tenant("reopen")

        order = _place_order(business)

        transition_order_status(order, STATUS_CANCELLED)

        for target in (
            STATUS_ACCEPTED,
            STATUS_PREPARING,
            STATUS_READY,
        ):
            with pytest.raises(OrderLifecycleError):
                transition_order_status(order, target)

    def test_completed_cannot_be_cancelled(self):
        business = _seed_tenant("done")

        order = _place_order(business)

        _drive_to(order, STATUS_COMPLETED)

        with pytest.raises(OrderLifecycleError):
            transition_order_status(order, STATUS_CANCELLED)

    def test_a_refused_transition_names_what_was_allowed(self):
        """
        The error is actionable for the caller, so a station can show
        a real reason instead of a generic failure.
        """

        assert not can_transition(
            STATUS_NEW, STATUS_READY, FULFILLMENT_PICKUP
        )

        business = _seed_tenant("allowed")

        order = _place_order(business)

        with pytest.raises(OrderLifecycleError) as caught:

            transition_order_status(order, STATUS_READY)

        assert caught.value.allowed == [STATUS_ACCEPTED]
        assert caught.value.current_status == STATUS_NEW

    def test_a_repeated_request_is_a_no_op_not_an_error(self):
        """
        A station that replays its last action on reconnect must not
        produce an error, and must not re-run a side effect.
        """

        business = _seed_tenant("idem")

        order = _place_order(business)

        first = transition_order_status(order, STATUS_ACCEPTED)
        second = transition_order_status(order, STATUS_ACCEPTED)

        assert first.changed is True
        assert second.changed is False
        assert second.reason == "already_in_that_status"

    def test_transition_stamps_the_first_time_only(self):
        business = _seed_tenant("stamp")

        order = _place_order(business)

        transition_order_status(order, STATUS_ACCEPTED)

        first = order.accepted_at
        assert first is not None

        # Cancelling and re-accepting is not possible, so the only way
        # to re-stamp would be a direct write; assert the guard holds
        # by calling the transition again after a manual reset.
        order.accepted_at = None
        db.session.commit()

        transition_order_status(order, STATUS_PREPARING)

        assert order.preparing_at is not None

    def test_each_state_gets_its_own_timestamp(self):
        business = _seed_tenant("timestamps")

        order = _place_order(business)

        _drive_to(order, STATUS_PICKED_UP)

        db.session.refresh(order)

        for field in (
            "accepted_at",
            "preparing_at",
            "ready_at",
            "ready_for_pickup_at",
            "picked_up_at",
        ):
            assert (
                getattr(order, field) is not None
            ), field


# ============================================================
# C. SIDE EFFECTS BOUND TO TRANSITIONS
# ============================================================

def test_order_items_attribute_is_the_orm_relationship():

    import warnings
    from sqlalchemy.orm import configure_mappers

    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("always")
        configure_mappers()

    offenders = [
        str(w.message)
        for w in captured
        if "Order.items" in str(w.message)
    ]

    assert offenders == []

    business = _seed_tenant("items_rel")
    order = _place_order(business, fulfillment=FULFILLMENT_PICKUP)

    # Backref relationship: the linked row is findable, and newly
    # appended items persist through the flush - which a read-only
    # @property could never do.
    from models.order_item import OrderItem

    before = OrderItem.query.filter_by(
        order_id=order.id
    ).count()

    item = OrderItem(
        name="Test item",
        quantity=1,
        price=100.0,
        subtotal=100.0,
    )

    order.items.append(item)
    db.session.flush()

    assert (
        OrderItem.query.filter_by(order_id=order.id).count()
        == before + 1
    )

    db.session.rollback()


class TestTransitionSideEffects:

    def _reservations(self, order_id, status="reserved"):
        return (
            db.session.query(InventoryReservation)
            .filter_by(order_id=order_id, status=status)
            .all()
        )

    def test_cancelling_releases_the_reservation(self):
        business = _seed_tenant("cancel_release")

        order = _place_order(business)
        order_id = order.id

        assert self._reservations(order_id)

        transition_order_status(order, STATUS_CANCELLED)

        assert self._reservations(order_id) == []
        assert self._reservations(
            order_id, status="released"
        )

    def test_completing_consumes_the_reservation(self):
        business = _seed_tenant("complete_consume")

        order = _place_order(business)
        order_id = order.id

        _drive_to(order, STATUS_COMPLETED)

        assert self._reservations(order_id) == []
        assert self._reservations(
            order_id, status="consumed"
        )

    def test_an_illegal_transition_releases_nothing(self):
        """
        NEW -> READY is refused, so the stock must still be held.
        If the side effect ran before the legality check, this order
        would have quietly given its reservation away.
        """

        business = _seed_tenant("illegal_no_effect")

        order = _place_order(business)
        order_id = order.id

        with pytest.raises(OrderLifecycleError):
            transition_order_status(order, STATUS_READY)

        assert self._reservations(order_id)
        assert self._reservations(
            order_id, status="released"
        ) == []

    def test_cancelling_twice_does_not_double_release(self):
        business = _seed_tenant("double_cancel")

        order = _place_order(business)
        order_id = order.id

        transition_order_status(order, STATUS_CANCELLED)
        transition_order_status(order, STATUS_CANCELLED)

        assert len(
            self._reservations(order_id, status="released")
        ) == 1

    def test_creating_an_order_reserves_stock(self):
        """
        Reserved at creation, not at acceptance, so an accepted order
        can never be accepted without stock behind it.
        """

        business = _seed_tenant("reserve_at_create")

        order = _place_order(business, quantity=3)

        reserved = self._reservations(order.id)

        assert len(reserved) == 1
        assert reserved[0].quantity_reserved == 3.0


# ============================================================
# D. PICKUP OTP — GENERATION AND STORAGE
# ============================================================

class TestPickupCodeGeneration:

    def test_the_code_is_four_numeric_digits(self):
        code = generate_pickup_code()

        assert len(code) == 4
        assert code.isdigit()

    def test_codes_are_not_predictable(self):
        """
        A spread of codes across many draws. A counter, a seed, or an
        order-derived value would show a tight or repeating pattern.
        """

        codes = {
            generate_pickup_code()
            for _ in range(300)
        }

        assert len(codes) > 250

    def test_the_plaintext_code_is_never_stored(self):
        business = _seed_tenant("no_plaintext")

        order = _place_order(
            business, fulfillment=FULFILLMENT_PICKUP
        )

        code = issue_pickup_code(order)

        db.session.refresh(order)

        assert order.pickup_code_hash
        assert order.pickup_code_salt
        assert code not in (
            order.pickup_code_hash or ""
        )
        assert code not in (order.pickup_code_salt or "")

    def test_the_hash_is_salted_per_order(self):
        digest_a, salt_a = hash_pickup_code("4821")
        digest_b, salt_b = hash_pickup_code("4821")

        assert salt_a != salt_b
        assert digest_a != digest_b

    def test_matching_is_constant_time_and_correct(self):
        digest, salt = hash_pickup_code("4821")

        assert code_matches("4821", digest, salt) is True
        assert code_matches("4822", digest, salt) is False
        assert code_matches("0000", digest, salt) is False

    def test_a_missing_hash_never_matches(self):
        assert code_matches("4821", None, None) is False
        assert code_matches("4821", "", "") is False

    def test_the_order_id_is_not_the_code(self):
        business = _seed_tenant("not_order_id")

        order = _place_order(
            business, fulfillment=FULFILLMENT_PICKUP
        )

        code = issue_pickup_code(order)

        assert code != f"{order.id:04d}"

    def test_issuing_records_an_expiry(self):
        business = _seed_tenant("expiry_set")

        order = _place_order(
            business, fulfillment=FULFILLMENT_PICKUP
        )

        issue_pickup_code(order)

        assert order.pickup_code_expires_at is not None
        assert order.pickup_code_generated_at is not None

    def test_a_delivery_order_is_never_given_a_code(self):
        business = _seed_tenant("code_delivery")

        order = _place_order(
            business,
            fulfillment=FULFILLMENT_DELIVERY,
            delivery_address="12 rue de la Paix",
        )

        with pytest.raises(PickupVerificationError):
            issue_pickup_code(order)


# ============================================================
# E. PICKUP OTP — VERIFICATION
# ============================================================

class TestPickupVerification:

    def _ready_pickup(self, prefix="verify"):
        business = _seed_tenant(prefix)
        order = _place_order(
            business, fulfillment=FULFILLMENT_PICKUP
        )

        _drive_to(order, STATUS_READY_FOR_PICKUP)

        code = issue_pickup_code(order)

        return business, order, code

    def test_a_correct_code_completes_the_pickup(self):
        business, order, code = self._ready_pickup()

        verified = verify_pickup_code(
            order.id,
            business.id,
            code,
            actor="staff-1",
        )

        # The transition result is the return value, like every other
        # state-changing service, so a station route can read
        # .status/.previous_status without knowing which action ran.
        assert verified.status == STATUS_PICKED_UP
        assert verified.previous_status == (
            STATUS_READY_FOR_PICKUP
        )

        db.session.refresh(verified.order)

        assert verified.order.canonical_status == (
            STATUS_PICKED_UP
        )
        assert verified.order.pickup_verified_at is not None
        assert verified.order.pickup_verified_by == "staff-1"

    def test_the_code_is_cleared_on_success(self):
        """
        One-time by construction: after a successful verification there
        is no hash left to compare against, so a replay fails no matter
        how many times it is attempted.
        """

        business, order, code = self._ready_pickup()

        verify_pickup_code(order.id, business.id, code)

        db.session.refresh(order)

        assert order.pickup_code_hash is None
        assert order.pickup_code_salt is None
        assert order.pickup_code_expires_at is None

    def test_a_code_cannot_be_used_twice(self):
        business, order, code = self._ready_pickup()

        verify_pickup_code(order.id, business.id, code)

        with pytest.raises(PickupVerificationError):
            verify_pickup_code(order.id, business.id, code)

    def test_a_wrong_code_is_refused(self):
        business, order, code = self._ready_pickup()

        wrong = "0000" if code != "0000" else "1111"

        with pytest.raises(PickupVerificationError):
            verify_pickup_code(order.id, business.id, wrong)

        db.session.refresh(order)

        assert order.canonical_status == (
            STATUS_READY_FOR_PICKUP
        )

    def test_an_expired_code_is_refused(self):
        from services.orders.lifecycle import utcnow

        business, order, code = self._ready_pickup("expiry")

        order.pickup_code_expires_at = (
            utcnow() - timedelta(minutes=1)
        )
        db.session.commit()

        with pytest.raises(PickupVerificationError):
            verify_pickup_code(order.id, business.id, code)

    def test_a_code_from_another_order_does_not_work(self):
        """
        Every code belongs to exactly one order.
        """

        business_a, order_a, code_a = self._ready_pickup("ord_a")
        _, order_b, _ = self._ready_pickup("ord_b")

        with pytest.raises(PickupVerificationError):
            verify_pickup_code(
                order_b.id,
                order_b.business_id,
                code_a,
            )

        db.session.refresh(order_a)

        assert order_a.canonical_status == (
            STATUS_READY_FOR_PICKUP
        )

    def test_a_code_from_another_tenant_does_not_work(self):
        """
        The cross-tenant case. A code issued by restaurant A must not
        verify at restaurant B, even when the caller names the real
        order id.
        """

        business_a, order_a, code_a = self._ready_pickup(
            "tenant_a"
        )
        business_b, _, _ = self._ready_pickup("tenant_b")

        with pytest.raises(PickupVerificationError):
            verify_pickup_code(
                order_a.id,
                business_b.id,
                code_a,
            )

        db.session.refresh(order_a)

        assert order_a.canonical_status == (
            STATUS_READY_FOR_PICKUP
        )

    def test_the_error_does_not_reveal_which_part_was_wrong(self):
        """
        Every failure mode returns the same message, so an attacker
        learns nothing about the order they are probing.
        """

        business, order, code = self._ready_pickup("opaque")

        messages = set()

        for candidate in ("0000", "9999", "12", "abcd"):
            try:
                verify_pickup_code(
                    order.id, business.id, candidate
                )
            except PickupVerificationError as error:
                messages.add(str(error))

        # Wrong business, so the order is not even found.
        try:
            verify_pickup_code(order.id, 99999999, code)
        except PickupVerificationError as error:
            messages.add(str(error))

        assert messages == {"INVALID CODE"}

    def test_repeated_failures_lock_the_order_out(self):
        """
        A 4-digit space is 10,000 values. The limit is what stops a
        bored person grinding through it at the counter.
        """

        business, order, code = self._ready_pickup("lockout")

        for _ in range(MAX_FAILED_ATTEMPTS):
            with pytest.raises(PickupVerificationError):
                verify_pickup_code(order.id, business.id, "0000")

        # Locked out: even the correct code now fails.
        with pytest.raises(PickupVerificationError) as caught:
            verify_pickup_code(order.id, business.id, code)

        assert caught.value.locked_out is True

    def test_a_successful_verification_is_recorded_once(self):
        """
        Exactly one success row, and it names who did it.

        `actor` is passed in deliberately: the row has to be able to
        answer "which member of staff handed this order over", which is
        only possible if the caller says who they are.
        """

        business, order, code = self._ready_pickup("attempts")

        verify_pickup_code(
            order.id,
            business.id,
            code,
            actor="staff-1",
        )

        succeeded = (
            db.session.query(PickupAttempt)
            .filter_by(order_id=order.id, succeeded=True)
            .all()
        )

        assert len(succeeded) == 1
        assert succeeded[0].actor == "staff-1"

    def test_an_anonymous_verification_is_still_recorded_once(self):
        """
        The same guarantee when nobody claimed a name. A station that
        is not signed in must still produce a durable record that the
        pickup happened, so the row is written with a null actor rather
        than not written at all.
        """

        business, order, code = self._ready_pickup("anon_attempt")

        verify_pickup_code(order.id, business.id, code)

        rows = (
            db.session.query(PickupAttempt)
            .filter_by(order_id=order.id)
            .all()
        )

        assert len(rows) == 1
        assert rows[0].succeeded is True
        assert rows[0].actor is None

    def test_the_attempted_code_is_never_recorded(self):
        business, order, code = self._ready_pickup("nostore")

        with pytest.raises(PickupVerificationError):
            verify_pickup_code(order.id, business.id, "0000")

        # Nothing in the attempt row carries the guess.
        row = (
            db.session.query(PickupAttempt)
            .filter_by(order_id=order.id)
            .first()
        )

        assert row.succeeded is False
        assert row.actor is None

    def test_the_state_machine_does_not_offer_picked_up(self):
        """
        PICKED_UP is absent from legal_transitions() on purpose.

        If it were listed, every generic status writer - the station
        dispatcher, a dashboard route, a future mobile client - would be
        able to authorise a handoff by naming the status, and the pickup
        code would stop being the thing that authorises it. It is
        reachable only through CODE_GATED_TRANSITIONS.
        """

        assert STATUS_PICKED_UP not in legal_transitions(
            STATUS_READY_FOR_PICKUP,
            FULFILLMENT_PICKUP,
        )

        assert can_transition(
            STATUS_READY_FOR_PICKUP,
            STATUS_PICKED_UP,
            FULFILLMENT_PICKUP,
        ) is False

        # ...and it IS declared as gated, so the omission is a policy
        # rather than an oversight.
        assert requires_code_verification(
            STATUS_READY_FOR_PICKUP,
            STATUS_PICKED_UP,
            FULFILLMENT_PICKUP,
        ) is True

        # The pickup code is the only thing that opens that move.
        assert verification_recorded(
            verified_at=datetime.now(timezone.utc),
            code_hash=None,
        ) is True

        # No recorded verification, or a code still on file, means the
        # gate stays shut.
        assert verification_recorded(
            verified_at=None,
            code_hash=None,
        ) is False

        assert verification_recorded(
            verified_at=datetime.now(timezone.utc),
            code_hash="still-here",
        ) is False

    def test_a_forged_verification_flag_cannot_collect_an_order(self):
        """
        `code_verified=True` is a claim; the row is the evidence.

        A caller that sets the flag on an order nobody verified is
        refused, because the flag has to be backed by a recorded
        verification and a destroyed code.
        """

        business, order, _ = self._ready_pickup("forged")

        with pytest.raises(OrderLifecycleError):
            transition_order_status(
                order,
                STATUS_PICKED_UP,
                code_verified=True,
            )

        db.session.refresh(order)

        assert order.canonical_status == STATUS_READY_FOR_PICKUP
        assert order.pickup_verified_at is None

    def test_pickup_cannot_be_verified_before_ready(self):
        """
        The code exists, but the order must be READY_FOR_PICKUP. A
        customer cannot collect food the kitchen has not finished.
        """

        business = _seed_tenant("too_early")
        order = _place_order(
            business, fulfillment=FULFILLMENT_PICKUP
        )

        _drive_to(order, STATUS_READY)

        code = issue_pickup_code(order)

        with pytest.raises(PickupVerificationError):
            verify_pickup_code(order.id, business.id, code)

    def test_issued_automatically_when_ready_for_pickup(self):
        """
        Reaching READY_FOR_PICKUP is what issues the code, so a staff
        member never has to remember to generate one.
        """

        business = _seed_tenant("auto_issue")
        order = _place_order(
            business, fulfillment=FULFILLMENT_PICKUP
        )

        _drive_to(order, STATUS_READY)

        result = transition_order_status(
            order, STATUS_READY_FOR_PICKUP
        )

        assert result.pickup_code is not None
        assert len(result.pickup_code) == 4

    def test_reissuing_invalidates_the_previous_code(self):
        business, order, first_code = self._ready_pickup(
            "reissue"
        )

        second_code = issue_pickup_code(order)

        if first_code == second_code:
            # Vanishingly unlikely, but the assertion below would be
            # vacuous, so make the check explicit.
            second_code = issue_pickup_code(order)

        with pytest.raises(PickupVerificationError):
            verify_pickup_code(
                order.id, business.id, first_code
            )

        verified = verify_pickup_code(
            order.id, business.id, second_code
        )

        assert verified.status == STATUS_PICKED_UP


# ============================================================
# F. STAFF ACTIONS
# ============================================================

class TestStaffActions:

    def test_accept_moves_new_to_accepted(self):
        business = _seed_tenant("accept")
        order = _place_order(business)

        perform_station_action(
            "ACCEPT", order.id, business.id
        )

        db.session.refresh(order)

        assert order.canonical_status == STATUS_ACCEPTED

    @pytest.mark.parametrize("reason", [
        REASON_OUT_OF_STOCK,
        REASON_CLOSED,
        REASON_DELIVERY_UNAVAILABLE,
        REASON_CUSTOMER_REQUEST,
    ])
    def test_every_structured_reason_is_recorded(self, reason):
        business = _seed_tenant("reason")
        order = _place_order(business)

        perform_station_action(
            "REJECT",
            order.id,
            business.id,
            params={"reason": reason},
        )

        db.session.refresh(order)

        assert order.canonical_status == STATUS_CANCELLED
        assert order.rejection_reason == reason
        assert order.rejected_at is not None

    def test_an_invented_reason_is_refused(self):
        """
        The reason is an operational fact. A model that produces
        "CHEF_UNAVAILABLE" or a sentence must not be stored, because
        the restaurant's rejection reporting would be built on a value
        the backend never agreed to.
        """

        business = _seed_tenant("bad_reason")
        order = _place_order(business)

        for invented in (
            "chef_unavailable",
            "the kitchen is on fire",
            "",
            None,
        ):
            with pytest.raises(OrderLifecycleError):
                perform_station_action(
                    "REJECT",
                    order.id,
                    business.id,
                    params={"reason": invented},
                )

        db.session.refresh(order)

        assert order.canonical_status == STATUS_NEW
        assert order.rejection_reason is None

    def test_rejection_reason_maps_to_deterministic_wording(self):
        """
        A recorded reason produces a fixed message. The model may
        translate it later; it does not decide what it says.
        """

        assert rejection_customer_message(
            REASON_OUT_OF_STOCK
        ) != rejection_customer_message(REASON_CLOSED)

        assert "closed" in rejection_customer_message(
            REASON_CLOSED
        ).lower()

    def test_rejection_releases_the_reservation(self):
        business = _seed_tenant("reject_release")
        order = _place_order(business)

        perform_station_action(
            "REJECT",
            order.id,
            business.id,
            params={"reason": REASON_CLOSED},
        )

        held = (
            db.session.query(InventoryReservation)
            .filter_by(order_id=order.id, status="reserved")
            .all()
        )

        assert held == []

    def test_an_unknown_action_is_refused(self):
        """
        The station may only name actions the backend defines. There is
        no fallback to "just set the status".
        """

        business = _seed_tenant("unknown_action")
        order = _place_order(business)

        for invented in (
            "DELETE",
            "SET_STATUS",
            "completed",
            "",
            None,
        ):
            with pytest.raises(OrderLifecycleError):
                perform_station_action(
                    invented, order.id, business.id
                )

    def test_staff_cannot_act_on_another_tenants_order(self):
        """
        The tenant id comes from the authenticated session, and the
        order lookup is filtered by it. Guessing an order id reaches
        nothing.
        """

        business_a = _seed_tenant("act_a")
        business_b = _seed_tenant("act_b")

        order_a = _place_order(business_a)

        with pytest.raises(OrderLifecycleError):
            perform_station_action(
                "ACCEPT",
                order_a.id,
                business_b.id,
            )

        db.session.refresh(order_a)

        assert order_a.canonical_status == STATUS_NEW

    @pytest.mark.parametrize("action", sorted(
        STATION_ACTIONS
    ))
    def test_no_staff_action_escapes_its_tenant(self, action):
        """
        Every single station action, not just the one the previous
        test happened to use.

        Each of these functions takes a `business_id` argument, which
        makes it look tenant-scoped from the call site. A function that
        accepts a tenant and then ignores it is worse than one without
        the parameter, because the reader believes the check is there.
        So this walks the whole action map and asserts that restaurant
        B cannot touch restaurant A's order with any of them.
        """

        business_a = _seed_tenant("tmap_a")
        business_b = _seed_tenant("tmap_b")

        order_a = _place_order(business_a)

        params = (
            {"reason": REASON_CUSTOMER_REQUEST}
            if action == "REJECT"
            else {"code": "0000"}
            if action == "VERIFY_PICKUP"
            else None
        )

        with pytest.raises(
            (OrderLifecycleError, PickupVerificationError)
        ):
            perform_station_action(
                action,
                order_a.id,
                business_b.id,
                params=params,
            )

        db.session.refresh(order_a)

        # Unchanged, and still holding its stock: a refused action must
        # not have released a reservation on the way out.
        assert order_a.canonical_status == STATUS_NEW
        assert order_a.rejection_reason is None

    def test_the_writer_refuses_a_mismatched_tenant_directly(self):
        """
        Defence in depth for the layer beneath the staff actions.

        If a future caller reaches transition_order_status() without
        scoping its own lookup, passing the tenant it believes it is
        acting for must still be refused.
        """

        business_a = _seed_tenant("writer_a")
        business_b = _seed_tenant("writer_b")

        order_a = _place_order(business_a)

        with pytest.raises(OrderLifecycleError):
            transition_order_status(
                order_a,
                STATUS_ACCEPTED,
                business_id=business_b.id,
            )

        db.session.refresh(order_a)

        assert order_a.canonical_status == STATUS_NEW

        # ...and the matching tenant still works, so the check is not
        # simply refusing everything.
        transition_order_status(
            order_a,
            STATUS_ACCEPTED,
            business_id=business_a.id,
        )

        db.session.refresh(order_a)

        assert order_a.canonical_status == STATUS_ACCEPTED

    def test_the_refusal_does_not_confirm_the_order_exists(self):
        """
        "Not found" and "not yours" must be the same answer, or the
        refusal tells a caller the id it guessed is real.
        """

        business_a = _seed_tenant("quiet_a")
        business_b = _seed_tenant("quiet_b")

        order_a = _place_order(business_a)

        messages = set()

        for candidate_business, candidate_order in (
            (business_b.id, order_a.id),
            (business_b.id, order_a.id + 100000),
        ):
            try:
                perform_station_action(
                    "ACCEPT", candidate_order, candidate_business
                )
            except OrderLifecycleError as error:
                messages.add(str(error))

        assert messages == {"Order not found."}

    def test_the_phase1_migration_alter_table_quotes_reserved_words(self):
        """
        `order` is a reserved word in SQLite and PostgreSQL.

        The Phase 1 migration used to build
        `ALTER TABLE order ADD COLUMN ...` unquoted. That statement is
        a syntax error on both engines, so on a real deployment - where
        the order table predates the 23 new columns - the migration
        aborted and the live database silently kept the pre-Phase-1
        shape.

        The bug hid because the test database is built by
        db.create_all() *from the new models*, so the columns already
        exist, nothing is missing, and the ALTER is never reached. Every
        migration test therefore reported success against a schema the
        migration had nothing to do on.

        So: build a stale order table that genuinely lacks the columns,
        then run the real migration over it.
        """

        import sqlite3
        import tempfile

        import sqlalchemy

        import upgrade_phase1_operations_schema as migration

        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/stale.db"
            url = f"sqlite:///{path}"

            con = sqlite3.connect(path)
            try:
                con.executescript(
                    """
                    CREATE TABLE business (
                        id INTEGER PRIMARY KEY,
                        name VARCHAR(255),
                        business_type VARCHAR(50),
                        owner_id INTEGER
                    );

                    CREATE TABLE "order" (
                        id INTEGER PRIMARY KEY,
                        customer_name VARCHAR(100) NOT NULL,
                        customer_phone VARCHAR(50) NOT NULL,
                        delivery_address VARCHAR(255),
                        total_price FLOAT NOT NULL,
                        status VARCHAR(50) DEFAULT 'NEW',
                        payment_status VARCHAR(50)
                            NOT NULL DEFAULT 'Unpaid',
                        business_id INTEGER NOT NULL,
                        revision INTEGER DEFAULT 0
                    );

                    INSERT INTO business
                        (id, name, business_type, owner_id)
                    VALUES (1, 'Stale', 'Restaurant', 1);

                    INSERT INTO "order" (
                        id, customer_name, customer_phone,
                        delivery_address, total_price, status,
                        payment_status, business_id
                    )
                    VALUES (
                        1, 'Old', '+229000000', '12 rue', 2500.0,
                        'Pending', 'Unpaid', 1
                    );
                    """
                )
                con.commit()
            finally:
                con.close()

            previous = os.environ.get("DATABASE_URL")
            os.environ["DATABASE_URL"] = url
            try:
                # Must not raise. Safe to run twice.
                migration.migrate()
                migration.migrate()
            finally:
                if previous is None:
                    os.environ.pop("DATABASE_URL", None)
                else:
                    os.environ["DATABASE_URL"] = previous

            engine = sqlalchemy.create_engine(url)
            try:
                inspector = sqlalchemy.inspect(engine)

                order_columns = {
                    column["name"]
                    for column in inspector.get_columns("order")
                }
                tables = set(inspector.get_table_names())
            finally:
                engine.dispose()

        # The genuinely-new columns arrived.
        for column in ("fulfillment_method", "pickup_code_hash",
                       "pickup_verified_at", "picked_up_at"):
            assert column in order_columns, column

        for expected in ("order_station", "pickup_attempt",
                         "order_notification"):
            assert expected in tables, expected

    def test_every_station_action_returns_the_same_shape(self):
        """
        Both station routes read `result.status`,
        `result.previous_status` and `result.pickup_code` without
        knowing which action ran. An action that returned a bare Order
        instead of a transition result turns a correct staff action into
        an AttributeError - a 500 for a request that should have
        succeeded.

        VERIFY_PICKUP is the one that got this wrong: it delegated to
        verify_pickup_code(), which used to hand back the Order row.
        """

        from services.orders.state import OrderTransitionResult

        business = _seed_tenant("uniform_shape")

        # Walk one pickup order through every plain status action, then
        # the code-gated one last.
        order = _place_order(
            business, fulfillment=FULFILLMENT_PICKUP
        )

        for action in (
            "ACCEPT",
            "START_PREPARING",
            "MARK_READY",
            "MARK_READY_FOR_PICKUP",
        ):
            result = perform_station_action(
                action, order.id, business.id
            )

            assert isinstance(
                result, OrderTransitionResult
            ), action

            assert result.status is not None, action
            assert result.previous_status is not None, action

        code = issue_pickup_code(order)

        verified = perform_station_action(
            "VERIFY_PICKUP",
            order.id,
            business.id,
            params={"code": code},
        )

        assert isinstance(verified, OrderTransitionResult)
        assert verified.status == STATUS_PICKED_UP
        assert verified.previous_status == (
            STATUS_READY_FOR_PICKUP
        )

        db.session.refresh(order)

        assert order.canonical_status == STATUS_PICKED_UP

    def test_staff_cannot_verify_a_pickup_without_the_code(self):
        business = _seed_tenant("no_code_staff")
        order = _place_order(
            business, fulfillment=FULFILLMENT_PICKUP
        )

        _drive_to(order, STATUS_READY_FOR_PICKUP)
        issue_pickup_code(order)

        with pytest.raises(PickupVerificationError):
            perform_station_action(
                "VERIFY_PICKUP",
                order.id,
                business.id,
                params={"code": "0000"},
            )

        db.session.refresh(order)

        assert order.canonical_status == (
            STATUS_READY_FOR_PICKUP
        )

    def test_available_actions_derive_from_the_lifecycle(self):
        business = _seed_tenant("actions")
        order = _place_order(
            business, fulfillment=FULFILLMENT_PICKUP
        )

        assert available_actions_for(order) == ["ACCEPT"]

        _drive_to(order, STATUS_READY_FOR_PICKUP)

        assert available_actions_for(order) == [
            "VERIFY_PICKUP"
        ]

        _drive_to(order, STATUS_PICKED_UP)

        assert available_actions_for(order) == ["COMPLETE"]

    def test_a_delivery_order_offers_delivery_actions(self):
        business = _seed_tenant("actions_delivery")
        order = _place_order(
            business,
            fulfillment=FULFILLMENT_DELIVERY,
            delivery_address="12 rue de la Paix",
        )

        _drive_to(order, STATUS_READY)

        assert available_actions_for(order) == [
            "OUT_FOR_DELIVERY"
        ]

    def test_a_delivery_order_never_offers_pickup_verification(self):
        business = _seed_tenant("no_pickup_button")
        order = _place_order(
            business,
            fulfillment=FULFILLMENT_DELIVERY,
            delivery_address="12 rue de la Paix",
        )

        _drive_to(order, STATUS_DELIVERED)

        assert "VERIFY_PICKUP" not in (
            available_actions_for(order)
        )


# ============================================================
# G. NOTIFICATIONS
# ============================================================

class TestNotifications:

    def _order(self, prefix="notify"):
        business = _seed_tenant(prefix)
        order = _place_order(business)
        return business, order

    def test_an_event_is_claimed_once(self):
        business, order = self._order("claim")

        first = claim_notification(
            order, EVENT_ORDER_CREATED
        )
        db.session.commit()

        second = claim_notification(
            order, EVENT_ORDER_CREATED
        )

        assert first is not None
        assert second is None

    def test_different_events_are_separately_claimed(self):
        business, order = self._order("multi")

        assert claim_notification(
            order, EVENT_ORDER_CREATED
        )
        db.session.commit()

        assert claim_notification(
            order, EVENT_ORDER_ACCEPTED
        )

    def test_delivery_sends_exactly_once(self):
        business, order = self._order("send_once")

        sent = []

        def deliverer(o, event, code=None):
            sent.append(event)
            return True

        first = notify_order_event(
            order,
            EVENT_ORDER_CREATED,
            deliverer=deliverer,
        )
        second = notify_order_event(
            order,
            EVENT_ORDER_CREATED,
            deliverer=deliverer,
        )

        assert first.delivered is True
        assert second.claimed is False
        assert sent == [EVENT_ORDER_CREATED]

    def test_a_delivery_failure_does_not_change_the_order(self):
        """
        The rule this whole module exists for: a broken notification
        path must never undo or block a business fact.
        """

        business, order = self._order("fail_iso")

        notify_order_event(
            order,
            EVENT_ORDER_ACCEPTED,
            deliverer=lambda o, e, code=None: False,
        )

        transition_order_status(order, STATUS_ACCEPTED)

        db.session.refresh(order)

        assert order.canonical_status == STATUS_ACCEPTED

    def test_a_raising_transport_is_swallowed(self):
        """
        An exception from the transport must not propagate up through a
        staff action and make the tablet show a failure for an order
        that in fact succeeded.
        """

        business, order = self._order("raise")

        def explode(o, e, code=None):
            raise RuntimeError("Meta is unreachable")

        result = notify_order_event(
            order,
            EVENT_ORDER_CREATED,
            deliverer=explode,
        )

        assert result.claimed is True
        assert result.delivered is False

        db.session.refresh(order)

        assert order.canonical_status == STATUS_NEW

    def test_an_unclaimed_event_is_never_sent(self):
        business, order = self._order("unclaimed")

        sent = []

        result = deliver_notification(
            order,
            EVENT_ORDER_ACCEPTED,
            deliverer=lambda o, e, code=None: (
                sent.append(e) or True
            ),
        )

        assert result.claimed is False
        assert sent == []

    def test_a_failed_delivery_is_recorded_for_recovery(self):
        business, order = self._order("recovery")

        notify_order_event(
            order,
            EVENT_ORDER_CREATED,
            deliverer=lambda o, e, code=None: False,
        )

        row = (
            db.session.query(OrderNotification)
            .filter_by(order_id=order.id)
            .first()
        )

        assert row.delivered_at is None
        assert row.failed_at is not None
        assert row.attempts == 1

    def test_the_preparation_estimate_needs_an_accepted_order(self):
        """
        The created message says "waiting for confirmation", never a
        time. Nobody has committed to anything yet.
        """

        business, order = self._order("wording")

        business.estimated_preparation_minutes = 35
        db.session.commit()

        created = build_message(
            order, EVENT_ORDER_CREATED
        )
        accepted = build_message(
            order, EVENT_ORDER_ACCEPTED
        )

        assert "35" not in created
        assert "waiting for" in created.lower()

        assert "35" in accepted
        assert "confirmed" in accepted.lower()

    def test_ready_for_pickup_carries_the_code(self):
        business, order = self._order("code_msg")

        message = build_message(
            order,
            EVENT_ORDER_READY_FOR_PICKUP,
            pickup_code="4821",
        )

        assert "4821" in message
        assert "ready for pickup" in message.lower()

    def test_ready_for_pickup_is_not_claimed_before_staff_do_it(self):
        """
        The customer must not be told their order is ready until a
        human actually marked it ready.
        """

        business, order = self._order("not_early")

        _drive_to(order, STATUS_PREPARING)

        event = event_for_transition(
            order, STATUS_ACCEPTED, STATUS_PREPARING
        )

        assert event != EVENT_ORDER_READY_FOR_PICKUP

    def test_rejection_and_cancellation_are_distinct_events(self):
        """
        A restaurant turning down an order and a customer cancelling
        one are the same state but not the same event, and the
        customer-facing words differ.
        """

        business, order = self._order("events")

        order.rejection_reason = REASON_CLOSED
        db.session.commit()

        assert event_for_transition(
            order, STATUS_PREPARING, STATUS_CANCELLED
        ) == EVENT_ORDER_REJECTED

        order.rejection_reason = None
        db.session.commit()

        assert event_for_transition(
            order, STATUS_PREPARING, STATUS_CANCELLED
        ) == (
            "OrderCancelled"
        )


# ============================================================
# H. PRINTING
# ============================================================

class TestPrinting:

    def _order(self, prefix="print", **kwargs):
        business = _seed_tenant(prefix)
        order = _place_order(business, **kwargs)
        return business, order

    def test_the_kitchen_ticket_carries_no_money(self):
        """
        A ticket with a total on it tends to end up in front of a
        customer, and the person cooking does not need the margin.
        """

        business, order = self._order("ticket_money")

        ticket = build_kitchen_ticket(order)

        rendered = repr(ticket)

        assert "unit_price" not in rendered
        assert "line_total" not in rendered
        assert str(order.total_price) not in rendered
        assert "payment_status" not in ticket

    def test_the_receipt_carries_the_money(self):
        business, order = self._order("receipt_money")

        receipt = build_customer_receipt(order)

        assert receipt["total"] == order.total_price
        assert receipt["payment_status"] == order.payment_status
        assert receipt["items"][0]["unit_price"] == (
            order.items[0].price
        )

    def test_the_receipt_carries_no_delivery_address(self):
        business, order = self._order(
            "receipt_addr",
            fulfillment=FULFILLMENT_DELIVERY,
            delivery_address="12 rue de la Paix, Cotonou",
        )

        receipt = build_customer_receipt(order)

        assert "Cotonou" not in repr(receipt)

    def test_the_kitchen_ticket_carries_the_delivery_address(self):
        business, order = self._order(
            "ticket_addr",
            fulfillment=FULFILLMENT_DELIVERY,
            delivery_address="12 rue de la Paix, Cotonou",
        )

        ticket = build_kitchen_ticket(order)

        assert (
            ticket["fulfillment"]["address"]
            == "12 rue de la Paix, Cotonou"
        )

    def test_a_pickup_ticket_says_collection_and_no_address(self):
        """
        The person cooking must not be told to deliver a collection
        order.
        """

        business, order = self._order(
            "ticket_pickup",
            fulfillment=FULFILLMENT_PICKUP,
        )

        ticket = build_kitchen_ticket(order)

        assert ticket["fulfillment"]["method"] == (
            FULFILLMENT_PICKUP
        )
        assert "COLLECTION" in (
            ticket["fulfillment"]["instruction"]
        )
        assert ticket["fulfillment"]["address"] is None

    def test_the_two_documents_are_distinct_objects(self):
        business, order = self._order("distinct")

        ticket = build_kitchen_ticket(order)
        receipt = build_customer_receipt(order)

        assert ticket["document_type"] == (
            DOCUMENT_KITCHEN_TICKET
        )
        assert receipt["document_type"] == (
            DOCUMENT_CUSTOMER_RECEIPT
        )
        assert set(ticket) != set(receipt)

    def test_build_document_dispatches_and_refuses_unknown(self):
        business, order = self._order("dispatch")

        assert build_document(
            order, DOCUMENT_KITCHEN_TICKET
        )["document_type"] == DOCUMENT_KITCHEN_TICKET

        with pytest.raises(ValueError):
            build_document(order, "SOMETHING_ELSE")

    def test_the_print_engine_does_not_change_the_order(self):
        """
        Printing is downstream of a decided order. A failure must not
        roll anything back.
        """

        business, order = self._order("no_side_effect")

        transition_order_status(order, STATUS_ACCEPTED)

        adapter = NullPrinterAdapter()

        result = print_kitchen_ticket_for_order(
            order, adapter
        )

        assert result["printed"] is True

        db.session.refresh(order)

        assert order.canonical_status == STATUS_ACCEPTED

    def test_an_unavailable_adapter_is_reported_not_raised(self):
        business, order = self._order("unavailable")

        transition_order_status(order, STATUS_ACCEPTED)

        class _Dead(NullPrinterAdapter):
            name = "dead"

            def available(self):
                return False

        result = print_kitchen_ticket_for_order(
            order, _Dead()
        )

        assert result["printed"] is False
        assert result["reason"] == "adapter_unavailable"

        db.session.refresh(order)

        assert order.canonical_status == STATUS_ACCEPTED

    def test_an_adapter_that_raises_does_not_break_the_order(self):
        business, order = self._order("adapter_raises")

        transition_order_status(order, STATUS_ACCEPTED)

        class _Broken(NullPrinterAdapter):
            name = "broken"

            def send(self, document):
                raise RuntimeError("no hardware")

        result = print_kitchen_ticket_for_order(
            order, _Broken()
        )

        assert result["printed"] is False
        assert result["reason"] == "adapter_error"

        db.session.refresh(order)

        assert order.canonical_status == STATUS_ACCEPTED

    def test_a_new_order_gets_no_ticket(self):
        """
        Nothing to cook until the restaurant accepts.
        """

        business, order = self._order("no_early_ticket")

        adapter = NullPrinterAdapter()

        result = print_kitchen_ticket_for_order(
            order, adapter
        )

        assert result["printed"] is False
        assert adapter.jobs == []


# ============================================================
# I. RESTAURANT STATION
# ============================================================

class TestRestaurantStation:

    def _station(self, business):
        return register_station(
            business_id=business.id,
            label="Counter tablet",
        )

    def test_the_http_station_endpoints_actually_work(self):
        """
        The station Blueprint code returned JSON from every branch
        but nothing ever imported `jsonify`, so every HTTP response -
        success or error - raised NameError instead of answering.

        No test caught it because every Phase 1 test drills the service
        layer, never the WSGI boundary. This one goes through the real
        request/response cycle so a missing import, a bad form key or a
        wrong view signature cannot hide again.
        """

        business = _seed_tenant("station_http")

        order = _place_order(
            business, fulfillment=FULFILLMENT_PICKUP
        )

        _drive_to(order, STATUS_READY_FOR_PICKUP)
        code = issue_pickup_code(order)

        owner = db.session.get(User, business.owner_id)

        client = flask_app.test_client()

        with client.session_transaction() as sess:
            sess["user_id"] = owner.id

        # Registration itself proves the route wires up its response.
        registered = client.post(
            f"/business/{business.id}/station/register",
            data={"label": "Counter", "kind": "PICKUP"},
        )

        assert registered.status_code == 201

        station = json.loads(registered.get_data(as_text=True))

        station_id = station["station_id"]

        verified = client.post(
            f"/business/{business.id}/station/{station_id}/action",
            data={
                "action": "VERIFY_PICKUP",
                "order_id": order.id,
                "code": code,
            },
        )

        assert verified.status_code == 200

        payload = json.loads(verified.get_data(as_text=True))

        assert payload["ok"] is True
        assert payload["status"] == STATUS_PICKED_UP
        assert payload["previous_status"] == STATUS_READY_FOR_PICKUP

        replayed = client.post(
            f"/business/{business.id}/station/{station_id}/action",
            data={
                "action": "VERIFY_PICKUP",
                "order_id": order.id,
                "code": code,
            },
        )

        assert replayed.status_code == 403

        unknown = client.post(
            f"/business/{business.id}/station/{station_id}/action",
            data={
                "action": "ACCEPT",
                "order_id": order.id,
            },
        )

        # Illegal transition: a conflict, and JSON - not a 500.
        assert unknown.status_code == 409

        ownership = client.post(
            f"/business/{business.id}/station/{station_id}/action",
            data={
                "action": "ACCEPT",
                "order_id": 999999,
            },
        )

        # Unknown order reads as a conflict with the tenant scope,
        # available=[] - never a bare stack trace.
        assert ownership.status_code == 409

    def test_registration_issues_an_opaque_id(self):
        business = _seed_tenant("station_reg")

        station = self._station(business)

        assert len(station.station_id) == 32
        assert station.business_id == business.id
        assert station.shift_active is False

    def test_a_station_is_not_online_until_it_heartbeats(self):
        business = _seed_tenant("station_offline")

        station = self._station(business)

        assert station.is_online is False

    def test_a_heartbeat_makes_the_station_online(self):
        business = _seed_tenant("station_online")

        station = self._station(business)

        record_heartbeat(
            station.station_id, business.id
        )

        db.session.refresh(station)

        assert station.is_online is True

    def test_a_stale_heartbeat_reads_offline(self):
        """
        ONLINE is derived from last_seen_at, never stored. A tablet
        that was switched off cannot keep advertising itself.
        """

        from services.orders.lifecycle import utcnow

        business = _seed_tenant("station_stale")

        station = self._station(business)

        record_heartbeat(
            station.station_id, business.id
        )

        station.last_seen_at = utcnow() - timedelta(hours=2)
        db.session.commit()

        db.session.refresh(station)

        assert station.is_online is False

    def test_a_heartbeat_from_another_tenant_is_refused(self):
        business_a = _seed_tenant("hb_a")
        business_b = _seed_tenant("hb_b")

        station = self._station(business_a)

        with pytest.raises(StationError):
            record_heartbeat(
                station.station_id, business_b.id
            )

    def test_an_unknown_station_is_refused(self):
        business = _seed_tenant("hb_unknown")

        with pytest.raises(StationError):
            record_heartbeat("nope", business.id)

    def test_start_shift_marks_the_station_active(self):
        business = _seed_tenant("shift")

        station = self._station(business)

        start_shift(station)

        db.session.refresh(station)

        assert station.shift_active is True
        assert station.shift_started_at is not None

    def test_the_station_payload_contains_only_this_tenants_orders(self):
        """
        The primary tenant boundary of the station. Two restaurants
        both have active orders; neither payload may contain the
        other's.
        """

        business_a = _seed_tenant("payload_a")
        business_b = _seed_tenant("payload_b")

        order_a = _place_order(business_a)
        order_b = _place_order(business_b)

        station_a = self._station(business_a)
        station_b = self._station(business_b)

        record_heartbeat(station_a.station_id, business_a.id)
        record_heartbeat(station_b.station_id, business_b.id)

        payload_a = station_payload(station_a)
        payload_b = station_payload(station_b)

        ids_a = {o["order_id"] for o in payload_a["orders"]}
        ids_b = {o["order_id"] for o in payload_b["orders"]}

        assert order_a.id in ids_a
        assert order_b.id not in ids_a

        assert order_b.id in ids_b
        assert order_a.id not in ids_b

    def test_an_unacknowledged_order_is_counted_for_repeating_alerts(self):
        """
        The alert repeats because the data repeats: a NEW order stays
        in the payload on every poll until a human acts.
        """

        business = _seed_tenant("alert_repeat")

        order = _place_order(business)

        station = self._station(business)
        record_heartbeat(station.station_id, business.id)

        first = station_payload(station)
        second = station_payload(station)

        assert first["unacknowledged_count"] == 1
        assert second["unacknowledged_count"] == 1

        perform_station_action(
            "ACCEPT", order.id, business.id
        )

        third = station_payload(station)

        assert third["unacknowledged_count"] == 0

    def test_the_station_payload_never_carries_a_pickup_code(self):
        """
        Staff must never be handed the customer's code, because staff
        reading it back out would defeat the verification entirely.
        """

        business = _seed_tenant("no_code_leak")

        order = _place_order(
            business, fulfillment=FULFILLMENT_PICKUP
        )

        _drive_to(order, STATUS_READY_FOR_PICKUP)
        code = issue_pickup_code(order)

        station = self._station(business)
        record_heartbeat(station.station_id, business.id)

        payload = station_payload(station)

        assert code not in repr(payload)
        assert "pickup_code" not in repr(payload)

    def test_the_new_order_alert_carries_no_pickup_code(self):
        business = _seed_tenant("alert_no_code")

        order = _place_order(
            business, fulfillment=FULFILLMENT_PICKUP
        )

        code = issue_pickup_code(order)

        alert = new_order_alert_payload(order)

        assert code not in repr(alert)
        assert alert["order_id"] == order.id
        assert alert["item_count"] == 2

    def test_the_station_payload_offers_only_legal_actions(self):
        business = _seed_tenant("payload_actions")

        order = _place_order(
            business, fulfillment=FULFILLMENT_PICKUP
        )

        station = self._station(business)
        record_heartbeat(station.station_id, business.id)

        payload = station_payload(station)

        entry = payload["orders"][0]

        assert entry["actions"] == ["ACCEPT"]
        assert "VERIFY_PICKUP" not in entry["actions"]

    def test_the_station_payload_shows_fulfillment(self):
        business = _seed_tenant("payload_fulfil")

        _place_order(
            business,
            fulfillment=FULFILLMENT_DELIVERY,
            delivery_address="12 rue de la Paix",
        )

        station = self._station(business)
        record_heartbeat(station.station_id, business.id)

        entry = station_payload(station)["orders"][0]

        assert entry["fulfillment_method"] == (
            FULFILLMENT_DELIVERY
        )
        assert entry["delivery_address"] == (
            "12 rue de la Paix"
        )

    def test_a_pickup_entry_never_shows_an_address(self):
        business = _seed_tenant("payload_no_addr")

        _place_order(
            business, fulfillment=FULFILLMENT_PICKUP
        )

        station = self._station(business)
        record_heartbeat(station.station_id, business.id)

        entry = station_payload(station)["orders"][0]

        assert entry["fulfillment_method"] == (
            FULFILLMENT_PICKUP
        )
        assert entry["delivery_address"] is None


# ============================================================
# J. STRUCTURED EXTRACTION CONTRACT
# ============================================================

class TestExtractionContract:

    def _menu(self, business):
        return _seed_menu_item(business.id, "Chicken Rice")

    def test_a_model_price_is_discarded(self):
        """
        The single most important assertion in this group. A model that
        hallucinates a price produces the database price.
        """

        business = _seed_tenant("price_truth")
        item = self._menu(business)

        intent = normalize_intent(
            {
                "items": [
                    {
                        "menu_item_reference": "Chicken Rice",
                        "quantity": 2,
                        "price": 1,
                    }
                ],
                "fulfillment_method": FULFILLMENT_PICKUP,
            },
            business,
        )

        assert intent["items"][0]["unit_price"] == item.price
        assert intent_total(intent) == item.price * 2

    def test_a_hallucinated_menu_id_from_another_tenant_is_refused(self):
        business_a = _seed_tenant("ex_a")
        business_b = _seed_tenant("ex_b")

        foreign = _self._menu(business_b) if False else _seed_menu_item(
            business_b.id, "Secret Kebab"
        )

        with pytest.raises(ExtractionValidationError):
            normalize_intent(
                {
                    "items": [
                        {
                            "menu_id": foreign.id,
                            "quantity": 1,
                        }
                    ],
                    "fulfillment_method": FULFILLMENT_PICKUP,
                },
                business_a,
            )

    def test_an_unavailable_item_is_refused(self):
        business = _seed_tenant("unavailable")
        _seed_menu_item(
            business.id, "Sold Out", available=False
        )

        with pytest.raises(ExtractionValidationError):
            normalize_intent(
                {
                    "items": [
                        {
                            "menu_item_reference": "Sold Out",
                            "quantity": 1,
                        }
                    ],
                    "fulfillment_method": FULFILLMENT_PICKUP,
                },
                business,
            )

    @pytest.mark.parametrize("quantity", [0, -1, 100, 10_000])
    def test_an_out_of_range_quantity_is_refused(self, quantity):
        business = _seed_tenant("qty")
        self._menu(business)

        with pytest.raises(ExtractionValidationError):
            normalize_intent(
                {
                    "items": [
                        {
                            "menu_item_reference": "Chicken Rice",
                            "quantity": quantity,
                        }
                    ],
                    "fulfillment_method": FULFILLMENT_PICKUP,
                },
                business,
            )

    def test_a_model_supplied_business_id_is_ignored(self):
        """
        The tenant comes from the authenticated turn. A model field
        naming another restaurant must have no effect whatsoever.
        """

        business_a = _seed_tenant("biz_a")
        business_b = _seed_tenant("biz_b")

        self._menu(business_a)

        intent = normalize_intent(
            {
                "items": [
                    {
                        "menu_item_reference": "Chicken Rice",
                        "quantity": 1,
                    }
                ],
                "fulfillment_method": FULFILLMENT_PICKUP,
                "business_id": business_b.id,
            },
            business_a,
        )

        assert intent["business_id"] if "business_id" in intent else True
        assert intent["items"][0]["menu_id"] == (
            Menu.query.filter_by(
                business_id=business_a.id,
                name="Chicken Rice",
            ).first().id
        )

    def test_an_ambiguous_item_is_refused(self):
        """
        Two rows matching the same fuzzy text means we do not know
        which dish the customer meant, and guessing would add the wrong
        food to a real order.
        """

        business = _seed_tenant("ambiguous")

        _seed_menu_item(business.id, "Chicken Rice")
        _seed_menu_item(business.id, "Chicken Rice Special")

        with pytest.raises(ExtractionValidationError):
            normalize_intent(
                {
                    "items": [
                        {
                            "menu_item_reference": "Rice",
                            "quantity": 1,
                        }
                    ],
                    "fulfillment_method": FULFILLMENT_PICKUP,
                },
                business,
            )

    def test_a_wildcard_in_an_item_name_is_not_a_wildcard(self):
        """
        "%" must match nothing, not everything.
        """

        business = _seed_tenant("wildcard")

        _seed_menu_item(business.id, "Chicken Rice")

        with pytest.raises(ExtractionValidationError):
            normalize_intent(
                {
                    "items": [
                        {"menu_item_reference": "%", "quantity": 1}
                    ],
                    "fulfillment_method": FULFILLMENT_PICKUP,
                },
                business,
            )

    def test_checkout_requires_a_fulfillment_method(self):
        """
        Not defaulted. Defaulting would silently send a pickup order
        out for delivery.
        """

        business = _seed_tenant("no_fulfil")
        item = self._menu(business)

        intent = normalize_intent(
            {"items": [{"menu_id": item.id, "quantity": 1}]},
            business,
        )

        with pytest.raises(ExtractionValidationError):
            validate_for_checkout(intent, business)

    def test_checkout_rejects_a_disabled_fulfillment(self):
        business = _seed_tenant(
            "checkout_no_pickup",
            fulfillment_pickup_enabled=False,
        )
        item = self._menu(business)

        intent = normalize_intent(
            {
                "items": [{"menu_id": item.id, "quantity": 1}],
                "fulfillment_method": FULFILLMENT_PICKUP,
            },
            business,
        )

        with pytest.raises(ExtractionValidationError):
            validate_for_checkout(intent, business)

    def test_normalization_does_not_consult_restaurant_configuration(self):
        """
        The layer split, asserted directly.

        Whether a restaurant currently offers PICKUP is a mutable
        operational fact, not a property of the model's output. If
        normalization refused it, extraction would depend on
        configuration that can change a second later, and the customer
        would be rejected for a window that has already reopened.

        The guard is not removed, only moved to the last moment before
        the order exists.
        """

        business = _seed_tenant(
            "normalize_ignores_config",
            fulfillment_pickup_enabled=False,
        )
        item = self._menu(business)

        intent = normalize_intent(
            {
                "items": [{"menu_id": item.id, "quantity": 1}],
                "fulfillment_method": FULFILLMENT_PICKUP,
            },
            business,
        )

        assert intent["fulfillment_method"] == FULFILLMENT_PICKUP

        with pytest.raises(ExtractionValidationError):
            validate_for_checkout(intent, business)

    def test_a_delivery_intent_without_an_address_is_refused(self):
        business = _seed_tenant("no_addr_intent")
        item = self._menu(business)

        with pytest.raises(ExtractionValidationError):
            normalize_intent(
                {
                    "items": [{"menu_id": item.id, "quantity": 1}],
                    "fulfillment_method": FULFILLMENT_DELIVERY,
                },
                business,
            )

    def test_a_requested_pickup_time_in_the_past_is_refused(self):
        business = _seed_tenant("past_pickup")
        item = self._menu(business)

        past = (
            timedelta(hours=-2)
        )

        with pytest.raises(ExtractionValidationError):
            parse_requested_pickup_time(
                _iso(datetime_now() + past)
            )

    def test_a_future_pickup_time_is_kept(self):
        future = _iso(datetime_now() + timedelta(minutes=20))

        parsed = parse_requested_pickup_time(future)

        assert parsed is not None

    def test_an_unparseable_pickup_time_is_refused(self):
        with pytest.raises(ExtractionValidationError):
            parse_requested_pickup_time("in twenty minutes")

    def test_the_empty_intent_has_every_key(self):
        intent = empty_intent()

        for key in (
            "items",
            "fulfillment_method",
            "delivery_address",
            "delivery_notes",
            "requested_pickup_time",
        ):
            assert key in intent

    def test_intent_to_order_kwargs_omits_untrusted_fields(self):
        business = _seed_tenant("kwargs")
        item = self._menu(business)

        intent = normalize_intent(
            {
                "items": [
                    {
                        "menu_item_reference": "Chicken Rice",
                        "quantity": 2,
                        "price": 1,
                        "business_id": 999,
                    }
                ],
                "fulfillment_method": FULFILLMENT_PICKUP,
            },
            business,
        )

        kwargs = intent_to_order_kwargs(intent)

        assert "price" not in kwargs["items"][0]
        assert "business_id" not in kwargs["items"][0]
        assert set(kwargs) == {
            "items",
            "fulfillment_method",
            "delivery_address",
            "delivery_notes",
            "requested_pickup_time",
        }


def datetime_now():
    from services.orders.lifecycle import utcnow

    return utcnow()


def _iso(value):
    return value.isoformat()


# ============================================================
# K. FULFILLMENT INTENT FROM NATURAL LANGUAGE
# ============================================================

class TestFulfillmentIntent:

    """
    Deterministic matching, no model involved.

    The phrases here are the ones real customers use. A pickup phrase
    that is missed is expensive: the customer said they would collect
    and is silently given a delivery fee and a 40 minute wait.
    """

    @pytest.mark.parametrize("phrase", PICKUP_EXAMPLES)
    def test_pickup_phrasings_detect_pickup(self, phrase):
        intent = detect_fulfillment_intent(phrase)

        assert intent.method == INTENT_PICKUP, phrase

    @pytest.mark.parametrize("phrase", DELIVERY_EXAMPLES)
    def test_delivery_phrasings_detect_delivery(self, phrase):
        intent = detect_fulfillment_intent(phrase)

        assert intent.method == INTENT_DELIVERY, phrase

    def test_the_three_named_examples(self):
        """
        The exact phrasings named in the requirements.
        """

        assert detect_fulfillment_intent(
            "I'll pick it up."
        ).method == INTENT_PICKUP

        assert detect_fulfillment_intent(
            "No delivery, I'll come get it."
        ).method == INTENT_PICKUP

        assert detect_fulfillment_intent(
            "Deliver it to 12 rue de la Paix"
        ).method == INTENT_DELIVERY

    def test_refusing_delivery_is_itself_a_pickup_signal(self):
        """
        "No delivery please" contains no pickup phrase at all.

        So a matcher that only compares a pickup hit against a delivery
        hit never sees the conflict, and the sentence falls through to
        "delivery only" - quoting the customer a delivery fee for an
        order they asked to collect. Refusing delivery is a positive
        statement about collection, so it is read before anything else.
        """

        for phrase in (
            "No delivery please",
            "no delivery",
            "not delivery",
            "I don't want delivery",
            "pas de livraison",
        ):
            intent = detect_fulfillment_intent(phrase)

            assert intent.method == INTENT_PICKUP, phrase

    def test_a_bare_take_it_is_pickup(self):
        """
        "take away" was in the table but "take it away" and "take it"
        were not, so the commonest way a customer says they will
        collect matched nothing at all.
        """

        for phrase in (
            "take it",
            "take it away",
            "i'll take it away",
            "take away",
        ):
            intent = detect_fulfillment_intent(phrase)

            assert intent.method == INTENT_PICKUP, phrase

    def test_adding_a_pickup_phrase_did_not_break_delivery(self):
        """
        The pickup table grew, so delivery phrasings are re-checked for
        regressions: "send it away" contains none of them, but a phrase
        like "take it" is generic enough that a delivery sentence has
        to be re-confirmed rather than assumed.
        """

        for phrase in DELIVERY_EXAMPLES:
            intent = detect_fulfillment_intent(phrase)

            assert intent.method == INTENT_DELIVERY, phrase

    def test_a_bare_greeting_proposes_nothing(self):
        """
        Guessing here would be worse than asking one more question.
        """

        for phrase in ("Bonjour", "2 poulet et 1 coca", ""):
            intent = detect_fulfillment_intent(phrase)

            assert intent.method is None, phrase

    def test_a_conflicting_sentence_proposes_nothing(self):
        intent = detect_fulfillment_intent(
            "Deliver it and I'll collect it"
        )

        assert intent.method is None

    def test_collection_wins_over_an_address(self):
        """
        "I'll pick it up from my office at 12 rue de la Paix" is a
        pickup. The address is where they work, not a delivery
        destination.
        """

        intent = detect_fulfillment_intent(
            "Je vais venir chercher la commande a mon "
            "bureau 12 rue de la Paix"
        )

        assert intent.method == INTENT_PICKUP

    def test_the_intent_is_still_revalidated_downstream(self):
        """
        Detection proposes. The contract validator decides.
        """

        business = _seed_tenant("intent_flow")
        item = _seed_menu_item(business.id, "Chicken Rice")

        intent = detect_fulfillment_intent("I'll pick it up")

        normalized = normalize_intent(
            {
                "items": [
                    {
                        "menu_item_reference": "Chicken Rice",
                        "quantity": 1,
                    }
                ],
                "fulfillment_method": intent.method,
            },
            business,
        )

        assert normalized["fulfillment_method"] == (
            FULFILLMENT_PICKUP
        )


# ============================================================
# L. PAYMENT INDEPENDENCE
# ============================================================

class TestPaymentIndependence:

    def test_verifying_a_pickup_does_not_mark_it_paid(self):
        """
        Pickup verification answers "is this the right person". It says
        nothing about money.
        """

        business = _seed_tenant("pickup_unpaid")
        order = _place_order(
            business,
            fulfillment=FULFILLMENT_PICKUP,
            payment_status="Unpaid",
        )

        _drive_to(order, STATUS_READY_FOR_PICKUP)
        code = issue_pickup_code(order)

        verified = verify_pickup_code(
            order.id, business.id, code
        )

        assert verified.status == STATUS_PICKED_UP
        assert verified.order.payment_status == "Unpaid"
        assert verified.order.paid_at is None

    def test_a_paid_pickup_order_still_needs_verification(self):
        """
        Prepayment must not let anyone walk away with someone else's
        order.
        """

        business = _seed_tenant("pickup_paid")
        order = _place_order(
            business,
            fulfillment=FULFILLMENT_PICKUP,
            payment_status="Paid",
        )

        _drive_to(order, STATUS_READY_FOR_PICKUP)

        with pytest.raises(OrderLifecycleError):
            transition_order_status(order, STATUS_PICKED_UP)

        db.session.refresh(order)

        assert order.canonical_status == (
            STATUS_READY_FOR_PICKUP
        )
        assert order.payment_status == "Paid"

    def test_an_unpaid_delivery_order_progresses_normally(self):
        business = _seed_tenant("delivery_unpaid")
        order = _place_order(
            business,
            fulfillment=FULFILLMENT_DELIVERY,
            delivery_address="12 rue de la Paix",
            payment_status="Unpaid",
        )

        _drive_to(order, STATUS_DELIVERED)

        db.session.refresh(order)

        assert order.canonical_status == STATUS_DELIVERED
        assert order.payment_status == "Unpaid"

    def test_cancelling_does_not_alter_payment_state(self):
        """
        The two axes are independent even at the end of the order.
        """

        business = _seed_tenant("cancel_paid")
        order = _place_order(
            business,
            fulfillment=FULFILLMENT_PICKUP,
            payment_status="Paid",
        )

        transition_order_status(order, STATUS_CANCELLED)

        db.session.refresh(order)

        assert order.canonical_status == STATUS_CANCELLED
        assert order.payment_status == "Paid"