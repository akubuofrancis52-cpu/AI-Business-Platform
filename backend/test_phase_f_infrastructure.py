import json
import sqlite3
from pathlib import Path

import pytest

from app import app
from database.db import db
from models.rate_limit_bucket import RateLimitBucket
from services.rate_limiter import consume_rate_limit


def test_liveness_does_not_require_database():
    response = app.test_client().get("/health/live")
    assert response.status_code == 200
    assert response.get_json() == {"status": "ok"}


def test_readiness_executes_database_probe():
    response = app.test_client().get("/health/ready")
    assert response.status_code == 200
    assert response.get_json() == {"status": "ready"}


def test_readiness_fails_closed_when_database_probe_fails(monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("private database details")

    monkeypatch.setattr(db.session, "execute", fail)
    response = app.test_client().get("/health/ready")
    assert response.status_code == 503
    assert response.get_json() == {"status": "not_ready"}
    assert "private database details" not in response.get_data(as_text=True)
    db.session.rollback()


def test_persistent_rate_limiter_shares_fixed_window_counter():
    with app.app_context():
        db.session.query(RateLimitBucket).delete()
        db.session.commit()
        first = consume_rate_limit(
            secret_key=app.config["SECRET_KEY"],
            endpoint="test-endpoint",
            remote_addr="192.0.2.10",
            limit=2,
            window_seconds=60,
            now_epoch=180,
        )
        second = consume_rate_limit(
            secret_key=app.config["SECRET_KEY"],
            endpoint="test-endpoint",
            remote_addr="192.0.2.10",
            limit=2,
            window_seconds=60,
            now_epoch=181,
        )
        third = consume_rate_limit(
            secret_key=app.config["SECRET_KEY"],
            endpoint="test-endpoint",
            remote_addr="192.0.2.10",
            limit=2,
            window_seconds=60,
            now_epoch=182,
        )
        other_ip = consume_rate_limit(
            secret_key=app.config["SECRET_KEY"],
            endpoint="test-endpoint",
            remote_addr="192.0.2.11",
            limit=2,
            window_seconds=60,
            now_epoch=182,
        )
        assert first[0] is True and first[2] == 1
        assert second[0] is True and second[2] == 2
        assert third[0] is False and third[2] == 3
        assert other_ip[0] is True and other_ip[2] == 1
        stored_keys = [row.bucket_key for row in RateLimitBucket.query.all()]
        assert all(len(key) == 64 for key in stored_keys)
        assert "192.0.2." not in "".join(stored_keys)


def test_public_demo_chat_is_rate_limited(monkeypatch):
    with app.app_context():
        db.session.query(RateLimitBucket).delete()
        db.session.commit()
    monkeypatch.setitem(app.config, "RATE_LIMITS_ENABLED", True)
    client = app.test_client()
    responses = [
        client.post("/demo/chat", json={"message": "hello"}, environ_base={"REMOTE_ADDR": "198.51.100.9"})
        for _ in range(11)
    ]
    assert [response.status_code for response in responses[:10]] == [410] * 10
    assert responses[10].status_code == 429
    assert int(responses[10].headers["Retry-After"]) > 0


def test_sqlite_backup_and_restore_round_trip(tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, str(Path(__file__).parent / "scripts"))
    from database_backup import create_backup
    from database_restore import restore

    source = tmp_path / "source.sqlite3"
    connection = sqlite3.connect(source)
    connection.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, value TEXT)")
    connection.execute("INSERT INTO sample(value) VALUES ('before')")
    connection.commit()
    connection.close()

    backup, manifest = create_backup(
        database_url=f"sqlite:///{source}",
        backup_dir=tmp_path / "backups",
    )
    assert backup.exists() and manifest.exists()
    assert backup.stat().st_mode & 0o777 == 0o600
    data = json.loads(manifest.read_text())
    assert data["database_type"] == "sqlite"
    assert len(data["sha256"]) == 64

    target = tmp_path / "target.sqlite3"
    target_conn = sqlite3.connect(target)
    target_conn.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, value TEXT)")
    target_conn.execute("INSERT INTO sample(value) VALUES ('after')")
    target_conn.commit()
    target_conn.close()

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{target}")
    dry_run = restore(backup, apply=False, confirmed_database="target.sqlite3")
    assert "Dry run" in dry_run
    target_conn = sqlite3.connect(target)
    assert target_conn.execute("SELECT value FROM sample").fetchone()[0] == "after"
    target_conn.close()

    with pytest.raises(RuntimeError, match="does not match"):
        restore(backup, apply=True, confirmed_database="wrong-name")

    result = restore(backup, apply=True, confirmed_database="target.sqlite3")
    assert "Safety backup" in result
    target_conn = sqlite3.connect(target)
    assert target_conn.execute("SELECT value FROM sample").fetchone()[0] == "before"
    target_conn.close()


def test_rate_limit_migration_is_idempotent(tmp_path):
    from sqlalchemy import create_engine, inspect
    from migrations.add_rate_limit_bucket import upgrade

    engine = create_engine(f"sqlite:///{tmp_path / 'migration.sqlite3'}")
    try:
        first = upgrade(engine)
        second = upgrade(engine)
        assert first == [
            "table:rate_limit_bucket",
            "index:ix_rate_limit_bucket_updated_at",
        ]
        assert second == []
        assert "rate_limit_bucket" in inspect(engine).get_table_names()
    finally:
        engine.dispose()


def test_restore_rejects_modified_backup_checksum(tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, str(Path(__file__).parent / "scripts"))
    from database_backup import create_backup
    from database_restore import restore

    source = tmp_path / "source-checksum.sqlite3"
    connection = sqlite3.connect(source)
    connection.execute("CREATE TABLE sample (value TEXT)")
    connection.execute("INSERT INTO sample VALUES ('safe')")
    connection.commit()
    connection.close()
    backup, _ = create_backup(
        database_url=f"sqlite:///{source}",
        backup_dir=tmp_path / "checksum-backups",
    )

    target = tmp_path / "target-checksum.sqlite3"
    target_conn = sqlite3.connect(target)
    target_conn.execute("CREATE TABLE sample (value TEXT)")
    target_conn.commit()
    target_conn.close()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{target}")
    backup.write_bytes(backup.read_bytes() + b"tampered")

    with pytest.raises(RuntimeError, match="checksum"):
        restore(backup, apply=True, confirmed_database=target.name)


def test_redis_rate_limiter_uses_atomic_shared_counter(monkeypatch):
    import services.rate_limiter as limiter

    class FakeRedis:
        def __init__(self):
            self.counts = {}
            self.calls = []

        def eval(self, script, key_count, key, ttl_ms):
            self.calls.append((script, key_count, key, ttl_ms))
            self.counts[key] = self.counts.get(key, 0) + 1
            return self.counts[key]

    fake = FakeRedis()
    monkeypatch.setenv("REDIS_URL", "redis://test.invalid/0")
    monkeypatch.setattr(limiter, "_REDIS_CLIENT", fake)
    monkeypatch.setattr(limiter, "_REDIS_CLIENT_URL", "redis://test.invalid/0")

    with app.app_context():
        first = consume_rate_limit(
            secret_key=app.config["SECRET_KEY"], endpoint="redis-test",
            remote_addr="192.0.2.25", limit=2, window_seconds=60,
            now_epoch=180,
        )
        second = consume_rate_limit(
            secret_key=app.config["SECRET_KEY"], endpoint="redis-test",
            remote_addr="192.0.2.25", limit=2, window_seconds=60,
            now_epoch=181,
        )
        third = consume_rate_limit(
            secret_key=app.config["SECRET_KEY"], endpoint="redis-test",
            remote_addr="192.0.2.25", limit=2, window_seconds=60,
            now_epoch=182,
        )

    assert first == (True, 60, 1)
    assert second == (True, 59, 2)
    assert third == (False, 58, 3)
    assert len(fake.calls) == 3
    assert all(call[1] == 1 and call[2].startswith("elyro:rate:v1:") for call in fake.calls)
    assert all(call[3] > 0 for call in fake.calls)


def test_redis_rate_limiter_falls_back_to_database_when_redis_errors(monkeypatch):
    import services.rate_limiter as limiter
    from redis.exceptions import ConnectionError as RedisConnectionError

    class BrokenRedis:
        def eval(self, *args, **kwargs):
            raise RedisConnectionError("test outage")

    monkeypatch.setenv("REDIS_URL", "redis://test.invalid/0")
    monkeypatch.setattr(limiter, "_REDIS_CLIENT", BrokenRedis())
    monkeypatch.setattr(limiter, "_REDIS_CLIENT_URL", "redis://test.invalid/0")
    with app.app_context():
        db.session.query(RateLimitBucket).delete()
        db.session.commit()
        result = consume_rate_limit(
            secret_key=app.config["SECRET_KEY"], endpoint="redis-fallback",
            remote_addr="192.0.2.26", limit=2, window_seconds=60,
            now_epoch=180,
        )
        assert result == (True, 60, 1)
        assert RateLimitBucket.query.count() == 1
