from datetime import datetime, timezone

from database.db import db


class PendingOrder(db.Model):

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    business_id = db.Column(
        db.Integer,
        db.ForeignKey("business.id"),
        nullable=False,
        index=True
    )

    customer_id = db.Column(
        db.Integer,
        db.ForeignKey("customer.id"),
        nullable=False,
        index=True
    )

    items_json = db.Column(
        db.Text,
        nullable=False
    )

    total_price = db.Column(
        db.Float,
        nullable=False,
        default=0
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
        db.String(30),
        nullable=False,
        default="pending",
        index=True
    )

    # Fulfillment information collected before confirmation.
    # Nullable for backward compatibility with existing previews.
    fulfillment_type = db.Column(
        db.String(20),
        nullable=True
    )

    delivery_address = db.Column(
        db.String(255),
        nullable=True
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

    created_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=False
    )

    def __repr__(self):
        return (
            f"<PendingOrder {self.id} "
            f"- {self.status}>"
        )