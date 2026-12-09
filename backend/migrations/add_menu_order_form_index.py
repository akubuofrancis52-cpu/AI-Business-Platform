"""Add a composite index for tenant-scoped available menu listing."""

from sqlalchemy import inspect, text

INDEX_NAME = "ix_menu_business_available_category_name"


def upgrade(engine):
    if engine.dialect.name not in {"sqlite", "postgresql"}:
        raise RuntimeError(f"Unsupported database dialect: {engine.dialect.name}")
    inspector = inspect(engine)
    if not inspector.has_table("menu"):
        raise RuntimeError("menu table must exist before adding the order-form index")
    existing = {index["name"] for index in inspector.get_indexes("menu")}
    if INDEX_NAME in existing:
        return []

    # On PostgreSQL use CONCURRENTLY so the live menu table remains writable.
    # SQLite has no concurrent index creation; its small local DB migration is
    # performed inside a regular transaction.
    if engine.dialect.name == "postgresql":
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.execute(text(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {INDEX_NAME} "
                "ON menu (business_id, available, category, name)"
            ))
    else:
        with engine.begin() as connection:
            connection.execute(text(
                f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} "
                "ON menu (business_id, available, category, name)"
            ))
    return [INDEX_NAME]


if __name__ == "__main__":
    import os
    import sys
    from pathlib import Path

    if os.environ.get("BOTIFY_ALLOW_SCHEMA_MIGRATION") != "1":
        raise SystemExit(
            "Refusing to migrate without explicit approval. Set "
            "BOTIFY_ALLOW_SCHEMA_MIGRATION=1 only after verifying DATABASE_URL."
        )
    backend_dir = str(Path(__file__).resolve().parents[1])
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    from app import app, db
    with app.app_context():
        print(upgrade(db.engine))
