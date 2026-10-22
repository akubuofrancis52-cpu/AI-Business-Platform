"""
Durable record of failed pickup-code attempts.

An unbounded guess at a 4-digit code is 10,000 tries. At the speed a
human can type into a tablet that is a few minutes, so the limit is
not primarily anti-brute-force: it exists so a customer standing at
the counter, or a bored child with the tablet, cannot burn through
every code on the board and lock the restaurant out of its own
pickups.

Only FAILED attempts are recorded. A correct code is recorded on the
order itself (`pickup_verified_at`), so a successful verification is
already one-time by construction and does not need a row here.
"""

from datetime import datetime, timezone

from database.db import db


class PickupAttempt(db.Model):

    __tablename__ = "pickup_attempt"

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

    station_id = db.Column(
        db.String(64),
        nullable=True,
    )

    #: Who was standing at the counter, when this exists. Free text so
    #: a future staff-roles table can fill it without another
    #: migration.
    actor = db.Column(
        db.String(150),
        nullable=True,
    )

    #: NEVER the attempted code. Only the fact that a wrong code was
    #: entered, so a support investigation cannot recover customer
    #: secrets from this table.
    succeeded = db.Column(
        db.Boolean,
        nullable=False,
        default=False,
    )

    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        index=True,
    )

    order = db.relationship(
        "Order",
        backref=db.backref(
            "pickup_attempts",
            lazy=True,
            cascade="all, delete-orphan",
        ),
    )

    def __repr__(self):
        return (
            f"<PickupAttempt order={self.order_id} "
            f"succeeded={self.succeeded}>"
        )
