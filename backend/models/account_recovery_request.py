"""
A manual account-recovery request: the Phase 1.6B fallback for an
owner who cannot use *any* self-service channel.

Self-service recovery in this application can prove exactly two
things: control of the address on the account (password reset, email
change confirmation) and possession of a signed-in session plus the
account password (email change from settings). There is no verified
phone number, no backup address, no second factor and no external
identity provider - so someone who has lost both the address and the
password has nothing left to prove *themselves* with.

This table is the auditable record of the manual alternative: the
requester states who they are and how support can reach them
out-of-band; a staff member verifies that identity outside the
application and records, under their own account and with a required
note, what they verified and what they changed.

The public form writes a row and nothing else. There is no lookup, no
question to answer, and no response that depends on whether any
account exists - because a question whose *answer* depends on account
data is exactly the enumeration oracle this flow must not open.
"""

from datetime import datetime, timezone

from database.db import db


def _utcnow():
    return datetime.now(timezone.utc)


class AccountRecoveryRequest(db.Model):

    __tablename__ = "account_recovery_request"

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    # What the requester quotes when support contacts them, or when
    # they follow up. Random, unguessable, and never derived from any
    # account data - so possessing it reveals nothing and guessing it
    # yields nothing.
    reference = db.Column(
        db.String(40),
        nullable=False,
        unique=True
    )

    # Linked only when staff identify the account during verification.
    # Never populated by the public form, never used to answer it.
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id"),
        nullable=True,
        index=True
    )

    # Everything below is what the requester chose to write. None of it
    # is verified by the application, none of it is a security answer,
    # and none of it is ever echoed back on a public page.
    name = db.Column(db.String(100), nullable=True)

    # How support can reach the requester out-of-band (phone, messaging
    # handle, alternate address they currently read). A routing hint
    # for a human, not an authentication factor.
    contact_hint = db.Column(db.String(200), nullable=True)

    restaurant_hint = db.Column(db.String(150), nullable=True)

    details = db.Column(db.Text, nullable=True)

    status = db.Column(
        db.String(20),
        nullable=False,
        default="open",
        index=True
    )

    # Required for every staff action - apply, close, or decline. An
    # account change nobody can explain afterwards is the thing this
    # table exists to prevent.
    resolution_note = db.Column(db.Text, nullable=True)

    handled_by = db.Column(
        db.Integer,
        db.ForeignKey("user.id"),
        nullable=True
    )

    handled_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True
    )

    request_ip = db.Column(db.String(60), nullable=True)

    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        index=True
    )

    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow
    )

    user = db.relationship(
        "User",
        foreign_keys=[user_id],
        backref=db.backref(
            "recovery_requests",
            lazy=True
        )
    )

    handler = db.relationship(
        "User",
        foreign_keys=[handled_by]
    )
