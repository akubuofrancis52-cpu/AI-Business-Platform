"""Add Payment.checkout_url.

Safe to run more than once. Supports SQLite and PostgreSQL and preserves
all existing payment rows.
"""

from sqlalchemy import inspect, text

TABLE_NAME = "payment"
COLUMN_NAME = "checkout_url"


def migrate(engine):
    if engine.dialect.name not in {"sqlite", "postgresql"}:
        raise RuntimeError(
            f"Unsupported database dialect: {engine.dialect.name}"
        )

    with engine.begin() as connection:
        inspector = inspect(connection)
        if not inspector.has_table(TABLE_NAME):
            raise RuntimeError(
                "The payment table does not exist. Initialize the database first."
            )

        columns = {
            column["name"]
            for column in inspect(connection).get_columns(TABLE_NAME)
        }
        if COLUMN_NAME not in columns:
            connection.execute(
                text(
                    "ALTER TABLE payment ADD COLUMN checkout_url TEXT"
                )
            )
            print("Added payment.checkout_url.")
        else:
            print("Column payment.checkout_url already exists.")

    print("Migration completed successfully.")


if __name__ == "__main__":
    import os
    import sys
    from pathlib import Path

    if os.environ.get("BOTIFY_ALLOW_SCHEMA_MIGRATION") != "1":
        raise SystemExit(
            "Refusing to migrate without explicit approval. "
            "Set BOTIFY_ALLOW_SCHEMA_MIGRATION=1 after verifying DATABASE_URL."
        )

    backend_dir = str(Path(__file__).resolve().parents[1])
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)

    from app import app, db

    with app.app_context():
        migrate(db.engine)
