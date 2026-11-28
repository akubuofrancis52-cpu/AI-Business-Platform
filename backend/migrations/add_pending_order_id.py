"""
Add Order.pending_order_id and a unique index.

Safe to run more than once.
Supports PostgreSQL and SQLite.
Does not delete or modify existing order records.
"""

from sqlalchemy import inspect, text


TABLE_NAME = "order"
COLUMN_NAME = "pending_order_id"
INDEX_NAME = "uq_order_pending_order_id"


def migrate(engine):
    dialect = engine.dialect.name

    if dialect not in {"sqlite", "postgresql"}:
        raise RuntimeError(
            f"Unsupported database dialect: {dialect}"
        )

    with engine.begin() as connection:
        inspector = inspect(connection)

        if not inspector.has_table(TABLE_NAME):
            raise RuntimeError(
                "The order table does not exist. "
                "Initialize the database before running this migration."
            )

        columns = {
            column["name"]: column
            for column in inspector.get_columns(TABLE_NAME)
        }

        if COLUMN_NAME not in columns:
            connection.execute(
                text(
                    'ALTER TABLE "order" '
                    'ADD COLUMN pending_order_id INTEGER'
                )
            )
            print("Added order.pending_order_id.")
        else:
            print("Column order.pending_order_id already exists.")

        # Check for duplicate references before creating the index.
        duplicates = connection.execute(
            text(
                """
                SELECT pending_order_id, COUNT(*) AS total
                FROM "order"
                WHERE pending_order_id IS NOT NULL
                GROUP BY pending_order_id
                HAVING COUNT(*) > 1
                """
            )
        ).fetchall()

        if duplicates:
            details = [
                {
                    "pending_order_id": row[0],
                    "count": row[1],
                }
                for row in duplicates
            ]
            raise RuntimeError(
                "Duplicate pending_order_id values found. "
                f"No unique index was created: {details}"
            )

        indexes = inspect(connection).get_indexes(TABLE_NAME)
        existing_index = next(
            (
                index
                for index in indexes
                if index["name"] == INDEX_NAME
            ),
            None,
        )

        if existing_index:
            if (
                not existing_index.get("unique")
                or existing_index.get("column_names")
                != [COLUMN_NAME]
            ):
                raise RuntimeError(
                    f"Index {INDEX_NAME} already exists but does "
                    "not have the expected unique definition."
                )

            print("Unique index already exists.")
        else:
            connection.execute(
                text(
                    'CREATE UNIQUE INDEX '
                    '"uq_order_pending_order_id" '
                    'ON "order" (pending_order_id)'
                )
            )
            print("Created unique index on order.pending_order_id.")

    print("Migration completed successfully.")


if __name__ == "__main__":
    import sys
    from pathlib import Path

    backend_dir = str(Path(__file__).resolve().parents[1])
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)

    from app import app, db

    with app.app_context():
        migrate(db.engine)
