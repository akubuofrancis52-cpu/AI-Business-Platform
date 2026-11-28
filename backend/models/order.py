from datetime import datetime, timezone

from database.db import db


class Order(db.Model):

    __tablename__ = "order"

    __table_args__ = (
        db.Index(
            "uq_order_pending_order_id",
            "pending_order_id",
            unique=True,
        ),
        db.Index(
            "ix_order_live_alert_ack",
            "business_id",
            "status",
            "staff_acknowledged_at",
        ),
    )

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    customer_name = db.Column(
        db.String(100),
        nullable=False
    )

    customer_phone = db.Column(
        db.String(50),
        nullable=False
    )

    delivery_address = db.Column(
        db.String(255),
        nullable=True
    )

    fulfillment_type = db.Column(
        db.String(20),
        nullable=True,
        default="delivery"
    )

    delivery_instructions = db.Column(
        db.String(500),
        nullable=True
    )

    # Immutable fulfilment quote snapshot captured at order confirmation.
    delivery_fee = db.Column(db.Float, nullable=False, default=0)
    delivery_fee_taxable = db.Column(db.Boolean, nullable=False, default=False)
    delivery_fee_tax_amount = db.Column(db.Float, nullable=False, default=0)
    delivery_zone = db.Column(db.String(120), nullable=True)
    estimated_prep_time_minutes = db.Column(db.Integer, nullable=True)

    total_price = db.Column(
        db.Float,
        nullable=False
    )

    # Immutable pricing snapshot captured when the quote/order is created.
    items_subtotal = db.Column(db.Float, nullable=True)
    tax_amount = db.Column(db.Float, nullable=True)
    tax_rate = db.Column(db.Float, nullable=True)
    tax_enabled = db.Column(db.Boolean, nullable=True)
    tax_inclusive = db.Column(db.Boolean, nullable=True)
    currency_code = db.Column(db.String(3), nullable=True)
    currency_symbol = db.Column(db.String(10), nullable=True)

    status = db.Column(
        db.String(50),
        default="Pending"
    )

    # A durable staff acknowledgement prevents the Live Order Desk from
    # replaying an alert after refresh, reconnect, or server restart.
    staff_acknowledged_at = db.Column(
        db.DateTime,
        nullable=True,
    )

    staff_acknowledged_by = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
    )

    # ==========================================================
    # PAYMENT
    # ==========================================================

    payment_status = db.Column(
        db.String(50),
        nullable=False,
        default="Unpaid"
    )

    payment_token = db.Column(
        db.String(150),
        nullable=True
    )

    payment_method = db.Column(
        db.String(50),
        nullable=True
    )

    payment_transaction_id = db.Column(
        db.String(150),
        nullable=True
    )

    paid_at = db.Column(
        db.DateTime,
        nullable=True
    )

    # ==========================================================
    # TIMESTAMPS
    # ==========================================================

    created_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=True
    )

    accepted_at = db.Column(
        db.DateTime,
        nullable=True
    )

    preparing_at = db.Column(
        db.DateTime,
        nullable=True
    )

    ready_at = db.Column(
        db.DateTime,
        nullable=True
    )

    out_for_delivery_at = db.Column(
        db.DateTime,
        nullable=True
    )

    delivered_at = db.Column(
        db.DateTime,
        nullable=True
    )

    completed_at = db.Column(
        db.DateTime,
        nullable=True
    )

    rejected_at = db.Column(
        db.DateTime,
        nullable=True
    )

    cancelled_at = db.Column(
        db.DateTime,
        nullable=True
    )

    rejection_reason = db.Column(
        db.String(500),
        nullable=True
    )

    cancellation_reason = db.Column(
        db.String(500),
        nullable=True
    )

    # ==========================================================
    # RELATIONSHIPS
    # ==========================================================

    customer_id = db.Column(
        db.Integer,
        db.ForeignKey("customer.id"),
        nullable=True
    )

    pending_order_id = db.Column(
        db.Integer,
        nullable=True,
    )

    business_id = db.Column(
        db.Integer,
        db.ForeignKey("business.id"),
        nullable=False
    )

    # ==========================================================
    # HELPERS
    # ==========================================================

    @property
    def is_paid(self):
        """
        True only when the payment has been confirmed.
        """

        return (
            self.payment_status or ""
        ).lower() == "paid"

    @property
    def is_unpaid(self):
        return not self.is_paid

    def mark_as_paid(
        self,
        payment_method=None,
        transaction_id=None
    ):
        """
        Mark this order as paid.

        Revenue should only be counted after this method
        has been called following verified payment confirmation.
        """

        self.payment_status = "Paid"

        if not self.paid_at:
            self.paid_at = datetime.now(timezone.utc)

        if payment_method:
            self.payment_method = payment_method

        if transaction_id:
            self.payment_transaction_id = transaction_id

    def mark_as_unpaid(self):
        """
        Mark the order as unpaid.

        Normally used before payment has been confirmed.
        """

        self.payment_status = "Unpaid"
        self.paid_at = None

    def __repr__(self):

        return (
            f"<Order {self.id} - "
            f"{self.status} - "
            f"{self.payment_status}>"
        )