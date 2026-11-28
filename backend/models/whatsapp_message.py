from datetime import datetime, timezone

from database.db import db


class WhatsAppMessage(db.Model):
    """
    Durable WhatsApp webhook idempotency record.

    The unique message_id constraint is the authoritative guard
    across process restarts, multiple workers, and instances.
    """

    __tablename__ = "whatsapp_message"

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    message_id = db.Column(
        db.String(255),
        nullable=False,
        unique=True,
        index=True
    )

    business_id = db.Column(
        db.Integer,
        nullable=False,
        index=True
    )

    from_phone = db.Column(
        db.String(50),
        nullable=True,
        index=True
    )

    status = db.Column(
        db.String(32),
        nullable=False,
        default="processing",
        index=True
    )

    attempts = db.Column(
        db.Integer,
        nullable=False,
        default=1
    )

    # Persist the exact customer-facing reply before attempting delivery.
    # A delivery retry can then resend this response without running the
    # AI agent or mutating an order a second time.
    response_text = db.Column(
        db.Text,
        nullable=True
    )

    delivery_attempts = db.Column(
        db.Integer,
        nullable=False,
        default=0
    )

    # Meta's outbound WAMID and asynchronous delivery/read receipt state.
    provider_message_id = db.Column(
        db.String(255),
        nullable=True,
        unique=True,
        index=True,
    )
    delivery_status = db.Column(
        db.String(20),
        nullable=True,
    )
    delivery_status_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )
    delivery_error_code = db.Column(
        db.String(32),
        nullable=True,
    )
    delivery_error_title = db.Column(
        db.String(255),
        nullable=True,
    )

    last_error = db.Column(
        db.Text,
        nullable=True
    )

    processing_started_at = db.Column(
        db.DateTime,
        nullable=True
    )

    # Durable compare-and-set ownership for cross-process workers.
    # Nullable so pre-migration rows remain readable and recoverable.
    owner_token = db.Column(
        db.String(64),
        nullable=True,
        index=True,
    )

    lease_expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
        index=True,
    )

    created_at = db.Column(
        db.DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc)
    )

    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc)
    )

    completed_at = db.Column(
        db.DateTime,
        nullable=True
    )

    def __repr__(self):
        return (
            f"<WhatsAppMessage {self.message_id} "
            f"{self.status} attempts={self.attempts}>"
        )
