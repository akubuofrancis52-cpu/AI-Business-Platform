from database.db import db


class RateLimitBucket(db.Model):
    """Hashed fixed-window request counter; no raw IP or request data."""

    __tablename__ = "rate_limit_bucket"

    bucket_key = db.Column(db.String(64), primary_key=True)
    request_count = db.Column(db.Integer, nullable=False, default=0)
    window_started_at = db.Column(db.DateTime, nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False)

    __table_args__ = (
        db.Index("ix_rate_limit_bucket_updated_at", "updated_at"),
    )
