from sqlalchemy import create_engine, inspect

from migrations.add_login_throttle import upgrade


def test_login_throttle_migration_is_idempotent():
    engine = create_engine("sqlite:///:memory:")
    assert set(upgrade(engine)) == {"table:login_throttle", "index:ix_login_throttle_updated_at"}
    assert upgrade(engine) == []
    inspector = inspect(engine)
    assert {"bucket_key", "attempts", "window_started_at", "blocked_until", "updated_at"}.issubset(
        {column["name"] for column in inspector.get_columns("login_throttle")}
    )
    assert "ix_login_throttle_updated_at" in {
        index["name"] for index in inspector.get_indexes("login_throttle")
    }
    engine.dispose()
