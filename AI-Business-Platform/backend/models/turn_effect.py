from datetime import datetime, timezone

from sqlalchemy import UniqueConstraint

from database.db import db


TURN_EFFECT_UNIQUE_CONSTRAINT = (
    "uq_turn_effects_message_id_effect_key"
)


class TurnEffect(db.Model):
    """
    Durable ledger of the business effects already applied for one
    inbound WhatsApp turn.

    Meta may deliver the same inbound message (the same wamid) more
    than once. Every non-idempotent business effect therefore records
    a row here, inside the SAME transaction as the mutation it
    protects, so UNIQUE(message_id, effect_key) is the final
    authority on whether that effect may be applied again.

    A row is inserted BEFORE the effect it protects, and both are
    committed together. Either the effect and its ledger row are
    both durable, or neither is. A ledger row can never exist
    without its effect.
    """

    __tablename__ = "turn_effects"

    __table_args__ = (
        UniqueConstraint(
            "message_id",
            "effect_key",
            name=TURN_EFFECT_UNIQUE_CONSTRAINT,
        ),
    )

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    # The Meta message id (wamid), used verbatim as the turn identity.
    message_id = db.Column(
        db.String(255),
        nullable=False
    )

    # Stable, business-derived name of the protected effect.
    effect_key = db.Column(
        db.String(255),
        nullable=False
    )

    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    def __repr__(self):
        return (
            f"<TurnEffect {self.message_id} "
            f"effect={self.effect_key}>"
        )
