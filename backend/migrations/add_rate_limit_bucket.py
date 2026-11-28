"""Create the persistent fixed-window rate-limit bucket table. Idempotent."""
from sqlalchemy import inspect, text


def upgrade(engine):
    inspector = inspect(engine)
    if "rate_limit_bucket" in inspector.get_table_names():
        indexes = {
            index.get("name")
            for index in inspector.get_indexes("rate_limit_bucket")
        }
        if "ix_rate_limit_bucket_updated_at" not in indexes:
            with engine.begin() as connection:
                connection.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_rate_limit_bucket_updated_at "
                    "ON rate_limit_bucket (updated_at)"
                ))
            return ["index:ix_rate_limit_bucket_updated_at"]
        return []

    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE rate_limit_bucket ("
            "bucket_key VARCHAR(64) PRIMARY KEY, "
            "request_count INTEGER NOT NULL DEFAULT 0, "
            "window_started_at TIMESTAMP NOT NULL, "
            "updated_at TIMESTAMP NOT NULL)"
        ))
        connection.execute(text(
            "CREATE INDEX ix_rate_limit_bucket_updated_at "
            "ON rate_limit_bucket (updated_at)"
        ))
    return ["table:rate_limit_bucket", "index:ix_rate_limit_bucket_updated_at"]
