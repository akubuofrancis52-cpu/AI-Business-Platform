"""
Customer notification events.

The vocabulary of things a customer may be told about their order.

The event name is the idempotency key: one notification per event per
order, ever. That is why `OrderCreated` and `OrderAccepted` are
distinct events rather than one "notify" flag - the customer is told
the order arrived, then later that it was confirmed, and those are two
different facts about two different moments.

This module names events and describes them. It does not send
anything. See services/notifications/dispatcher.py for delivery and
models/order_notification.py for the durable claim.
"""


EVENT_ORDER_CREATED = "OrderCreated"
EVENT_ORDER_ACCEPTED = "OrderAccepted"
EVENT_ORDER_REJECTED = "OrderRejected"
EVENT_ORDER_PREPARING = "OrderPreparing"
EVENT_ORDER_READY = "OrderReady"
EVENT_ORDER_READY_FOR_PICKUP = "OrderReadyForPickup"
EVENT_ORDER_OUT_FOR_DELIVERY = "OrderOutForDelivery"
EVENT_ORDER_DELIVERED = "OrderDelivered"
EVENT_ORDER_PICKED_UP = "OrderPickedUp"
EVENT_ORDER_COMPLETED = "OrderCompleted"
EVENT_ORDER_CANCELLED = "OrderCancelled"

ALL_EVENTS = frozenset({
    EVENT_ORDER_CREATED,
    EVENT_ORDER_ACCEPTED,
    EVENT_ORDER_REJECTED,
    EVENT_ORDER_PREPARING,
    EVENT_ORDER_READY,
    EVENT_ORDER_READY_FOR_PICKUP,
    EVENT_ORDER_OUT_FOR_DELIVERY,
    EVENT_ORDER_DELIVERED,
    EVENT_ORDER_PICKED_UP,
    EVENT_ORDER_COMPLETED,
    EVENT_ORDER_CANCELLED,
})


#: Which lifecycle status produces which event.
#:
#: CANCELLED has two sources - the customer cancelling, and the
#: restaurant rejecting - and they must not share an event, because
#: the customer-facing message is different.
EVENT_FOR_STATUS = {
    "ACCEPTED": EVENT_ORDER_ACCEPTED,
    "PREPARING": EVENT_ORDER_PREPARING,
    "READY": EVENT_ORDER_READY,
    "READY_FOR_PICKUP": EVENT_ORDER_READY_FOR_PICKUP,
    "OUT_FOR_DELIVERY": EVENT_ORDER_OUT_FOR_DELIVERY,
    "DELIVERED": EVENT_ORDER_DELIVERED,
    "PICKED_UP": EVENT_ORDER_PICKED_UP,
    "COMPLETED": EVENT_ORDER_COMPLETED,
}


def event_for_transition(order, previous_status, new_status):
    """
    The event a completed transition should emit, or None.

    Returns None rather than guessing when the transition does not map
    to a customer-facing event. Emitting a wrong event is worse than
    emitting none: the customer would be told something untrue.
    """

    if new_status == "CANCELLED":
        from services.orders.staff_actions import (
            normalize_rejection_reason,
        )

        reason = normalize_rejection_reason(
            order.rejection_reason
        )

        if reason is not None:
            return EVENT_ORDER_REJECTED

        return EVENT_ORDER_CANCELLED

    return EVENT_FOR_STATUS.get(new_status)


def is_customer_visible(event):
    """
    Should this event produce a message the customer sees?

    Every event in this vocabulary does. The predicate exists so a
    future internal event can be added without a customer ever being
    sent an operational detail.
    """

    return event in ALL_EVENTS
