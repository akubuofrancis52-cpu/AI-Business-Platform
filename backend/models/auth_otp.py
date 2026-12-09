from datetime import datetime, timezone

from database.db import db


class AuthOTP(db.Model):
    """Hashed, short-lived one-time codes for account recovery and phone verification."""

    __tablename__ = "auth_otp"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    purpose = db.Column(db.String(32), nullable=False, index=True)
    channel = db.Column(db.String(16), nullable=False)
    destination = db.Column(db.String(254), nullable=False)
    code_digest = db.Column(db.String(64), nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    consumed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None), index=True)
