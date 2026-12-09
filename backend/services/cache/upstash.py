"""Shared Upstash Redis REST client for Serva's Flask backend.

Credentials are loaded from the backend environment/.env using python-dotenv.
Keep Redis keys tenant-scoped (business_id) and never store payment truth here;
orders/payments remain authoritative in PostgreSQL and PayDunya IPN records.
"""
from __future__ import annotations

import os
from functools import lru_cache
from typing import Any

from upstash_redis import Redis


@lru_cache(maxsize=1)
def get_redis() -> Redis:
    """Return one reusable Redis client; fail clearly if configuration is absent."""
    url = os.getenv("UPSTASH_REDIS_REST_URL", "").strip()
    token = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    if not url or not token:
        raise RuntimeError(
            "Upstash Redis is not configured. Set UPSTASH_REDIS_REST_URL and "
            "UPSTASH_REDIS_REST_TOKEN in backend/.env."
        )
    return Redis(url=url, token=token)


def redis_is_configured() -> bool:
    return bool(os.getenv("UPSTASH_REDIS_REST_URL", "").strip() and
                os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip())


def ping_redis() -> Any:
    """Explicit connection check; only call from health checks/admin diagnostics."""
    return get_redis().ping()
