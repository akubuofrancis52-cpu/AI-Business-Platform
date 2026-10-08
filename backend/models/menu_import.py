"""
A staged menu import.

One row per upload. It records what happened, what was proposed and
what the owner decided — and, critically, it holds the proposal
*separately from the canonical menu*. Extraction writes only to this
row and its `menu_import_rows`. Nothing reaches `menu` until the owner
approves rows and publishing runs, through the same
`services.menu.service` the manual editor uses.

That separation is the whole point of the feature. An AI reading a
photographed menu produces guesses; letting a guess write straight
into the price a customer is quoted is exactly the failure mode this
table exists to prevent.

Status transitions, and nothing else is legal:

    UPLOADED -> EXTRACTING -> REVIEW -> PUBLISHED
                             \\-> FAILED

`REVIEW` is where the owner sees ADDED / CHANGED / DUPLICATE /
INVALID / AMBIGUOUS and decides per row. A batch is only ever
PUBLISHED from REVIEW, and only its APPROVED rows are written.

The uploaded file itself is stored outside the web root, under the
Flask instance folder, in a directory scoped to the tenant. Only the
generated filename is recorded; the client never chooses it.
"""

from datetime import datetime, timezone

from database.db import db


def _utcnow():
    return datetime.now(timezone.utc)


# ---- batch status ----

IMPORT_UPLOADED = "UPLOADED"
IMPORT_EXTRACTING = "EXTRACTING"
IMPORT_REVIEW = "REVIEW"
IMPORT_PUBLISHED = "PUBLISHED"
IMPORT_FAILED = "FAILED"

IMPORT_STATUSES = (
    IMPORT_UPLOADED,
    IMPORT_EXTRACTING,
    IMPORT_REVIEW,
    IMPORT_PUBLISHED,
    IMPORT_FAILED,
)

#: Statuses from which no further work happens.
IMPORT_TERMINAL_STATUSES = (
    IMPORT_PUBLISHED,
    IMPORT_FAILED,
)


# ---- source types ----

SOURCE_CSV = "CSV"
SOURCE_XLSX = "XLSX"
SOURCE_PDF = "PDF"
SOURCE_IMAGE = "IMAGE"

SOURCE_TYPES = (
    SOURCE_CSV,
    SOURCE_XLSX,
    SOURCE_PDF,
    SOURCE_IMAGE,
)


class MenuImport(db.Model):

    __tablename__ = "menu_imports"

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

    #: CSV / XLSX / PDF / IMAGE. Decided by sniffing the bytes, not by
    #: the extension the client sent.
    source_type = db.Column(
        db.String(20),
        nullable=False,
    )

    #: What the owner called the file. Kept for the owner's benefit in
    #: the history list. Never used to build a path.
    original_filename = db.Column(
        db.String(255),
        nullable=True,
    )

    #: The generated name inside the tenant's private directory. This
    #: is the only name that touches the filesystem.
    stored_filename = db.Column(
        db.String(255),
        nullable=False,
    )

    status = db.Column(
        db.String(20),
        nullable=False,
        default=IMPORT_UPLOADED,
        index=True,
    )

    #: Why an import failed, in owner-facing language. NULL unless
    #: status is FAILED.
    error = db.Column(
        db.Text,
        nullable=True,
    )

    total_rows = db.Column(
        db.Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    added_count = db.Column(
        db.Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    changed_count = db.Column(
        db.Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    duplicate_count = db.Column(
        db.Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    invalid_count = db.Column(
        db.Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    ambiguous_count = db.Column(
        db.Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    approved_count = db.Column(
        db.Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    rejected_count = db.Column(
        db.Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    #: How many approved rows publishing actually wrote. Fewer than
    #: approved_count means some were refused at publish time, which is
    #: recorded rather than hidden.
    published_count = db.Column(
        db.Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    #: Set only after publishing commits, so a crash mid-publish leaves
    #: the batch in REVIEW rather than looking finished.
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

    rows = db.relationship(
        "MenuImportRow",
        backref=db.backref("import_batch", lazy=True),
        lazy=True,
        cascade="all, delete-orphan",
        order_by="MenuImportRow.row_number.asc()",
    )

    @property
    def is_reviewable(self):
        return self.status == IMPORT_REVIEW

    @property
    def is_terminal(self):
        return self.status in IMPORT_TERMINAL_STATUSES

    def __repr__(self):
        return (
            f"<MenuImport "
            f"id={self.id} "
            f"business={self.business_id} "
            f"source={self.source_type} "
            f"status={self.status}>"
        )