from database.db import db


class Conversation(db.Model):

    __table_args__ = (
        db.Index("ix_conversation_customer_id_id", "customer_id", "id"),
        db.UniqueConstraint(
            "whatsapp_message_id",
            name="uq_conversation_whatsapp_message_id",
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

    # `ai` is the default for legacy paired messages. Human-supervised
    # inbound messages begin as `human_pending` and become `human` only
    # after the outbound WhatsApp reply has been delivered.
    response_source = db.Column(
        db.String(30),
        nullable=False,
        default="ai",
    )

    whatsapp_message_id = db.Column(
        db.String(255),
        nullable=True,
        index=True,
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