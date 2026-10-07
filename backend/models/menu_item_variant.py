"""
Menu item variants - the size or style of an existing item.

Small / Medium / Large, or Mild / Hot, or any other finite set the
restaurant already sells. A variant never becomes its own menu item:
it has no separate identity, no separate description and no separate
recipe, it only carries the price difference and whether that choice
is currently on offer.

Pricing is stored as a signed adjustment against the parent item's
price rather than as an absolute price, so changing the parent's price
cannot leave a stale absolute price behind on a variant. The resulting
price is still deterministic - it is computed by
`services.menu.service.resolve_variant_price` and never by the model
or the browser - but the single fact stays on the parent row where the
customer-facing menu already reads it.
"""

from datetime import datetime, timezone

from database.db import db


class MenuItemVariant(db.Model):

    __tablename__ = "menu_item_variants"

    id = db.Column(
        db.Integer,
        primary_key=True,
    )

    menu_id = db.Column(
        db.Integer,
        db.ForeignKey("menu.id"),
        nullable=False,
        index=True,
    )

    name = db.Column(
        db.String(100),
        nullable=False,
    )

    #: Signed money added to the parent price. Zero means the variant
    #: costs the same as the base item; negative is a legitimate
    #: smaller size, not a mistake, so it is not clamped.
    price_adjustment = db.Column(
        db.Float,
        nullable=False,
        default=0.0,
        server_default="0",
    )

    #: Explicit per-variant availability. The parent item being
    #: available does not make a sold-out variant available.
    available = db.Column(
        db.Boolean,
        nullable=False,
        default=True,
        server_default="1",
    )

    sort_order = db.Column(
        db.Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    archived_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
        index=True,
    )

    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    menu = db.relationship(
        "Menu",
        backref=db.backref(
            "variants",
            lazy=True,
            cascade="all, delete-orphan",
        ),
    )

    @property
    def is_archived(self):
        return self.archived_at is not None

    @property
    def is_orderable(self):
        """
        Can this exact choice be put in an order right now?
        """

        return bool(self.available) and not self.is_archived

    def __repr__(self):
        return (
            f"<MenuItemVariant "
            f"id={self.id} "
            f"menu={self.menu_id} "
            f"name={self.name!r}>"
        )