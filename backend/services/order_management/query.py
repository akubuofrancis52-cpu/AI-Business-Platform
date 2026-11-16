"""
Read side of the order management page.

Everything the restaurant's order list and order detail need to know,
derived from the database and nothing else.

What this module is responsible for
-----------------------------------
* Bounding. The old orders page did `Order.query.filter_by(...).all()`
  over a table that only ever grows, and then walked `order.items` for
  every card. A restaurant with a year of orders paid for that twice:
  an unbounded read, and one extra query per row. Here the row count
  is capped, the page size is capped, and item counts come from a
  single grouped query.

* Speaking the canonical vocabulary. `order.status` is a raw column
  holding either a canonical status or one of the legacy spellings
  written before the lifecycle existed. Filtering or counting on the
  literal "Pending" silently misses every canonical NEW row, which is
  how the previous page reported zero pending orders while the
  dashboard reported several. Every comparison here goes through the
  stored-value set derived from `lifecycle`, exactly as the Phase 1.4
  dashboard does.

* Refusing to guess. An unparseable status is not treated as NEW. It is
  reported as UNKNOWN so the operator sees that the row needs
  attention, instead of the row quietly appearing in the wrong bucket.

What this module deliberately does not do
-----------------------------------------
It never writes. No status, payment state or total is ever changed from
here; those go through `services.orders.lifecycle` via
`services.orders.staff_actions`, which validate the move.
"""

import math
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_

from database.db import db

from models.order import Order
from models.order_item import OrderItem
from models.order_notification import OrderNotification
from services.dashboard.service import _stored_values_for
from services.orders import lifecycle


# ============================================================
# BOUNDS
# ============================================================

#: One page of the order list. Large enough that a busy restaurant is
#: not paging constantly, small enough that the HTML stays sane.
PAGE_SIZE = 25

#: Hard ceiling on the page size a client may ask for. The page size
#: arrives in a query string, so without this a request for
#: `page_size=100000` reads the whole table.
MAX_PAGE_SIZE = 100

#: A search term longer than this is not a search, it is an attempt to
#: make the database compare every row against a huge string.
MAX_SEARCH_LENGTH = 120


# ============================================================
# PAYMENT STATE
# ============================================================

#: The payment states the system actually writes.
#:
#: `Order.mark_as_paid` and `mark_as_unpaid` are the only writers of
#: `payment_status`, and they use "Paid" and "Unpaid". "Failed" is
#: written by the payment provider callback path.
#:
#: There is deliberately no "Refunded" state here. Nothing in this
#: codebase performs a refund, so offering it as a filter would
#: promise a capability that does not exist — and, worse, an order that
#: had been paid and then cancelled would look identical to one that
#: had been paid and genuinely refunded. `payment_state()` reports
#: that distinction explicitly instead.
PAYMENT_PAID = "Paid"
PAYMENT_UNPAID = "Unpaid"
PAYMENT_FAILED = "Failed"
PAYMENT_PENDING = "Pending"

PAYMENT_STATES = (
    PAYMENT_PAID,
    PAYMENT_UNPAID,
    PAYMENT_FAILED,
    PAYMENT_PENDING,
)

#: Stored payment values, normalized for comparison. Compared
#: case-insensitively because the column is free text and has held
#: more than one casing over the system's life.
PAYMENT_FILTERS = {
    PAYMENT_PAID.lower(): PAYMENT_PAID,
    PAYMENT_UNPAID.lower(): PAYMENT_UNPAID,
    PAYMENT_FAILED.lower(): PAYMENT_FAILED,
    PAYMENT_PENDING.lower(): PAYMENT_PENDING,
}


# ============================================================
# STORED VALUE SETS
# ============================================================

#: Canonical statuses, plus every legacy spelling that normalizes to
#: one of them. This is what a status filter has to match against,
#: because the column holds raw strings.
STATUS_FILTER_VALUES = {
    status: _stored_values_for({status})
    for status in sorted(lifecycle.ALL_STATUSES)
}

#: The inverse: which canonical status a stored value means, or None
#: when the value cannot be read at all.
STORED_TO_CANONICAL = {}

for _canonical, _stored_values in STATUS_FILTER_VALUES.items():
    for _value in _stored_values:
        STORED_TO_CANONICAL[_value] = _canonical

del _canonical, _stored_values, _value

FULFILLMENT_FILTERS = {
    lifecycle.FULFILLMENT_DELIVERY.lower(): (
        lifecycle.FULFILLMENT_DELIVERY
    ),
    lifecycle.FULFILLMENT_PICKUP.lower(): lifecycle.FULFILLMENT_PICKUP,
}

SORT_NEWEST = "newest"
SORT_OLDEST = "oldest"

SORT_ORDERS = (SORT_NEWEST, SORT_OLDEST)


# ============================================================
# FILTER PARSING
# ============================================================

class OrderFilterError(Exception):
    """
    A filter value the reader cannot honour.

    Raised rather than silently ignored, because "show me failed
    payments" returning every payment would be a wrong answer rather
    than an empty one, and the operator would not know to distrust it.
    """

    def __init__(self, field, value, allowed):
        super().__init__(
            f"Unknown {field}: {value!r}. Expected one of "
            f"{sorted(allowed)}."
        )

        self.field = field
        self.value = value
        self.allowed = sorted(allowed)


def _clean_text(value, limit=None):
    """
    A trimmed single-line string, or None.

    Control characters are stripped rather than passed through: these
    values end up in HTML and in a LIKE pattern, and a newline in a
    search box should not silently become a different query.
    """

    if value is None:
        return None

    text = str(value).strip()

    if not text:
        return None

    text = re.sub(r"[\x00-\x1f\x7f]", " ", text).strip()

    if not text:
        return None

    if limit is not None:
        text = text[:limit]

    return text


def normalize_page_size(value):
    """
    A page size the reader will actually honour.

    Anything unparseable becomes the default rather than an error: a
    page size is a display preference, and refusing to show orders
    because someone typed `page_size=abc` helps nobody.
    """

    try:
        size = int(value)
    except (TypeError, ValueError):
        return PAGE_SIZE

    if size < 1:
        return PAGE_SIZE

    return min(size, MAX_PAGE_SIZE)


def parse_filters(args):
    """
    Turn query-string arguments into validated filters.

    Every value is normalized here so the query builder below can be
    trusted: by the time it runs, each filter is either a canonical
    value from the known set or absent.
    """

    status = _clean_text(args.get("status"))

    if status:
        canonical = STORED_TO_CANONICAL.get(
            status, lifecycle.normalize_status(status)
        )

        if canonical is None:
            raise OrderFilterError(
                "status",
                status,
                sorted(lifecycle.ALL_STATUSES),
            )

        status = canonical

    payment = _clean_text(args.get("payment"))

    if payment:
        resolved = PAYMENT_FILTERS.get(payment.lower())

        if resolved is None:
            raise OrderFilterError(
                "payment",
                payment,
                PAYMENT_STATES,
            )

        payment = resolved

    fulfillment = _clean_text(args.get("fulfillment"))

    if fulfillment:
        resolved = FULFILLMENT_FILTERS.get(fulfillment.lower())

        if resolved is None:
            raise OrderFilterError(
                "fulfillment",
                fulfillment,
                sorted(lifecycle.ALL_FULFILLMENT_METHODS),
            )

        fulfillment = resolved

    sort = _clean_text(args.get("sort"))

    if sort:
        resolved = sort.lower()

        if resolved not in SORT_ORDERS:
            raise OrderFilterError("sort", sort, SORT_ORDERS)

        sort = resolved

    return {
        "q": _clean_text(args.get("q"), MAX_SEARCH_LENGTH),
        "status": status,
        "payment": payment,
        "fulfillment": fulfillment,
        "date_from": _parse_date(args.get("date_from"), "date_from"),
        "date_to": _parse_date(args.get("date_to"), "date_to"),
        "sort": sort or SORT_NEWEST,
        "page": _parse_page(args.get("page")),
        # Without this the page size a caller asks for is dropped on
        # the floor and list_orders always reads the default page. It is
        # normalized (and capped) here so the query builder can trust it.
        "page_size": normalize_page_size(args.get("page_size")),
    }


def _parse_page(value):
    try:
        page = int(value)
    except (TypeError, ValueError):
        return 1

    if page < 1:
        return 1

    return page


def _parse_date(value, field):
    """
    A `YYYY-MM-DD` boundary, or None.

    Both ends of a date filter are inclusive, and the comparison runs
    against naive UTC because `order.created_at` is a naive column on
    both backends.
    """

    text = _clean_text(value)

    if not text:
        return None

    try:
        parsed = datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        raise OrderFilterError(
            field,
            value,
            ("YYYY-MM-DD",),
        )

    return parsed


# ============================================================
# QUERY BUILDING
# ============================================================

def _search_predicate(term):
    """
    Match a search term against the columns a staff member can see.

    Deliberately narrow: id, customer name and phone. The phone match
    is what makes "find the order for this number" work, and it is
    scoped to this restaurant's rows by the caller, so it cannot be
    used to confirm that a number ordered elsewhere.

    The id column is matched as text as well as by number, because an
    operator looking for "#4821" is looking for `4821`, and the stored
    id is an integer.
    """

    escaped = (
        term.replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )

    pattern = f"%{escaped}%"

    clauses = [
        Order.customer_name.ilike(pattern, escape="\\"),
        Order.customer_phone.ilike(pattern, escape="\\"),
    ]

    stripped = term.lstrip("#").strip()

    if stripped.isdigit():
        clauses.append(Order.id == int(stripped))

    return or_(*clauses)


def build_order_query(business_id, filters):
    """
    The base query for one restaurant's order list.

    The tenant filter is the very first predicate and is never
    optional: every caller passes a business id derived from the
    session, and there is no signature by which a caller can ask for
    "all orders".
    """

    query = db.session.query(Order).filter(
        Order.business_id == business_id
    )

    term = filters.get("q")

    if term:
        query = query.filter(_search_predicate(term))

    status = filters.get("status")

    if status:
        query = query.filter(
            Order.status.in_(STATUS_FILTER_VALUES[status])
        )

    payment = filters.get("payment")

    if payment:
        query = query.filter(
            func.lower(Order.payment_status) == payment.lower()
        )

    fulfillment = filters.get("fulfillment")

    if fulfillment:
        query = query.filter(
            func.upper(func.trim(Order.fulfillment_method))
            == fulfillment
        )

    date_from = filters.get("date_from")

    if date_from is not None:
        query = query.filter(Order.created_at >= date_from)

    date_to = filters.get("date_to")

    if date_to is not None:
        # Inclusive of the whole day the operator named.
        query = query.filter(
            Order.created_at < date_to + timedelta(days=1)
        )

    if filters.get("sort") == SORT_OLDEST:
        return query.order_by(
            Order.created_at.asc().nulls_last(),
            Order.id.asc(),
        )

    return query.order_by(
        Order.created_at.desc().nulls_last(),
        Order.id.desc(),
    )


def _item_counts(business_id, order_ids):
    """
    Item totals for a page of orders, in one query.

    The previous page walked `order.items` per card, which is one query
    per row. This is the same shape the Phase 1.4 dashboard uses for
    its board.

    The join to `Order` is what keeps the aggregate inside the
    authorized tenant: `order_ids` is already tenant-scoped, but the
    business predicate is applied here too so a caller that passed ids
    from more than one restaurant still cannot read across the boundary.
    """

    if not order_ids:
        return {}

    rows = (
        db.session.query(
            OrderItem.order_id,
            func.coalesce(func.sum(OrderItem.quantity), 0),
        )
        .join(Order, OrderItem.order_id == Order.id)
        .filter(
            Order.business_id == business_id,
            OrderItem.order_id.in_(order_ids),
        )
        .group_by(OrderItem.order_id)
        .all()
    )

    counts = dict(rows)

    return {
        order_id: int(counts.get(order_id, 0) or 0)
        for order_id in order_ids
    }


def _items_for_orders(business_id, order_ids):
    """
    The item lines for a page of orders, in one query.

    The list shows each line the customer ordered, so the rows are
    needed, not just a count. They are fetched for the whole page in a
    single `IN (...)` query and grouped in Python, which is what keeps
    the page free of one query per card.

    Scoped to the business for the same reason as `_item_counts`: the
    join makes the tenant boundary part of the query itself rather than
    an assumption about the caller.
    """

    if not order_ids:
        return {}

    rows = (
        db.session.query(OrderItem)
        .join(Order, OrderItem.order_id == Order.id)
        .filter(
            Order.business_id == business_id,
            OrderItem.order_id.in_(order_ids),
        )
        .order_by(
            OrderItem.order_id.asc(),
            OrderItem.id.asc(),
        )
        .all()
    )

    grouped = {order_id: [] for order_id in order_ids}

    for item in rows:
        grouped.setdefault(item.order_id, []).append(
            _order_line(item)
        )

    return grouped


def order_card(order, item_count, now=None):
    """
    One row of the order list.

    The canonical status is read through `normalize_status`, so a
    legacy row is presented in the state it means rather than as the
    raw string it happens to hold. A status that cannot be read at all
    is reported as UNKNOWN and is not folded into a neighbouring
    bucket.
    """

    canonical = lifecycle.normalize_status(order.status)

    fulfillment = order.normalized_fulfillment_method

    created_at = order.created_at

    if created_at is not None and created_at.tzinfo is not None:
        created_at = created_at.astimezone(
            timezone.utc
        ).replace(tzinfo=None)

    paid_at = order.paid_at

    if paid_at is not None and paid_at.tzinfo is not None:
        paid_at = paid_at.astimezone(
            timezone.utc
        ).replace(tzinfo=None)

    return {
        "id": order.id,
        "reference": f"#{order.id}",
        "customer_name": (
            order.customer_name or "Unknown customer"
        ),
        # Staff need the number to find a customer; it is shown in full
        # on the detail page, where the reader has already been
        # authorized for this order.
        "customer_phone": order.customer_phone or "",
        "status": canonical,
        "status_raw": order.status,
        "status_label": (
            (canonical or order.status or "UNKNOWN")
            .replace("_", " ")
            .title()
        ),
        "status_readable": canonical is not None,
        "payment_status": payment_state(order),
        "payment_status_label": (
            order.payment_status or PAYMENT_UNPAID
        ),
        # The payment facts the list card shows beside the state. They
        # are read off the row that was already loaded, so carrying them
        # costs no extra query.
        "payment_method": order.payment_method,
        "payment_transaction_id": order.payment_transaction_id,
        "paid_at": paid_at,
        "fulfillment": fulfillment,
        "fulfillment_label": (fulfillment or "").title() or "Unset",
        "total": round(float(order.total_price or 0.0), 2),
        "item_count": int(item_count or 0),
        "created_at": created_at,
        "age": _relative_age(created_at, now),
    }


def _relative_age(created_at, now=None):
    """
    How long ago an order arrived, as a short phrase.

    Same convention as the dashboard's `relative_age`, so an order
    reads the same way on both screens.
    """

    if created_at is None:
        return ""

    reference = now or datetime.now(timezone.utc)

    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)

    moment = (
        created_at.replace(tzinfo=timezone.utc)
        if created_at.tzinfo is None
        else created_at.astimezone(timezone.utc)
    )

    seconds = (reference - moment).total_seconds()

    if seconds < 0:
        return "just now"

    if seconds < 60:
        return "just now"

    minutes = int(seconds // 60)

    if minutes < 60:
        return f"{minutes} min ago"

    hours = int(minutes // 60)

    if hours < 24:
        return f"{hours} h ago"

    days = int(hours // 24)

    if days < 30:
        return f"{days} d ago"

    return created_at.strftime("%d %b %Y")


def payment_state(order):
    """
    What can honestly be said about this order's money.

    Returns one of the four states the system actually writes. There is
    no "Refunded": this codebase has no refund path, so reporting one
    would be inventing a fact. `refund_state()` is where that question
    is answered honestly.
    """

    raw = (order.payment_status or "").strip()

    if not raw:
        return PAYMENT_UNPAID

    lowered = raw.lower()

    for state in PAYMENT_STATES:
        if lowered == state.lower():
            return state

    # An unrecognised value is passed through rather than coerced. The
    # operator should see what is stored.
    return raw


def refund_state(order):
    """
    The truthful answer to "was this money returned?".

    Always "not refunded", with the reason, because no code path in
    this system issues a refund. A cancelled order that was paid is
    money the restaurant still holds: that is an operational fact the
    owner needs to see, and it is the opposite of a refund.

    Returning a real value here requires a provider-confirmed refund
    to be recorded first; that is follow-up work, not something to
    infer from a cancelled status.
    """

    if payment_state(order) == PAYMENT_PAID:
        return {
            "refunded": False,
            "reason": (
                "Payment was received and no refund has been issued. "
                "Cancelling an order does not return the money."
            ),
            "requires_action": True,
        }

    return {
        "refunded": False,
        "reason": (
            "No payment was received, so there is nothing to refund."
        ),
        "requires_action": False,
    }


def list_orders(business_id, filters):
    """
    One page of this restaurant's orders.

    Returns the rows, the pagination state, and the totals the page
    header shows. The counts are for the *filtered* set, computed in
    the database, so they do not drift from what the list shows.
    """

    query = build_order_query(business_id, filters)

    total = query.order_by(None).count()

    page_size = normalize_page_size(filters.get("page_size"))
    page = max(int(filters.get("page") or 1), 1)

    page_count = max(int(math.ceil(total / page_size)), 1)

    # A page number past the end shows the last page rather than an
    # empty list, because "no results" and "you scrolled too far" are
    # different situations and an operator paging back needs the rows.
    if page > page_count:
        page = page_count

    orders = (
        query.limit(page_size)
        .offset((page - 1) * page_size)
        .all()
    )

    order_ids = [order.id for order in orders]

    counts = _item_counts(business_id, order_ids)

    items_by_order = _items_for_orders(business_id, order_ids)

    now = datetime.now(timezone.utc)

    cards = []

    for order in orders:
        card = order_card(order, counts.get(order.id, 0), now)

        # The lines shown on the card, loaded for the whole page in one
        # query. A card without lines gets an empty list rather than a
        # missing key, so the template never has to guard the type.
        card["items"] = items_by_order.get(order.id, [])

        cards.append(card)

    return {
        "orders": cards,
        "total": total,
        "page": page,
        "page_size": page_size,
        "page_count": page_count,
        "has_previous": page > 1,
        "has_next": page < page_count,
        "previous_page": max(page - 1, 1),
        "next_page": min(page + 1, page_count),
        "counts": status_counts(business_id),
        "payment_counts": payment_counts(business_id),
        "filters": filters,
        "has_filters": any(
            filters.get(key)
            for key in (
                "q",
                "status",
                "payment",
                "fulfillment",
                "date_from",
                "date_to",
            )
        ),
    }


def payment_counts(business_id):
    """
    How many orders this restaurant holds in each payment state.

    A bounded, business-scoped aggregate so the list header can show a
    truthful paid/unpaid split over the whole restaurant rather than
    over the one page that happens to be on screen. Only the states the
    system actually writes are counted; an unrecognised stored value is
    reported as UNKNOWN, exactly as `status_counts` does.
    """

    rows = (
        db.session.query(
            Order.payment_status,
            func.count(Order.id),
        )
        .filter(Order.business_id == business_id)
        .group_by(Order.payment_status)
        .all()
    )

    counts = {state: 0 for state in PAYMENT_STATES}
    counts["UNKNOWN"] = 0

    by_lower = {
        state.lower(): state
        for state in PAYMENT_STATES
    }

    for raw, count in rows:
        matched = by_lower.get(
            (raw or "").strip().lower()
        )

        key = matched if matched is not None else "UNKNOWN"

        counts[key] = counts.get(key, 0) + int(count or 0)

    return counts



def status_counts(business_id):
    """
    How many orders this restaurant holds in each canonical state.

    Read from the database rather than counted in the template over the
    rows that happen to be on screen. The previous page counted the
    literal strings "Pending" and "Preparing", so a restaurant using
    the canonical vocabulary — which is everything written through the
    lifecycle — saw zeros on every tile.
    """

    rows = (
        db.session.query(Order.status, func.count(Order.id))
        .filter(Order.business_id == business_id)
        .group_by(Order.status)
        .all()
    )

    counts = {status: 0 for status in lifecycle.ALL_STATUSES}
    counts["UNKNOWN"] = 0

    for raw, count in rows:
        canonical = STORED_TO_CANONICAL.get(
            raw, lifecycle.normalize_status(raw)
        )

        key = canonical if canonical is not None else "UNKNOWN"

        counts[key] = counts.get(key, 0) + int(count or 0)

    return counts


def order_detail(business_id, order_id):
    """
    Everything one order detail page shows.

    Returns None when the order does not exist *for this restaurant*.
    That is the same answer as "no such order", deliberately: telling
    a caller that the id exists but belongs to someone else confirms
    the id is real, which is the one thing the tenant filter exists to
    withhold.
    """

    order = (
        db.session.query(Order)
        .filter(
            Order.id == order_id,
            Order.business_id == business_id,
        )
        .first()
    )

    if order is None:
        return None

    items = (
        db.session.query(OrderItem)
        .filter(OrderItem.order_id == order.id)
        .order_by(OrderItem.id.asc())
        .all()
    )

    lines = [_order_line(item) for item in items]

    subtotal = sum(line["subtotal"] for line in lines)

    delivery_fee = (
        float(order.delivery_fee or 0.0)
        if order.delivery_fee is not None
        else None
    )

    # `total_price` is what the customer was charged and is stored on
    # the order. It is the authoritative figure. The sum of the lines
    # is reported beside it so a discrepancy is visible rather than
    # hidden: this page must not quietly present a recomputed number as
    # the real one.
    recorded_total = round(float(order.total_price or 0.0), 2)

    payment_reference = (
        order.payment_transaction_id or order.payment_token or None
    )

    detail = {
        "order": order,
        "card": order_card(
            order,
            sum(line["quantity"] for line in lines),
        ),
        "lines": lines,
        "subtotal": round(subtotal, 2),
        "delivery_fee": delivery_fee,
        # There is no discount column on the order, so this is None
        # rather than a fabricated 0.00.
        "discount": None,
        "recorded_total": recorded_total,
        "totals_agree": abs(
            recorded_total - round(subtotal + (delivery_fee or 0.0), 2)
        ) < 0.01,
        "payment": {
            "state": payment_state(order),
            "raw_status": order.payment_status,
            "method": order.payment_method,
            "reference": payment_reference,
            "paid_at": order.paid_at,
            "token": order.payment_token,
        },
        "refund": refund_state(order),
        "fulfillment": {
            "method": order.normalized_fulfillment_method,
            "address": order.delivery_address,
            "notes": order.delivery_notes,
            "requested_pickup_time": order.requested_pickup_time,
        },
        "customer_notes": order.delivery_notes,
        "timestamps": _timestamps(order),
        "rejection": _rejection(order),
        "notifications": _notifications(order),
        "pickup": _pickup(order),
    }

    return detail


def _order_line(item):
    """
    One order line.

    Only fields that were persisted are rendered. There is no
    reconstruction here: a modifier or variant that was never stored
    cannot be recovered from the item name, and inventing one would
    show the kitchen a selection the customer never made.
    """

    quantity = int(item.quantity or 0)
    price = float(item.price or 0.0)
    subtotal = (
        float(item.subtotal)
        if item.subtotal is not None
        else round(price * quantity, 2)
    )

    return {
        "id": item.id,
        "name": item.name,
        "quantity": quantity,
        "price": round(price, 2),
        # Stored rather than derived when present, so the page shows
        # what was recorded.
        "subtotal": round(subtotal, 2),
        "notes": getattr(item, "notes", None),
    }


def _timestamps(order):
    """
    When the order reached each state it has reached.

    Only statuses that were actually reached appear. The column for a
    state the order never entered stays empty and is simply absent
    here, rather than being rendered as a real time.
    """

    fields = lifecycle.status_timestamp_fields()

    rows = []
    previous = order.created_at

    for status in (
        lifecycle.STATUS_ACCEPTED,
        lifecycle.STATUS_PREPARING,
        lifecycle.STATUS_READY,
        lifecycle.STATUS_READY_FOR_PICKUP,
        lifecycle.STATUS_OUT_FOR_DELIVERY,
        lifecycle.STATUS_DELIVERED,
        lifecycle.STATUS_PICKED_UP,
        lifecycle.STATUS_COMPLETED,
        lifecycle.STATUS_CANCELLED,
    ):
        value = getattr(order, fields[status], None)

        if value is None:
            continue

        rows.append({
            "status": status,
            "label": status.replace("_", " ").title(),
            "at": value,
            "elapsed": _elapsed(previous, value),
        })

        previous = value

    return rows


def _elapsed(previous, value):
    if previous is None or value is None:
        return ""

    try:
        seconds = (value - previous).total_seconds()
    except TypeError:
        return ""

    if seconds < 0:
        return ""

    if seconds < 60:
        return f"{int(seconds)}s"

    minutes = int(seconds // 60)

    if minutes < 60:
        return f"{minutes}m"

    return f"{int(minutes // 60)}h"


def _rejection(order):
    """
    The reason a restaurant gave, when it gave one.

    The reason code was chosen by staff through a closed set, so it is
    trustworthy. The free-text note beside it was written by a person
    too, and is shown as written.
    """

    if not order.rejection_reason:
        return None

    return {
        "reason": order.rejection_reason,
        "label": order.rejection_reason.replace("_", " ").title(),
        "note": order.rejection_note,
        "at": order.rejected_at,
    }


def _notifications(order):
    """
    Notifications recorded against this order, newest first.

    This is the history the existing schema keeps: a row per thing
    the system told someone about this order.
    """

    rows = (
        db.session.query(OrderNotification)
        .filter(OrderNotification.order_id == order.id)
        .order_by(OrderNotification.id.desc())
        .limit(50)
        .all()
    )

    return [
        {
            "channel": row.channel,
            "kind": row.notification_type,
            "status": row.status,
            "at": row.created_at,
            "error": row.error_message,
        }
        for row in rows
    ]


def _pickup(order):
    """
    Pickup-code facts for this order.

    The plaintext code is never rendered here: only its hash is
    stored, and it is shown once at the moment it is issued. Reporting
    that a code exists is what the detail page needs; the code itself
    comes from the action that issued it.
    """

    return {
        "code_issued": order.pickup_code_hash is not None,
        "expires_at": order.pickup_code_expires_at,
        "verified_at": order.pickup_verified_at,
        "verified_by": order.pickup_verified_by,
    }


# ============================================================
# AVAILABLE ACTIONS
# ============================================================

#: The actions this page offers, with the button text and the class
#: used to style them. Derived from the action names the existing
#: `staff_actions` layer already dispatches, so there is no second
#: vocabulary to keep in step with the lifecycle.
ACTION_LABELS = {
    "ACCEPT": "Accept order",
    "START_PREPARING": "Start preparing",
    "MARK_READY": "Mark ready",
    "MARK_READY_FOR_PICKUP": "Ready for pickup",
    "OUT_FOR_DELIVERY": "Out for delivery",
    "DELIVERED": "Mark delivered",
    "COMPLETE": "Complete",
    "VERIFY_PICKUP": "Verify pickup",
}

#: Actions that must not be offered as a bare button.
#:
#: REJECT needs a reason the restaurant chose, so it is presented as
#: its own form rather than folded into the button row. VERIFY_PICKUP
#: needs a code, for the same reason.
NEEDS_INPUT = frozenset({"REJECT", "VERIFY_PICKUP"})


def available_actions(business_id, order):
    """
    The buttons this order may show right now.

    Comes from `staff_actions.available_actions_for`, which derives
    them from the lifecycle table rather than from a hand-written list,
    so a button for an illegal move cannot appear here. Cancellation
    is added on the same basis: `can_cancel` is the single predicate
    that answers it, and it is false for terminal orders.

    Nothing here mutates anything. The endpoint re-validates; a button
    that is visible is not a promise that the request will succeed.
    """

    from services.orders.staff_actions import (
        available_actions_for,
    )

    actions = list(available_actions_for(order))

    if lifecycle.can_cancel(order.status):
        actions.append("REJECT")

    return [
        {
            "name": action,
            "label": ACTION_LABELS.get(
                action, action.replace("_", " ").title()
            ),
            "needs_input": action in NEEDS_INPUT,
        }
        for action in actions
    ]