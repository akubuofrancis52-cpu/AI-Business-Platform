from uuid import uuid4

from app import app
from database.db import db
from models.user import User


def test_registration_rejects_password_shorter_than_twelve_characters():
    client = app.test_client()
    response = client.post("/register", data={
        "username": "Short Password User",
        "email": f"short-{uuid4().hex}@example.test",
        "password": "short-pass1",
        "language": "English",
    })
    assert response.status_code == 200
    assert b"Password must be at least 12 characters" in response.data


def test_registration_accepts_twelve_character_passphrase():
    suffix = uuid4().hex
    email = f"long-{suffix}@example.test"
    client = app.test_client()
    response = client.post("/register", data={
        "username": f"LongPass-{suffix[:8]}",
        "email": email,
        "password": "correct-horse-battery",
        "language": "English",
    })
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/login")
    with app.app_context():
        user = User.query.filter_by(email=email).first()
        assert user is not None
        assert user.password != "correct-horse-battery"
