"""Add a unique order/ingredient reservation key after duplicate preflight."""

from sqlalchemy import inspect, text


INDEX_NAME = "uq_inventory_reservation_order_ingredient"
TABLE_NAME = "inventory_reservations"


def upgrade(engine):
    inspector = inspect(engine)
    if TABLE_NAME not in inspector.get_table_names():
        raise RuntimeError(
            f"Required table {TABLE_NAME!r} does not exist; initialize schema first."
        )

    existing_indexes = {
        index.get("name")
        for index in inspector.get_indexes(TABLE_NAME)
    }
    existing_constraints = {
        constraint.get("name")
        for constraint in inspector.get_unique_constraints(TABLE_NAME)
    }
    if INDEX_NAME in existing_indexes or INDEX_NAME in existing_constraints:
        return INDEX_NAME

    with engine.begin() as connection:
        duplicates = connection.execute(text(f"""
            SELECT order_id, ingredient_id, COUNT(*) AS row_count
            FROM {TABLE_NAME}
            GROUP BY order_id, ingredient_id
            HAVING COUNT(*) > 1
            ORDER BY order_id, ingredient_id
            LIMIT 10
        """)).fetchall()

        if duplicates:
            examples = ", ".join(
                f"order={row[0]}/ingredient={row[1]}/rows={row[2]}"
                for row in duplicates
            )
            raise RuntimeError(
                "Cannot add the inventory reservation uniqueness index: "
                f"duplicate rows must be reconciled first ({examples})."
            )

        connection.execute(text(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {INDEX_NAME} "
            f"ON {TABLE_NAME} (order_id, ingredient_id)"
        ))

    return INDEX_NAME
