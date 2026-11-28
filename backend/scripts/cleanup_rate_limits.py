#!/usr/bin/env python3
"""Remove expired hashed rate-limit counters; safe to run from a daily job."""
from datetime import datetime, timedelta, timezone

import os

if os.environ.get("APP_ENV", "").strip().lower() not in {"production", "prod"}:
    raise SystemExit("Refusing cleanup: set APP_ENV=production explicitly.")

from app import app
from database.db import db
from models.rate_limit_bucket import RateLimitBucket

with app.app_context():
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=2)
    deleted = RateLimitBucket.query.filter(
        RateLimitBucket.updated_at < cutoff
    ).delete(synchronize_session=False)
    db.session.commit()
    print(f"Expired rate-limit buckets removed: {deleted}")
