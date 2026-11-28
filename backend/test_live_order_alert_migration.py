from sqlalchemy import Column, Integer, MetaData, String, create_engine, inspect, text
from sqlalchemy.schema import Table

from migrations.add_order_staff_acknowledgement import upgrade


def test_order_staff_acknowledgement_migration_is_idempotent():
    engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    Table("user", metadata, Column("id", Integer, primary_key=True))
    Table(
        "order",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("business_id", Integer, nullable=False),
        Column("status", String(50)),
    )
    metadata.create_all(engine)

    assert set(upgrade(engine)) == {"staff_acknowledged_at", "staff_acknowledged_by"}
    assert upgrade(engine) == []

    columns = {column["name"] for column in inspect(engine).get_columns("order")}
    assert {"staff_acknowledged_at", "staff_acknowledged_by"}.issubset(columns)
    indexes = {index["name"] for index in inspect(engine).get_indexes("order")}
    assert "ix_order_live_alert_ack" in indexes

    with engine.begin() as connection:
        connection.execute(text('INSERT INTO "user" (id) VALUES (1)'))
        connection.execute(text('INSERT INTO "order" (id, business_id, status, staff_acknowledged_by) VALUES (1, 10, \'Pending\', 1)'))
        assert connection.execute(text('SELECT staff_acknowledged_by FROM "order" WHERE id=1')).scalar_one() == 1

    engine.dispose()
