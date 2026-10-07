"""
Notification delivery, outside the order transaction.

The rule this module exists to enforce:

    The order is the source of truth. A notification failure is never
    a reason to undo an order.

An order that has been ACCEPTED is accepted, whether or not WhatsApp
was reachable. If the notification path is broken, the restaurant
still gets the order and the customer can still be told by another
route; silently reverting the order would be worse for the customer
than a missing message.

Two-phase by design:

  claim  -> an OrderNotification row is inserted INSIDE the order's
            transaction, before the order commits. UNIQUE(order_id,
            event) means a second attempt to claim the same event
            loses, so a retried turn cannot double-notify.

  deliver -> runs AFTER the order has committed. Its failure updates
            the claim row and returns False. It never touches the
            order.

The claim is committed with the order so it cannot exist without the
event having happened, and cannot be missing for an event that did.
"""

import logging

from sqlalchemy.exc import IntegrityError

from database.db import db

from models.order_notification import (
    ORDER_NOTIFICATION_UNIQUE_CONSTRAINT,
    OrderNotification,
)
from services.notifications.events import (
    ALL_EVENTS,
    EVENT_ORDER_ACCEPTED,
    EVENT_ORDER_CANCELLED,
    EVENT_ORDER_COMPLETED,
    EVENT_ORDER_COMPLETED as _COMPLETED,
    EVENT_ORDER_CREATED,
    EVENT_ORDER_DELIVERED,
    EVENT_ORDER_OUT_FOR_DELIVERY,
    EVENT_ORDER_PICKED_UP,
    EVENT_ORDER_PREPARING,
    EVENT_ORDER_READY,
    EVENT_ORDER_READY_FOR_PICKUP,
    EVENT_ORDER_REJECTED,
)
from services.orders.lifecycle import (
    FULFILLMENT_PICKUP,
    normalize_status,
    utcnow,
)


logger = logging.getLogger(__name__)


CURRENCY = "FCFA"


class NotificationResult:
    """
    Outcome of one dispatch attempt.

    `claimed` False means the event was already claimed, which is a
    success from the caller's point of view: the customer has already
    been, or is already being, told.
    """

    __slots__ = (
        "event",
        "order_id",
        "claimed",
        "delivered",
        "reason",
    )

    def __init__(
        self,
        event,
        order_id,
        claimed=False,
        delivered=False,
        reason=None,
    ):
        self.event = event
        self.order_id = order_id
        self.claimed = claimed
        self.delivered = delivered
        self.reason = reason

    def __bool__(self):
        return bool(self.claimed)

    def __repr__(self):
        return (
            f"<NotificationResult {self.event} "
            f"claimed={self.claimed} delivered={self.delivered}>"
        )


# ============================================================
# CLAIM
# ============================================================

def claim_notification(order, event):
    """
    Record the intent to notify about `event`, inside the caller's
    transaction.

    Returns the OrderNotification, or None when this event was already
    claimed for this order. The caller is expected to commit.

    Never commits and never rolls back: the claim must become durable
    together with the business effect it belongs to, and that is the
    caller's transaction to control.
    """

    if event not in ALL_EVENTS:
        raise ValueError(
            f"Unknown order notification event: {event!r}."
        )

    existing = (
        db.session.query(OrderNotification)
        .filter_by(
            order_id=order.id,
            event=event,
        )
        .first()
    )

    if existing is not None:
        return None

    notification = OrderNotification(
        order_id=order.id,
        business_id=order.business_id,
        event=event,
    )

    db.session.add(notification)

    try:
        # Flush so the unique constraint is checked now, inside this
        # transaction, rather than at some unpredictable later commit
        # that might be outside the order's own transaction.
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        return None

    return notification


# ============================================================
# MESSAGE BUILDING
# ============================================================

def _order_reference(order):
    return f"#{order.id}"


def _format_total(order):
    try:
        amount = float(order.total_price or 0.0)
    except (TypeError, ValueError):
        amount = 0.0

    return f"{amount:,.0f} {CURRENCY}"


def build_message(order, event, pickup_code=None):
    """
    The customer-facing text for one event.

    Every string here is conditional on a fact the backend actually
    holds. The two that matter most:

    * "ready for pickup" is only ever produced for the
      OrderReadyForPickup event, which only a staff action can cause.
    * a preparation estimate is only ever mentioned for an ACCEPTED
      order, and only when the restaurant actually configured one.
      There is no "will arrive in 35 minutes" on an unaccepted order,
      because nobody has committed to anything yet.
    """

    reference = _order_reference(order)
    fulfillment = order.normalized_fulfillment_method

    if event == EVENT_ORDER_CREATED:
        return (
            f"Your order {reference} has been received and is "
            "waiting for restaurant confirmation."
        )

    if event == EVENT_ORDER_ACCEPTED:
        message = f"Your order {reference} has been confirmed."

        estimate = getattr(
            order.business,
            "estimated_preparation_minutes",
            None,
        )

        if estimate:
            message += (
                f" It should be ready in about {int(estimate)} "
                "minutes."
            )

        return message

    if event == EVENT_ORDER_REJECTED:
        from services.orders.staff_actions import (
            rejection_customer_message,
        )

        return rejection_customer_message(
            order.rejection_reason
        )

    if event == EVENT_ORDER_CANCELLED:
        return f"Your order {reference} has been cancelled."

    if event == EVENT_ORDER_PREPARING:
        if fulfillment == FULFILLMENT_PICKUP:
            return (
                f"Your order {reference} is being prepared for "
                "pickup."
            )

        return f"Your order {reference} is being prepared."

    if event == EVENT_ORDER_READY:
        if fulfillment == FULFILLMENT_PICKUP:
            return (
                f"Your order {reference} is ready. We will let you "
                "know when it is ready to collect."
            )

        return (
            f"Your order {reference} is ready and will be on its "
            "way shortly."
        )

    if event == EVENT_ORDER_READY_FOR_PICKUP:
        if pickup_code:
            return (
                f"Your order {reference} is ready for pickup. "
                f"Your pickup code is {pickup_code}."
            )

        return (
            f"Your order {reference} is ready for pickup."
        )

    if event == EVENT_ORDER_OUT_FOR_DELIVERY:
        return (
            f"Your order {reference} is on its way."
        )

    if event == EVENT_ORDER_DELIVERED:
        return (
            f"Your order {reference} has been delivered. "
            "Thank you."
        )

    if event == EVENT_ORDER_PICKED_UP:
        return (
            f"Your order {reference} has been picked up "
            "successfully. Thank you."
        )

    if event == EVENT_ORDER_COMPLETED:
        return (
            f"Your order {reference} is complete. "
            "Thank you."
        )

    raise ValueError(
        f"No customer message for event {event!r}."
    )


# ============================================================
# DELIVERY
# ============================================================

def _deliver(order, event, pickup_code=None):
    """
    Hand the message to the WhatsApp transport.

    Imported lazily and called through one narrow seam so a delivery
    test can substitute it, and so importing this module never drags
    in requests/Graph config.
    """

    from app import send_whatsapp_message

    return send_whatsapp_message(
        order.customer_phone,
        build_message(order, event, pickup_code),
        business_id=order.business_id,
    )


def deliver_notification(
    order,
    event,
    pickup_code=None,
    deliverer=None,
):
    """
    Attempt delivery of a previously claimed event.

    MUST be called after the order has committed.

    Returns a NotificationResult. `delivered=False` is a normal,
    expected outcome that the caller should log and move past: the
    order is already correct and must not be revisited because a
    message did not go out.
    """

    if event not in ALL_EVENTS:
        raise ValueError(
            f"Unknown order notification event: {event!r}."
        )

    notification = (
        db.session.query(OrderNotification)
        .filter_by(
            order_id=order.id,
            event=event,
        )
        .first()
    )

    if notification is None:
        # Never claimed, so never send. Sending an unclaimed event
        # would defeat the whole idempotency mechanism.
        return NotificationResult(
            event,
            order.id,
            claimed=False,
            delivered=False,
            reason="not_claimed",
        )

    if notification.delivered_at is not None:
        return NotificationResult(
            event,
            order.id,
            claimed=True,
            delivered=True,
            reason="already_delivered",
        )

    sender = deliverer or _deliver

    try:
        delivered = bool(
            sender(order, event, pickup_code)
        )
    except Exception:
        logger.exception(
            "[NOTIFY] delivery raised for order=%s event=%s; the "
            "order itself is unaffected.",
            order.id,
            event,
        )

        notification.attempts = (
            notification.attempts or 0
        ) + 1
        notification.failed_at = utcnow()
        notification.failure_detail = (
            "delivery raised an exception"
        )

        try:
            db.session.commit()
        except Exception:
            db.session.rollback()

        return NotificationResult(
            event,
            order.id,
            claimed=True,
            delivered=False,
            reason="delivery_error",
        )

    notification.attempts = (
        notification.attempts or 0
    ) + 1

    if delivered:
        notification.delivered_at = utcnow()
        notification.failed_at = None
        notification.failure_detail = None
    else:
        notification.failed_at = utcnow()
        notification.failure_detail = (
            "transport reported failure"
        )

    try:
        db.session.commit()
    except Exception:
        logger.exception(
            "[NOTIFY] could not record delivery state for "
            "order=%s event=%s",
            order.id,
            event,
        )
        db.session.rollback()

    return NotificationResult(
        event,
        order.id,
        claimed=True,
        delivered=delivered,
        reason="delivered" if delivered else "transport_failed",
    )


def notify_order_event(
    order,
    event,
    commit_order_state=True,
    deliverer=None,
    pickup_code=None,
):
    """
    The convenience entry point: claim, then deliver.

    With `commit_order_state=True` this commits the order AND the
    claim together, then delivers. That is the normal path for a
    staff action.

    A delivery failure here returns `delivered=False` and changes
    nothing about the order. It is caught, logged and swallowed on
    purpose: raising here would propagate up through the staff action
    and make the restaurant's tablet show a failure for an order that
    in fact succeeded.
    """

    notification = claim_notification(order, event)

    if notification is None:
        return NotificationResult(
            event,
            order.id,
            claimed=False,
            delivered=False,
            reason="already_claimed",
        )

    if commit_order_state:
        db.session.commit()
    else:
        db.session.flush()

    return deliver_notification(
        order,
        event,
        pickup_code=pickup_code,
        deliverer=deliverer,
    )


def pending_notifications(limit=100):
    """
    Claimed but not yet delivered.

    The recovery path for a process that died between commit and
    send. Nothing calls this automatically in Phase 1 - there is no
    scheduler - but the query exists so the gap is a missing cron job
    rather than a missing capability.
    """

    return (
        db.session.query(OrderNotification)
        .filter(
            OrderNotification.delivered_at.is_(None),
        )
        .order_by(
            OrderNotification.claimed_at.asc()
        )
        .limit(limit)
        .all()
    )
