"""
The canonical menu.

One row per thing a customer can order. This table has always been
the single source the customer-facing AI and the ordering pipeline read
from, and Phase 1.2 does not replace it: `price`, `category` and
`available` stay exactly where they were and keep exactly the meaning
they had. Management is added around them, not instead of them.

Two columns are deliberately denormalised and are written only by
`services.menu.service`:

    `category`   the free-text grouping key that five services read.
                 Copied from the owning MenuCategory's name so the AI
                 can never disagree with the owner's category list.

    `available`  the customer-visible switch. Derived as "not archived,
                 not inside an archived category, and availability is
                 AVAILABLE". Every existing reader filters on it, so
                 deriving it here is what keeps archiving, sold-out and
                 the new columns correct in all of them at once,
                 without editing any of them.

Everything else here is owner-facing state that no existing reader
looks at.
"""

from datetime import datetime, timezone

from database.db import db


#: Owner-selectable availability. These are presentation states for the
#: restaurant's own management screen; only AVAILABLE results in the
#: item being offered to a customer.
AVAILABILITY_AVAILABLE = "AVAILABLE"
AVAILABILITY_UNAVAILABLE = "UNAVAILABLE"
AVAILABILITY_SOLD_OUT = "SOLD_OUT"

AVAILABILITY_VALUES = (
    AVAILABILITY_AVAILABLE,
    AVAILABILITY_UNAVAILABLE,
    AVAILABILITY_SOLD_OUT,
)


def _utcnow():
    return datetime.now(timezone.utc)


class Menu(db.Model):

    __tablename__ = "menu"

    id = db.Column(db.Integer, primary_key=True)

    name = db.Column(db.String(150), nullable=False)

    description = db.Column(db.String(500))

    price = db.Column(db.Float, nullable=False)

    category = db.Column(db.String(100))

    #: Denormalised customer-visible switch. See the module docstring.
    #: `server_default` as well as `default` for the same reason the
    #: Business operational columns carry one: parts of this codebase
    #: insert rows without going through the ORM.
    available = db.Column(
        db.Boolean,
        nullable=False,
        default=True,
        server_default="1",
    )

    business_id = db.Column(
        db.Integer,
        db.ForeignKey("business.id"),
        nullable=False
    )

    # ----------------------------------------------------
    # PHASE 1.2 MANAGEMENT STATE
    # ----------------------------------------------------

    #: Owner's explicit availability choice. Distinct from `available`,
    #: which is derived: an item can be SOLD OUT (a temporary,
    #: customer-visible state) and separately archived (out of the
    #: menu entirely). Both suppress the customer-visible flag.
    availability = db.Column(
        db.String(20),
        nullable=False,
        default=AVAILABILITY_AVAILABLE,
        server_default="AVAILABILITY_AVAILABLE",
    )

    #: NULL means active. Archiving is reversible; the old delete route
    #: destroyed the row and took its recipe with it.
    archived_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
        index=True,
    )

    #: Owner's position within its category.
    sort_order = db.Column(
        db.Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    #: Owner's position of the owning category, denormalised.
    #:
    #: Ordering by this needs no join, which is the point: the AI's
    #: menu queries filter by `business_id` and must not acquire a
    #: second table in their FROM clause, where a mistake would put
    #: another tenant's categories into this one's sort. It is written
    #: in the same function, in the same transaction, as `category`
    #: itself - see services.menu.service.sync_category_label - so the
    #: label and its position cannot disagree.
    #:
    #: NULL means "no category", which sorts last.
    category_sort_order = db.Column(
        db.Integer,
        nullable=True,
    )

    category_id = db.Column(
        db.Integer,
        db.ForeignKey("menu_categories.id"),
        nullable=True,
        index=True,
    )

    #: A URL or a root-relative path under /static, never a filesystem
    #: path. See services.menu.service for what is accepted.
    image_url = db.Column(
        db.String(500),
        nullable=True,
    )

    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
    )

    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
    )

    @property
    def is_archived(self):
        return self.archived_at is not None

    @property
    def is_orderable(self):
        """
        May a customer be offered this item right now?

        Derived from the stored customer-visible flag rather than
        recomputed here, so this and the queries the AI already runs
        can never disagree about the same row.
        """

        return bool(self.available)

    def __repr__(self):
        return (
            f"<Menu "
            f"id={self.id} "
            f"business={self.business_id} "
            f"name={self.name!r}>"
        )