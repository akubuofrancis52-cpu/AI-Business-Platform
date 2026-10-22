"""
Deterministic restaurant staff actions.

Every function here is something a human with authority at the
restaurant did: accept, reject, start preparing, mark ready, send out
for delivery, confirm delivery, verify a pickup, cancel.

What none of these functions do
-------------------------------
They never trust the caller for identity, tenant, or reason.

  * `business_id` is supplied by the authenticated session, never by
    the request body.
  * The order is loaded with `filter_by(id=..., business_id=...)`, so
    a guessed order id cannot reach another restaurant's order.
  * `rejection_reason` must be one of REJECTION_REASONS. The LLM may
    write a sentence explaining the rejection afterwards, but it
    cannot invent the reason code, and it cannot call these functions.

The rejection reason is the important one. "Sorry, we're closed" and
"Sorry, we are out of stock" are different operational facts. If the
model chooses which one happened, the restaurant loses the ability to
know why it turned down revenue, and the customer receives a confident
explanation of something that never occurred.
"""

import logging

from database.db import db

from services.orders.lifecycle import (
    FULFILLMENT_DELIVERY,
    FULFILLMENT_PICKUP,
    STATUS_ACCEPTED,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_DELIVERED,
    STATUS_OUT_FOR_DELIVERY,
    STATUS_PICKED_UP,
    STATUS_PREPARING,
    STATUS_READY,
    STATUS_READY_FOR_PICKUP,
    normalize_status,
    utcnow,
    OrderLifecycleError,
)
from services.orders.state import (
    lock_order_for_update,
    transition_order_status,
)


logger = logging.getLogger(__name__)


# ============================================================
# REJECTION REASONS
# ============================================================

REASON_OUT_OF_STOCK = "OUT_OF_STOCK"
REASON_CLOSED = "CLOSED"
REASON_DELIVERY_UNAVAILABLE = "DELIVERY_UNAVAILABLE"
REASON_PICKUP_UNAVAILABLE = "PICKUP_UNAVAILABLE"
REASON_CUSTOMER_REQUEST = "CUSTOMER_REQUEST"
REASON_OTHER = "OTHER"

REJECTION_REASONS = frozenset({
    REASON_OUT_OF_STOCK,
    REASON_CLOSED,
    REASON_DELIVERY_UNAVAILABLE,
    REASON_PICKUP_UNAVAILABLE,
    REASON_CUSTOMER_REQUEST,
    REASON_OTHER,
})

REASON_CUSTOMER_MESSAGES = {
    REASON_OUT_OF_STOCK: (
        "Unfortunately one of the items on your order is no "
        "longer available. Please place a new order and we will "
        "be glad to help."
    ),
    REASON_CLOSED: (
        "We have already closed for today and cannot take this "
        "order. Please contact us for tomorrow."
    ),
    REASON_DELIVERY_UNAVAILABLE: (
        "We are not able to deliver right now. You can collect "
        "your order from the restaurant instead."
    ),
    REASON_PICKUP_UNAVAILABLE: (
        "We cannot prepare this order for collection right now."
    ),
    REASON_CUSTOMER_REQUEST: (
        "Your order has been cancelled as requested."
    ),
    REASON_OTHER: (
        "Unfortunately we were not able to confirm this order. "
        "Please contact the restaurant."
    ),
}


def normalize_rejection_reason(value):
    """
    Map a submitted reason to the canonical set, or None.

    Accepts the canonical name only. A near-miss like "out of stock"
    is rejected rather than fuzzy-matched, because a reason code that
    the backend does not recognise cannot be reported on.
    """

    if value is None:
        return None

    text = str(value).strip().upper()

    if text in REJECTION_REASONS:
        return text

    return None


def rejection_customer_message(reason):
    """
    The customer-facing wording for a recorded reason.

    This is a lookup table, not generation. A deterministic reason
    produces deterministic wording, which means the restaurant's
    explanations stay consistent and reviewable. Free-text
    translation of these can be layered on later.
    """

    return REASON_CUSTOMER_MESSAGES.get(
        reason,
        REASON_CUSTOMER_MESSAGES[REASON_OTHER],
    )


# ============================================================
# LOADING
# ============================================================

def load_tenant_order(order_id, business_id):
    """
    Load an order scoped to its tenant.

    Two filters, always. `id` alone would let a staff member of one
    restaurant act on another restaurant's order by changing a number
    in the URL.
    """

    from models.order import Order

    return (
        db.session.query(Order)
        .filter_by(
            id=order_id,
            business_id=business_id,
        )
        .first()
    )


def tenant_order_or_refuse(order_id, business_id):
    """
    The only way a staff action is allowed to obtain its order.

    Every action below funnels through here. That is deliberate: each
    action used to take `business_id` as a parameter and then drop it on
    the floor, so a restaurant B session that guessed a restaurant A
    order id could accept it. Routing them all through one function
    means the tenant filter cannot be forgotten when the next action is
    added.

    Refuses identically for "no such order" and "not your order", so the
    refusal does not confirm that an id is real.
    """

    order = load_tenant_order(order_id, business_id)

    if order is None:
        raise OrderLifecycleError("Order not found.")

    return order


def apply_status_action(
    order_id,
    business_id,
    status,
    actor=None,
):
    """
    Move a tenant's own order to `status`.

    The single implementation behind every plain status action, so the
    tenant scope and the "everything goes through the lifecycle service"
    rule are enforced in one place rather than once per button.
    """

    order = tenant_order_or_refuse(order_id, business_id)

    return transition_order_status(
        order,
        status,
        actor=actor or "restaurant-staff",
        business_id=business_id,
    )


# ============================================================
# ACTIONS
# ============================================================

def accept_order(order_id, business_id, actor=None):
    """
    ACCEPTED.

    The point at which the restaurant takes responsibility for the
    order. Only after this may the customer be told a preparation
    time, because only now is there a commitment behind it.
    """

    return apply_status_action(
        order_id,
        business_id,
        STATUS_ACCEPTED,
        actor=actor,
    )


def reject_order(
    order_id,
    business_id,
    reason,
    note=None,
    actor=None,
):
    """
    CANCELLED with a recorded reason.

    The reason is stored BEFORE the transition and committed by it,
    so an order can never end up cancelled with no reason recorded.

    A customer-request cancellation and a restaurant cancellation are
    the same state but not the same event: only the second carries a
    rejection reason the restaurant chose.
    """

    normalized = normalize_rejection_reason(reason)

    if normalized is None:
        raise OrderLifecycleError(
            f"Unknown rejection reason: {reason!r}. Expected one "
            f"of {sorted(REJECTION_REASONS)}."
        )

    order = tenant_order_or_refuse(order_id, business_id)

    locked = lock_order_for_update(order_id)

    # The tenant check has to be repeated against the LOCKED row, not
    # only against the earlier read: the row could have been reassigned
    # in between, and a rejection is irreversible.
    if locked is None or locked.business_id != business_id:
        raise OrderLifecycleError("Order not found.")

    locked.rejection_reason = normalized
    locked.rejection_note = (note or None)
    locked.rejected_at = utcnow()

    # Rejection is always a cancellation, so it also releases the
    # stock the order was holding.
    return transition_order_status(
        locked,
        STATUS_CANCELLED,
        actor=actor or "restaurant-staff",
        business_id=business_id,
    )


def start_preparing(order_id, business_id, actor=None):
    return apply_status_action(
        order_id,
        business_id,
        STATUS_PREPARING,
        actor=actor,
    )


def mark_ready(order_id, business_id, actor=None):
    """
    READY.

    "Ready" and "ready for pickup" are different operational facts and
    are separate states. READY means the food is done; READY_FOR_PICKUP
    additionally means it is on the counter with a code issued.
    """

    return apply_status_action(
        order_id,
        business_id,
        STATUS_READY,
        actor=actor,
    )


def mark_ready_for_pickup(order_id, business_id, actor=None):
    """
    READY_FOR_PICKUP.

    Legal only for a pickup order; the lifecycle table enforces it. The
    returned result carries the plaintext pickup code so the caller can
    deliver it once.
    """

    return apply_status_action(
        order_id,
        business_id,
        STATUS_READY_FOR_PICKUP,
        actor=actor,
    )


def mark_out_for_delivery(order_id, business_id, actor=None):
    return apply_status_action(
        order_id,
        business_id,
        STATUS_OUT_FOR_DELIVERY,
        actor=actor,
    )


def mark_delivered(order_id, business_id, actor=None):
    return apply_status_action(
        order_id,
        business_id,
        STATUS_DELIVERED,
        actor=actor,
    )


def complete_order(order_id, business_id, actor=None):
    return apply_status_action(
        order_id,
        business_id,
        STATUS_COMPLETED,
        actor=actor,
    )


def verify_pickup(
    order_id,
    business_id,
    code,
    station_id=None,
    actor=None,
):
    """
    READY_FOR_PICKUP -> PICKED_UP, gated on the code.

    This wrapper exists so staff-facing callers have one obvious entry
    point. The check is in services.pickup.otp; nothing here can
    bypass it, because PICKED_UP is only reachable through
    verify_pickup_code().
    """

    from services.pickup.otp import verify_pickup_code

    return verify_pickup_code(
        order_id,
        business_id,
        code,
        station_id=station_id,
        actor=actor,
    )


# ============================================================
# STATION ACTION MAP
# ============================================================

#: Which lifecycle action each station button performs.
#:
#: The station sends an ACTION name, never a status string. That
#: matters: a station that could post `status=READY_FOR_PICKUP`
#: directly would bypass the fulfillment check and could move a
#: delivery order into a pickup state.
STATION_ACTIONS = {
    "ACCEPT": accept_order,
    "REJECT": reject_order,
    "START_PREPARING": start_preparing,
    "MARK_READY": mark_ready,
    "MARK_READY_FOR_PICKUP": mark_ready_for_pickup,
    "OUT_FOR_DELIVERY": mark_out_for_delivery,
    "DELIVERED": mark_delivered,
    "COMPLETE": complete_order,
    "VERIFY_PICKUP": verify_pickup,
}


def perform_station_action(
    action,
    order_id,
    business_id,
    params=None,
    station_id=None,
    actor=None,
):
    """
    Dispatch one named station action.

    The action name is resolved through STATION_ACTIONS. An unknown
    name is an error, not a fallback to "try to set the status", so a
    station cannot invent a move the backend has not defined.
    """

    handler = STATION_ACTIONS.get(str(action or "").strip().upper())

    if handler is None:
        raise OrderLifecycleError(
            f"Unknown order action: {action!r}. Expected one of "
            f"{sorted(STATION_ACTIONS)}."
        )

    params = params or {}

    if handler is reject_order:
        return handler(
            order_id,
            business_id,
            reason=params.get("reason"),
            note=params.get("note"),
            actor=actor,
        )

    if handler is verify_pickup:
        return handler(
            order_id,
            business_id,
            params.get("code"),
            station_id=station_id,
            actor=actor,
        )

    return handler(
        order_id,
        business_id,
        actor=actor,
    )


def available_actions_for(order):
    """
    Which buttons the station should show for this order.

    Derived from the lifecycle, never hand-maintained. A button for an
    illegal move would produce an error at the worst moment: a
    customer standing at the counter.
    """

    from services.orders.lifecycle import legal_transitions

    status = normalize_status(order.status)

    if status is None:
        return []

    fulfillment = order.normalized_fulfillment_method

    allowed = legal_transitions(status, fulfillment)

    actions = []

    for target in sorted(allowed):
        if target == STATUS_ACCEPTED:
            actions.append("ACCEPT")
        elif target == STATUS_PREPARING:
            actions.append("START_PREPARING")
        elif target == STATUS_READY:
            actions.append("MARK_READY")
        elif target == STATUS_READY_FOR_PICKUP:
            actions.append("MARK_READY_FOR_PICKUP")
        elif target == STATUS_OUT_FOR_DELIVERY:
            actions.append("OUT_FOR_DELIVERY")
        elif target == STATUS_DELIVERED:
            actions.append("DELIVERED")
        elif target == STATUS_COMPLETED:
            actions.append("COMPLETE")

    if status == STATUS_READY_FOR_PICKUP:
        actions.append("VERIFY_PICKUP")

    return actions
