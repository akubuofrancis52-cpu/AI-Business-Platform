"""
The restaurant tablet: registration, shifts, heartbeat, station data.

What a station is
-----------------
An Android tablet on the counter, plugged in, open all day. It is the
restaurant's primary notification surface. It is explicitly NOT the
owner's phone: a phone can be off, flat, or in another city, and none
of those should be able to silence an order.

The repeating-alert problem
---------------------------
One notification beep is not an alert. Browsers require a user
gesture before audio is permitted, so a station that was merely loaded
cannot make noise, and no amount of JavaScript changes that. Rather
than pretend otherwise, the station has an explicit START SHIFT
gesture: staff press it once, the browser's audio context is unlocked
while a gesture is in progress, and from that point the station is the
active order station and heartbeats.

What the backend does and does not promise
------------------------------------------
It records that a station was last seen at a time. ONLINE/OFFLINE is
derived from that timestamp and is never stored as a flag, because a
stored flag outlives the process that set it and a tablet that was
switched off would keep advertising itself as available.

No SMS escalation, no push infrastructure, no monitoring. The contract
is the model, the heartbeat write, and the station payload.
"""

import logging
import secrets

from datetime import timedelta

from database.db import db

from models.order import Order
from models.order_station import (
    HEARTBEAT_TIMEOUT_SECONDS,
    OrderStation,
)
from services.orders.lifecycle import (
    ACTIVE_STATUSES,
    FULFILLMENT_DELIVERY,
    FULFILLMENT_PICKUP,
    STATUS_NEW,
    STATUS_READY_FOR_PICKUP,
    normalize_status,
    utcnow,
)


logger = logging.getLogger(__name__)


class StationError(Exception):
    """
    A station request was not valid.

    Distinct from OrderLifecycleError because these are transport
    problems (unknown station, wrong tenant), not order state problems.
    """


def _naive_to_utc(value):
    """
    SQLite returns naive datetimes for timezone-aware columns.
    """

    from datetime import timezone as _tz

    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=_tz.utc)

    return value


# ============================================================
# REGISTRATION
# ============================================================

def register_station(
    business_id,
    label=None,
    station_kind=None,
):
    """
    Register a new tablet and issue its station id.

    Called by staff from an authenticated dashboard, never by the
    tablet itself with a self-declared tenant. The station id is the
    only credential the tablet carries afterwards, which is why it is
    32 bytes of secrets.token_hex rather than a sequential integer.
    """

    if business_id is None:
        raise StationError(
            "A station must belong to a business."
        )

    station_id = secrets.token_hex(16)

    station = OrderStation(
        station_id=station_id,
        business_id=business_id,
        label=label,
        station_kind=station_kind,
    )

    db.session.add(station)
    db.session.commit()

    logger.info(
        "[STATION] registered station=%s business=%s",
        station_id,
        business_id,
    )

    return station


def find_station(station_id):
    return (
        db.session.query(OrderStation)
        .filter(
            OrderStation.station_id == str(station_id or "")
        )
        .first()
    )


# ============================================================
# SHIFT
# ============================================================

def start_shift(station):
    """
    Staff pressed START SHIFT.

    This is the gesture that unlocks browser audio and marks the
    station as the active order station. Recorded server-side so the
    backend knows the restaurant is open, and so a station that never
    pressed it is visibly not watching.
    """

    station.shift_active = True
    station.shift_started_at = utcnow()
    station.shift_ended_at = None
    station.last_seen_at = utcnow()

    db.session.commit()

    logger.info(
        "[STATION] shift started station=%s",
        station.station_id,
    )

    return station


def end_shift(station):
    station.shift_active = False
    station.shift_ended_at = utcnow()

    db.session.commit()

    logger.info(
        "[STATION] shift ended station=%s",
        station.station_id,
    )

    return station


# ============================================================
# HEARTBEAT
# ============================================================

def record_heartbeat(station_id, business_id):
    """
    Record that this tablet is alive.

    `business_id` is required even though the station id is already
    unique, because the two must agree. A station id presented with
    someone else's business id is either a bug or an attempt to
    redirect a heartbeat into another tenant's station list, and
    refusing is cheaper than diagnosing it later.
    """

    station = find_station(station_id)

    if station is None:
        raise StationError("Unknown station.")

    if station.business_id != business_id:
        raise StationError(
            "This station does not belong to this business."
        )

    if not station.is_active:
        raise StationError(
            "This station has been deactivated."
        )

    station.last_seen_at = utcnow()

    db.session.commit()

    return station


def station_status(station):
    """
    ONLINE / OFFLINE, derived from the last heartbeat.
    """

    if not station.is_active:
        return "OFFLINE"

    return "ONLINE" if station.is_online else "OFFLINE"


def stations_for_business(business_id):
    return (
        db.session.query(OrderStation)
        .filter(
            OrderStation.business_id == business_id,
        )
        .order_by(
            OrderStation.id.asc()
        )
        .all()
    )


# ============================================================
# STATION DATA
# ============================================================

def active_orders_for(business_id):
    """
    Orders the restaurant is still working on.

    One query, filtered to the tenant twice over (business_id on the
    order, and nothing else is joined in) so no cross-tenant order can
    reach a station payload.
    """

    return (
        db.session.query(Order)
        .filter(
            Order.business_id == business_id,
            Order.status.in_(list(ACTIVE_STATUSES)),
        )
        .order_by(
            Order.created_at.asc()
        )
        .all()
    )


def _unacknowledged_count(orders):
    """
    Orders a staff member has not acted on yet.

    This is what makes the station's alert repeat: an unacknowledged
    order stays in the list on every poll, so the tablet keeps showing
    it rather than relying on a one-shot notification.
    """

    return sum(
        1
        for order in orders
        if normalize_status(order.status) == STATUS_NEW
    )


def order_payload(order, actions=None):
    """
    One order as the station needs it.

    Everything here is derived server-side from the order itself.
    The station sends ACTION NAMES and never a status string, so a
    buggy or tampered tablet cannot drive a state machine that does
    not exist.
    """

    from services.orders.staff_actions import (
        available_actions_for,
    )

    if actions is None:
        actions = available_actions_for(order)

    status = normalize_status(order.status)

    items = [
        {
            "name": item.name,
            "quantity": item.quantity,
            "price": float(item.price or 0.0),
            "subtotal": float(item.subtotal or 0.0),
        }
        for item in order.items
    ]

    fulfillment = order.normalized_fulfillment_method

    payload = {
        "order_id": order.id,
        "reference": f"#{order.id}",
        "status": status,
        "fulfillment_method": fulfillment,
        "customer_name": order.customer_name,
        "customer_phone": order.customer_phone,
        "total_price": float(order.total_price or 0.0),
        "items": items,
        "payment_status": order.payment_status,
        "actions": list(actions),
        "created_at": (
            order.created_at.isoformat()
            if order.created_at
            else None
        ),
        "is_unacknowledged": status == STATUS_NEW,
    }

    # Fulfillment-specific detail, only where it means something. A
    # pickup order with a delivery address on it would be a bug, and
    # the payload would render it to staff as if it were real.
    if fulfillment == FULFILLMENT_DELIVERY:
        payload["delivery_address"] = order.delivery_address
        payload["delivery_notes"] = (
            order.delivery_notes
        )
    else:
        payload["delivery_address"] = None
        payload["delivery_notes"] = None
        # Tells the tablet to prompt for a code rather than offering a
        # "mark collected" button. The status constant is used rather
        # than the literal so this cannot drift from the lifecycle.
        payload["awaiting_pickup_verification"] = (
            status == STATUS_READY_FOR_PICKUP
        )

    if fulfillment == FULFILLMENT_PICKUP:
        payload["requested_pickup_time"] = (
            order.requested_pickup_time.isoformat()
            if order.requested_pickup_time
            else None
        )

    return payload


def station_payload(station):
    """
    The complete station state in one object.

    One round trip per poll. The alternative - a separate call for
    each order - turns a 30 second heartbeat into a burst of requests
    on a tablet that is probably on restaurant wifi.
    """

    business_id = station.business_id

    orders = active_orders_for(business_id)

    return {
        "station_id": station.station_id,
        "business_id": business_id,
        "status": station_status(station),
        "shift_active": bool(station.shift_active),
        "shift_started_at": (
            station.shift_started_at.isoformat()
            if station.shift_started_at
            else None
        ),
        "last_seen_at": (
            _naive_to_utc(station.last_seen_at).isoformat()
            if station.last_seen_at
            else None
        ),
        "heartbeat_timeout_seconds": (
            HEARTBEAT_TIMEOUT_SECONDS
        ),
        "unacknowledged_count": _unacknowledged_count(
            orders
        ),
        "orders": [
            order_payload(order)
            for order in orders
        ],
    }


def new_order_alert_payload(order):
    """
    The payload for a single new-order alert.

    Separate from station_payload because an alert is an event, not a
    poll. It carries only what a sound-and-colour alert needs, and it
    deliberately does NOT carry a pickup code: staff must never see
    the customer's pickup code, because staff handing it back out
    would defeat the verification entirely.
    """

    return {
        "order_id": order.id,
        "reference": f"#{order.id}",
        "fulfillment_method": (
            order.normalized_fulfillment_method
        ),
        "customer_name": order.customer_name,
        "customer_phone": order.customer_phone,
        "total_price": float(order.total_price or 0.0),
        "item_count": sum(
            item.quantity or 0
            for item in order.items
        ),
        "created_at": (
            order.created_at.isoformat()
            if order.created_at
            else None
        ),
    }
