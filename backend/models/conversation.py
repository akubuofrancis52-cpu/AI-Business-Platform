from sqlalchemy import UniqueConstraint

from database.db import db


CONVERSATION_UNIQUE_CONSTRAINT = (
    "uq_conversations_whatsapp_message_id"
)


class Conversation(db.Model):

    # A turn replayed by Meta must not create a second equivalent
    # record. NULL (no inbound WhatsApp turn) never conflicts, so
    # every non-WhatsApp conversation path is unaffected.
    __table_args__ = (
        UniqueConstraint(
            "whatsapp_message_id",
            name=CONVERSATION_UNIQUE_CONSTRAINT,
        ),
    )

    id = db.Column(
        db.Integer,
        primary_key=True
    )


    message = db.Column(
        db.Text,
        nullable=False
    )


    response = db.Column(
        db.Text,
        nullable=False
    )


    created_at = db.Column(
        db.DateTime,
        server_default=db.func.now()
    )


    customer_id = db.Column(
        db.Integer,
        db.ForeignKey("customer.id"),
        nullable=False
    )


    # The inbound Meta message id (wamid) that produced this record,
    # stored verbatim. NULL for conversations that were not created
    # by an inbound WhatsApp turn.
    whatsapp_message_id = db.Column(
        db.String(255),
        nullable=True
    )
