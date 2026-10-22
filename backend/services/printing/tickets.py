"""
Printer/POS integration boundary.

The engine is a renderer, not a source of truth.

Nothing in this package decides what an order is, what it costs, or
whether it was paid. It reads an Order that is already authoritative
and produces a document. If a printer is unplugged, misconfigured, or
unsupported, the order is unaffected - a missed ticket is an
operational problem, not a reason to change order state.

Two documents, deliberately not the same
-----------------------------------------
A kitchen ticket answers "what must be cooked, and who is it for". A
customer receipt answers "what did you pay for". They overlap and
they are not the same document:

  * the kitchen ticket carries quantities, fulfillment, the address or
    "COLLECTION", and the notes the kitchen needs. It does not carry
    a price breakdown or a total.
  * the receipt carries the itemised money and the payment status. It
    does not carry the delivery address or kitchen notes.

Printing one document for both purposes leaks internal cost and margin
to the customer, or leaves the kitchen without the address.

Adapter boundary
----------------
`PrinterAdapter` is the seam. It knows how to move bytes to a device
and nothing else. `build_kitchen_ticket()` and `build_customer_receipt()`
know how to turn an order into a document and nothing else.

No adapter is implemented in this phase, and none should be until
there is hardware to test against. The payload builders and the
adapter contract are tested with a recording adapter; claiming that
ESC/POS output works on a real thermal printer without a real thermal
printer would be inventing a result.
"""

import logging

from database.db import db

from services.orders.lifecycle import (
    FULFILLMENT_DELIVERY,
    FULFILLMENT_PICKUP,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_NEW,
    STATUS_PICKED_UP,
    STATUS_READY,
    STATUS_READY_FOR_PICKUP,
    normalize_status,
    utcnow,
)


logger = logging.getLogger(__name__)


# ============================================================
# DOCUMENT TYPES
# ============================================================

DOCUMENT_KITCHEN_TICKET = "KITCHEN_TICKET"
DOCUMENT_CUSTOMER_RECEIPT = "CUSTOMER_RECEIPT"

DOCUMENT_TYPES = frozenset({
    DOCUMENT_KITCHEN_TICKET,
    DOCUMENT_CUSTOMER_RECEIPT,
})


# ============================================================
# ADAPTER CONTRACT
# ============================================================

class PrinterAdapter:
    """
    The seam every printer integration implements.

    Subclasses translate a rendered document into whatever their
    device speaks. They must not:

      * read or write Order rows,
      * decide order state,
      * decide whether an order "should" be printed.

    Those decisions belong to the caller. An adapter that queries the
    database becomes a second source of truth the moment two adapters
    disagree.
    """

    #: Stable identifier for this adapter, e.g. "escpos-network".
    name = "abstract"

    def available(self):
        """
        Can this adapter currently print?

        Checked before every send so a disconnected printer produces a
        clear "printer unavailable" result rather than a traceback
        from deep inside a transport.
        """

        raise NotImplementedError

    def render(self, document):
        """
        Turn a document dict into device-ready bytes or text.

        `document` is one of the outputs of build_kitchen_ticket() or
        build_customer_receipt().
        """

        raise NotImplementedError

    def send(self, document):
        """
        Render and transmit. Returns True only when the device
        acknowledged.
        """

        raise NotImplementedError


class NullPrinterAdapter(PrinterAdapter):
    """
    Records what it was asked to print and reports success.

    Used by the test suite and by a restaurant with no printer
    configured, so the print path can be exercised end to end without
    pretending hardware exists.
    """

    name = "null"

    def __init__(self):
        self.jobs = []

    def available(self):
        return True

    def render(self, document):
        return repr(document)

    def send(self, document):
        self.jobs.append(document)
        return True


# ============================================================
# DOCUMENT BUILDING
# ============================================================

def _money(value):
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _lines(order):
    return [
        {
            "name": item.name,
            "quantity": int(item.quantity or 0),
            "unit_price": _money(item.price),
            "line_total": _money(item.subtotal),
        }
        for item in order.items
    ]


def build_kitchen_ticket(order):
    """
    What the kitchen must produce.

    Deliberately excluded: prices, totals, and payment status. The
    person cooking does not need the margin, and a ticket with a total
    on it tends to end up in front of a customer.

    Deliberately included: fulfillment, because a collection order and
    a delivery order are different jobs, and the address, because
    somebody has to drive it there.
    """

    fulfillment = order.normalized_fulfillment_method
    status = normalize_status(order.status)

    if fulfillment == FULFILLMENT_PICKUP:
        fulfillment_block = {
            "method": FULFILLMENT_PICKUP,
            "instruction": "COLLECTION - do not send out",
            "address": None,
            "awaiting_code": (
                status == STATUS_READY_FOR_PICKUP
            ),
            "requested_pickup_time": (
                order.requested_pickup_time.isoformat()
                if order.requested_pickup_time
                else None
            ),
        }
    else:
        fulfillment_block = {
            "method": FULFILLMENT_DELIVERY,
            "instruction": "DELIVERY",
            "address": order.delivery_address,
            "delivery_notes": order.delivery_notes,
            "awaiting_code": False,
            "requested_pickup_time": None,
        }

    return {
        "document_type": DOCUMENT_KITCHEN_TICKET,
        "order_id": order.id,
        "reference": f"#{order.id}",
        "business_name": (
            order.business.name
            if order.business
            else None
        ),
        "status": status,
        "created_at": (
            order.created_at.isoformat()
            if order.created_at
            else None
        ),
        # Quantities and names only. No money anywhere in this
        # document.
        "items": [
            {
                "name": item["name"],
                "quantity": item["quantity"],
            }
            for item in _lines(order)
        ],
        "fulfillment": fulfillment_block,
        "customer": {
            "name": order.customer_name,
            # The kitchen needs a number for the "customer is outside
            # asking" case. It is the one piece of customer contact
            # data a kitchen ticket legitimately carries.
            "phone": order.customer_phone,
        },
        "notes": (
            order.delivery_notes
            if fulfillment == FULFILLMENT_DELIVERY
            else order.fulfillment_notes
        ),
    }


def build_customer_receipt(order):
    """
    What the customer paid or owes.

    Deliberately excluded: the delivery address, kitchen notes, and any
    internal status detail. A customer does not need the driver's
    instructions.

    Payment status is included because it is the single fact a receipt
    exists to communicate.
    """

    lines = _lines(order)

    return {
        "document_type": DOCUMENT_CUSTOMER_RECEIPT,
        "order_id": order.id,
        "reference": f"#{order.id}",
        "business_name": (
            order.business.name
            if order.business
            else None
        ),
        "issued_at": utcnow().isoformat(),
        "customer": {
            "name": order.customer_name,
        },
        "items": [
            {
                "name": item["name"],
                "quantity": item["quantity"],
                "unit_price": item["unit_price"],
                "line_total": item["line_total"],
            }
            for item in lines
        ],
        "subtotal": sum(
            item["line_total"] for item in lines
        ),
        "delivery_fee": (
            _money(order.delivery_fee)
            if order.delivery_fee is not None
            else None
        ),
        "total": _money(order.total_price),
        "payment_status": order.payment_status,
        "payment_method": order.payment_method,
        "paid_at": (
            order.paid_at.isoformat()
            if order.paid_at
            else None
        ),
        "fulfillment_method": (
            order.normalized_fulfillment_method
        ),
    }


def build_document(order, document_type):
    """
    Dispatch to the right builder.

    One entry point so the station can ask for "whatever this order
    needs printed" without knowing the two document types apart.
    """

    if document_type == DOCUMENT_KITCHEN_TICKET:
        return build_kitchen_ticket(order)

    if document_type == DOCUMENT_CUSTOMER_RECEIPT:
        return build_customer_receipt(order)

    raise ValueError(
        f"Unknown print document type: {document_type!r}. "
        f"Expected one of {sorted(DOCUMENT_TYPES)}."
    )


# ============================================================
# PRINT JOBS
# ============================================================

#: Which statuses justify a kitchen ticket.
#
#: A ticket is printed when the kitchen should start, and reprinted if
#: the order is cancelled while it is still in progress. Printing for
#: CANCELLED is deliberate: a ticket already on the rail must be
#: crossed off, or the food gets made for an order nobody is paying
#: for.
KITCHEN_TICKET_STATUSES = frozenset({
    "ACCEPTED",
    "PREPARING",
    "READY",
    "READY_FOR_PICKUP",
    "OUT_FOR_DELIVERY",
    "CANCELLED",
})


def should_print_kitchen_ticket(order):
    return (
        normalize_status(order.status)
        in KITCHEN_TICKET_STATUSES
    )


def print_document(order, document_type, adapter):
    """
    Build and send one document.

    Returns a result dict. A failure is reported, never raised into
    the caller: printing is downstream of an order that has already
    been decided, and a printer failure must not roll that back.
    """

    document = build_document(order, document_type)

    if not adapter.available():
        logger.warning(
            "[PRINT] adapter=%s unavailable; order=%s "
            "document=%s was NOT printed. The order is unaffected.",
            getattr(adapter, "name", "?"),
            order.id,
            document_type,
        )

        return {
            "printed": False,
            "reason": "adapter_unavailable",
            "document": document,
        }

    try:
        sent = bool(adapter.send(document))
    except Exception:
        logger.exception(
            "[PRINT] adapter=%s raised for order=%s "
            "document=%s; the order is unaffected.",
            getattr(adapter, "name", "?"),
            order.id,
            document_type,
        )

        return {
            "printed": False,
            "reason": "adapter_error",
            "document": document,
        }

    logger.info(
        "[PRINT] adapter=%s order=%s document=%s sent=%s",
        getattr(adapter, "name", "?"),
        order.id,
        document_type,
        sent,
    )

    return {
        "printed": sent,
        "reason": None if sent else "adapter_rejected",
        "document": document,
    }


def print_kitchen_ticket_for_order(order, adapter):
    """
    Print a kitchen ticket if this order's status calls for one.

    The status check is here, not in the caller, so every caller gets
    the same answer about whether a ticket is due.
    """

    if not should_print_kitchen_ticket(order):
        return {
            "printed": False,
            "reason": "status_does_not_call_for_a_ticket",
            "document": None,
        }

    return print_document(
        order,
        DOCUMENT_KITCHEN_TICKET,
        adapter,
    )
