"""Database-backed fixed-window limits shared across application workers."""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import time
from threading import Lock
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from database.db import db
from models.rate_limit_bucket import RateLimitBucket

logger = logging.getLogger(__name__)
_REDIS_CLIENT = None
_REDIS_CLIENT_URL = None
_REDIS_CLIENT_LOCK = Lock()
_REDIS_INCREMENT_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
    redis.call('PEXPIRE', KEYS[1], ARGV[1])
end
return count
"""


def _consume_redis_rate_limit(*, redis_url, bucket_key, remaining_ms):
    """Use one atomic Redis script and a process-wide pooled client."""
    global _REDIS_CLIENT, _REDIS_CLIENT_URL
    try:
        from redis import Redis
        from redis.exceptions import RedisError
    except ImportError as exc:
        raise RuntimeError("REDIS_URL is set but the redis package is unavailable.") from exc

    with _REDIS_CLIENT_LOCK:
        if _REDIS_CLIENT is None or _REDIS_CLIENT_URL != redis_url:
            _REDIS_CLIENT = Redis.from_url(
                redis_url,
                socket_connect_timeout=0.35,
                socket_timeout=0.35,
                health_check_interval=30,
                decode_responses=False,
            )
            _REDIS_CLIENT_URL = redis_url
        client = _REDIS_CLIENT

    try:
        count = client.eval(
            _REDIS_INCREMENT_SCRIPT,
            1,
            f"elyro:rate:v1:{bucket_key}",
            max(1, remaining_ms),
        )
    except RedisError:
        logger.warning("Redis rate limiter unavailable; falling back to persistent DB counter.")
        return None
    return int(count)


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

    redis_url = os.environ.get("REDIS_URL", "").strip()
    if redis_url:
        redis_count = _consume_redis_rate_limit(
            redis_url=redis_url,
            bucket_key=bucket_key,
            remaining_ms=(window_epoch + window_seconds - now_epoch) * 1000,
        )
        if redis_count is not None:
            retry_after = max(1, window_epoch + window_seconds - now_epoch)
            return redis_count <= limit, retry_after, redis_count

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
    # PostgreSQL/SQLite RETURNING gives the updated count in the same
    # statement. The former INSERT/UPDATE + SELECT + COMMIT path required
    # three network exchanges on remote PostgreSQL for every limited request.
    if dialect in {"postgresql", "sqlite"}:
        count = db.session.execute(
            statement.returning(RateLimitBucket.request_count)
        ).scalar_one()
    else:  # Defensive fallback if another supported dialect is added later.
        db.session.execute(statement)
        count = db.session.execute(
            select(RateLimitBucket.request_count).where(
                RateLimitBucket.bucket_key == bucket_key
            )
        ).scalar_one()
    db.session.commit()

    retry_after = max(1, window_epoch + window_seconds - now_epoch)
    return count <= limit, retry_after, int(count)
