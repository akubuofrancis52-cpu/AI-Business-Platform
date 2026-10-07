"""
An order line.

Phase 1.2 adds two snapshot columns so a placed order records what was
actually chosen, not what the menu looks like now:

    `variant_name`    the variant the customer chose, by name.
    `modifiers`       the extras, as a JSON list of name/price pairs.

Both are snapshots on purpose. The menu is editable, so resolving an
old order through the live menu would quietly reprice and rename
history; `price` and `subtotal` have always been snapshotted for the
same reason, and these follow that existing rule.

Both are nullable and default to NULL so every existing order line,
every existing test fixture and every raw insert keeps working
unchanged.
"""

from database.db import db


class OrderItem(db.Model):

    __tablename__ = "order_items"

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


    #: The chosen variant, snapshotted by name. NULL when the customer
    #: took the base item.
    variant_name = db.Column(
        db.String(100),
        nullable=True,
    )

    #: JSON list of {"name": ..., "price": ...} for the chosen extras,
    #: snapshotted at order time. NULL when there were none.
    modifiers = db.Column(
        db.Text,
        nullable=True,
    )


    order = db.relationship(
        "Order",
        backref="items"
    )