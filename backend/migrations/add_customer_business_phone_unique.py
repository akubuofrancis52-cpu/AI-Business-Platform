"""Enforce one customer identity per restaurant and phone number.

The migration refuses to proceed if legacy duplicate identities exist.
It never deletes, merges, or rewrites customer/conversation/order history.
"""

from sqlalchemy import inspect, text


INDEX_NAME = "uq_customer_business_phone"


def upgrade(engine):
    if engine.dialect.name not in {"sqlite", "postgresql"}:
        raise RuntimeError(
            f"Unsupported database dialect: {engine.dialect.name}"
        )

    with engine.begin() as connection:
        inspector = inspect(connection)
        if not inspector.has_table("customer"):
            raise RuntimeError("Cannot enforce customer identity: customer table is missing.")

        duplicates = connection.execute(text("""
            SELECT business_id, COUNT(*) AS duplicate_count
            FROM customer
            GROUP BY business_id, phone
            HAVING COUNT(*) > 1
            ORDER BY duplicate_count DESC
            LIMIT 10
        """)).fetchall()

        if duplicates:
            summary = ", ".join(
                f"business_id={row[0]} (rows={row[1]})"
                for row in duplicates
            )
            raise RuntimeError(
                "Customer identity migration stopped: duplicate "
                "(business_id, phone) records exist. Resolve/merge them "
                f"with an explicit data plan first. Duplicate groups: {summary}"
            )

        connection.execute(text(
            f'CREATE UNIQUE INDEX IF NOT EXISTS "{INDEX_NAME}" '
            'ON "customer" ("business_id", "phone")'
        ))

    return INDEX_NAME


if __name__ == "__main__":
    import os
    import sys
    from pathlib import Path

    if os.environ.get("BOTIFY_ALLOW_SCHEMA_MIGRATION") != "1":
        raise SystemExit(
            "Refusing to migrate without explicit approval. "
            "Set BOTIFY_ALLOW_SCHEMA_MIGRATION=1 only after verifying DATABASE_URL."
        )

    backend_dir = str(Path(__file__).resolve().parents[1])
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)

    from app import app, db

    with app.app_context():
        print(upgrade(db.engine))
