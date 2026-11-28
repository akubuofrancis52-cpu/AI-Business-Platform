#!/usr/bin/env python3
"""Apply the additive rate-limit table migration to the configured DB."""
import os

if os.environ.get("APP_ENV", "").strip().lower() not in {"production", "prod"}:
    raise SystemExit("Refusing migration: set APP_ENV=production explicitly.")

from app import app, db
from migrations.add_rate_limit_bucket import upgrade

with app.app_context():
    changes = upgrade(db.engine)
    print("Rate-limit schema migration complete.")
    print("Schema changes:", ", ".join(changes) if changes else "none (already current)")
