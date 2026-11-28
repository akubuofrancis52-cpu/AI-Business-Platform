"""Add tenant fulfilment settings and immutable order/preview fee snapshots."""
from sqlalchemy import inspect, text


def upgrade(engine):
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    required = {"business_settings", "order", "pending_order"}
    missing = required - tables
    if missing:
        raise RuntimeError("Cannot add fulfilment policy; missing tables: " + ", ".join(sorted(missing)))
    additions = {
        "business_settings": {
            "delivery_enabled": "BOOLEAN NOT NULL DEFAULT TRUE",
            "pickup_enabled": "BOOLEAN NOT NULL DEFAULT TRUE",
            "minimum_order_amount": "NUMERIC(12,2) NOT NULL DEFAULT 0",
            "base_delivery_fee": "NUMERIC(12,2) NOT NULL DEFAULT 0",
            "delivery_fee_taxable": "BOOLEAN NOT NULL DEFAULT FALSE",
            "delivery_zones_text": "TEXT",
            "estimated_prep_time_minutes": "INTEGER NOT NULL DEFAULT 30",
            "accepting_orders": "BOOLEAN NOT NULL DEFAULT TRUE",
            "enforce_business_hours": "BOOLEAN NOT NULL DEFAULT FALSE",
            "opening_schedule_text": "TEXT",
        },
        "order": {
            "delivery_fee": "DOUBLE PRECISION NOT NULL DEFAULT 0",
            "delivery_fee_taxable": "BOOLEAN NOT NULL DEFAULT FALSE",
            "delivery_fee_tax_amount": "DOUBLE PRECISION NOT NULL DEFAULT 0",
            "delivery_zone": "VARCHAR(120)",
            "estimated_prep_time_minutes": "INTEGER",
        },
        "pending_order": {
            "delivery_fee": "DOUBLE PRECISION NOT NULL DEFAULT 0",
            "delivery_fee_taxable": "BOOLEAN NOT NULL DEFAULT FALSE",
            "delivery_fee_tax_amount": "DOUBLE PRECISION NOT NULL DEFAULT 0",
            "delivery_zone": "VARCHAR(120)",
            "estimated_prep_time_minutes": "INTEGER",
        },
    }
    changes = []
    with engine.begin() as connection:
        for table, columns in additions.items():
            existing = {column["name"] for column in inspect(connection).get_columns(table)}
            for name, sql_type in columns.items():
                if name in existing:
                    continue
                connection.execute(text(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {sql_type}'))
                changes.append(f"{table}.{name}")
    return changes
