from database.db import db


class OrderItem(db.Model):

    __table_args__ = (
        db.Index(
            "ix_order_item_order_id",
            "order_id",
        ),
    )


    id = db.Column(
        db.Integer,
        primary_key=True
    )


    name = db.Column(
        db.String(100),
        nullable=False
    )


    quantity = db.Column(
        db.Integer,
        default=1
    )


    price = db.Column(
        db.Float,
        nullable=False
    )


    subtotal = db.Column(
        db.Float,
        nullable=False
    )


    order_id = db.Column(
        db.Integer,
        db.ForeignKey("order.id")
    )


    order = db.relationship(
        "Order",
        backref="items"
    )

    # Price before add-ons; price remains the final per-unit amount.
    base_price = db.Column(db.Float, nullable=True)

    # Selected add-ons and free-text kitchen instructions.
    modifiers_json = db.Column(db.Text, nullable=True)
    special_instructions = db.Column(db.String(500), nullable=True)

    @property
    def modifiers(self):
        import json

        try:
            value = json.loads(self.modifiers_json or "[]")
        except (TypeError, json.JSONDecodeError):
            return []
        return value if isinstance(value, list) else []
