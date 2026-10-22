from datetime import datetime, timezone

from database.db import db


UNROUTABLE_STATUS_UNROUTABLE = "unroutable"


class UnroutableWhatsAppMessage(db.Model):
    """
    Durable record of a real inbound message that no tenant owns.

    A Meta webhook event carries the `phone_number_id` of the number
    it was delivered to. When that number is not mapped to a business
    the message cannot be answered, but it is still a real customer
    message that this deployment accepted responsibility for, and it
    was accepted with a 200 to Meta.

    Discarding it leaves nothing behind: no log, no row, no way to
    tell a voice note that arrived and was never answered from one
    that was never sent.

    This table is deliberately separate from `whatsapp_messages`:

      * `whatsapp_messages.business_id` is NOT NULL because a turn
        that is being processed belongs to exactly one tenant. An
        unroutable message belongs to no tenant, and inventing an
        owner for it would repeat, in the database, the very
        cross-tenant mistake the resolver refuses to make.
      * A worker never leases these rows, because there is no tenant
        to reply as.

    UNIQUE(message_id) keeps the guarantee the normal path gets from
    its claim: a Meta redelivery of the same wamid is recorded once,
    not once per delivery attempt.
    """

    __tablename__ = "unroutable_whatsapp_messages"

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    # The Meta message id (wamid), used verbatim as the identity.
    message_id = db.Column(
        db.String(255),
        nullable=False,
        unique=True,
        index=True,
    )

    # NULL by definition: this is the whole point of the row.
    business_id = db.Column(
        db.Integer,
        nullable=True,
        index=True,
    )

    # The WhatsApp number the event was delivered to, which is what
    # an operator needs in order to fix the mapping.
    phone_number_id = db.Column(
        db.String(64),
        nullable=True,
        index=True,
    )

    from_phone = db.Column(
        db.String(255),
        nullable=True,
    )

    message_type = db.Column(
        db.String(64),
        nullable=True,
    )

    status = db.Column(
        db.String(32),
        nullable=False,
        default=UNROUTABLE_STATUS_UNROUTABLE,
        index=True,
    )

    error = db.Column(
        db.Text,
        nullable=True,
    )

    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    def __repr__(self):
        return (
            f"<UnroutableWhatsAppMessage {self.message_id} "
            f"phone_number_id={self.phone_number_id}>"
        )
