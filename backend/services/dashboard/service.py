"""
Restaurant operations dashboard: everything the page shows.

The dashboard answers one question — what is happening in this
restaurant right now — and every number on it comes out of the
database. There is no sampled data, no cached aggregate and no
placeholder: if a row does not exist, the page says so.

WHAT THIS MODULE REUSES RATHER THAN REDEFINES

  * `services.orders.lifecycle` owns the state vocabulary. The board
    columns, the "is this order still being worked on" test and the
    "is this order terminal" test are all derived from
    ACTIVE_STATUSES, TERMINAL_STATUSES and LEGACY_STATUS_ALIASES, so
    a new lifecycle state appears on the dashboard without this file
    being edited, and the dashboard cannot disagree with the order
    station about what an order's status means.
  * `services.orders.staff_actions.available_actions_for` decides what
    a card may offer, so a button for an illegal transition cannot
    appear here either.
  * `models.inventory_reservation` / `models.ingredient` hold the real
    stock numbers. Nothing here invents a stock level.

THE TIME BOUNDARY, STATED PLAINLY

"Today" means the current UTC calendar day. The application stores
every timestamp in UTC and there is no per-restaurant timezone
anywhere in the schema, so a UTC day is the only boundary that can be
computed honestly. `timezone_label` carries that fact to the template
instead of the page pretending to know the restaurant's local time.
The alternative — silently shifting the boundary by the server's own
offset — would move the revenue number twice a day without telling
anyone, which is worse than a labelled approximation.

REVENUE

Revenue counts an order when the order is paid and is not cancelled.
Both halves are enforced in SQL, not in a Python loop, so an order is
counted once or not at all:

  * `payment_status == 'Paid'` is the only state that contributes.
    Unpaid, Pending, Failed and Refunded contribute nothing, so a
    payment that failed cannot inflate the number.
  * the cancelled statuses are excluded, using both the canonical
    value and its legacy spellings, so an order cancelled by an older
    release is still excluded.

This is the same rule the application has always used for revenue
(`is_order_revenue_eligible` in app.py: paid and not cancelled), and
it deliberately includes orders that are paid but still open: this
product takes payment before the food is ready, so the money is
already the restaurant's. `revenue_completed` is reported alongside it
— the same figure restricted to closed orders — so an owner can see
both without either number being a guess.

`Order` has no `updated_at` and no per-status "started" column beyond
the ones the lifecycle stamps, so "time in the current state" is
measured from the timestamp the lifecycle already writes.

NO N+1

Every widget is a fixed number of queries — one aggregation, one
board query, one item-count query, one per attention condition. Item
counts for the board come from a single grouped query over the visible
order ids rather than one query per card.
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import func

from database.db import db
from models.conversation import Conversation
from models.customer import Customer
from models.ingredient import Ingredient
from models.inventory_reservation import InventoryReservation
from models.order import Order
from models.order_item import OrderItem
from services.orders import lifecycle


# ============================================================
# STATUS VOCABULARY, DERIVED
# ============================================================

def _stored_values_for(canonical_statuses):
    """
    Every literal that can appear in `order.status` and normalizes to
    one of these canonical statuses.

    The database holds canonical values, but rows written before the
    lifecycle existed hold the legacy spellings, and the lifecycle
    accepts all of them. Filtering on the canonical set alone would
    silently hide those rows from the dashboard — which is exactly what
    `restaurant_station.active_orders_for` does today.

    Three spellings of each legacy alias are included because the
    legacy values that actually exist in deployed databases are
    title-case ("Pending", "Cancelled"), while the alias table itself
    is lowercase. Matching only the table's own casing would miss
    every row written before the lifecycle was introduced.
    """

    values = set(canonical_statuses)

    for legacy, canonical in lifecycle.LEGACY_STATUS_ALIASES.items():

        if canonical in canonical_statuses:
            values.add(legacy)
            values.add(legacy.upper())
            values.add(legacy.capitalize())

    return sorted(values)


#: Rows whose order is still being worked on.
ACTIVE_STORED_STATUSES = _stored_values_for(
    lifecycle.ACTIVE_STATUSES
)

#: Rows whose order is finished, one way or the other.
TERMINAL_STORED_STATUSES = _stored_values_for(
    lifecycle.TERMINAL_STATUSES
)

#: Rows the restaurant gave up on. These are the only ones excluded
#: from revenue: a completed order that was paid is revenue, and a
#: cancelled one is not, whatever the payment says.
CANCELLED_STORED_STATUSES = _stored_values_for(
    {lifecycle.STATUS_CANCELLED}
)

#: Rows the restaurant has finished and closed.
COMPLETED_STORED_STATUSES = _stored_values_for(
    {lifecycle.STATUS_COMPLETED}
)

#: Payment states that represent money actually received. Read from the
#: order, not the Payment table: the Payment row only exists for the
#: PayDunya callback path, so revenue built on it would miss every
#: order paid by any other route.
PAID_PAYMENT_STATUS = "Paid"

#: The de-facto failure state. Nothing enforces the payment vocabulary
#: with a constraint, and orders.html already renders a Failed branch,
#: so it is read as a real state and reported when it appears.
FAILED_PAYMENT_STATUS = "Failed"


# ============================================================
# THE BOARD
# ============================================================

class BoardColumn:
    """
    One column of the live board.

    `key` is the canonical lifecycle status the column holds;
    `stores` are every stored spelling that normalizes to it, so a
    legacy row lands in the right column instead of vanishing.
    """

    __slots__ = ("key", "label", "stores", "hint")

    def __init__(self, key, label, hint=""):
        self.key = key
        self.label = label
        self.hint = hint
        self.stores = _stored_values_for({key})


#: The five columns the board always shows, even when empty, because a
#: board with holes in it cannot be scanned. The order is the kitchen's
#: order of work, not a sort.
CORE_COLUMNS = (
    BoardColumn(
        lifecycle.STATUS_NEW, "New", "not acknowledged yet"
    ),
    BoardColumn(
        lifecycle.STATUS_ACCEPTED, "Confirmed", "accepted by staff"
    ),
    BoardColumn(
        lifecycle.STATUS_PREPARING, "Preparing", "in the kitchen"
    ),
    BoardColumn(
        lifecycle.STATUS_READY, "Ready", "ready to go out or hand over"
    ),
    BoardColumn(
        lifecycle.STATUS_OUT_FOR_DELIVERY,
        "Out for delivery",
        "on the way to the customer",
    ),
)

#: Columns that only appear when they have orders. PICKED_UP and
#: DELIVERED are real states that mean "done, not closed yet"; showing
#: them only when they hold something keeps the board from carrying
#: three permanently empty columns.
CONDITIONAL_COLUMNS = (
    BoardColumn(
        lifecycle.STATUS_READY_FOR_PICKUP,
        "Ready for pickup",
        "waiting for the customer to collect",
    ),
    BoardColumn(
        lifecycle.STATUS_PICKED_UP,
        "Picked up",
        "collected, not yet closed",
    ),
    BoardColumn(
        lifecycle.STATUS_DELIVERED,
        "Delivered",
        "delivered, not yet closed",
    ),
)


# ============================================================
# TIME
# ============================================================

def utcnow():
    return datetime.now(timezone.utc)


def day_bounds(now=None):
    """
    The current UTC day as (start, end), both naive.

    The stored timestamps are naive UTC on both backends, so the
    bounds are naive too and the comparison happens in the database.
    The aware value is returned separately for display.
    """

    moment = now or utcnow()

    start = moment.replace(
        hour=0, minute=0, second=0, microsecond=0
    )

    return start, start + timedelta(days=1), moment


def _as_aware(value):
    """
    Stored timestamps come back naive from SQLite and aware from
    PostgreSQL. Age arithmetic is only meaningful in one of those, so
    they are normalised to aware UTC at the edge.
    """

    if value is None:
        return None

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)

    return value.astimezone(timezone.utc)


def relative_age(value, now=None):
    """
    "just now", "12 min", "3 h", "2 d".

    Human-scale on purpose: the owner needs "how long has this been
    sitting here", and an absolute timestamp makes them do the sum.
    """

    moment = _as_aware(value)

    if moment is None:
        return ""

    reference = _as_aware(now or utcnow())

    seconds = (reference - moment).total_seconds()

    if seconds < 0:
        # A timestamp in the future is a clock or timezone artefact,
        # not an age, and must not read as "-4 min".
        return "just now"

    if seconds < 60:
        return "just now"

    if seconds < 3600:
        return f"{int(seconds // 60)} min"

    if seconds < 86400:
        return f"{int(seconds // 3600)} h"

    return f"{int(seconds // 86400)} d"


def time_of_day(value):
    """
    The wall-clock time of a timestamp in UTC, for the card subtitle.

    UTC is stated in the label rather than hidden, because a time
    without a zone is the thing that makes an operations screen
    untrustworthy.
    """

    moment = _as_aware(value)

    if moment is None:
        return ""

    return moment.strftime("%H:%M")


def mask_phone(value):
    """
    The last four digits of a phone number, nothing else.

    The board is a glance, not an address book: the owner can open the
    order for the full number. A full phone number on every card is
    customer data nobody needs in order to see that an order is waiting.
    """

    digits = "".join(
        character for character in str(value or "")
        if character.isdigit()
    )

    if not digits:
        return ""

    if len(digits) <= 4:
        return digits

    return f"···{digits[-4:]}"


# ============================================================
# TODAY
# ============================================================

def today_metrics(business_id, now=None):
    """
    Today's real numbers, in two queries.

    Revenue is a single conditional SUM over today's orders, so an
    order cannot be counted twice and cannot be counted because it
    happens to appear in another list.
    """

    start, end, moment = day_bounds(now)

    row = (
        db.session.query(
            func.count(Order.id).label("orders"),
            func.coalesce(
                func.sum(
                    db.case(
                        (
                            db.and_(
                                Order.payment_status
                                == PAID_PAYMENT_STATUS,
                                Order.status.notin_(
                                    CANCELLED_STORED_STATUSES
                                ),
                            ),
                            Order.total_price,
                        ),
                        else_=0.0,
                    )
                ),
                0.0,
            ).label("revenue"),
            func.coalesce(
                func.sum(
                    db.case(
                        (
                            Order.payment_status
                            == PAID_PAYMENT_STATUS,
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("paid"),
            func.coalesce(
                func.sum(
                    db.case(
                        (
                            Order.status.in_(
                                TERMINAL_STORED_STATUSES
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("closed"),
            func.coalesce(
                func.sum(
                    db.case(
                        (
                            db.and_(
                                Order.payment_status
                                == PAID_PAYMENT_STATUS,
                                Order.status.in_(
                                    COMPLETED_STORED_STATUSES
                                ),
                            ),
                            Order.total_price,
                        ),
                        else_=0.0,
                    )
                ),
                0.0,
            ).label("closed_revenue"),
        )
        .filter(
            Order.business_id == business_id,
            Order.created_at >= start,
            Order.created_at < end,
        )
        .one()
    )

    # Conversation has no business_id; it is scoped through its
    # customer. One join, counted in the database.
    conversation_row = (
        db.session.query(
            func.count(Conversation.id).label("messages"),
            func.count(func.distinct(Conversation.customer_id))
            .label("customers"),
        )
        .join(
            Customer, Customer.id == Conversation.customer_id
        )
        .filter(
            Customer.business_id == business_id,
            Conversation.created_at >= start,
            Conversation.created_at < end,
        )
        .one()
    )

    return {
        "orders": int(row.orders or 0),
        "revenue": float(row.revenue or 0.0),
        "revenue_completed": float(row.closed_revenue or 0.0),
        "paid_orders": int(row.paid or 0),
        "closed_orders": int(row.closed or 0),
        "open_orders": (
            int(row.orders or 0) - int(row.closed or 0)
        ),
        "messages": int(conversation_row.messages or 0),
        "active_customers": int(conversation_row.customers or 0),
        "timezone_label": "UTC",
        "day_start": start,
        "day_end": end,
        "generated_at": moment,
    }


# ============================================================
# LIVE BOARD
# ============================================================

#: How many active orders one board load will read. A restaurant
#: running a hundred open orders at once is not a state this product
#: supports, and an unbounded `.all()` on a table that only grows is
#: how a dashboard takes the site down.
BOARD_LIMIT = 100


def _order_card(order, item_count, now):
    canonical = lifecycle.normalize_status(order.status)

    return {
        "id": order.id,
        "reference": f"#{order.id}",
        "customer_name": order.customer_name or "Unknown customer",
        "customer_phone_masked": mask_phone(order.customer_phone),
        "status": canonical or order.status or "UNKNOWN",
        "status_label": (canonical or order.status or "").replace(
            "_", " "
        ).title(),
        "fulfillment": (
            order.normalized_fulfillment_method or ""
        ).title() or "Unset",
        "payment_status": order.payment_status or "Unpaid",
        "total": round(float(order.total_price or 0.0), 2),
        "item_count": int(item_count or 0),
        "age": relative_age(order.created_at, now),
        "time_of_day": time_of_day(order.created_at),
        "created_at": _as_aware(order.created_at),
        "awaiting_pickup": (
            canonical == lifecycle.STATUS_READY_FOR_PICKUP
        ),
    }


def _item_counts(order_ids):
    """
    Item counts for a set of orders, in one query.

    The naive version is one query per card, which on a busy board is
    the difference between two queries and a hundred.
    """

    if not order_ids:
        return {}

    rows = (
        db.session.query(
            OrderItem.order_id,
            func.coalesce(func.sum(OrderItem.quantity), 0),
        )
        .filter(OrderItem.order_id.in_(order_ids))
        .group_by(OrderItem.order_id)
        .all()
    )

    return {
        order_id: int(total or 0)
        for order_id, total in rows
    }


def live_board(business_id, now=None, limit=BOARD_LIMIT):
    """
    Active orders, grouped by lifecycle state.

    `cards` is keyed by canonical status so the template never has to
    decide what a status means.
    """

    moment = _as_aware(now or utcnow())

    orders = (
        db.session.query(Order)
        .filter(
            Order.business_id == business_id,
            Order.status.notin_(TERMINAL_STORED_STATUSES),
        )
        .order_by(
            Order.created_at.asc(), Order.id.asc()
        )
        .limit(limit)
        .all()
    )

    counts = _item_counts([order.id for order in orders])

    cards = {}

    for order in orders:
        card = _order_card(
            order, counts.get(order.id), moment
        )
        cards.setdefault(card["status"], []).append(card)

    # The five core columns are always shown, so a board with two
    # orders still reads as the workflow rather than as two loose
    # cards. The rest appear only when they hold something, because
    # "Delivered" and "Picked up" are transient states that would
    # otherwise sit empty all day.
    columns = [
        {
            "key": column.key,
            "label": column.label,
            "hint": column.hint,
            "orders": cards.get(column.key, []),
        }
        for column in CORE_COLUMNS
    ]

    for column in CONDITIONAL_COLUMNS:

        if column.key in cards:
            columns.append({
                "key": column.key,
                "label": column.label,
                "hint": column.hint,
                "orders": cards[column.key],
            })

    # A lifecycle state this board has no column for must not make an
    # order disappear while still counting towards the total. It gets
    # an honest column of its own instead of being silently dropped.
    shown = {column["key"] for column in columns}

    unplaced = sorted(key for key in cards if key not in shown)

    if unplaced:

        columns.append({
            "key": "UNPLACED",
            "label": "Other states",
            "hint": (
                "open, in a state this board has no column for: "
                + ", ".join(unplaced)
            ),
            "orders": [
                card for key in unplaced for card in cards[key]
            ],
        })

    return {
        "columns": columns,
        "total": len(orders),
        "truncated": len(orders) >= limit,
        "generated_at": moment,
    }


# ============================================================
# ATTENTION
# ============================================================

SEVERITY_CRITICAL = "critical"
SEVERITY_WARNING = "warning"
SEVERITY_INFO = "info"


def _alert(kind, severity, title, detail, count=0, link=None):
    return {
        "kind": kind,
        "severity": severity,
        "title": title,
        "detail": detail,
        "count": count,
        "link": link,
    }


def _unacknowledged_orders(business_id):
    rows = (
        db.session.query(func.count(Order.id))
        .filter(
            Order.business_id == business_id,
            Order.status.in_(
                _stored_values_for({lifecycle.STATUS_NEW})
            ),
        )
        .scalar()
    )

    return int(rows or 0)


def _orders_waiting_too_long(business, now):
    """
    Orders that have been in their current state longer than the
    restaurant's own stated preparation time.

    The threshold is the owner's, from
    `Business.estimated_preparation_minutes`. When it is unset there
    is no honest number to compare against, so this check reports
    nothing rather than inventing a default the owner never agreed to.
    """

    minutes = getattr(
        business, "estimated_preparation_minutes", None
    )

    if not minutes or int(minutes) <= 0:
        return 0, None

    from services.orders.lifecycle import status_timestamp_fields

    fields = status_timestamp_fields()

    threshold = int(minutes)
    cutoff = now - timedelta(minutes=threshold)

    # NEW orders have no status timestamp of their own, so their clock
    # starts at creation; every later state has a stamped column.
    clauses = [
        db.and_(
            Order.status.in_(
                _stored_values_for({lifecycle.STATUS_NEW})
            ),
            Order.created_at <= cutoff,
        )
    ]

    for field in sorted(set(fields.values())):

        if field == "cancelled_at":
            continue

        clauses.append(
            db.and_(
                getattr(Order, field).isnot(None),
                getattr(Order, field) <= cutoff,
            )
        )

    overdue = (
        db.session.query(func.count(Order.id))
        .filter(
            Order.business_id == business.id,
            Order.status.in_(ACTIVE_STORED_STATUSES),
            db.or_(*clauses),
        )
        .scalar()
    )

    return int(overdue or 0), threshold


def _unpaid_closed_orders(business_id):
    """
    Orders that reached the end of the workflow and were never paid.

    This is the alert that matters most on a dashboard: the food has
    already gone out. The status filter carries the legacy spellings
    too, so an order closed by an older release is still counted.
    """

    row = (
        db.session.query(
            func.count(Order.id),
            func.min(Order.id),
        )
        .filter(
            Order.business_id == business_id,
            Order.payment_status != PAID_PAYMENT_STATUS,
            Order.status.in_(
                _stored_values_for({lifecycle.STATUS_COMPLETED})
            ),
        )
        .one()
    )

    return int(row[0] or 0), ([row[1]] if row[1] is not None else [])


def _failed_payments(business_id):
    count = (
        db.session.query(func.count(Order.id))
        .filter(
            Order.business_id == business_id,
            Order.payment_status == FAILED_PAYMENT_STATUS,
        )
        .scalar()
    )

    return int(count or 0)


def _active_reservation_statuses():
    """
    The reservation states that hold stock back, read from the
    inventory service rather than copied here.
    """

    from services.inventory import ACTIVE_RESERVATION_STATUSES

    return sorted(ACTIVE_RESERVATION_STATUSES)


def _low_stock(business_id, limit=10):
    """
    Ingredients whose available quantity is at or below the owner's own
    threshold.

    Available is stock minus what is already reserved by open orders,
    which is the same arithmetic `services.inventory` uses when it
    decides whether an order can be taken. Both numbers come from one
    grouped query rather than a loop over ingredients.
    """

    rows = (
        db.session.query(
            Ingredient.id,
            Ingredient.name,
            Ingredient.unit,
            Ingredient.stock_quantity,
            Ingredient.low_stock_threshold,
            func.coalesce(
                func.sum(
                    db.case(
                        (
                            InventoryReservation.status.in_(
                                _active_reservation_statuses()
                            ),
                            InventoryReservation.quantity_reserved,
                        ),
                        else_=0.0,
                    )
                ),
                0.0,
            ).label("reserved"),
        )
        .outerjoin(
            InventoryReservation,
            InventoryReservation.ingredient_id == Ingredient.id,
        )
        .filter(
            Ingredient.business_id == business_id,
            Ingredient.active.is_(True),
            Ingredient.low_stock_threshold > 0,
        )
        .group_by(
            Ingredient.id,
            Ingredient.name,
            Ingredient.unit,
            Ingredient.stock_quantity,
            Ingredient.low_stock_threshold,
        )
        .order_by(Ingredient.name.asc())
        .all()
    )

    low = []

    for row in rows:

        available = max(
            float(row.stock_quantity or 0.0) - float(row.reserved or 0.0),
            0.0,
        )

        if available <= float(row.low_stock_threshold or 0.0):
            low.append({
                "name": row.name,
                "unit": row.unit or "",
                "available": round(available, 2),
                "threshold": round(
                    float(row.low_stock_threshold or 0.0), 2
                ),
                "out": available <= 0,
            })

    low.sort(key=lambda item: (not item["out"], item["available"]))

    return low[:limit], len(low)


def _expired_pickup_codes(business_id, now):
    """
    Pickup orders whose pickup code has expired while the customer has
    not collected yet.

    The comparison happens in Python rather than in SQL for the same
    reason the pickup service does it that way: SQLite hands back
    naive datetimes for this column and PostgreSQL hands back aware
    ones, and only one of the two can be compared to a bound
    parameter. Pickup orders waiting to be collected are a handful, so
    reading them is cheap.

    The code cannot be re-read — only its hash is stored — so this is
    reported as "needs a new code", which is exactly the action the
    staff member has to take.
    """

    waiting = (
        db.session.query(
            Order.id,
            Order.pickup_code_expires_at,
        )
        .filter(
            Order.business_id == business_id,
            Order.status.in_(
                _stored_values_for(
                    {lifecycle.STATUS_READY_FOR_PICKUP}
                )
            ),
            Order.pickup_code_expires_at.isnot(None),
        )
        .limit(200)
        .all()
    )

    return sum(
        1
        for _order_id, expires_at in waiting
        if _as_aware(expires_at) < now
    )


def _pending_notifications(business_id):
    """
    Notifications claimed but never delivered, scoped to this tenant.

    `pending_notifications()` in the notification service has no tenant
    filter at all, so it is not used here: a dashboard that counts
    another restaurant's failed messages is worse than no dashboard.
    """

    from models.order_notification import OrderNotification

    count = (
        db.session.query(func.count(OrderNotification.id))
        .join(Order, Order.id == OrderNotification.order_id)
        .filter(
            Order.business_id == business_id,
            OrderNotification.delivered_at.is_(None),
            OrderNotification.claimed_at.isnot(None),
        )
        .scalar()
    )

    return int(count or 0)


def attention(business, now=None):
    """
    Real conditions that need a human. Nothing else.

    Every entry is derived from a query against actual state. Where a
    condition cannot be computed honestly — an order waiting "too
    long" with no stated preparation time — it is simply absent, and
    `capabilities` records that it was considered and why it is not
    shown.
    """

    moment = _as_aware(now or utcnow())
    business_id = business.id

    alerts = []
    capabilities = []

    waiting = _unacknowledged_orders(business_id)

    if waiting:
        alerts.append(_alert(
            "unacknowledged",
            SEVERITY_INFO,
            f"{waiting} order(s) not acknowledged",
            "These are visible to the customer and to the kitchen "
            "but nobody has accepted them yet.",
            count=waiting,
            link=f"/business/{business_id}/orders",
        ))

    overdue, threshold = _orders_waiting_too_long(business, moment)

    if overdue and threshold:
        alerts.append(_alert(
            "overdue",
            SEVERITY_WARNING,
            f"{overdue} order(s) waiting longer than {threshold} min",
            "Measured against the preparation time you set for this "
            "restaurant.",
            count=overdue,
            link=f"/business/{business_id}/orders",
        ))

    unpaid, unpaid_ids = _unpaid_closed_orders(business_id)

    if unpaid:
        alerts.append(_alert(
            "unpaid",
            SEVERITY_CRITICAL,
            f"{unpaid} completed order(s) were never paid",
            "The order reached the end of the workflow and no payment "
            "was recorded.",
            count=unpaid,
            link=(
                f"/business/{business_id}/orders"
                + (
                    f"?status=COMPLETED&payment=unpaid"
                    f"&order={','.join(str(i) for i in unpaid_ids)}"
                    if unpaid_ids else ""
                )
            ),
        ))

    failed = _failed_payments(business_id)

    if failed:
        alerts.append(_alert(
            "payment_failed",
            SEVERITY_CRITICAL,
            f"{failed} payment(s) failed",
            "A payment attempt was recorded as failed and needs to "
            "be retried or collected another way.",
            count=failed,
            link=f"/business/{business_id}/orders",
        ))

    low, low_total = _low_stock(business_id)

    if low_total:
        names = ", ".join(
            f"{item['name']} ({item['available']:g}"
            f"{(' ' + item['unit']) if item['unit'] else ''})"
            for item in low[:3]
        )

        alerts.append(_alert(
            "low_stock",
            SEVERITY_WARNING,
            f"{low_total} ingredient(s) at or below the low-stock "
            "threshold",
            names + ("…" if low_total > len(low) else ""),
            count=low_total,
        ))

    expired = _expired_pickup_codes(business_id, moment)

    if expired:
        alerts.append(_alert(
            "expired_pickup",
            SEVERITY_WARNING,
            f"{expired} pickup code(s) expired before collection",
            "Only the hash of a pickup code is kept, so the code "
            "cannot be shown again — it has to be reissued.",
            count=expired,
            link=f"/business/{business_id}/orders",
        ))

    pending = _pending_notifications(business_id)

    if pending:
        alerts.append(_alert(
            "notification_pending",
            SEVERITY_WARNING,
            f"{pending} customer notification(s) never went out",
            "Claimed for sending but not delivered. The customer may "
            "not know their order moved on.",
            count=pending,
        ))

    # Considered and deliberately not shown, so the absence is a
    # decision on the page rather than an oversight in it.
    if not getattr(business, "estimated_preparation_minutes", None):
        capabilities.append({
            "capability": "orders_waiting_too_long",
            "reason": (
                "No preparation time is set for this restaurant, so "
                "there is no honest threshold to call an order late "
                "against. Set one in settings and this alert appears."
            ),
        })

    capabilities.append({
        "capability": "new_customers_today",
        "reason": (
            "Customer rows carry no created_at column, so the number "
            "of customers who joined today cannot be computed from "
            "real data and is not shown."
        ),
    })

    capabilities.append({
        "capability": "restaurant_local_day",
        "reason": (
            "There is no timezone column on the restaurant, so "
            "today's figures use a UTC day boundary."
        ),
    })

    return {
        "alerts": alerts,
        "capabilities": capabilities,
        "critical": sum(
            1 for alert in alerts
            if alert["severity"] == SEVERITY_CRITICAL
        ),
    }


# ============================================================
# RECENT ACTIVITY
# ============================================================

ACTIVITY_LIMIT = 8


def recent_activity(business_id, now=None, limit=ACTIVITY_LIMIT):
    """
    The last things that actually happened, merged from the three
    tables that record events.

    Three capped queries and a sort in Python: the alternative is one
    query per source with no bound, or a union with per-source
    subqueries that is harder to read and no cheaper here.
    """

    moment = _as_aware(now or utcnow())

    events = []

    orders = (
        db.session.query(
            Order.id,
            Order.customer_name,
            Order.status,
            Order.payment_status,
            Order.total_price,
            Order.created_at,
            Order.cancelled_at,
        )
        .filter(
            Order.business_id == business_id,
            Order.status.notin_(_stored_values_for({lifecycle.STATUS_NEW})),
        )
        .order_by(Order.created_at.desc())
        .limit(limit)
        .all()
    )

    for row in orders:

        status = lifecycle.normalize_status(row.status) or ""

        events.append({
            "kind": "order",
            "at": _as_aware(
                row.cancelled_at or row.created_at
            ),
            "title": f"Order #{row.id} — {row.customer_name or 'customer'}",
            "detail": status.replace("_", " ").title() or row.status,
            "amount": round(float(row.total_price or 0.0), 2),
            "link": f"/business/{business_id}/orders",
        })

    conversations = (
        db.session.query(
            Conversation.id,
            Conversation.message,
            Conversation.created_at,
            Customer.id,
            Customer.name,
        )
        .join(
            Customer, Customer.id == Conversation.customer_id
        )
        .filter(
            Customer.business_id == business_id,
        )
        .order_by(Conversation.created_at.desc())
        .limit(limit)
        .all()
    )

    for row in conversations:

        events.append({
            "kind": "conversation",
            "at": _as_aware(row.created_at),
            "title": (
                f"Conversation with {row.name or 'a customer'}"
            ),
            "detail": (row.message or "")[:80],
            "amount": None,
            "link": f"/business/{business_id}/customer/{row.id}",
        })

    payments = (
        db.session.query(
            Order.id,
            Order.paid_at,
            Order.total_price,
            Order.payment_status,
        )
        .filter(
            Order.business_id == business_id,
            Order.paid_at.isnot(None),
        )
        .order_by(Order.paid_at.desc())
        .limit(limit)
        .all()
    )

    for row in payments:

        events.append({
            "kind": "payment",
            "at": _as_aware(row.paid_at),
            "title": f"Payment received for order #{row.id}",
            "detail": row.payment_status or PAID_PAYMENT_STATUS,
            "amount": round(float(row.total_price or 0.0), 2),
            "link": f"/business/{business_id}/orders",
        })

    events.sort(key=lambda event: event["at"] or moment, reverse=True)

    for event in events:
        event["age"] = relative_age(event["at"], moment)

    return events[:limit]


# ============================================================
# THE PAGE
# ============================================================

def _widget(name, function, *args, **kwargs):
    """
    Run one widget, and never let it take the page down with it.

    A dashboard is the first screen an owner opens; a single failing
    query turning it into a 500 loses every other real number on it.
    A widget that fails is reported as unavailable and the rest of the
    page renders.
    """

    try:
        return function(*args, **kwargs), None

    except Exception as exc:  # noqa: BLE001
        db.session.rollback()

        return None, str(exc)


def build_view(business, now=None):
    """
    Everything the dashboard template renders.

    Widgets are loaded independently so one failure degrades to "not
    available" instead of an error page.
    """

    moment = now or utcnow()
    business_id = business.id

    metrics, metrics_error = _widget(
        "today", today_metrics, business_id, moment
    )

    board, board_error = _widget(
        "live", live_board, business_id, moment
    )

    alerts, alerts_error = _widget(
        "attention", attention, business, moment
    )

    activity, activity_error = _widget(
        "activity", recent_activity, business_id, moment
    )

    return {
        "business": business,
        "metrics": metrics,
        "board": board,
        "attention": alerts,
        "activity": activity,
        "errors": {
            key: value
            for key, value in (
                ("today", metrics_error),
                ("live", board_error),
                ("attention", alerts_error),
                ("activity", activity_error),
            )
            if value
        },
    }