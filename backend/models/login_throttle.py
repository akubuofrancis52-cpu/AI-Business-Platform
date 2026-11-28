from database.db import db


class LoginThrottle(db.Model):
    """Hashed per-email/per-IP login failure bucket; no raw PII is stored."""

    __tablename__ = "login_throttle"

    bucket_key = db.Column(db.String(64), primary_key=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    window_started_at = db.Column(db.DateTime, nullable=False)
    blocked_until = db.Column(db.DateTime, nullable=True)
    updated_at = db.Column(db.DateTime, nullable=False)

    __table_args__ = (
        db.Index("ix_login_throttle_updated_at", "updated_at"),
    )
