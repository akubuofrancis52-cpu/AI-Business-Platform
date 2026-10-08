"""
One proposed menu line from an import.

This row is a *proposal*, not a menu item. It exists so the owner can
look at what was extracted, correct it, and only then let it become a
real item. Every field has a `_raw` side (what the file or the model
said) and a resolved side (what would actually be published), because
the difference between the two is exactly what the owner needs to see.

Three independent facts are tracked per row:

  `classification`  ADDED / CHANGED / DUPLICATE / INVALID / AMBIGUOUS
                    - what the import thinks this row is. Nothing is
                    inferred from it at publish time.

  `action`          PENDING / APPROVED / REJECTED
                    - what the owner decided. Only APPROVED rows are
                    ever written to the canonical menu.

  `validation_error`  why an INVALID row cannot be published.

`matched_menu_id` is the existing item a duplicate or change refers
to. It is recorded at extraction so the owner sees *which* item would
be touched, and publishing re-resolves it through the tenant-scoped
menu service rather than trusting this pointer.
"""

from datetime import datetime, timezone

from database.db import db


def _utcnow():
    return datetime.now(timezone.utc)


# ---- how the row was read ----

ROW_ADDED = "ADDED"
ROW_CHANGED = "CHANGED"
ROW_DUPLICATE = "DUPLICATE"
ROW_INVALID = "INVALID"
ROW_AMBIGUOUS = "AMBIGUOUS"

ROW_CLASSIFICATIONS = (
    ROW_ADDED,
    ROW_CHANGED,
    ROW_DUPLICATE,
    ROW_INVALID,
    ROW_AMBIGUOUS,
)

# ---- what the owner decided ----

ROW_PENDING = "PENDING"
ROW_APPROVED = "APPROVED"
ROW_REJECTED = "REJECTED"

ROW_ACTIONS = (
    ROW_PENDING,
    ROW_APPROVED,
    ROW_REJECTED,
)

# ---- whether publishing touches the item ----

#: ADD or CHANGE. Set when the owner approves, because a DUPLICATE row
#: can be resolved either way and INVALID/AMBIGUOUS rows have no
#: publishable intent until corrected.
INTENT_NONE = "NONE"
INTENT_ADD = "ADD"
INTENT_CHANGE = "CHANGE"

ROW_INTENTS = (
    INTENT_NONE,
    INTENT_ADD,
    INTENT_CHANGE,
)


class MenuImportRow(db.Model):

    __tablename__ = "menu_import_rows"

    id = db.Column(
        db.Integer,
        primary_key=True,
    )

    #: ON DELETE CASCADE is declared in the migration; the ORM
    #: relationship above owns it too.
    import_id = db.Column(
        db.Integer,
        db.ForeignKey("menu_imports.id"),
        nullable=False,
        index=True,
    )

    business_id = db.Column(
        db.Integer,
        db.ForeignKey("business.id"),
        nullable=False,
        index=True,
    )

    #: 1-based position in the source file, so the owner can find the
    #: row they are looking at. For image imports this is the order the
    #: items were read, not a file line.
    row_number = db.Column(
        db.Integer,
        nullable=False,
    )

    classification = db.Column(
        db.String(20),
        nullable=False,
        default=ROW_ADDED,
    )

    action = db.Column(
        db.String(20),
        nullable=False,
        default=ROW_PENDING,
        index=True,
    )

    intent = db.Column(
        db.String(10),
        nullable=False,
        default=INTENT_NONE,
    )

    #: ---- what the source said ----

    raw_name = db.Column(
        db.String(300),
        nullable=True,
    )

    raw_category = db.Column(
        db.String(200),
        nullable=True,
    )

    raw_description = db.Column(
        db.String(500),
        nullable=True,
    )

    raw_price = db.Column(
        db.String(100),
        nullable=True,
    )

    raw_availability = db.Column(
        db.String(40),
        nullable=True,
    )

    #: The untouched source line, kept so the owner can see what was
    #: actually read and why a row was rejected. Capped, and stripped
    #: of anything that is not menu-shaped text.
    raw_line = db.Column(
        db.String(500),
        nullable=True,
    )

    #: ---- what would be published ----

    resolved_name = db.Column(
        db.String(150),
        nullable=True,
    )

    resolved_category = db.Column(
        db.String(100),
        nullable=True,
    )

    resolved_description = db.Column(
        db.String(500),
        nullable=True,
    )

    resolved_price = db.Column(
        db.Float,
        nullable=True,
    )

    resolved_availability = db.Column(
        db.String(20),
        nullable=True,
    )

    #: The existing item this row duplicates or would change, resolved
    #: when the row was extracted.
    matched_menu_id = db.Column(
        db.Integer,
        nullable=True,
        index=True,
    )

    #: Why an INVALID row cannot be published, in owner-facing words.
    validation_error = db.Column(
        db.String(300),
        nullable=True,
    )

    #: What is uncertain about an AMBIGUOUS row. Not an error: the row
    #: is publishable once the owner picks.
    ambiguity_note = db.Column(
        db.String(300),
        nullable=True,
    )

    #: Set once publishing has written this row, so a republish attempt
    #: is idempotent rather than duplicating items.
    published_menu_id = db.Column(
        db.Integer,
        nullable=True,
    )

    published_at = db.Column(
        db.DateTime(timezone=True),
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
    def is_approved(self):
        return self.action == ROW_APPROVED

    @property
    def is_publishable(self):
        """
        May this row be written to the canonical menu?

        An approved row with an intent, no validation error, a name and
        a price. Everything else waits.
        """

        if self.action != ROW_APPROVED:
            return False

        if self.intent not in (INTENT_ADD, INTENT_CHANGE):
            return False

        if self.validation_error:
            return False

        if not self.resolved_name:
            return False

        if self.resolved_price is None:
            return False

        return True

    def __repr__(self):
        return (
            f"<MenuImportRow "
            f"id={self.id} "
            f"import={self.import_id} "
            f"#{self.row_number} "
            f"{self.classification}/{self.action}>"
        )