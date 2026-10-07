"""
Menu item extras - the add-ons a customer can attach to an item.

Fries, extra cheese, a sauce. Like a variant, an extra is not a menu
item: it has no description of its own, no availability of its own in
the customer's eyes beyond being switched on, and no recipe. It
carries a name and a price, and it is attached to exactly one parent
item so it can never be ordered on its own.

The ordering pipeline snapshots what was actually chosen onto the order
line (`OrderItem.modifiers`), so a later change to this row cannot
rewrite the price a customer was already quoted.
"""

from datetime import datetime, timezone

from database.db import db


class MenuItemModifier(db.Model):

    __tablename__ = "menu_item_modifiers"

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

    #: Absolute money added to the line. Unlike a variant this is not
    #: relative to the parent, because an extra's cost does not move
    #: when the item's price does.
    price = db.Column(
        db.Float,
        nullable=False,
        default=0.0,
        server_default="0",
    )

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
            "modifiers",
            lazy=True,
            cascade="all, delete-orphan",
        ),
    )

    @property
    def is_archived(self):
        return self.archived_at is not None

    @property
    def is_orderable(self):
        return bool(self.available) and not self.is_archived

    def __repr__(self):
        return (
            f"<MenuItemModifier "
            f"id={self.id} "
            f"menu={self.menu_id} "
            f"name={self.name!r}>"
        )