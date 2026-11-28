"""Add immutable tax and currency snapshots to pending orders and orders.

Safe to run more than once. Supports PostgreSQL and SQLite.
Existing rows remain NULL so historical orders are not retroactively repriced.
"""

from sqlalchemy import inspect, text


COLUMNS = {
    "items_subtotal": "FLOAT",
    "tax_amount": "FLOAT",
    "tax_rate": "FLOAT",
    "tax_enabled": "BOOLEAN",
    "tax_inclusive": "BOOLEAN",
    "currency_code": "VARCHAR(3)",
    "currency_symbol": "VARCHAR(10)",
}


def upgrade(engine):
    if engine.dialect.name not in {"sqlite", "postgresql"}:
        raise RuntimeError(
            f"Unsupported database dialect: {engine.dialect.name}"
        )

    added = {"order": [], "pending_order": []}

    with engine.begin() as connection:
        inspector = inspect(connection)
        for table_name in ("order", "pending_order"):
            if not inspector.has_table(table_name):
                raise RuntimeError(
                    f"Cannot add pricing snapshot: {table_name} table is missing."
                )

            existing = {
                column["name"]
                for column in inspect(connection).get_columns(table_name)
            }

            for column_name, sql_type in COLUMNS.items():
                if column_name in existing:
                    continue
                connection.execute(
                    text(
                        f'ALTER TABLE "{table_name}" '
                        f'ADD COLUMN "{column_name}" {sql_type}'
                    )
                )
                added[table_name].append(column_name)

    return added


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
