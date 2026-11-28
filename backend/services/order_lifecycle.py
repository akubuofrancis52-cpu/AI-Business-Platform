from datetime import datetime, timezone

from database.db import db
from models.order import Order


# ======================================================================
# BOTIFY AI ORDER LIFECYCLE
# ======================================================================

ORDER_STATUSES = {
    "Pending",
    "Accepted",
    "Preparing",
    "Ready",
    "Out for Delivery",
    "Delivered",
    "Rejected",
    "Cancelled",
    "Completed",  # Legacy terminal status.
}


TERMINAL_STATUSES = {
    "Delivered",
    "Rejected",
    "Cancelled",
    "Completed",
}


ACTIVE_STATUSES = {
    "Pending",
    "Accepted",
    "Preparing",
    "Ready",
    "Out for Delivery",
}


# Normal production transitions.
#
# Completed is deliberately excluded from normal transitions.
# Existing Completed orders remain valid, while new orders use
# Delivered as the terminal operational state.
NORMAL_TRANSITIONS = {
    "Pending": {
        "Accepted",
        "Rejected",
        "Cancelled",
    },
    "Accepted": {
        "Preparing",
        "Cancelled",
    },
    "Preparing": {
        "Ready",
        "Cancelled",
    },
    "Ready": {
        "Out for Delivery",
        "Delivered",
        "Cancelled",
    },
    "Out for Delivery": {
        "Delivered",
    },
    "Delivered": set(),
    "Rejected": set(),
    "Cancelled": set(),
    "Completed": set(),
}


TIMESTAMP_FIELDS = {
    "Accepted": "accepted_at",
    "Preparing": "preparing_at",
    "Ready": "ready_at",
    "Out for Delivery": "out_for_delivery_at",
    "Delivered": "delivered_at",
    "Rejected": "rejected_at",
    "Cancelled": "cancelled_at",
    "Completed": "completed_at",
}


def normalize_fulfillment_type(order):
    """
    Existing production orders have NULL fulfillment_type.

    For backwards compatibility, NULL is treated as delivery.
    New orders should explicitly store delivery or pickup.
    """

    value = (
        getattr(order, "fulfillment_type", None)
        or "delivery"
    )

    value = str(value).strip().lower()

    if value not in {"delivery", "pickup"}:
        raise ValueError(
            "Invalid fulfillment type. "
            "Expected 'delivery' or 'pickup'."
        )

    return value


def allowed_next_statuses(order):
    """
    Return statuses that can legally follow the current status.
    """

    current = order.status or "Pending"

    allowed = set(
        NORMAL_TRANSITIONS.get(
            current,
            set()
        )
    )

    # Ready has fulfillment-specific behavior.
    if current == "Ready":

        fulfillment = normalize_fulfillment_type(order)

        if fulfillment == "pickup":
            allowed.discard("Out for Delivery")
        else:
            allowed.discard("Delivered")

    return allowed


def can_transition(order, new_status):
    """
    Check whether an order can move from its current status
    to new_status.
    """

    new_status = str(new_status or "").strip()

    if new_status not in ORDER_STATUSES:
        return False

    return new_status in allowed_next_statuses(order)


def _consume_inventory(order):
    """
    Consume reserved inventory exactly when the order becomes
    operationally complete.

    Import locally to avoid unnecessary module coupling.
    """

    from services.inventory import consume_inventory_for_order

    consume_inventory_for_order(order.id)


def _release_inventory(order):
    """
    Release reserved inventory when an order is rejected/cancelled.
    """

    from services.inventory import release_inventory_for_order

    release_inventory_for_order(order.id)


def transition_order(
    order,
    new_status,
    *,
    reason=None,
    allow_legacy_completion=False,
    manage_inventory=True,
):
    """
    Apply one validated order-status transition.

    This function DOES NOT commit the database transaction.

    The caller remains responsible for db.session.commit() or
    db.session.rollback().

    Returns:
        dict containing old_status, new_status and changed flag.

    Raises:
        ValueError for invalid transitions.
        RuntimeError for inventory failures.
    """

    new_status = str(new_status or "").strip()

    if new_status not in ORDER_STATUSES:
        raise ValueError(
            f"Invalid order status: {new_status}"
        )

    old_status = order.status or "Pending"

    # Idempotent request: no change required.
    if old_status == new_status:

        return {
            "changed": False,
            "old_status": old_status,
            "new_status": new_status,
        }

    # --------------------------------------------------------------
    # Legacy Completed support.
    # --------------------------------------------------------------
    #
    # Existing production orders may already be Completed.
    # New operational flows must not use Completed.
    #
    # The only code allowed to create a new Completed order should
    # explicitly opt into this compatibility path.
    # --------------------------------------------------------------

    if new_status == "Completed":

        if not allow_legacy_completion:
            raise ValueError(
                "Completed is a legacy terminal status. "
                "New orders must use Delivered."
            )

        if old_status in {
            "Delivered",
            "Rejected",
            "Cancelled",
            "Completed",
        }:
            raise ValueError(
                f"Cannot move {old_status} to Completed."
            )

    elif not can_transition(order, new_status):

        allowed = sorted(
            allowed_next_statuses(order)
        )

        if allowed:
            allowed_text = ", ".join(allowed)
        else:
            allowed_text = "none"

        raise ValueError(
            f"Invalid order transition: "
            f"{old_status} -> {new_status}. "
            f"Allowed next statuses: {allowed_text}."
        )

    # --------------------------------------------------------------
    # Inventory transition handling.
    # --------------------------------------------------------------

    if manage_inventory:

        if new_status in {
            "Delivered",
            "Completed",
        }:

            try:
                _consume_inventory(order)

            except Exception as exc:

                raise RuntimeError(
                    "Inventory could not be finalized for "
                    f"order #{order.id}."
                ) from exc

        elif new_status in {
            "Rejected",
            "Cancelled",
        }:

            try:
                _release_inventory(order)

            except Exception as exc:

                raise RuntimeError(
                    "Inventory could not be released for "
                    f"order #{order.id}."
                ) from exc

    # --------------------------------------------------------------
    # Apply status.
    # --------------------------------------------------------------

    order.status = new_status

    # --------------------------------------------------------------
    # Apply lifecycle timestamp.
    # --------------------------------------------------------------

    timestamp_field = TIMESTAMP_FIELDS.get(
        new_status
    )

    if timestamp_field:

        current_timestamp = getattr(
            order,
            timestamp_field,
            None
        )

        if not current_timestamp:
            setattr(
                order,
                timestamp_field,
                datetime.now(timezone.utc)
            )

    # --------------------------------------------------------------
    # Store optional reasons.
    # --------------------------------------------------------------

    if new_status == "Rejected":

        if reason:
            order.rejection_reason = str(
                reason
            ).strip()[:500]

    elif new_status == "Cancelled":

        if reason:
            order.cancellation_reason = str(
                reason
            ).strip()[:500]

    return {
        "changed": True,
        "old_status": old_status,
        "new_status": new_status,
    }


def transition_order_status(
    order,
    new_status,
    *,
    reason=None,
    allow_legacy_completion=False,
    manage_inventory=True,
):
    """
    Compatibility alias for callers that prefer an explicit name.
    """

    return transition_order(
        order,
        new_status,
        reason=reason,
        allow_legacy_completion=allow_legacy_completion,
        manage_inventory=manage_inventory,
    )


def is_active_order(order):
    return (
        (order.status or "Pending")
        in ACTIVE_STATUSES
    )


def is_terminal_order(order):
    return (
        (order.status or "")
        in TERMINAL_STATUSES
    )
