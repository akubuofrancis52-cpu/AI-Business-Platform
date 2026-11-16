"""
Phase 1.6B — forgotten email address and account recovery.

Two flows, tested where each is actually decided:

  A  The public manual-recovery request: no lookup of any kind,
     auditable record, CSRF, rate limit.
  B  The authenticated email change: password, validation, honest
     delivery reporting, cancel, rate limit, CSRF.
  C  The confirmation token: digest-only storage, expiry twice, tamper,
     purpose binding both directions, single use, GET changes nothing,
     leak headers.
  D  The staff fallback: authorisation, required verification note,
     apply/close/decline, audit fields, idempotence.
  E  Nothing else about the account moves.

SMTP is faked at the `smtplib` boundary (same FakeSMTP as Phase 1.6A,
imported from that module so there is only one recorder to keep
honest), and no test contacts a real mail server, payment provider,
Meta, or model. No test touches a production database: conftest.py has
already pointed DATABASE_URL at the isolated test database.
"""

import re
from contextlib import contextmanager

import pytest

from database.db import db

from test_password_recovery import (
    FakeSMTP,
    _csrf,
    _destroy_user,
    _make_user,
    _mint_session_csrf,
)


# ============================================================
# FIXTURES
# ============================================================

@pytest.fixture
def app(monkeypatch):
    """
    The real application, imported inside the fixture so conftest.py
    has already pointed DATABASE_URL at the isolated test database.

    SMTP is deliberately left unconfigured unless a test asks for the
    fake, so no test can accidentally reach a real mail server.
    """

    monkeypatch.setenv("SECRET_KEY", "account-recovery-test-secret")
    monkeypatch.setenv(
        "PUBLIC_BASE_URL",
        "https://dashboard.example.test",
    )

    from app import app as flask_app

    flask_app.config.update(TESTING=True)

    return flask_app


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture(autouse=True)
def clean_recovery_state(app):
    """
    Reset the process-local limiters and empty the request table
    around every test.

    Both are module/session state: a budget deliberately exhausted by
    one test would lock the next one out of the form, and a request
    row left behind would make the next test's inbox counts wrong.
    """

    from services.auth import account_recovery, password_reset
    from models.account_recovery_request import AccountRecoveryRequest

    account_recovery.reset_recovery_limits()
    password_reset.revoke_all_reset_tokens()

    with app.app_context():
        db.session.query(AccountRecoveryRequest).delete()
        db.session.commit()

    yield

    account_recovery.reset_recovery_limits()
    password_reset.revoke_all_reset_tokens()

    with app.app_context():
        db.session.query(AccountRecoveryRequest).delete()
        db.session.commit()
        db.session.remove()


@pytest.fixture
def mail_config(monkeypatch):
    """The `app` module, whose SMTP_* globals are the mail config."""

    import app as app_module

    return app_module


@pytest.fixture
def no_smtp(mail_config, monkeypatch):
    """SMTP unconfigured: exactly a deployment with no mail set up."""

    monkeypatch.setattr(mail_config, "SMTP_HOST", "")
    monkeypatch.setattr(mail_config, "SMTP_USERNAME", "")
    monkeypatch.setattr(mail_config, "SMTP_PASSWORD", "")

    return mail_config


@pytest.fixture
def fake_smtp(mail_config, monkeypatch):
    """SMTP configured, delivery recorded, nothing sent anywhere."""

    monkeypatch.setattr(mail_config, "SMTP_HOST", "smtp.example.test")
    monkeypatch.setattr(mail_config, "SMTP_PORT", 587)
    monkeypatch.setattr(
        mail_config,
        "SMTP_USERNAME",
        "no-reply@example.test",
    )
    monkeypatch.setattr(
        mail_config,
        "SMTP_PASSWORD",
        "smtp-secret-value",
    )
    monkeypatch.setattr(mail_config, "SMTP_USE_TLS", True)

    FakeSMTP.sent = []
    FakeSMTP.instances = 0
    FakeSMTP.fail_on_send = False
    FakeSMTP.fail_on_login = False
    FakeSMTP.fail_on_connect = False

    monkeypatch.setattr("smtplib.SMTP", FakeSMTP)

    return FakeSMTP


@pytest.fixture
def owner(app):
    """An account with a business, an order and a menu item."""

    made = _make_user(app, "recovery")

    yield made

    _destroy_user(app, made)


@pytest.fixture
def other(app):
    """A second, unrelated account — for 'address already in use'."""

    made = _make_user(app, "second")

    yield made

    _destroy_user(app, made)


@pytest.fixture
def admin(app, monkeypatch):
    """The one staff account: email matching ADMIN_EMAIL, signed in."""

    import app as app_module

    from models.user import User

    monkeypatch.setattr(
        app_module,
        "ADMIN_EMAIL",
        "admin@example.test",
    )

    with app.app_context():

        user = User(
            username="recovery_admin",
            email="admin@example.test",
        )
        user.set_password("admin-password-1")

        db.session.add(user)
        db.session.commit()

        made = {
            "user_id": user.id,
            "email": user.email,
            "password": "admin-password-1",
        }

    yield made

    with app.app_context():

        db.session.query(User).filter(
            User.id == made["user_id"]
        ).delete(synchronize_session=False)

        db.session.commit()
        db.session.remove()


# ============================================================
# HELPERS
# ============================================================

@contextmanager
def fresh_session(app):
    """
    A brand-new SQLAlchemy session for DB assertions.

    The test harness holds one application context for the whole
    session, so Flask-SQLAlchemy's thread-scoped session — and with it
    the ORM identity map — is shared across every request in a test.
    Reading the model straight after a request can therefore return
    the pre-request state. `db.session.remove()` ends that session so
    the next access re-reads from the database.
    """

    with app.app_context():

        db.session.remove()

        try:
            yield db.session

        finally:
            db.session.remove()


def _login(client, email, password):
    """Sign in the way the login form does (anonymous POST: no CSRF)."""

    return client.post(
        "/login",
        data={
            "email": email,
            "password": password,
        },
        follow_redirects=True,
    )


def _submit_recovery_request(client, **overrides):
    """Fill and submit the public form exactly as a browser would."""

    data = {
        "name": "Ada Owner",
        "contact_hint": "+229 0000 0001",
        "restaurant_hint": "Ada's Kitchen",
        "details": "I registered the account last year.",
    }

    data.update(overrides)

    data["csrf_token"] = _csrf(client, "/forgot-email")

    return client.post(
        "/forgot-email",
        data=data,
        follow_redirects=True,
    )


def _stage_change(
    client,
    owner,
    new_email="new-owner@example.test",
    password=None,
):
    """Submit /account/email the way the signed-in owner would."""

    token = _csrf(client, "/account/email")

    return client.post(
        "/account/email",
        data={
            "new_email": new_email,
            "current_password": (
                password if password is not None
                else owner["password"]
            ),
            "csrf_token": token,
        },
        follow_redirects=True,
    )


def _confirm_token_from(message):
    """Pull the confirmation token out of the delivered email."""

    text_body = message.get_body(preferencelist=("plain",))
    html_body = message.get_body(preferencelist=("html",))

    assert text_body is not None, "no plain-text part"
    assert html_body is not None, "no HTML part"

    pattern = re.compile(
        r"https://dashboard\.example\.test"
        r"/account/email/confirm/([A-Za-z0-9._\-]+)"
    )

    match = pattern.search(text_body.get_content())

    assert match, "no confirmation link in the plain-text part"

    # Both parts must carry the same link, not two destinations.
    assert match.group(1) in html_body.get_content()

    return match.group(1)


def _stage_and_fetch_token(app, client, fake_smtp, owner, **kwargs):
    response = _stage_change(client, owner, **kwargs)

    assert len(fake_smtp.sent) == 1, "expected exactly one email"

    return response, _confirm_token_from(fake_smtp.sent[0])


def _latest_request_row(app):
    """The most recently submitted recovery request."""

    from models.account_recovery_request import AccountRecoveryRequest

    with fresh_session(app) as session:

        return (
            session.query(AccountRecoveryRequest)
            .order_by(AccountRecoveryRequest.id.desc())
            .first()
        )


def _staff_resolve(
    client,
    app,
    request_id,
    action,
    note,
    target_email=None,
    new_email=None,
    csrf_token=None,
):
    """POST a staff action from the signed-in admin's browser."""

    token = csrf_token or _csrf(
        client, "/admin/account-recovery"
    )

    data = {
        "action": action,
        "note": note,
        "csrf_token": token,
    }

    if target_email is not None:
        data["target_email"] = target_email

    if new_email is not None:
        data["new_email"] = new_email

    return client.post(
        f"/admin/account-recovery/{request_id}/resolve",
        data=data,
        follow_redirects=True,
    )


# ============================================================
# A — THE PUBLIC MANUAL-RECOVERY REQUEST
# ============================================================

def test_the_request_page_renders_and_never_asks_for_a_password(
    client,
):
    """The form collects identity, not credentials."""

    response = client.get("/forgot-email")

    assert response.status_code == 200

    body = response.get_data(as_text=True)

    assert 'name="csrf_token"' in body
    assert 'name="name"' in body
    assert 'name="contact_hint"' in body

    # Nothing password-shaped exists anywhere on this screen: there
    # is nothing here to trick a worried owner into handing over.
    assert 'name="password"' not in body
    assert 'type="password"' not in body

    # The screen states plainly that submitting changes nothing.
    assert "changes nothing" in body


def test_a_valid_request_is_recorded_with_a_reference(
    app,
    client,
):
    response = _submit_recovery_request(client)

    assert response.status_code == 200

    row = _latest_request_row(app)

    assert row is not None
    assert row.status == "open"
    assert row.reference.startswith("AR-")
    assert re.match(r"^AR-[A-Za-z0-9_-]{10,}$", row.reference)

    # What the requester wrote, stored verbatim...
    assert row.name == "Ada Owner"
    assert row.contact_hint == "+229 0000 0001"
    assert row.restaurant_hint == "Ada's Kitchen"
    assert row.details == "I registered the account last year."

    # ...and no account is attached to it: the public form does not
    # know, and cannot learn, which account this is about.
    assert row.user_id is None
    assert row.status == "open"
    assert row.request_ip == "127.0.0.1"

    body = response.get_data(as_text=True)

    assert "has been received" in body
    assert row.reference in body

    # The acknowledgement carries no account data: there is nothing
    # on this page that came out of any account.
    assert "example.test" not in body


def test_a_request_without_the_required_fields_changes_nothing(
    app,
    client,
):
    """Name and contact are required; a refusal writes no row."""

    missing_name = _submit_recovery_request(client, name="   ")

    body = missing_name.get_data(as_text=True)

    assert "Enter your name" in body
    assert _latest_request_row(app) is None

    missing_contact = _submit_recovery_request(
        client,
        contact_hint="",
    )

    body = missing_contact.get_data(as_text=True)

    assert "Enter a way for support to reach you" in body
    assert _latest_request_row(app) is None


def test_overlong_fields_are_refused_wholesale(app, client):
    """A field over its cap is refused, never silently truncated."""

    response = _submit_recovery_request(
        client,
        details="x" * 2001,
    )

    assert "too long" in response.get_data(as_text=True)
    assert _latest_request_row(app) is None


def test_csrf_is_enforced_on_the_public_form(client):
    """No token: refused before anything happens."""

    response = client.post(
        "/forgot-email",
        data={
            "name": "Ada Owner",
            "contact_hint": "+229 0000 0001",
        },
    )

    assert response.status_code == 400


def test_the_request_performs_no_account_lookup(
    app,
    client,
    monkeypatch,
):
    """
    The property the whole design rests on, asserted at the source.

    If any code on this path reached for `User.query`, the form could
    behave differently for a registered and an unregistered name —
    and it would be an enumeration oracle. So the descriptor is
    replaced with one that fails the test if it is touched at all.
    """

    from models.user import User

    class _ForbiddenQuery:
        def __get__(self, instance, owner):
            raise AssertionError(
                "the public recovery path must not query User"
            )

    monkeypatch.setattr(User, "query", _ForbiddenQuery())

    response = _submit_recovery_request(client)

    assert response.status_code == 200
    assert "has been received" in response.get_data(as_text=True)

    # The write still happened: refusing lookups did not break the
    # one thing the form is for.
    row = _latest_request_row(app)

    assert row is not None
    assert row.user_id is None


def test_the_rate_limit_stops_the_inbox_being_flooded(
    app,
    client,
    monkeypatch,
):
    monkeypatch.setenv("RECOVERY_REQUEST_LIMIT", "2")
    monkeypatch.setenv("RECOVERY_REQUEST_LIMIT_WINDOW", "600")

    for _ in range(2):
        _submit_recovery_request(client)

    with fresh_session(app) as session:

        from models.account_recovery_request import (
            AccountRecoveryRequest,
        )

        assert session.query(AccountRecoveryRequest).count() == 2

    refused = _submit_recovery_request(client)

    body = refused.get_data(as_text=True)

    assert "Too many recovery requests" in body
    assert "has been received" not in body

    with fresh_session(app) as session:

        from models.account_recovery_request import (
            AccountRecoveryRequest,
        )

        # A refused request is not recorded.
        assert session.query(AccountRecoveryRequest).count() == 2


def test_references_are_unique_between_requests(app, client):
    _submit_recovery_request(client)
    first = _latest_request_row(app)

    _submit_recovery_request(client)
    second = _latest_request_row(app)

    assert first.reference != second.reference


# ============================================================
# B — THE AUTHENTICATED EMAIL CHANGE
# ============================================================

def test_the_change_screen_requires_a_session(app, client):
    response = client.get("/account/email")

    assert response.status_code == 302
    assert "/login" in response.headers["Location"]


def test_a_wrong_password_refuses_the_change(
    app,
    client,
    owner,
    fake_smtp,
):
    _login(client, owner["email"], owner["password"])

    response = _stage_change(
        client,
        owner,
        password="not-the-password",
    )

    body = response.get_data(as_text=True)

    assert "current password is incorrect" in body
    assert fake_smtp.sent == []

    with fresh_session(app) as session:

        from models.user import User

        user = session.get(User, owner["user_id"])

        assert user.pending_email is None
        assert user.has_pending_email_change is False


def test_a_malformed_address_is_refused_before_anything(
    app,
    client,
    owner,
    fake_smtp,
):
    _login(client, owner["email"], owner["password"])

    for bad in ("", "   ", "not-an-address", "a@", "a@b"):

        response = _stage_change(
            client,
            owner,
            new_email=bad,
        )

        assert "Enter a valid email address" in (
            response.get_data(as_text=True)
        ), bad

    assert fake_smtp.sent == []

    with fresh_session(app) as session:

        from models.user import User

        user = session.get(User, owner["user_id"])

        assert user.pending_email is None


def test_the_current_address_cannot_be_the_new_one(
    app,
    client,
    owner,
    fake_smtp,
):
    _login(client, owner["email"], owner["password"])

    response = _stage_change(
        client,
        owner,
        new_email=owner["email"],
    )

    assert "already the address on this account" in (
        response.get_data(as_text=True)
    )
    assert fake_smtp.sent == []


def test_an_address_held_by_another_account_is_refused(
    app,
    client,
    owner,
    other,
    fake_smtp,
):
    _login(client, owner["email"], owner["password"])

    response = _stage_change(
        client,
        owner,
        new_email=other["email"],
    )

    assert "An account with that email already exists" in (
        response.get_data(as_text=True)
    )
    assert fake_smtp.sent == []

    with fresh_session(app) as session:

        from models.user import User

        assert session.get(
            User, other["user_id"]
        ).email == other["email"]


def test_an_address_pending_on_another_account_is_refused(
    app,
    client,
    owner,
    other,
    fake_smtp,
):
    """A mid-change address is held too — it cannot be squatted."""

    with app.app_context():

        from models.user import User

        user = session_user = db.session.get(
            User,
            other["user_id"],
        )
        user.pending_email = "held@example.test"
        db.session.commit()

    _login(client, owner["email"], owner["password"])

    response = _stage_change(
        client,
        owner,
        new_email="held@example.test",
    )

    assert "An account with that email already exists" in (
        response.get_data(as_text=True)
    )
    assert fake_smtp.sent == []


def test_a_successful_request_stages_the_change_and_mails_the_new_address(
    app,
    client,
    owner,
    fake_smtp,
):
    _login(client, owner["email"], owner["password"])

    response, token = _stage_and_fetch_token(
        app, client, fake_smtp, owner,
    )

    body = response.get_data(as_text=True)

    # The mail exists (the SMTP server accepted it), so naming it is
    # not a claim without evidence.
    assert (
        "A confirmation link was sent to new-owner@example.test"
        in body
    )

    # Delivered to the NEW address only.
    assert fake_smtp.sent[0]["To"] == "new-owner@example.test"

    with fresh_session(app) as session:

        from models.user import User

        user = session.get(User, owner["user_id"])

        # Staged, digest only, address not moved.
        assert user.pending_email == "new-owner@example.test"
        assert user.email == owner["email"]
        assert user.email_change_token_hash
        assert token not in user.email_change_token_hash
        assert token not in (user.email_change_token_salt or "")


def test_staging_alone_never_changes_who_can_sign_in(
    app,
    client,
    owner,
    fake_smtp,
):
    """The old address works, the new one does not — until confirmed."""

    _login(client, owner["email"], owner["password"])

    _stage_and_fetch_token(app, client, fake_smtp, owner)

    fresh = app.test_client()

    old = _login(fresh, owner["email"], owner["password"])
    assert "Welcome back" in old.get_data(as_text=True)

    new = _login(
        fresh,
        "new-owner@example.test",
        owner["password"],
    )
    assert "Invalid email or password" in new.get_data(as_text=True)


def test_smtp_failure_is_reported_honestly_and_stages_nothing(
    app,
    client,
    owner,
    fake_smtp,
):
    """No SMTP acceptance: no success claim, and the link dies."""

    _login(client, owner["email"], owner["password"])

    fake_smtp.fail_on_send = True

    response = _stage_change(client, owner)

    body = response.get_data(as_text=True)

    # Honest: it says the email could not be sent...
    assert "confirmation email could not be sent" in body
    # ...and claims nothing was sent.
    assert "A confirmation link was sent" not in body

    with fresh_session(app) as session:

        from models.user import User

        user = session.get(User, owner["user_id"])

        # No half-delivered state: pending cleared, no live token.
        assert user.has_pending_email_change is False
        assert user.email_change_token_hash is None
        assert user.email == owner["email"]


def test_unconfigured_smtp_is_refused_not_faked(
    app,
    client,
    owner,
    no_smtp,
):
    """A deployment with no mail cannot silently 'succeed'."""

    _login(client, owner["email"], owner["password"])

    response = _stage_change(client, owner)

    body = response.get_data(as_text=True)

    assert "confirmation email could not be sent" in body
    assert "A confirmation link was sent" not in body

    with fresh_session(app) as session:

        from models.user import User

        user = session.get(User, owner["user_id"])

        assert user.has_pending_email_change is False


def test_a_pending_change_can_be_cancelled(
    app,
    client,
    owner,
    fake_smtp,
):
    _login(client, owner["email"], owner["password"])

    _stage_and_fetch_token(app, client, fake_smtp, owner)

    token = _csrf(client, "/account/email")

    response = client.post(
        "/account/email",
        data={
            "cancel": "1",
            "csrf_token": token,
        },
        follow_redirects=True,
    )

    body = response.get_data(as_text=True)

    assert "pending email change was cancelled" in body
    assert "has not changed" in body

    with fresh_session(app) as session:

        from models.user import User

        user = session.get(User, owner["user_id"])

        assert user.has_pending_email_change is False
        assert user.pending_email is None
        assert user.email == owner["email"]


def test_the_change_budget_stops_password_grinding(
    app,
    client,
    owner,
    fake_smtp,
    monkeypatch,
):
    monkeypatch.setenv("EMAIL_CHANGE_RATE_LIMIT", "2")
    monkeypatch.setenv("EMAIL_CHANGE_RATE_LIMIT_WINDOW", "600")

    _login(client, owner["email"], owner["password"])

    for _ in range(2):
        _stage_change(client, owner)

    assert len(fake_smtp.sent) == 2

    refused = _stage_change(client, owner)

    body = refused.get_data(as_text=True)

    assert "Too many attempts" in body
    assert len(fake_smtp.sent) == 2


def test_csrf_is_enforced_on_the_change_post(
    app,
    client,
    owner,
):
    """Signed in: the global deny-by-default hook refuses it."""

    _login(client, owner["email"], owner["password"])

    response = client.post(
        "/account/email",
        data={
            "new_email": "new-owner@example.test",
            "current_password": owner["password"],
        },
    )

    assert response.status_code == 400


def test_the_change_screen_renders_for_the_owner(app, client, owner):
    _login(client, owner["email"], owner["password"])

    response = client.get("/account/email")

    assert response.status_code == 200
    assert owner["email"] in response.get_data(as_text=True)
    assert 'name="csrf_token"' in response.get_data(as_text=True)


# ============================================================
# C — THE CONFIRMATION TOKEN
# ============================================================

def test_opening_the_link_does_not_apply_the_change(
    app,
    client,
    owner,
    fake_smtp,
):
    _login(client, owner["email"], owner["password"])
    _, token = _stage_and_fetch_token(app, client, fake_smtp, owner)

    response = client.get(f"/account/email/confirm/{token}")

    assert response.status_code == 200
    assert "new-owner@example.test" in (
        response.get_data(as_text=True)
    )

    with fresh_session(app) as session:

        from models.user import User

        user = session.get(User, owner["user_id"])

        # GET three times: still staged, still not applied.
        assert user.email == owner["email"]
        assert user.has_pending_email_change is True

    client.get(f"/account/email/confirm/{token}")
    client.get(f"/account/email/confirm/{token}")

    with fresh_session(app) as session:

        from models.user import User

        user = session.get(User, owner["user_id"])

        assert user.email == owner["email"]


def test_a_valid_confirmation_applies_the_change_in_one_step(
    app,
    client,
    owner,
    fake_smtp,
):
    _login(client, owner["email"], owner["password"])
    _, token = _stage_and_fetch_token(app, client, fake_smtp, owner)

    page = client.get(f"/account/email/confirm/{token}")

    csrf_match = re.search(
        r'name="csrf_token"\s+value="([^"]+)"',
        page.get_data(as_text=True),
    )

    assert csrf_match, "the confirmation page renders no form"

    response = client.post(
        f"/account/email/confirm/{token}",
        data={"csrf_token": csrf_match.group(1)},
        follow_redirects=True,
    )

    body = response.get_data(as_text=True)

    assert "has been changed to new-owner@example.test" in body
    assert "Please sign in with it" in body

    with fresh_session(app) as session:

        from models.user import User

        user = session.get(User, owner["user_id"])

        assert user.email == "new-owner@example.test"
        assert user.pending_email is None
        assert user.email_change_token_hash is None
        assert user.email_change_token_salt is None
        assert user.email_change_expires_at is None
        assert user.email_updated_at is not None

    # The action itself opened no session: the next sign-in is with
    # the new address, exactly like a password reset.
    fresh = app.test_client()

    with fresh.session_transaction() as fresh_client_session:
        assert "user_id" not in fresh_client_session

    good = _login(
        fresh,
        "new-owner@example.test",
        owner["password"],
    )
    assert "Welcome back" in good.get_data(as_text=True)

    bad = _login(fresh, owner["email"], owner["password"])
    assert "Invalid email or password" in bad.get_data(as_text=True)


def test_the_confirmation_link_is_single_use(
    app,
    client,
    owner,
    fake_smtp,
):
    _login(client, owner["email"], owner["password"])
    _, token = _stage_and_fetch_token(app, client, fake_smtp, owner)

    # Taken while the page still renders its form: once the token is
    # used the page deliberately renders none.
    page = client.get(f"/account/email/confirm/{token}")

    csrf_match = re.search(
        r'name="csrf_token"\s+value="([^"]+)"',
        page.get_data(as_text=True),
    )

    assert csrf_match

    csrf = csrf_match.group(1)

    client.post(
        f"/account/email/confirm/{token}",
        data={"csrf_token": csrf},
        follow_redirects=True,
    )

    replay = client.post(
        f"/account/email/confirm/{token}",
        data={"csrf_token": csrf},
        follow_redirects=True,
    )

    body = replay.get_data(as_text=True)

    assert "invalid or has expired" in body

    with fresh_session(app) as session:

        from models.user import User

        # Exactly one move happened, not two.
        assert session.get(
            User, owner["user_id"]
        ).email == "new-owner@example.test"


def test_a_tampered_confirmation_link_is_refused(
    app,
    owner,
):
    from services.auth.account_recovery import (
        EmailChangeError,
        issue_email_change_token,
        validate_email_change_token,
    )
    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])
        user.pending_email = "new-owner@example.test"

        token = issue_email_change_token(user, commit=True)

        flipped = (
            token[:-2]
            + ("aa" if not token.endswith("aa") else "bb")
        )

        assert flipped != token

        with pytest.raises(EmailChangeError):
            validate_email_change_token(flipped)

        with pytest.raises(EmailChangeError):
            validate_email_change_token(token + "x")

        with pytest.raises(EmailChangeError):
            validate_email_change_token("A" * 501)

        # The genuine token still works after every refusal.
        assert (
            validate_email_change_token(token).id == user.id
        )


def test_an_expired_confirmation_link_is_refused_twice(
    app,
    owner,
    monkeypatch,
):
    """By the row's own expiry, and by the signed age."""

    from services.auth import account_recovery
    from services.auth.account_recovery import (
        EmailChangeError,
        issue_email_change_token,
        validate_email_change_token,
    )
    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])
        user.pending_email = "new-owner@example.test"

        token = issue_email_change_token(user, commit=True)

        # 1. The row's expiry, moved into the past directly.
        user.email_change_expires_at = (
            account_recovery.utcnow().replace(
                year=account_recovery.utcnow().year - 1
            )
        )
        db.session.commit()

        with pytest.raises(EmailChangeError):
            validate_email_change_token(token)

        # 2. The signed age: row expiry put back first, so the refusal
        #    can only come from the signature's own timestamp check.
        from datetime import timedelta

        user.email_change_expires_at = (
            account_recovery.utcnow() + timedelta(minutes=30)
        )
        db.session.commit()

        monkeypatch.setenv("EMAIL_CHANGE_TTL_SECONDS", "-1")

        with pytest.raises(EmailChangeError):
            validate_email_change_token(token)


def test_a_password_reset_token_cannot_confirm_an_email_change(
    app,
    owner,
):
    """Purpose binding across the two recovery flows, this direction."""

    from services.auth import password_reset
    from services.auth.account_recovery import (
        EmailChangeError,
        validate_email_change_token,
    )
    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])

        reset_token = password_reset.issue_reset_token(user)

        with pytest.raises(EmailChangeError):
            validate_email_change_token(reset_token)


def test_an_email_change_token_cannot_reset_a_password(
    app,
    client,
    owner,
):
    """Purpose binding, the other direction — refused at the route."""

    from services.auth.account_recovery import (
        issue_email_change_token,
    )
    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])
        user.pending_email = "new-owner@example.test"

        token = issue_email_change_token(user, commit=True)

    response = client.get(f"/reset-password/{token}")

    body = response.get_data(as_text=True)

    # No form is offered for a link this flow cannot honour.
    assert 'name="password"' not in body


def test_the_confirmation_page_never_leaks_the_token(
    app,
    client,
    owner,
    fake_smtp,
):
    _login(client, owner["email"], owner["password"])
    _, token = _stage_and_fetch_token(app, client, fake_smtp, owner)

    response = client.get(f"/account/email/confirm/{token}")

    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Cache-Control"] == "no-store"

    body = response.get_data(as_text=True)

    # The token appears exactly once: the form's own action URL.
    assert body.count(token) == 1


def test_headers_on_the_refused_confirmation_page(app, client):
    """Even a dead link's page leaks nothing onward."""

    response = client.get(
        "/account/email/confirm/not-a-real-token"
    )

    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Cache-Control"] == "no-store"

    body = response.get_data(as_text=True)

    assert "invalid or has expired" in body
    assert 'name="password"' not in body
    assert not re.search(
        r'<input\b[^>]*\bname="csrf_token"',
        body,
    )


def test_csrf_is_enforced_on_the_confirmation_post(
    app,
    client,
    owner,
    fake_smtp,
):
    _login(client, owner["email"], owner["password"])
    _, token = _stage_and_fetch_token(app, client, fake_smtp, owner)

    response = client.post(
        f"/account/email/confirm/{token}",
        data={},
    )

    assert response.status_code == 400

    with fresh_session(app) as session:

        from models.user import User

        user = session.get(User, owner["user_id"])

        # The refused POST burned nothing.
        assert user.has_pending_email_change is True


def test_the_confirmation_does_not_touch_any_other_account(
    app,
    owner,
    other,
):
    """A token is bound to the one uid inside it."""

    from services.auth.account_recovery import (
        confirm_email_change,
        issue_email_change_token,
    )
    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])
        user.pending_email = "new-owner@example.test"

        token = issue_email_change_token(user, commit=True)

        confirm_email_change(token)

        untouched = db.session.get(User, other["user_id"])

        assert untouched.email == other["email"]
        assert untouched.email_updated_at is None
        assert untouched.has_pending_email_change is False


def test_a_confirmation_racing_a_squatter_is_refused(
    app,
    owner,
    other,
):
    """If the target becomes someone else's mid-flight, no theft."""

    from services.auth.account_recovery import (
        EmailChangeError,
        confirm_email_change,
        issue_email_change_token,
    )
    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])
        user.pending_email = other["email"]  # staged before it was taken

        token = issue_email_change_token(user, commit=True)

        # The squatter registers the address between stage and confirm.
        squatter = db.session.get(User, other["user_id"])
        squatter.email = user.pending_email
        db.session.commit()

        with pytest.raises(EmailChangeError):
            confirm_email_change(token)

        db.session.refresh(user)

        assert user.email == owner["email"]
        assert user.has_pending_email_change is False


# ============================================================
# D — THE STAFF FALLBACK
# ============================================================

def test_the_staff_inbox_requires_a_session(app, client):
    response = client.get("/admin/account-recovery")

    assert response.status_code == 302
    assert "/login" in response.headers["Location"]


def test_the_staff_inbox_refuses_an_ordinary_account(
    app,
    client,
    owner,
):
    _login(client, owner["email"], owner["password"])

    response = client.get("/admin/account-recovery")

    assert response.status_code == 403
    assert b"Unauthorized" in response.data


def test_the_staff_inbox_lists_open_requests(
    app,
    client,
    admin,
):
    _login(client, admin["email"], admin["password"])

    _submit_recovery_request(client)

    row = _latest_request_row(app)

    response = client.get("/admin/account-recovery")

    assert response.status_code == 200

    body = response.get_data(as_text=True)

    assert row.reference in body
    assert "Ada Owner" in body
    assert 'name="csrf_token"' in body
    assert 'name="note"' in body


def test_apply_requires_a_verification_note(
    app,
    client,
    owner,
    admin,
    fake_smtp,
):
    """The change does not happen without a recorded reason."""

    _submit_recovery_request(client)
    row = _latest_request_row(app)

    _login(client, admin["email"], admin["password"])

    response = _staff_resolve(
        client,
        app,
        row.id,
        action="apply",
        note="   ",
        target_email=owner["email"],
        new_email="new-owner@example.test",
    )

    body = response.get_data(as_text=True)

    assert "note saying what you verified" in body

    with fresh_session(app) as session:

        from models.account_recovery_request import (
            AccountRecoveryRequest,
        )
        from models.user import User

        still_open = session.get(
            AccountRecoveryRequest, row.id
        )

        assert still_open.status == "open"
        assert still_open.resolution_note is None
        assert still_open.handled_by is None

        assert session.get(
            User, owner["user_id"]
        ).email == owner["email"]

    # ...and nothing was mailed: the staff path never contacts
    # anybody's mailbox.
    assert fake_smtp.sent == []


def test_apply_moves_the_address_and_records_the_audit(
    app,
    client,
    owner,
    admin,
    fake_smtp,
):
    # A pending change the previous owner had started must die with
    # the address the staff change replaces.
    _login(client, owner["email"], owner["password"])
    _stage_and_fetch_token(app, client, fake_smtp, owner)

    _submit_recovery_request(client)
    row = _latest_request_row(app)

    admin_client = app.test_client()
    _login(admin_client, admin["email"], admin["password"])

    note = (
        "Verified by phone call to the restaurant's listed "
        "number; caller knew recent order details."
    )

    response = _staff_resolve(
        admin_client,
        app,
        row.id,
        action="apply",
        note=note,
        target_email=owner["email"],
        new_email="recovered-owner@example.test",
    )

    assert "recovered-owner@example.test" in (
        response.get_data(as_text=True)
    )

    with fresh_session(app) as session:

        from models.account_recovery_request import (
            AccountRecoveryRequest,
        )
        from models.user import User

        user = session.get(User, owner["user_id"])

        assert user.email == "recovered-owner@example.test"
        assert user.email_updated_at is not None
        assert user.has_pending_email_change is False
        assert user.email_change_token_hash is None

        handled = session.get(AccountRecoveryRequest, row.id)

        assert handled.status == "resolved"
        assert handled.resolution_note == note
        assert handled.handled_by == admin["user_id"]
        assert handled.handled_at is not None
        assert handled.user_id == owner["user_id"]

    # The link mailed to the address this account no longer controls
    # is now dead: nothing it can open will move the account again.
    stale_token = _confirm_token_from(fake_smtp.sent[0])

    body = client.get(
        f"/account/email/confirm/{stale_token}"
    ).get_data(as_text=True)

    assert "invalid or has expired" in body


def test_apply_without_a_matching_account_is_refused(
    app,
    client,
    owner,
    admin,
):
    _submit_recovery_request(client)
    row = _latest_request_row(app)

    _login(client, admin["email"], admin["password"])

    response = _staff_resolve(
        client,
        app,
        row.id,
        action="apply",
        note="Verified out-of-band.",
        target_email="no-such-account@example.test",
        new_email="anything@example.test",
    )

    assert "No account matches that email address" in (
        response.get_data(as_text=True)
    )

    with fresh_session(app) as session:

        from models.account_recovery_request import (
            AccountRecoveryRequest,
        )
        from models.user import User

        assert session.get(
            AccountRecoveryRequest, row.id
        ).status == "open"

        assert session.get(
            User, owner["user_id"]
        ).email == owner["email"]


def test_apply_refuses_an_address_that_is_already_taken(
    app,
    client,
    owner,
    other,
    admin,
):
    _submit_recovery_request(client)
    row = _latest_request_row(app)

    _login(client, admin["email"], admin["password"])

    response = _staff_resolve(
        client,
        app,
        row.id,
        action="apply",
        note="Verified out-of-band.",
        target_email=owner["email"],
        new_email=other["email"],
    )

    assert "An account with that email already exists" in (
        response.get_data(as_text=True)
    )

    with fresh_session(app) as session:

        from models.user import User

        assert session.get(
            User, owner["user_id"]
        ).email == owner["email"]
        assert session.get(
            User, other["user_id"]
        ).email == other["email"]


def test_close_and_decline_both_require_a_note(
    app,
    client,
    admin,
):
    _submit_recovery_request(client)
    row = _latest_request_row(app)

    _login(client, admin["email"], admin["password"])

    for action in ("close", "decline"):

        response = _staff_resolve(
            client,
            app,
            row.id,
            action=action,
            note="",
        )

        assert "note saying what you verified" in (
            response.get_data(as_text=True)
        )

    with fresh_session(app) as session:

        from models.account_recovery_request import (
            AccountRecoveryRequest,
        )

        assert session.get(
            AccountRecoveryRequest, row.id
        ).status == "open"


def test_close_records_verification_without_touching_the_account(
    app,
    client,
    owner,
    admin,
):
    _submit_recovery_request(client)
    row = _latest_request_row(app)

    _login(client, admin["email"], admin["password"])

    note = "Verified by callback to the address on file."

    response = _staff_resolve(
        client,
        app,
        row.id,
        action="close",
        note=note,
    )

    assert "resolved" in response.get_data(as_text=True)

    with fresh_session(app) as session:

        from models.account_recovery_request import (
            AccountRecoveryRequest,
        )
        from models.user import User

        handled = session.get(
            AccountRecoveryRequest, row.id
        )

        assert handled.status == "resolved"
        assert handled.resolution_note == note
        assert handled.handled_by == admin["user_id"]

        # Identity verified; the address itself was never in question.
        assert session.get(
            User, owner["user_id"]
        ).email == owner["email"]


def test_decline_records_the_refusal(
    app,
    client,
    owner,
    admin,
):
    _submit_recovery_request(client)
    row = _latest_request_row(app)

    _login(client, admin["email"], admin["password"])

    note = "Caller could not confirm registration details."

    response = _staff_resolve(
        client,
        app,
        row.id,
        action="decline",
        note=note,
    )

    assert "declined" in response.get_data(as_text=True)

    with fresh_session(app) as session:

        from models.account_recovery_request import (
            AccountRecoveryRequest,
        )
        from models.user import User

        handled = session.get(
            AccountRecoveryRequest, row.id
        )

        assert handled.status == "declined"
        assert handled.resolution_note == note

        assert session.get(
            User, owner["user_id"]
        ).email == owner["email"]


def test_a_request_can_only_be_handled_once(
    app,
    client,
    owner,
    admin,
):
    _submit_recovery_request(client)
    row = _latest_request_row(app)

    _login(client, admin["email"], admin["password"])
    token = _csrf(client, "/admin/account-recovery")

    _staff_resolve(
        client,
        app,
        row.id,
        action="close",
        note="First look: verified.",
        csrf_token=token,
    )

    second = _staff_resolve(
        client,
        app,
        row.id,
        action="apply",
        note="Second look, changed mind.",
        target_email=owner["email"],
        new_email="should-not-happen@example.test",
        csrf_token=token,
    )

    assert "already been handled" in (
        second.get_data(as_text=True)
    )

    with fresh_session(app) as session:

        from models.user import User

        assert session.get(
            User, owner["user_id"]
        ).email == owner["email"]


def test_staff_actions_are_csrf_enforced(
    app,
    client,
    owner,
    admin,
):
    _submit_recovery_request(client)
    row = _latest_request_row(app)

    _login(client, admin["email"], admin["password"])

    response = client.post(
        f"/admin/account-recovery/{row.id}/resolve",
        data={
            "action": "apply",
            "note": "No token attached.",
            "target_email": owner["email"],
            "new_email": "new-owner@example.test",
        },
    )

    assert response.status_code == 400

    with fresh_session(app) as session:

        from models.account_recovery_request import (
            AccountRecoveryRequest,
        )
        from models.user import User

        assert session.get(
            AccountRecoveryRequest, row.id
        ).status == "open"

        assert session.get(
            User, owner["user_id"]
        ).email == owner["email"]


def test_an_ordinary_account_cannot_post_a_staff_action(
    app,
    client,
    owner,
):
    _submit_recovery_request(client)
    row = _latest_request_row(app)

    _login(client, owner["email"], owner["password"])

    token = _csrf(client, "/account/email")

    response = client.post(
        f"/admin/account-recovery/{row.id}/resolve",
        data={
            "action": "apply",
            "note": "Trying this from a customer session.",
            "target_email": owner["email"],
            "new_email": "hijacked@example.test",
            "csrf_token": token,
        },
    )

    assert response.status_code == 403

    with fresh_session(app) as session:

        from models.user import User

        assert session.get(
            User, owner["user_id"]
        ).email == owner["email"]


# ============================================================
# E — NOTHING ELSE MOVES
# ============================================================

def test_an_email_change_leaves_the_business_alone(
    app,
    client,
    owner,
    other,
    fake_smtp,
):
    """Business, order, menu and password all survive both flows."""

    _login(client, owner["email"], owner["password"])
    _, token = _stage_and_fetch_token(app, client, fake_smtp, owner)

    page = client.get(f"/account/email/confirm/{token}")

    csrf_match = re.search(
        r'name="csrf_token"\s+value="([^"]+)"',
        page.get_data(as_text=True),
    )

    assert csrf_match

    client.post(
        f"/account/email/confirm/{token}",
        data={"csrf_token": csrf_match.group(1)},
        follow_redirects=True,
    )

    with fresh_session(app) as session:

        from models.business import Business
        from models.menu import Menu
        from models.order import Order
        from models.user import User

        user = session.get(User, owner["user_id"])

        assert user.email == "new-owner@example.test"

        # The password did not move either.
        assert user.check_password(owner["password"])

        business = session.get(
            Business, owner["business_id"]
        )

        assert business is not None
        assert business.owner_id == owner["user_id"]
        assert business.name == "Recovery Kitchen"

        order = session.get(Order, owner["order_id"])

        assert order is not None
        assert order.total_price == 5000.0
        assert order.status == "NEW"

        menu_item = session.get(
            Menu, owner["menu_item_id"]
        )

        assert menu_item is not None
        assert menu_item.price == 3500


def test_login_and_logout_still_work_after_both_flows(
    app,
    client,
    owner,
    fake_smtp,
):
    _login(client, owner["email"], owner["password"])

    _stage_and_fetch_token(app, client, fake_smtp, owner)

    fresh = app.test_client()

    logged_in = _login(
        fresh,
        owner["email"],
        owner["password"],
    )

    assert "Welcome back" in logged_in.get_data(as_text=True)

    out = fresh.get("/logout", follow_redirects=True)

    assert "Sign in" in out.get_data(as_text=True) or (
        "login" in out.get_data(as_text=True).lower()
    )
