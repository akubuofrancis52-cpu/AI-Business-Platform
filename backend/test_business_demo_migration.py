from sqlalchemy import create_engine, inspect, text

from migrations.add_business_demo_flag import upgrade


def test_demo_flag_migration_is_idempotent_and_defaults_existing_tenants_off():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text(
            'CREATE TABLE business (id INTEGER PRIMARY KEY, name VARCHAR(150) NOT NULL)'
        ))
        connection.execute(text(
            "INSERT INTO business (id, name) VALUES (1, 'Existing restaurant')"
        ))

    assert upgrade(engine) == ["business.is_demo"]
    assert upgrade(engine) == []

    with engine.connect() as connection:
        row = connection.execute(text(
            "SELECT id, is_demo FROM business WHERE id = 1"
        )).one()
        assert row.is_demo in (0, False)
    indexes = {item["name"] for item in inspect(engine).get_indexes("business")}
    assert "ix_business_is_demo" in indexes
