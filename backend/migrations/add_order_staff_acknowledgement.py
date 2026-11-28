"""Add durable staff acknowledgement state for pending-order alerts.

Idempotent and non-destructive. Existing pending orders remain unacknowledged
so the Live Order Desk can surface work that still needs staff attention.
"""

from sqlalchemy import inspect, text


def upgrade(engine):
    inspector = inspect(engine)
    if "order" not in inspector.get_table_names():
        raise RuntimeError("Cannot add order acknowledgements: order table is missing.")

    existing = {column["name"] for column in inspector.get_columns("order")}
    additions = {
        "staff_acknowledged_at": "TIMESTAMP",
        "staff_acknowledged_by": 'INTEGER REFERENCES "user"(id) ON DELETE SET NULL',
    }
    added = []

    with engine.begin() as connection:
        for name, sql_type in additions.items():
            if name in existing:
                continue
            connection.execute(text(
                f'ALTER TABLE "order" ADD COLUMN "{name}" {sql_type}'
            ))
            added.append(name)

        indexes = {index.get("name") for index in inspect(connection).get_indexes("order")}
        if "ix_order_live_alert_ack" not in indexes:
            connection.execute(text(
                'CREATE INDEX IF NOT EXISTS ix_order_live_alert_ack '
                'ON "order" (business_id, status, staff_acknowledged_at)'
            ))

    return added
