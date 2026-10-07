"""
Restaurant menu categories.

The `menu.category` column is a free-text string and has always been
the grouping key the AI, the prompt builder and the ordering pipeline
read. That column is deliberately left in place and kept in step with
this table rather than being replaced: five services group and sort on
it, and the customer-facing menu is built from it. This table adds the
management the string never had - ownership, ordering, archiving and
a real identity - without a second menu system.

`services.menu.service` is the only writer. It copies the category
name onto every item's `category` string in the same transaction, so
the AI cannot drift from the owner's category list.
"""

from datetime import datetime, timezone

from database.db import db


class MenuCategory(db.Model):

    __tablename__ = "menu_categories"

    id = db.Column(
        db.Integer,
        primary_key=True,
    )

    business_id = db.Column(
        db.Integer,
        db.ForeignKey("business.id"),
        nullable=False,
        index=True,
    )

    name = db.Column(
        db.String(100),
        nullable=False,
    )

    #: Owner-controlled position. Lower comes first. Defaults to the
    #: end of the list so a new category never silently displaces an
    #: existing one; the service assigns an explicit value instead.
    sort_order = db.Column(
        db.Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    #: Soft delete. An archived category is hidden from customers
    #: along with its items, but nothing is destroyed and the owner
    #: can bring it back. NULL means active.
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

    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    items = db.relationship(
        "Menu",
        backref=db.backref(
            "category_record",
            lazy=True,
        ),
        foreign_keys="Menu.category_id",
        lazy=True,
    )

    @property
    def is_archived(self):
        return self.archived_at is not None

    def __repr__(self):
        return (
            f"<MenuCategory "
            f"id={self.id} "
            f"business={self.business_id} "
            f"name={self.name!r}>"
        )