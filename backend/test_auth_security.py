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
    with client.session_transaction() as current:
        current["demo_phone"] = "+22900000000"
        current["demo_business_id"] = 987
        current["pre_auth_state"] = "must-not-survive-login"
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
        assert "demo_phone" not in current
        assert "demo_business_id" not in current
        assert "pre_auth_state" not in current
    assert app.config["PERMANENT_SESSION_LIFETIME"].total_seconds() == 12 * 60 * 60



def test_login_blocks_after_five_failed_attempts_and_sets_retry_after():
    from uuid import uuid4

    from models.login_throttle import LoginThrottle

    email = f"throttle-{uuid4().hex}@example.test"
    client = app.test_client()
    remote = {"REMOTE_ADDR": "198.51.100.44"}

    for _ in range(5):
        response = client.post(
            "/login",
            data={"email": email, "password": "incorrect-password"},
            environ_base=remote,
        )
        assert response.status_code == 200
        assert b"Invalid email or password" in response.data

    blocked = client.post(
        "/login",
        data={"email": email, "password": "incorrect-password"},
        environ_base=remote,
    )
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) > 0
    assert b"Too many failed sign-in attempts" in blocked.data

    with app.app_context():
        buckets = LoginThrottle.query.all()
        assert len(buckets) == 1
        assert buckets[0].attempts == 5
        assert email.encode() not in buckets[0].bucket_key.encode()
        assert "198.51.100.44" not in buckets[0].bucket_key


def test_successful_login_clears_previous_failure_bucket():
    from uuid import uuid4

    from werkzeug.security import generate_password_hash

    from database.db import db
    from models.login_throttle import LoginThrottle
    from models.user import User
    from app import _login_throttle_bucket

    suffix = uuid4().hex
    email = f"reset-throttle-{suffix}@example.test"
    remote_addr = "198.51.100.45"
    user = User(
        username=f"reset-throttle-{suffix[:8]}",
        email=email,
        password=generate_password_hash("correct-horse-battery-staple"),
    )
    db.session.add(user)
    db.session.commit()
    bucket_key = _login_throttle_bucket(email, remote_addr)

    client = app.test_client()
    for _ in range(4):
        response = client.post(
            "/login",
            data={"email": email, "password": "wrong-password"},
            environ_base={"REMOTE_ADDR": remote_addr},
        )
        assert response.status_code == 200

    with app.app_context():
        assert LoginThrottle.query.filter_by(bucket_key=bucket_key).one().attempts == 4

    success = client.post(
        "/login",
        data={"email": email, "password": "correct-horse-battery-staple"},
        environ_base={"REMOTE_ADDR": remote_addr},
    )
    assert success.status_code == 302
    with app.app_context():
        assert LoginThrottle.query.filter_by(bucket_key=bucket_key).count() == 0


def test_login_failure_message_does_not_reveal_account_existence():
    from uuid import uuid4

    from werkzeug.security import generate_password_hash

    from database.db import db
    from models.user import User

    suffix = uuid4().hex
    existing_email = f"existing-{suffix}@example.test"
    user = User(
        username=f"existing-{suffix[:8]}",
        email=existing_email,
        password=generate_password_hash("correct-horse-battery-staple"),
    )
    db.session.add(user)
    db.session.commit()

    client = app.test_client()
    existing = client.post(
        "/login",
        data={"email": existing_email, "password": "wrong-password"},
        environ_base={"REMOTE_ADDR": "198.51.100.46"},
    )
    unknown = client.post(
        "/login",
        data={"email": f"missing-{suffix}@example.test", "password": "wrong-password"},
        environ_base={"REMOTE_ADDR": "198.51.100.46"},
    )
    assert existing.status_code == unknown.status_code == 200
    assert b"Invalid email or password" in existing.data
    assert b"Invalid email or password" in unknown.data


def test_registration_endpoint_has_persistent_public_rate_limit(monkeypatch):
    from database.db import db
    from models.rate_limit_bucket import RateLimitBucket

    with app.app_context():
        RateLimitBucket.query.delete()
        db.session.commit()

    monkeypatch.setitem(app.config, "RATE_LIMITS_ENABLED", True)
    client = app.test_client()
    remote = {"REMOTE_ADDR": "198.51.100.47"}
    responses = [
        client.post(
            "/register",
            data={"username": "A", "email": "invalid", "password": "short"},
            environ_base=remote,
        )
        for _ in range(6)
    ]
    assert [response.status_code for response in responses[:5]] == [200] * 5
    assert responses[5].status_code == 429
    assert int(responses[5].headers["Retry-After"]) > 0


def test_protected_dashboard_routes_reject_anonymous_users():
    client = app.test_client()
    protected_pages = (
        "/dashboard",
        "/create-business",
        "/business/1",
        "/business/1/orders",
        "/business/1/customers",
        "/business/1/settings",
        "/business/1/ai",
        "/business/1/ai-order",
        "/business/1/inbox",
        "/support/tickets",
        "/admin/support",
    )

    for path in protected_pages:
        response = client.get(path)
        assert response.status_code == 302, (path, response.status_code)
        assert response.headers["Location"].endswith("/login"), path


def test_live_order_api_rejects_anonymous_users():
    response = app.test_client().get("/api/business/1/live-order-alerts")
    assert response.status_code == 401
    assert response.get_json()["error"] == "Authentication required."


def test_logout_is_post_only():
    response = app.test_client().get("/logout")
    assert response.status_code == 405


def test_unknown_login_still_verifies_a_dummy_password_hash(monkeypatch):
    import app as app_module

    calls = []
    original = app_module.check_password_hash

    def tracking_check(password_hash, password):
        calls.append(password_hash)
        return original(password_hash, password)

    monkeypatch.setattr(app_module, "check_password_hash", tracking_check)
    response = app.test_client().post(
        "/login",
        data={
            "email": "not-registered@example.test",
            "password": "incorrect-password",
        },
        environ_base={"REMOTE_ADDR": "198.51.100.48"},
    )

    assert response.status_code == 200
    assert len(calls) == 1
    assert calls[0] == app_module._DUMMY_LOGIN_PASSWORD_HASH


def test_logout_response_prevents_cached_authenticated_pages():
    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = 123
        current["business_id"] = 456
    response = client.post("/logout")
    assert response.status_code == 302
    assert response.headers["Cache-Control"].startswith("no-store")
    assert response.headers["Pragma"] == "no-cache"
    assert response.headers["Clear-Site-Data"] == '"cache"'
    with client.session_transaction() as current:
        assert dict(current) == {}


def test_login_page_does_not_repopulate_submitted_email_or_cache_auth_form():
    client = app.test_client()
    response = client.post("/login", data={"email": "private@example.test", "password": "wrong-password"})
    assert response.status_code == 200
    assert b'value="private@example.test"' not in response.data
    assert b'autocomplete="off"' in response.data
    assert response.headers["Cache-Control"].startswith("no-store")


def test_authenticated_dashboard_is_not_cacheable():
    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = 123
    response = client.get("/dashboard")
    assert response.headers["Cache-Control"].startswith("no-store")
    assert response.headers["Vary"] == "Cookie"
