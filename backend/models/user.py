from database.db import db
from werkzeug.security import generate_password_hash, check_password_hash


class User(db.Model):

    id = db.Column(db.Integer, primary_key=True)

    username = db.Column(db.String(100), unique=True, nullable=False)

    email = db.Column(db.String(120), unique=True, nullable=False)

    password = db.Column(db.String(255), nullable=False)

    language = db.Column(
        db.String(20),
        default="English"
    )

    # ============================================================
    # PASSWORD RECOVERY
    # ============================================================
    #
    # State for the single outstanding password reset link. All four
    # columns are nullable and a normal account leaves every one of them
    # NULL, which is exactly the state that refuses a reset token: a
    # token is only ever accepted against a digest that is present.
    #
    # Only a salted PBKDF2 digest of the token is stored, never the
    # token itself, and the digest is cleared in the same commit that
    # stores the new password hash - which is what makes the link
    # single-use. See services/auth/password_reset.py.
    #
    # Issued as columns rather than a separate table because exactly one
    # reset link is outstanding per account: a new issue replaces this
    # row's digest, and clearing it invalidates every outstanding link
    # for the account at once.

    password_reset_token_hash = db.Column(
        db.String(255),
        nullable=True
    )

    password_reset_token_salt = db.Column(
        db.String(255),
        nullable=True
    )

    password_reset_issued_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True
    )

    password_reset_expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True
    )

    @property
    def has_outstanding_reset_token(self):
        """Whether a reset link is currently live for this account."""

        return bool(self.password_reset_token_hash)

    # ============================================================
    # EMAIL CHANGE (Phase 1.6B)
    # ============================================================
    #
    # State for the single outstanding *email change* confirmation.
    # Same shape and same reasoning as the reset columns above: all
    # nullable, digest only (never the token), one outstanding link per
    # account, cleared in the same commit that applies the change.
    #
    # `pending_email` is the proposed address. The account keeps
    # signing in with `email` until the link delivered to
    # `pending_email` is opened - proof that the new address can
    # receive mail - at which point one commit makes the swap and
    # clears every column here.

    pending_email = db.Column(
        db.String(120),
        nullable=True
    )

    email_change_token_hash = db.Column(
        db.String(255),
        nullable=True
    )

    email_change_token_salt = db.Column(
        db.String(255),
        nullable=True
    )

    email_change_expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True
    )

    # When the address last *changed*, for staff to see on any account
    # they are asked to recover. Not a token, not a secret.
    email_updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True
    )

    @property
    def has_pending_email_change(self):
        """Whether an email change is currently awaiting confirmation."""

        return bool(self.pending_email and self.email_change_token_hash)

    businesses = db.relationship(
        "Business",
        backref="owner",
        lazy=True
    )

    def set_password(self, password):
        """Hash and store a user's password."""
        self.password = generate_password_hash(password)

    def check_password(self, password):
        """Verify a plaintext password against the stored hash."""
        return check_password_hash(self.password, password)
