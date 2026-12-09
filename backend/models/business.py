from database.db import db


class Business(db.Model):

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    name = db.Column(
        db.String(150),
        nullable=False
    )

    business_type = db.Column(
        db.String(50),
        nullable=False
    )

    address = db.Column(
        db.String(255)
    )

    phone = db.Column(
        db.String(30)
    )

    opening_hours = db.Column(
        db.Text,
        nullable=True
    )

    delivery_policy = db.Column(
        db.Text,
        nullable=True
    )

    # ========================================================
    # WHATSAPP CLOUD API
    # ========================================================

    whatsapp_phone_number_id = db.Column(
        db.String(100),
        unique=True,
        nullable=True
    )

    # Public demo access is opt-in and must never be inferred from a name.
    is_demo = db.Column(
        db.Boolean,
        nullable=False,
        default=False,
        server_default=db.false(),
        index=True,
    )

    owner_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id"),
        nullable=False
    )

    menus = db.relationship(
        "Menu",
        backref="business",
        lazy=True,
        cascade="all, delete-orphan"
    )

    orders = db.relationship(
        "Order",
        backref="business",
        lazy=True,
        cascade="all, delete-orphan"
    )

    customers = db.relationship(
        "Customer",
        backref="business",
        lazy=True,
        cascade="all, delete-orphan"
    )