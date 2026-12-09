"""Create account phone and one-time password recovery storage. Idempotent."""

from sqlalchemy import inspect, text


def upgrade(engine):
    changes = []
    inspector = inspect(engine)
    columns = {column["name"] for column in inspector.get_columns("user")}
    dialect = engine.dialect.name
    with engine.begin() as connection:
        if "phone_number" not in columns:
            connection.execute(text('ALTER TABLE "user" ADD COLUMN phone_number VARCHAR(32)'))
            changes.append("user.phone_number")
        if "phone_verified_at" not in columns:
            connection.execute(text('ALTER TABLE "user" ADD COLUMN phone_verified_at TIMESTAMP NULL'))
            changes.append("user.phone_verified_at")
        tables = set(inspect(connection).get_table_names())
        if "auth_otp" not in tables:
            identity = "SERIAL PRIMARY KEY" if dialect == "postgresql" else "INTEGER PRIMARY KEY AUTOINCREMENT"
            connection.execute(text(
                f"CREATE TABLE auth_otp ("
                f"id {identity}, "
                f"user_id INTEGER NOT NULL REFERENCES \"user\"(id) ON DELETE CASCADE, "
                f"purpose VARCHAR(32) NOT NULL, channel VARCHAR(16) NOT NULL, "
                f"destination VARCHAR(254) NOT NULL, code_digest VARCHAR(64) NOT NULL, "
                f"expires_at TIMESTAMP NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, "
                f"consumed_at TIMESTAMP NULL, created_at TIMESTAMP NOT NULL)"
            ))
            changes.append("table:auth_otp")
        indexes = {index["name"] for index in inspect(connection).get_indexes("auth_otp")}
        for name, column in (("ix_auth_otp_user_id", "user_id"), ("ix_auth_otp_purpose", "purpose"), ("ix_auth_otp_expires_at", "expires_at"), ("ix_auth_otp_created_at", "created_at")):
            if name not in indexes:
                connection.execute(text(f"CREATE INDEX {name} ON auth_otp ({column})"))
                changes.append(f"index:{name}")
        user_indexes = {index["name"] for index in inspect(connection).get_indexes("user")}
        if "ix_user_phone_number_unique" not in user_indexes:
            connection.execute(text('CREATE UNIQUE INDEX ix_user_phone_number_unique ON "user" (phone_number)'))
            changes.append("index:ix_user_phone_number_unique")
    return changes
