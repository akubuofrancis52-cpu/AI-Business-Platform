import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app import app
from database.db import db
from models.auth_otp import AuthOTP
from models.user import User


def _new_user():
    suffix = uuid4().hex
    user = User(
        username=f"recovery-{suffix[:10]}",
        email=f"recovery-{suffix}@example.test",
        password="old-hash-placeholder",
    )
    user.set_password("old-password-long-enough")
    db.session.add(user)
    db.session.commit()
    return user


def test_email_password_recovery_sends_real_email_boundary_and_resets_password(monkeypatch):
    sent = {}

    def fake_email(recipient, subject, body, reply_to=None):
        sent.update(recipient=recipient, subject=subject, body=body)
        return True

    monkeypatch.setattr("app.send_support_email", fake_email)
    user = _new_user()
    client = app.test_client()
    requested = client.post("/forgot-password", data={"email": user.email, "channel": "email"})
    assert requested.status_code == 302
    assert requested.headers["Location"].endswith("/reset-password?channel=email")
    assert sent["recipient"] == user.email
    code = re.search(r"\b(\d{6})\b", sent["body"]).group(1)

    reset = client.post("/reset-password", data={
        "email": user.email,
        "channel": "email",
        "code": code,
        "password": "a-brand-new-password",
        "confirm_password": "a-brand-new-password",
    })
    assert reset.status_code == 302
    with app.app_context():
        refreshed = db.session.get(User, user.id)
        assert refreshed.check_password("a-brand-new-password")
        assert AuthOTP.query.filter_by(user_id=user.id, purpose="password_reset", consumed_at=None).count() == 0


def test_sms_password_recovery_requires_verified_phone_and_uses_sms_provider(monkeypatch):
    sent = {}

    def fake_sms(destination, body):
        sent.update(destination=destination, body=body)
        return True

    monkeypatch.setattr("app._send_auth_sms", fake_sms)
    user = _new_user()
    user.phone_number = "+22961234567"
    user.phone_verified_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.session.commit()
    client = app.test_client()
    response = client.post("/forgot-password", data={"email": user.email, "channel": "sms"})
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/reset-password?channel=sms")
    assert sent["destination"] == "+22961234567"
    code = re.search(r"\b(\d{6})\b", sent["body"]).group(1)
    response = client.post("/reset-password", data={
        "email": user.email, "channel": "sms", "code": code,
        "password": "sms-recovery-password", "confirm_password": "sms-recovery-password",
    })
    assert response.status_code == 302
    with app.app_context():
        assert db.session.get(User, user.id).check_password("sms-recovery-password")


def test_unverified_phone_cannot_receive_password_recovery_sms(monkeypatch):
    called = []
    monkeypatch.setattr("app._send_auth_sms", lambda *args: called.append(args) or True)
    user = _new_user()
    user.phone_number = "+22961234568"
    user.phone_verified_at = None
    db.session.commit()
    client = app.test_client()
    response = client.post("/forgot-password", data={"email": user.email, "channel": "sms"})
    assert response.status_code == 302
    assert called == []
    with app.app_context():
        assert AuthOTP.query.filter_by(user_id=user.id, purpose="password_reset").count() == 0


def test_password_reset_otp_is_single_use_and_attempt_limited(monkeypatch):
    monkeypatch.setattr("app.send_support_email", lambda *args, **kwargs: True)
    user = _new_user()
    client = app.test_client()
    client.post("/forgot-password", data={"email": user.email, "channel": "email"})
    with app.app_context():
        otp = AuthOTP.query.filter_by(user_id=user.id, purpose="password_reset").one()
        otp.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
        db.session.commit()
    response = client.post("/reset-password", data={
        "email": user.email, "channel": "email", "code": "123456",
        "password": "expired-reset-password", "confirm_password": "expired-reset-password",
    })
    assert response.status_code == 400
    with app.app_context():
        assert not db.session.get(User, user.id).check_password("expired-reset-password")


def test_forgot_password_response_does_not_reveal_account_existence():
    client = app.test_client()
    known = _new_user()
    existing = client.post("/forgot-password", data={"email": known.email, "channel": "email"})
    missing = client.post("/forgot-password", data={"email": f"missing-{uuid4().hex}@example.test", "channel": "email"})
    assert existing.status_code == missing.status_code == 302
    assert existing.headers["Location"] == missing.headers["Location"]


def test_phone_verification_marks_number_verified_only_after_correct_code(monkeypatch):
    sent = {}
    monkeypatch.setattr("app._send_auth_sms", lambda destination, body: sent.update(destination=destination, body=body) or True)
    user = _new_user()
    client = app.test_client()
    with client.session_transaction() as session:
        session["user_id"] = user.id
    response = client.post("/account/phone", data={"action": "send", "phone_number": "+2290161234567"})
    assert response.status_code == 200
    assert sent["destination"] == "+2290161234567"
    assert b"Six-digit verification code" in response.data
    code = re.search(r"\b(\d{6})\b", sent["body"]).group(1)
    with app.app_context():
        saved = db.session.get(User, user.id)
        assert saved.phone_number is None
        assert saved.phone_verified_at is None
    response = client.post("/account/phone", data={"action": "verify", "code": code})
    assert response.status_code == 200
    with app.app_context():
        saved = db.session.get(User, user.id)
        assert saved.phone_number == "+2290161234567"
        assert saved.phone_verified_at is not None


def test_replacing_phone_preserves_existing_verified_number_until_new_otp_is_confirmed(monkeypatch):
    sent = {}
    monkeypatch.setattr("app._send_auth_sms", lambda destination, body: sent.update(destination=destination, body=body) or True)
    user = _new_user()
    original_verified_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=5)
    user.phone_number = "+2290161234568"
    user.phone_verified_at = original_verified_at
    db.session.commit()
    client = app.test_client()
    with client.session_transaction() as session:
        session["user_id"] = user.id
    response = client.post("/account/phone", data={"action": "send", "phone_number": "+2290161234569"})
    assert response.status_code == 200
    with app.app_context():
        saved = db.session.get(User, user.id)
        assert saved.phone_number == "+2290161234568"
        assert saved.phone_verified_at == original_verified_at
    code = re.search(r"\b(\d{6})\b", sent["body"]).group(1)
    response = client.post("/account/phone", data={"action": "verify", "code": code})
    assert response.status_code == 200
    with app.app_context():
        saved = db.session.get(User, user.id)
        assert saved.phone_number == "+2290161234569"
        assert saved.phone_verified_at is not None
        assert saved.phone_verified_at > original_verified_at


def test_failed_sms_delivery_does_not_replace_existing_verified_phone(monkeypatch):
    monkeypatch.setattr("app._send_auth_sms", lambda *args: False)
    user = _new_user()
    original_verified_at = datetime.now(timezone.utc).replace(tzinfo=None)
    user.phone_number = "+2290161234570"
    user.phone_verified_at = original_verified_at
    db.session.commit()
    client = app.test_client()
    with client.session_transaction() as session:
        session["user_id"] = user.id
    response = client.post("/account/phone", data={"action": "send", "phone_number": "+2290161234571"})
    assert response.status_code == 200
    with app.app_context():
        saved = db.session.get(User, user.id)
        assert saved.phone_number == "+2290161234570"
        assert saved.phone_verified_at == original_verified_at
        otp = AuthOTP.query.filter_by(user_id=user.id, purpose="phone_verification").one()
        assert otp.consumed_at is not None


def test_phone_verification_does_not_accept_code_without_active_pending_destination():
    user = _new_user()
    client = app.test_client()
    with client.session_transaction() as session:
        session["user_id"] = user.id
    response = client.post("/account/phone", data={"action": "verify", "code": "123456"})
    assert response.status_code == 200
    with app.app_context():
        assert db.session.get(User, user.id).phone_verified_at is None


def test_phone_verification_page_shows_pending_code_form_only_for_active_otp(monkeypatch):
    sent = {}
    monkeypatch.setattr("app._send_auth_sms", lambda destination, body: sent.update(destination=destination, body=body) or True)
    user = _new_user()
    client = app.test_client()
    with client.session_transaction() as session:
        session["user_id"] = user.id
    first = client.get("/account/phone")
    assert b"Six-digit verification code" not in first.data
    response = client.post("/account/phone", data={"action": "send", "phone_number": "+2290161234572"})
    assert b"Six-digit verification code" in response.data
    assert b"*****4572" in response.data



def test_valid_otp_consumption_stays_in_callers_transaction_until_password_change_commit():
    from app import _check_auth_otp, _otp_digest

    user = _new_user()
    record = AuthOTP(
        user_id=user.id,
        purpose="password_reset",
        channel="email",
        destination=user.email,
        code_digest=_otp_digest("654321"),
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=10),
    )
    db.session.add(record)
    db.session.commit()

    assert _check_auth_otp(user, "password_reset", "email", "654321") is True
    assert record.consumed_at is not None
    db.session.rollback()
    with app.app_context():
        saved = AuthOTP.query.filter_by(id=record.id).one()
        assert saved.consumed_at is None


def test_invalid_otp_attempts_are_limited_and_code_is_consumed(monkeypatch):
    from app import _check_auth_otp, _otp_digest
    user = _new_user()
    record = AuthOTP(
        user_id=user.id,
        purpose="password_reset",
        channel="email",
        destination=user.email,
        code_digest=_otp_digest("654321"),
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=10),
    )
    db.session.add(record)
    db.session.commit()
    for _ in range(5):
        assert _check_auth_otp(user, "password_reset", "email", "000000") is False
    with app.app_context():
        saved = AuthOTP.query.filter_by(id=record.id).one()
        assert saved.attempts == 5
        assert saved.consumed_at is not None


def test_benin_phone_verification_requires_current_10_digit_number(monkeypatch):
    called = []
    monkeypatch.setattr("app._send_auth_sms", lambda *args: called.append(args) or True)
    user = _new_user()
    client = app.test_client()
    with client.session_transaction() as session:
        session["user_id"] = user.id
    response = client.post("/account/phone", data={"action": "send", "phone_number": "+22961234567"})
    assert response.status_code == 200
    assert b"current 10-digit format" in response.data
    assert called == []
    with app.app_context():
        assert AuthOTP.query.filter_by(user_id=user.id, purpose="phone_verification").count() == 0


def test_auth_sms_fails_closed_when_twilio_is_not_configured(monkeypatch):
    from app import _send_auth_sms
    for key in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_MESSAGING_SERVICE_SID", "TWILIO_FROM_NUMBER"):
        monkeypatch.setenv(key, "")
    called = []
    monkeypatch.setattr("app.requests.post", lambda *args, **kwargs: called.append((args, kwargs)))
    assert _send_auth_sms("+2290161234567", "Serva verification code") is False
    assert called == []


def test_auth_sms_prefers_dedicated_api_key_over_account_auth_token(monkeypatch):
    from app import _send_auth_sms
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC" + "1" * 32)
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "legacy-account-token")
    monkeypatch.setenv("TWILIO_API_KEY_SID", "SK" + "2" * 32)
    monkeypatch.setenv("TWILIO_API_KEY_SECRET", "dedicated-api-key-secret")
    monkeypatch.setenv("TWILIO_MESSAGING_SERVICE_SID", "MG" + "3" * 32)
    monkeypatch.setenv("TWILIO_FROM_NUMBER", "")

    class CreatedResponse:
        status_code = 201
        def json(self):
            return {"sid": "SM" + "4" * 32}

    captured = {}
    def fake_post(url, **kwargs):
        captured["auth"] = kwargs["auth"]
        return CreatedResponse()
    monkeypatch.setattr("app.requests.post", fake_post)
    assert _send_auth_sms("+2290161234567", "Serva OTP") is True
    assert captured["auth"] == ("SK" + "2" * 32, "dedicated-api-key-secret")


def test_auth_sms_requires_twilio_created_message_response(monkeypatch):
    from app import _send_auth_sms
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC" + "1" * 32)
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "test-token-only")
    monkeypatch.setenv("TWILIO_MESSAGING_SERVICE_SID", "MG" + "2" * 32)
    monkeypatch.setenv("TWILIO_FROM_NUMBER", "")

    class CreatedResponse:
        status_code = 201
        def json(self):
            return {"sid": "SM" + "3" * 32, "status": "queued"}

    captured = {}
    def fake_post(url, **kwargs):
        captured["url"] = url
        captured["payload"] = kwargs["data"]
        captured["timeout"] = kwargs["timeout"]
        return CreatedResponse()

    monkeypatch.setattr("app.requests.post", fake_post)
    assert _send_auth_sms("+2290161234567", "Serva verification code") is True
    assert captured["payload"]["To"] == "+2290161234567"
    assert captured["payload"]["MessagingServiceSid"].startswith("MG")
    assert captured["timeout"] == 12

    class RejectedResponse:
        status_code = 400
        def json(self):
            return {"message": "rejected"}

    monkeypatch.setattr("app.requests.post", lambda *args, **kwargs: RejectedResponse())
    assert _send_auth_sms("+2290161234567", "Serva verification code") is False


def test_auth_otp_migration_is_idempotent_on_sqlite():
    from sqlalchemy import create_engine, inspect, text
    from migrations.add_auth_otp import upgrade

    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE "user" (id INTEGER PRIMARY KEY, username VARCHAR(100), email VARCHAR(120), password VARCHAR(255))'))
    first = upgrade(engine)
    second = upgrade(engine)
    assert "table:auth_otp" in first
    assert "user.phone_number" in first
    assert second == []
    inspector = inspect(engine)
    assert {column["name"] for column in inspector.get_columns("user")} >= {"phone_number", "phone_verified_at"}
    assert "auth_otp" in inspector.get_table_names()
    engine.dispose()
