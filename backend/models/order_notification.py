"""
Durable ledger of customer notifications already attempted.

The problem this solves: WhatsApp delivery is not transactional with
the database. An order can be ACCEPTED and committed, and then the
notification can fail, time out, or be dropped. If "notify" lives
only in the request handler, three things go wrong:

  * a retry of the same turn sends the message a second time,
  * a crash between commit and send silently loses the message
    forever, and
  * there is no way to answer "did the customer actually get told?"

So the intent to notify is recorded in the SAME transaction as the
business effect, exactly like models/turn_effect.py does for inbound
message effects. UNIQUE(order_id, event) is the authority on whether
the event has already been claimed.

A row here means "this event will be, or has been, attempted". It is
inserted BEFORE the send. The send itself is outside the order
transaction, and its failure never rolls the order back.
"""

from datetime import datetime, timezone

from sqlalchemy import UniqueConstraint

from database.db import db


ORDER_NOTIFICATION_UNIQUE_CONSTRAINT = (
    "uq_order_notification_order_event"
)


class OrderNotification(db.Model):

    __tablename__ = "order_notification"

    __table_args__ = (
        UniqueConstraint(
            "order_id",
            "event",
            name=ORDER_NOTIFICATION_UNIQUE_CONSTRAINT,
        ),
    )

    id = db.Column(
        db.Integer,
        primary_key=True,
    )

    order_id = db.Column(
        db.Integer,
        db.ForeignKey("order.id"),
        nullable=False,
        index=True,
    )

    business_id = db.Column(
        db.Integer,
        db.ForeignKey("business.id"),
        nullable=False,
        index=True,
    )

    #: The business event name, e.g. "OrderAccepted". This is the
    #: idempotency key: one row per event per order, forever.
    event = db.Column(
        db.String(50),
        nullable=False,
    )

    #: Set once the notification has actually been delivered. NULL
    #: with a non-null `claimed_at` means "claimed, delivery not yet
    #: confirmed" - which is a real, retryable state, not an error.
    delivered_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    #: Set when a delivery attempt definitively failed. Kept distinct
    #: from "not attempted" so an operator can see the difference
    #: between a quiet order and a broken notification path.
    failed_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    failure_detail = db.Column(
        db.String(255),
        nullable=True,
    )

    #: Number of attempts made, for observability. Not used to decide
    #: whether to retry; the unique constraint does that.
    attempts = db.Column(
        db.Integer,
        nullable=False,
        default=0,
    )

    claimed_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    order = db.relationship(
        "Order",
        backref=db.backref(
            "notifications",
            lazy=True,
            cascade="all, delete-orphan",
        ),
    )

    def __repr__(self):
        return (
            f"<OrderNotification order={self.order_id} "
            f"event={self.event}>"
        )
