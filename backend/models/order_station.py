"""
A restaurant tablet, kept plugged in and open during business hours.

This is the restaurant's PRIMARY order notification surface. It is
deliberately not the owner's personal phone: the phone can be off,
out of charge, or in another city, and none of those should be able
to silence an incoming order.

Each physical tablet registers once and receives a stable station_id.
The station then heartbeats, and the backend derives ONLINE/OFFLINE
from `last_seen_at` rather than from an explicit flag that could get
stuck saying "online" on a tablet that was unplugged.

No station identity is inferred from a phone number or an IP address.
Both change. The station id is issued by this backend.
"""

from datetime import datetime, timezone

from database.db import db


#: A station that has not sent a heartbeat within this many seconds is
#: treated as offline. The tablet heartbeats roughly every 30 seconds,
#: so three missed beats is a deliberate margin rather than a tight
#: threshold that would flap on a slow network.
HEARTBEAT_TIMEOUT_SECONDS = 90


class OrderStation(db.Model):

    __tablename__ = "order_station"

    id = db.Column(
        db.Integer,
        primary_key=True,
    )

    # Opaque, issued by this backend. Not a phone number, not a
    # device fingerprint, not a counter.
    station_id = db.Column(
        db.String(64),
        nullable=False,
        unique=True,
        index=True,
    )

    business_id = db.Column(
        db.Integer,
        db.ForeignKey("business.id"),
        nullable=False,
        index=True,
    )

    label = db.Column(
        db.String(100),
        nullable=True,
    )

    # Where the tablet actually is: FRONT_COUNTER / KITCHEN etc. Free
    # text on purpose; enumerating every possible room name is not
    # this phase's problem.
    station_kind = db.Column(
        db.String(50),
        nullable=True,
    )

    last_seen_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
        index=True,
    )

    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    #: The station has been registered by staff and may report.
    is_active = db.Column(
        db.Boolean,
        nullable=False,
        default=True,
    )

    #: Staff pressed START SHIFT. Until then the station is not an
    #: active order station, so it does not drive alerts.
    shift_active = db.Column(
        db.Boolean,
        nullable=False,
        default=False,
    )

    shift_started_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    shift_ended_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    business = db.relationship(
        "Business",
        backref=db.backref(
            "order_stations",
            lazy=True,
            cascade="all, delete-orphan",
        ),
    )

    @property
    def is_online(self):
        """
        Derived from the last heartbeat.

        Never persisted as a boolean. A stored "online" flag survives
        the process that set it, so a tablet that was switched off
        would keep advertising itself as available and the restaurant
        would believe its orders were being watched.
        """

        if not self.last_seen_at:
            return False

        last_seen = self.last_seen_at

        # SQLite and some drivers return a naive datetime for a
        # timezone-aware column. Normalize before comparing so an
        # ONLINE station is not reported offline by a TypeError.
        if last_seen.tzinfo is None:
            last_seen = last_seen.replace(
                tzinfo=timezone.utc
            )

        age = (
            datetime.now(timezone.utc) - last_seen
        ).total_seconds()

        return age <= HEARTBEAT_TIMEOUT_SECONDS

    def __repr__(self):
        return (
            f"<OrderStation {self.station_id} "
            f"business={self.business_id}>"
        )
