"""Create the persistent, hashed login-throttle table. Idempotent."""

from sqlalchemy import inspect, text


def upgrade(engine):
    inspector = inspect(engine)
    if "login_throttle" in inspector.get_table_names():
        existing_indexes = {
            index.get("name")
            for index in inspector.get_indexes("login_throttle")
        }
        if "ix_login_throttle_updated_at" not in existing_indexes:
            with engine.begin() as connection:
                connection.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_login_throttle_updated_at "
                    "ON login_throttle (updated_at)"
                ))
            return ["index:ix_login_throttle_updated_at"]
        return []

    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE login_throttle ("
            "bucket_key VARCHAR(64) PRIMARY KEY, "
            "attempts INTEGER NOT NULL DEFAULT 0, "
            "window_started_at TIMESTAMP NOT NULL, "
            "blocked_until TIMESTAMP NULL, "
            "updated_at TIMESTAMP NOT NULL)"
        ))
        connection.execute(text(
            "CREATE INDEX ix_login_throttle_updated_at "
            "ON login_throttle (updated_at)"
        ))
    return ["table:login_throttle", "index:ix_login_throttle_updated_at"]
