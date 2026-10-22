"""
The canonical order lifecycle.

This module is the ONLY place in the application that decides whether
an order may move from one status to another. Nothing else - not the
AI agent, not a dashboard route, not a webhook, not a future mobile
app - may write `Order.status` on its own and consider the move done.

Why this exists
---------------
Before this module, `Order.status` was a free-form string written
from six different places in app.py plus the order executor. Each of
those places had its own idea of what was legal, so the same move
could succeed on one screen and fail on another, and there was no way
to ask "may this order go to READY right now?" without running a UI
route.

The states are stored as strings because that is the existing schema
convention (`Order.status`, `PendingOrder.status`,
`InventoryReservation.status` are all `String`). A database enum would
require a migration that rewrites existing production rows, so the
canonical vocabulary is enforced in Python and mirrored by a CHECK
constraint in the migration.

Fulfillment is separate from payment, and separate from both is the
status machine. A pickup order is not "unpaid" and a delivery order
is not "paid"; the two axes are independent and are validated
independently.
"""

from datetime import datetime, timezone


# ============================================================
# STATES
# ============================================================

STATUS_NEW = "NEW"
STATUS_ACCEPTED = "ACCEPTED"
STATUS_PREPARING = "PREPARING"
STATUS_READY = "READY"
STATUS_OUT_FOR_DELIVERY = "OUT_FOR_DELIVERY"
STATUS_DELIVERED = "DELIVERED"
STATUS_READY_FOR_PICKUP = "READY_FOR_PICKUP"
STATUS_PICKED_UP = "PICKED_UP"
STATUS_COMPLETED = "COMPLETED"
STATUS_CANCELLED = "CANCELLED"

ALL_STATUSES = frozenset({
    STATUS_NEW,
    STATUS_ACCEPTED,
    STATUS_PREPARING,
    STATUS_READY,
    STATUS_OUT_FOR_DELIVERY,
    STATUS_DELIVERED,
    STATUS_READY_FOR_PICKUP,
    STATUS_PICKED_UP,
    STATUS_COMPLETED,
    STATUS_CANCELLED,
})

#: States from which nothing further may happen.
TERMINAL_STATUSES = frozenset({
    STATUS_COMPLETED,
    STATUS_CANCELLED,
})

#: States where the order is still live kitchen work.
ACTIVE_STATUSES = frozenset(
    ALL_STATUSES - TERMINAL_STATUSES
)


# ============================================================
# FULFILLMENT
# ============================================================

FULFILLMENT_DELIVERY = "DELIVERY"
FULFILLMENT_PICKUP = "PICKUP"

ALL_FULFILLMENT_METHODS = frozenset({
    FULFILLMENT_DELIVERY,
    FULFILLMENT_PICKUP,
})


# ============================================================
# LEGACY STATUS ALIASES
# ============================================================

#: Pre-Phase-1 orders were written with these strings. They are read
#: and mapped so historical rows keep meaning what they meant, and so
#: an operator looking at an old order still sees a legal state.
LEGACY_STATUS_ALIASES = {
    "pending": STATUS_NEW,
    "new": STATUS_NEW,
    "accepted": STATUS_ACCEPTED,
    "confirmed": STATUS_ACCEPTED,
    "preparing": STATUS_PREPARING,
    "in_progress": STATUS_PREPARING,
    "ready": STATUS_READY,
    "out_for_delivery": STATUS_OUT_FOR_DELIVERY,
    "on_the_way": STATUS_OUT_FOR_DELIVERY,
    "delivered": STATUS_DELIVERED,
    "ready_for_pickup": STATUS_READY_FOR_PICKUP,
    "picked_up": STATUS_PICKED_UP,
    "completed": STATUS_COMPLETED,
    "cancelled": STATUS_CANCELLED,
    "canceled": STATUS_CANCELLED,
}


def normalize_status(value):
    """
    Map any stored/legacy status string to the canonical vocabulary.

    Returns None when the value cannot be understood, so a caller can
    refuse rather than guess. An unknown status is never silently
    treated as NEW: that would make a corrupted row look like a fresh
    order.
    """

    if value is None:
        return None

    text = str(value).strip()

    if not text:
        return None

    upper = text.upper()

    if upper in ALL_STATUSES:
        return upper

    return LEGACY_STATUS_ALIASES.get(text.lower())


def normalize_fulfillment_method(value):
    """
    Map a fulfillment value to the canonical vocabulary, or None.
    """

    if value is None:
        return None

    text = str(value).strip().upper()

    if text in ALL_FULFILLMENT_METHODS:
        return text

    return None


def default_fulfillment_method(delivery_address=None):
    """
    The fulfillment a legacy row implies.

    An existing order with a delivery address was, by definition of the
    old schema, a delivery. An existing order with no address was
    almost certainly a walk-in the owner recorded by hand. This only
    applies to rows that predate the column; it is never used to guess
    what a new customer order is.
    """

    if delivery_address and str(delivery_address).strip():
        return FULFILLMENT_DELIVERY

    return FULFILLMENT_PICKUP


# ============================================================
# TRANSITIONS
# ============================================================

#: Status transitions that are legal regardless of fulfillment.
#
#: CANCELLATION is deliberately not in here. Whether an order may be
#: cancelled depends on inventory state, which is checked by the
#: service layer, so it is expressed as a separate predicate.
_COMMON_TRANSITIONS = {
    STATUS_NEW: frozenset({STATUS_ACCEPTED}),
    STATUS_ACCEPTED: frozenset({STATUS_PREPARING}),
    STATUS_PREPARING: frozenset({STATUS_READY}),
    STATUS_COMPLETED: frozenset(),
    STATUS_CANCELLED: frozenset(),
}

#: Delivery adds the hand-off to a driver and the arrival.
_DELIVERY_TRANSITIONS = {
    STATUS_READY: frozenset({STATUS_OUT_FOR_DELIVERY}),
    STATUS_OUT_FOR_DELIVERY: frozenset({STATUS_DELIVERED}),
    STATUS_DELIVERED: frozenset({STATUS_COMPLETED}),
}

#: Pickup replaces the driver states with a code verification. A
#: pickup order can never be OUT_FOR_DELIVERY or DELIVERED.
#:
#: NOTE that READY_FOR_PICKUP -> PICKED_UP is NOT here. It is in
#: CODE_GATED_TRANSITIONS below. See the comment on that table before
#: "fixing" its absence from this one.
_PICKUP_TRANSITIONS = {
    STATUS_READY: frozenset({STATUS_READY_FOR_PICKUP}),
    STATUS_PICKED_UP: frozenset({STATUS_COMPLETED}),
}

#: Transitions that no caller may perform on its own authority.
#:
#: PICKED_UP means "the right person was handed this order". The only
#: evidence that supports that claim is a pickup code that matched, so
#: the transition is kept OUT of legal_transitions() deliberately: if it
#: were in the adjacency table, then every generic status writer - the
#: station dispatcher, a dashboard route, a future mobile client, an
#: AI tool - could authorise a handoff just by naming the status, and
#: the pickup code would stop being the thing that authorises it.
#:
#: The only door into this table is services/pickup/otp.py, which opens
#: it after a code has matched, and services/orders/state.py, which
#: additionally refuses unless the order already records a completed
#: verification. An order cannot be made PICKED_UP by paying for it,
#: by a staff button, or by replaying a request.
CODE_GATED_TRANSITIONS = {
    FULFILLMENT_PICKUP: {
        STATUS_READY_FOR_PICKUP: frozenset({STATUS_PICKED_UP}),
    },
}

TRANSITIONS_BY_FULFILLMENT = {
    FULFILLMENT_DELIVERY: _DELIVERY_TRANSITIONS,
    FULFILLMENT_PICKUP: _PICKUP_TRANSITIONS,
}


def legal_transitions(
    status,
    fulfillment_method
):
    """
    Every status this order may move to right now.

    CANCELLED is not included. Use `can_cancel()` instead, because
    cancelling has side effects (inventory release) that the pure state
    question does not carry.
    """

    current = normalize_status(status)
    fulfillment = normalize_fulfillment_method(fulfillment_method)

    if current is None or fulfillment is None:
        return frozenset()

    allowed = set(
        _COMMON_TRANSITIONS.get(current, frozenset())
    )

    allowed.update(
        TRANSITIONS_BY_FULFILLMENT
        .get(fulfillment, {})
        .get(current, frozenset())
    )

    return frozenset(allowed)


def can_transition(
    status,
    new_status,
    fulfillment_method
):
    """
    Is this one move legal for this order's current state?
    """

    current = normalize_status(status)
    target = normalize_status(new_status)

    if current is None or target is None:
        return False

    return target in legal_transitions(
        current,
        fulfillment_method,
    )


def is_terminal(status):
    current = normalize_status(status)

    return current in TERMINAL_STATUSES


def is_active(status):
    current = normalize_status(status)

    return current in ACTIVE_STATUSES


def can_cancel(status):
    """
    May this order be cancelled at all?

    Inventory side effects are the caller's responsibility; this is
    only the state question.
    """

    current = normalize_status(status)

    if current is None:
        return False

    return current not in TERMINAL_STATUSES


def requires_pickup_verification(status):
    """
    Does leaving this state require a verified pickup code?

    Only READY_FOR_PICKUP does. This is the single predicate the staff
    route and the service both consult, so an order can never be
    marked PICKED_UP without a code check having succeeded.
    """

    return normalize_status(status) == STATUS_READY_FOR_PICKUP


def requires_code_verification(
    status,
    new_status,
    fulfillment_method
):
    """
    Is this move one that only a matched pickup code may authorise?

    The state question behind CODE_GATED_TRANSITIONS. Kept pure so it
    can be asked without a database, and so the answer cannot drift
    from the table: it reads the same table the transition is missing
    from.
    """

    current = normalize_status(status)
    target = normalize_status(new_status)
    fulfillment = normalize_fulfillment_method(
        fulfillment_method
    )

    if current is None or target is None or fulfillment is None:
        return False

    return target in CODE_GATED_TRANSITIONS.get(
        fulfillment,
        {},
    ).get(current, frozenset())


def verification_recorded(
    verified_at=None,
    code_hash=None,
):
    """
    Does the durable state prove a pickup code was already accepted?

    The half of the gate that cannot be asserted by a caller. Passing
    `code_verified=True` into transition_order_status() is a claim; this
    is the evidence, read back from the order row inside the same
    transaction that is about to move it. Requiring BOTH means the flag
    has to be backed by a row that actually says the code matched and
    has since been destroyed.
    """

    return verified_at is not None and not code_hash


# ============================================================
# VALIDATION ERRORS
# ============================================================

class OrderLifecycleError(Exception):
    """
    A requested order move is not legal.

    Raised, never warned. A caller that ignores this and writes the
    status anyway has reintroduced exactly the defect this module
    exists to remove.
    """

    def __init__(
        self,
        message,
        current_status=None,
        requested_status=None,
        fulfillment_method=None,
        allowed=None,
    ):
        super().__init__(message)

        self.current_status = current_status
        self.requested_status = requested_status
        self.fulfillment_method = fulfillment_method
        self.allowed = (
            sorted(allowed)
            if allowed is not None
            else []
        )


# ============================================================
# FULFILLMENT VALIDATION
# ============================================================

def validate_fulfillment(
    fulfillment_method,
    delivery_address=None,
):
    """
    A fulfillment choice must be legal on its own terms.

    DELIVERY requires an address; PICKUP must not carry one, because a
    pickup order with an address means the customer asked to collect
    it and the restaurant has somewhere else to send it.

    Raises OrderLifecycleError on a contradiction. Returns the
    normalized method.
    """

    method = normalize_fulfillment_method(fulfillment_method)

    if method is None:
        raise OrderLifecycleError(
            "Unknown fulfillment method: "
            f"{fulfillment_method!r}. Expected one of "
            f"{sorted(ALL_FULFILLMENT_METHODS)}."
        )

    has_address = bool(
        delivery_address
        and str(delivery_address).strip()
    )

    if method == FULFILLMENT_DELIVERY and not has_address:
        raise OrderLifecycleError(
            "A delivery order requires a delivery address."
        )

    if method == FULFILLMENT_PICKUP and has_address:
        raise OrderLifecycleError(
            "A pickup order cannot carry a delivery address."
        )

    return method


# ============================================================
# TIMESTAMPS
# ============================================================

def utcnow():
    return datetime.now(timezone.utc)


def status_timestamp_fields():
    """
    Which Order columns record when a status was reached.

    Keyed by the status that stamps them. Absent entries mean that
    status has no timestamp of its own.
    """

    return {
        STATUS_ACCEPTED: "accepted_at",
        STATUS_PREPARING: "preparing_at",
        STATUS_READY: "ready_at",
        STATUS_READY_FOR_PICKUP: "ready_for_pickup_at",
        STATUS_OUT_FOR_DELIVERY: "out_for_delivery_at",
        STATUS_DELIVERED: "delivered_at",
        STATUS_PICKED_UP: "picked_up_at",
        STATUS_COMPLETED: "completed_at",
        STATUS_CANCELLED: "cancelled_at",
    }
