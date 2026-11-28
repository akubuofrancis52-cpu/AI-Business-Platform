from app import app


def test_logout_clears_entire_session():
    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = 123
        current["demo_phone"] = "+22900000000"
        current["demo_business_id"] = 77
        current["temporary_state"] = "must-clear"

    response = client.post("/logout")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/login")
    with client.session_transaction() as current:
        assert dict(current) == {}


def test_classifier_failure_does_not_become_chat():
    from services.ai.agent import classify_message

    class BrokenProvider:
        def generate(self, *args, **kwargs):
            raise RuntimeError("provider unavailable")

    assert classify_message(BrokenProvider(), "Please change my order") is None


def test_classifier_invalid_output_does_not_become_chat():
    from services.ai.agent import classify_message

    class InvalidProvider:
        def generate(self, *args, **kwargs):
            return "maybe order-ish"

    assert classify_message(InvalidProvider(), "Please change my order") is None


def test_successful_login_issues_a_bounded_permanent_session():
    from uuid import uuid4

    from werkzeug.security import generate_password_hash

    from database.db import db
    from models.user import User

    suffix = uuid4().hex
    user = User(
        username=f"session-user-{suffix}",
        email=f"session-user-{suffix}@example.test",
        password=generate_password_hash("correct-horse-battery-staple"),
    )
    db.session.add(user)
    db.session.commit()
    user_id = user.id

    client = app.test_client()
    response = client.post(
        "/login",
        data={
            "email": f"session-user-{suffix}@example.test",
            "password": "correct-horse-battery-staple",
        },
    )

    assert response.status_code == 302
    with client.session_transaction() as current:
        assert current["user_id"] == user_id
        assert current.permanent is True
    assert app.config["PERMANENT_SESSION_LIFETIME"].total_seconds() == 12 * 60 * 60
