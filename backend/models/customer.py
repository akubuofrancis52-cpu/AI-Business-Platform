from database.db import db


class Customer(db.Model):

    __table_args__ = (
        db.Index(
            "ix_customer_phone_business_id",
            "phone",
            "business_id",
        ),
        db.Index(
            "uq_customer_business_phone",
            "business_id",
            "phone",
            unique=True,
        ),
        db.Index(
            "ix_customer_human_takeover",
            "business_id",
            "human_takeover",
        ),
    )

    id = db.Column(
        db.Integer,
        primary_key=True
    )


    name = db.Column(
        db.String(100),
        nullable=True
    )


    phone = db.Column(
        db.String(50),
        nullable=False
    )


    language = db.Column(
        db.String(20),
        default="English"
    )

    # When enabled, inbound WhatsApp messages are queued for staff instead
    # of invoking the AI agent. The state is tenant-scoped to this customer.
    human_takeover = db.Column(
        db.Boolean,
        nullable=False,
        default=False,
    )

    human_takeover_updated_at = db.Column(
        db.DateTime,
        nullable=True,
    )

    human_takeover_updated_by = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
    )


    business_id = db.Column(
        db.Integer,
        db.ForeignKey("business.id"),
        nullable=False
    )


    # AI conversation history
    conversations = db.relationship(
        "Conversation",
        backref="customer",
        lazy=True,
        cascade="all, delete-orphan"
    )


    # Customer order history
    orders = db.relationship(
        "Order",
        backref="customer",
        lazy=True
    )


    def __repr__(self):

        return f"<Customer {self.name} - {self.phone}>"