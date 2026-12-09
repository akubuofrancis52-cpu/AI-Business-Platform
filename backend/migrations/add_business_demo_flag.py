"""Add an explicit opt-in flag for the isolated public demo tenant."""

from sqlalchemy import inspect, text


def upgrade(engine):
    if engine.dialect.name not in {"sqlite", "postgresql"}:
        raise RuntimeError(f"Unsupported database dialect: {engine.dialect.name}")
    inspector = inspect(engine)
    if not inspector.has_table("business"):
        raise RuntimeError("business table must exist before adding the demo flag")
    columns = {column["name"] for column in inspector.get_columns("business")}
    changes = []
    with engine.begin() as connection:
        if "is_demo" not in columns:
            if engine.dialect.name == "postgresql":
                connection.execute(text(
                    "ALTER TABLE business ADD COLUMN is_demo BOOLEAN NOT NULL DEFAULT FALSE"
                ))
                connection.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_business_is_demo ON business (is_demo)"
                ))
            else:
                connection.execute(text(
                    "ALTER TABLE business ADD COLUMN is_demo BOOLEAN NOT NULL DEFAULT 0"
                ))
                connection.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_business_is_demo ON business (is_demo)"
                ))
            changes.append("business.is_demo")
    return changes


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
