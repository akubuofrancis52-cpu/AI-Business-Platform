from datetime import datetime, timezone

from database.db import db


class BusinessSettings(db.Model):
    """Tenant-specific configuration for a business."""

    __tablename__ = "business_settings"

    id = db.Column(
        db.Integer,
        primary_key=True,
    )

    business_id = db.Column(
        db.Integer,
        db.ForeignKey("business.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )

    # Regional and currency configuration
    currency_code = db.Column(
        db.String(3),
        nullable=False,
        default="XOF",
    )

    currency_symbol = db.Column(
        db.String(10),
        nullable=False,
        default="FCFA",
    )

    locale = db.Column(
        db.String(10),
        nullable=False,
        default="fr",
    )

    timezone = db.Column(
        db.String(64),
        nullable=False,
        default="Africa/Porto-Novo",
    )

    # Tax configuration
    tax_enabled = db.Column(
        db.Boolean,
        nullable=False,
        default=False,
    )

    tax_rate = db.Column(
        db.Numeric(7, 4),
        nullable=False,
        default=0,
    )

    tax_inclusive = db.Column(
        db.Boolean,
        nullable=False,
        default=False,
    )

    # Tenant-configurable fulfilment policy. Delivery zones use one
    # `Zone name|fee` entry per line and are validated by the settings route.
    delivery_enabled = db.Column(db.Boolean, nullable=False, default=True)
    pickup_enabled = db.Column(db.Boolean, nullable=False, default=True)
    minimum_order_amount = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    base_delivery_fee = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    delivery_fee_taxable = db.Column(db.Boolean, nullable=False, default=False)
    delivery_zones_text = db.Column(db.Text, nullable=True)
    estimated_prep_time_minutes = db.Column(db.Integer, nullable=False, default=30)
    accepting_orders = db.Column(db.Boolean, nullable=False, default=True)
    enforce_business_hours = db.Column(db.Boolean, nullable=False, default=False)
    opening_schedule_text = db.Column(db.Text, nullable=True)

    # Branding configuration
    brand_primary_color = db.Column(
        db.String(20),
        nullable=False,
        default="#2563EB",
    )

    brand_logo_url = db.Column(
        db.String(500),
        nullable=True,
    )

    created_at = db.Column(
        db.DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc).replace(tzinfo=None),
    )

    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc).replace(tzinfo=None),
        onupdate=lambda: datetime.now(timezone.utc).replace(tzinfo=None),
    )

    def __repr__(self):
        return (
            f"<BusinessSettings "
            f"business_id={self.business_id}>"
        )
