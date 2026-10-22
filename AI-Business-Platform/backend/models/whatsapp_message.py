from datetime import datetime, timezone

from database.db import db


STATUS_PROCESSING = "processing"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"


class WhatsAppMessage(db.Model):
    """
    Durable idempotency record for inbound WhatsApp messages.

    A WhatsApp message ID (wamid) is globally unique for our purposes,
    while business_id keeps the record explicitly tenant-scoped.

    Durable ownership (D-04)
    -------------------------
    `owner_token` and `lease_expires_at` turn this row into a database
    backed lease. A worker that claims a message owns it until either
    it reports a terminal state or it stops refreshing the lease.

    `lease_expires_at` is a deadline, not a "last seen" stamp, so the
    reclaim rule is a single unambiguous comparison
    (`lease_expires_at < now()`) and the column stays indexable.

    `owner_token` is regenerated on every successful claim, which is
    what makes it impossible for a worker that lost the lease to write
    a terminal state over the new owner's turn.
    """

    __tablename__ = "whatsapp_messages"

    id = db.Column(db.Integer, primary_key=True)

    message_id = db.Column(
        db.String(255),
        nullable=False,
        unique=True,
        index=True,
    )

    business_id = db.Column(
        db.Integer,
        nullable=False,
        index=True,
    )

    from_phone = db.Column(
        db.String(255),
        nullable=True,
    )

    status = db.Column(
        db.String(32),
        nullable=False,
        default="processing",
        index=True,
    )

    attempts = db.Column(
        db.Integer,
        nullable=False,
        default=1,
    )

    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    completed_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    error = db.Column(
        db.Text,
        nullable=True,
    )

    # ------------------------------------------------
    # DURABLE OWNERSHIP (D-04)
    # ------------------------------------------------

    owner_token = db.Column(
        db.String(64),
        nullable=True,
        index=True,
    )

    lease_expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    def mark_completed(self):
        self.status = "completed"
        self.completed_at = datetime.now(timezone.utc)
        self.updated_at = datetime.now(timezone.utc)
        self.error = None
        self.owner_token = None
        self.lease_expires_at = None

    def mark_failed(self, error=None):
        self.status = "failed"
        self.updated_at = datetime.now(timezone.utc)
        self.error = str(error)[:4000] if error else None
        self.owner_token = None
        self.lease_expires_at = None

    def is_lease_expired(self, now=None):
        """
        Python-side view of the reclaim rule.

        The claim itself never uses this: it compares in SQL so the
        database decides. This exists for logging and for tests.
        """

        if self.status != STATUS_PROCESSING:
            return True

        if self.lease_expires_at is None:
            # A pre-D-04 processing row has no lease, so no worker is
            # refreshing it. Treat it as reclaimable rather than
            # locking the message forever.
            return True

        expires_at = self.lease_expires_at

        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)

        if now is None:
            now = datetime.now(timezone.utc)
        elif now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)

        return expires_at <= now

    def __repr__(self):
        return (
            f"<WhatsAppMessage {self.message_id} "
            f"status={self.status}>"
        )
