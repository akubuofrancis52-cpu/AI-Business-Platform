from datetime import datetime, timezone

from sqlalchemy import UniqueConstraint

from database.db import db


class TurnEffect(db.Model):
    """Business effects committed once for an inbound WhatsApp message."""

    __tablename__ = "turn_effects"
    __table_args__ = (
        UniqueConstraint("message_id", "effect_key", name="uq_turn_effects_message_id_effect_key"),
    )

    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(db.String(255), nullable=False)
    effect_key = db.Column(db.String(255), nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
