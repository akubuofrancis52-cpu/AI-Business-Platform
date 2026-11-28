"""Database-backed fixed-window limits shared across application workers."""
from __future__ import annotations

import hashlib
import hmac
import time
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from database.db import db
from models.rate_limit_bucket import RateLimitBucket


def consume_rate_limit(
    *,
    secret_key: str,
    endpoint: str,
    remote_addr: str,
    limit: int,
    window_seconds: int,
    now_epoch: int | None = None,
) -> tuple[bool, int, int]:
    """Atomically consume one request and return (allowed, retry_after, count)."""
    if not secret_key or len(secret_key) < 32:
        raise RuntimeError("Rate limiter requires the configured application secret.")
    if not endpoint or not remote_addr or limit < 1 or window_seconds < 1:
        raise ValueError("Invalid rate-limit parameters.")

    now_epoch = int(time.time() if now_epoch is None else now_epoch)
    window_epoch = (now_epoch // window_seconds) * window_seconds
    window_start = datetime.fromtimestamp(window_epoch, tz=timezone.utc).replace(tzinfo=None)
    now = datetime.fromtimestamp(now_epoch, tz=timezone.utc).replace(tzinfo=None)

    material = f"request:{endpoint}:{remote_addr}:{window_epoch}".encode("utf-8")
    bucket_key = hmac.new(
        secret_key.encode("utf-8"), material, hashlib.sha256
    ).hexdigest()

    dialect = db.engine.dialect.name
    insert_factory = (
        postgres_insert if dialect == "postgresql"
        else sqlite_insert if dialect == "sqlite"
        else None
    )
    if insert_factory is None:
        raise RuntimeError(
            f"Persistent rate limiting is unsupported for database dialect {dialect}."
        )

    statement = insert_factory(RateLimitBucket).values(
        bucket_key=bucket_key,
        request_count=1,
        window_started_at=window_start,
        updated_at=now,
    ).on_conflict_do_update(
        index_elements=[RateLimitBucket.bucket_key],
        set_={
            "request_count": RateLimitBucket.request_count + 1,
            "updated_at": now,
        },
    )
    db.session.execute(statement)
    count = db.session.execute(
        select(RateLimitBucket.request_count).where(
            RateLimitBucket.bucket_key == bucket_key
        )
    ).scalar_one()
    db.session.commit()

    retry_after = max(1, window_epoch + window_seconds - now_epoch)
    return count <= limit, retry_after, int(count)
