"""Add tenant-configured menu add-ons and persisted order customizations."""

from sqlalchemy import inspect, text


COLUMNS = {
    "menu": {"modifiers_json": "TEXT"},
    "order_item": {
        "base_price": "FLOAT",
        "modifiers_json": "TEXT",
        "special_instructions": "VARCHAR(500)",
    },
}


def upgrade(engine):
    if engine.dialect.name not in {"sqlite", "postgresql"}:
        raise RuntimeError(
            f"Unsupported database dialect: {engine.dialect.name}"
        )

    added = {}
    with engine.begin() as connection:
        for table_name, columns in COLUMNS.items():
            inspector = inspect(connection)
            if not inspector.has_table(table_name):
                raise RuntimeError(
                    f"Cannot add customizations: {table_name} table is missing."
                )
            existing = {
                column["name"]
                for column in inspect(connection).get_columns(table_name)
            }
            added[table_name] = []
            for column_name, sql_type in columns.items():
                if column_name in existing:
                    continue
                connection.execute(text(
                    f'ALTER TABLE "{table_name}" '
                    f'ADD COLUMN "{column_name}" {sql_type}'
                ))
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
