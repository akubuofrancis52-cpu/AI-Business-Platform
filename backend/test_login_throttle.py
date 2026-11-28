from uuid import uuid4

from werkzeug.security import generate_password_hash

from app import app
from database.db import db
from models.login_throttle import LoginThrottle
from models.user import User


def _login(client, email, password="wrong-password", remote_addr="127.0.0.1"):
    return client.post(
        "/login",
        data={"email": email, "password": password},
        environ_overrides={"REMOTE_ADDR": remote_addr},
    )


def test_login_throttle_blocks_after_five_failures_for_same_email_and_ip():
    email = f"throttle-{uuid4().hex}@example.test"
    client = app.test_client()

    for _ in range(5):
        response = _login(client, email)
        assert response.status_code == 200

    blocked = _login(client, email)
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) > 0
    assert b"Too many failed sign-in attempts" in blocked.data


def test_login_throttle_isolated_by_email_and_ip_pair():
    email = f"pair-{uuid4().hex}@example.test"
    client = app.test_client()

    for _ in range(5):
        assert _login(client, email, remote_addr="192.0.2.10").status_code == 200

    # The same email from a different source address has its own bucket.
    assert _login(client, email, remote_addr="192.0.2.11").status_code == 200
    # A different email from the original address is also independent.
    other_email = f"other-{uuid4().hex}@example.test"
    assert _login(client, other_email, remote_addr="192.0.2.10").status_code == 200


def test_successful_login_clears_its_failure_bucket():
    suffix = uuid4().hex
    email = f"reset-{suffix}@example.test"
    user = User(
        username=f"reset-{suffix[:8]}",
        email=email,
        password=generate_password_hash("a-long-test-passphrase"),
    )
    with app.app_context():
        db.session.add(user)
        db.session.commit()

    client = app.test_client()
    for _ in range(4):
        assert _login(client, email).status_code == 200

    success = _login(client, email, password="a-long-test-passphrase")
    assert success.status_code == 302

    for _ in range(5):
        assert _login(client, email).status_code == 200
    assert _login(client, email).status_code == 429


def test_login_throttle_stores_only_hashed_bucket_keys():
    email = f"privacy-{uuid4().hex}@example.test"
    client = app.test_client()
    _login(client, email)
    with app.app_context():
        from app import _login_throttle_bucket
        key = _login_throttle_bucket(email, "127.0.0.1")
        row = LoginThrottle.query.filter_by(bucket_key=key).one()
        assert email not in row.bucket_key
        assert "127.0.0.1" not in row.bucket_key
        assert len(row.bucket_key) == 64
