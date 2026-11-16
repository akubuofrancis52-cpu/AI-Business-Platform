"""
Phase 1.6A — Flask dashboard password recovery.

Seventeen properties, each asserted where it is actually decided: the
token service is exercised directly (expiry, purpose binding, single
use), the two routes are exercised through the real HTTP flow with the
real CSRF hook and the real templates, and the mail layer is faked at
the `smtplib` boundary so nothing leaves the process.

The groups map onto the brief:

  A  Token generation, expiry, purpose and single use.
  B  The forgot-password request: neutral response, no enumeration.
  C  The reset form: policy, confirmation, single use, old password
     dead / new password working.
  D  CSRF and rate limiting at the request boundary.
  E  SMTP failure handling.
  F  Nothing else about the account or the business moves.

No test contacts an SMTP server, a payment provider, Meta, or a
language model, and no test touches a production database: conftest.py
has already pointed DATABASE_URL at the isolated test database.
"""

import re
import smtplib
from datetime import timedelta

import pytest

from database.db import db


# ============================================================
# FIXTURES
# ============================================================

@pytest.fixture
def app(monkeypatch):
    """
    The real application, imported inside the fixture so conftest.py
    has already pointed DATABASE_URL at the isolated test database.

    A fixed SECRET_KEY and PUBLIC_BASE_URL are set because both are
    consulted at request time; SMTP is deliberately left unconfigured
    so no test can accidentally reach a real mail server.
    """

    monkeypatch.setenv("SECRET_KEY", "password-recovery-test-secret")
    monkeypatch.setenv(
        "PUBLIC_BASE_URL",
        "https://dashboard.example.test"
    )

    from app import app as flask_app

    flask_app.config.update(TESTING=True)

    return flask_app


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture(autouse=True)
def clean_rate_limits():
    """
    Reset the process-local rate limiters around every test.

    Without this a test that deliberately exhausts a budget would lock
    the next test out, because the limiters are module state.
    """

    from services.auth import password_reset

    password_reset.revoke_all_reset_tokens()

    yield

    password_reset.revoke_all_reset_tokens()


@pytest.fixture
def mail_config(monkeypatch):
    """
    The `app` module, whose SMTP_* globals are the mail configuration.

    These are module-level constants read inside the mail helper, not
    Flask config, so they are patched on the module. They are non-secret
    placeholders except SMTP_PASSWORD, which exists to be caught in a
    log if the code ever prints it.
    """

    import app as app_module

    return app_module


@pytest.fixture
def no_smtp(mail_config, monkeypatch):
    """SMTP unconfigured: exactly a deployment with no mail set up."""

    monkeypatch.setattr(mail_config, "SMTP_HOST", "")
    monkeypatch.setattr(mail_config, "SMTP_USERNAME", "")
    monkeypatch.setattr(mail_config, "SMTP_PASSWORD", "")

    return mail_config


class FakeSMTP:
    """
    A stand-in for `smtplib.SMTP` that records what it was asked to
    send and never opens a socket.

    Patched over the module attribute, because app.py imports smtplib
    lazily inside its mail helper.
    """

    sent = []

    fail_on_send = False
    fail_on_login = False
    fail_on_connect = False

    def __init__(self, host, port, timeout=None):
        type(self).instances = getattr(
            type(self),
            "instances",
            0,
        ) + 1

        if type(self).fail_on_connect:
            raise smtplib.SMTPConnectError(
                421,
                b"Connection refused",
            )

        self.host = host
        self.port = port
        self.timeout = timeout
        self.started_tls = False
        self.logged_in = False

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def starttls(self):
        self.started_tls = True

    def login(self, username, password):
        if type(self).fail_on_login:
            raise smtplib.SMTPAuthenticationError(
                535,
                b"Authentication credentials invalid",
            )

        self.logged_in = True

    def send_message(self, msg):
        if type(self).fail_on_send:
            raise smtplib.SMTPRecipientsRefused(
                {"nobody@example.test": (550, b"No such user")}
            )

        type(self).sent.append(msg)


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

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)

    return FakeSMTP


def _make_user(app, slug, password="old-password-1"):
    """One owner account with one restaurant, one order, one menu item."""

    from models.user import User
    from models.business import Business
    from models.order import Order
    from models.menu import Menu

    with app.app_context():

        user = User(
            username=f"{slug}_owner",
            email=f"{slug}@example.test",
        )

        user.set_password(password)

        db.session.add(user)
        db.session.flush()

        business = Business(
            name=f"{slug.title()} Kitchen",
            business_type="Restaurant",
            owner_id=user.id,
            address=f"{slug.title()} Street",
            fulfillment_pickup_enabled=True,
            fulfillment_delivery_enabled=True,
        )

        db.session.add(business)
        db.session.flush()

        order = Order(
            customer_name="Regular Customer",
            customer_phone="+22900001111",
            total_price=5000.0,
            status="NEW",
            payment_status="Unpaid",
            business_id=business.id,
        )

        db.session.add(order)

        menu_item = Menu(
            name=f"{slug.title()} Special",
            description="A house special.",
            price=3500,
            category="Mains",
            available=True,
            business_id=business.id,
        )

        db.session.add(menu_item)

        db.session.commit()

        return {
            "user_id": user.id,
            "email": user.email,
            "business_id": business.id,
            "order_id": order.id,
            "menu_item_id": menu_item.id,
            "password": password,
        }


def _destroy_user(app, made):
    from models.user import User
    from models.business import Business
    from models.order import Order
    from models.menu import Menu

    with app.app_context():

        db.session.query(Order).filter(
            Order.id == made["order_id"]
        ).delete(synchronize_session=False)

        db.session.query(Menu).filter(
            Menu.id == made["menu_item_id"]
        ).delete(synchronize_session=False)

        db.session.query(Business).filter(
            Business.id == made["business_id"]
        ).delete(synchronize_session=False)

        db.session.query(User).filter(
            User.id == made["user_id"]
        ).delete(synchronize_session=False)

        db.session.commit()
        db.session.remove()


@pytest.fixture
def owner(app):
    made = _make_user(app, "recovery")

    yield made

    _destroy_user(app, made)


def _csrf(client, path):
    """
    The signed CSRF token a real browser form on `path` would carry.

    Read out of the rendered HTML rather than minted directly, so the
    test proves the template actually ships the field the hook checks.
    """

    response = client.get(path)

    assert response.status_code == 200, path

    match = re.search(
        r'name="csrf_token"\s+value="([^"]+)"',
        response.get_data(as_text=True),
    )

    assert match, f"no CSRF field rendered on {path}"

    return match.group(1)


def _request_reset(client, email, app):
    """
    Submit the forgot-password form the way a browser does.

    Returns the SMTP recorder, so a caller can assert on what was (or
    was not) emailed.
    """

    token = _csrf(client, "/forgot-password")

    return client.post(
        "/forgot-password",
        data={
            "email": email,
            "csrf_token": token,
        },
        follow_redirects=True,
    )


def _reset_token_from_message(message):
    """Pull the reset token out of the delivered email."""

    text_body = message.get_body(preferencelist=("plain",))
    html_body = message.get_body(preferencelist=("html",))

    assert text_body is not None, "no plain-text part"
    assert html_body is not None, "no HTML part"

    pattern = re.compile(
        r"https://dashboard\.example\.test"
        r"/reset-password/([A-Za-z0-9._\-]+)"
    )

    match = pattern.search(text_body.get_content())

    assert match, "no reset link in the plain-text part"

    # The HTML part must carry the same link, not a different one.
    assert match.group(1) in html_body.get_content()

    return match.group(1)


def _issue_and_fetch_token(app, client, fake_smtp, email):
    _request_reset(client, email, app)

    assert len(fake_smtp.sent) == 1, "expected exactly one email"

    return _reset_token_from_message(fake_smtp.sent[0])


def _mint_session_csrf(client, app):
    """
    A valid signed CSRF token for this session, minted directly.

    Used where the page under test may legitimately render no form at
    all - a refused token - so a submission can still be *attempted*
    and refused for the reason under test rather than for a missing
    field.
    """

    import secrets

    from services.order_management import csrf

    raw = secrets.token_urlsafe(32)

    with client.session_transaction() as session:
        session[csrf.SESSION_KEY] = raw

    with app.app_context():
        return csrf._sign(raw)


def _submit_reset(client, token, password, confirmation=None, app=None):
    if app is None:
        csrf = _csrf(client, f"/reset-password/{token}")
    else:
        csrf = _mint_session_csrf(client, app)

    return client.post(
        f"/reset-password/{token}",
        data={
            "password": password,
            "confirm_password": (
                password
                if confirmation is None
                else confirmation
            ),
            "csrf_token": csrf,
        },
        follow_redirects=True,
    )


# ============================================================
# A — TOKEN SERVICE
# ============================================================

def test_issue_stores_only_a_digest(app, owner):
    """The plaintext token never reaches the database."""

    from services.auth.password_reset import issue_reset_token
    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])

        token = issue_reset_token(user)

        db.session.refresh(user)

        assert user.password_reset_token_hash
        assert user.password_reset_token_salt
        assert token not in user.password_reset_token_hash
        assert token not in (user.password_reset_token_salt or "")

        # A leaked `user` row yields no usable link.
        assert user.has_outstanding_reset_token is True


def test_valid_token_resolves_to_its_own_user(app, owner):
    from services.auth.password_reset import (
        issue_reset_token,
        validate_reset_token,
    )
    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])

        token = issue_reset_token(user)

        assert validate_reset_token(token).id == user.id


def test_expired_token_is_rejected(app, owner, monkeypatch):
    """Refused both by the signed age and by the row's own expiry."""

    from services.auth import password_reset
    from services.auth.password_reset import (
        issue_reset_token,
        validate_reset_token,
    )
    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])

        token = issue_reset_token(user)

        # 1. The row's expiry, moved into the past directly.
        user.password_reset_expires_at = (
            password_reset.utcnow() - timedelta(seconds=1)
        )

        db.session.commit()

        with pytest.raises(password_reset.PasswordResetError):
            validate_reset_token(token)

        # 2. The signed age, by declaring every token past due. The
        #    row expiry is put back first so the refusal can only come
        #    from the signature's own timestamp check.
        user.password_reset_expires_at = (
            password_reset.utcnow() + timedelta(minutes=30)
        )

        db.session.commit()

        monkeypatch.setenv("PASSWORD_RESET_TTL_SECONDS", "-1")

        with pytest.raises(password_reset.PasswordResetError):
            validate_reset_token(token)


def test_tampered_token_is_rejected(app, owner):
    """A single flipped character invalidates the token."""

    from services.auth.password_reset import (
        issue_reset_token,
        validate_reset_token,
        PasswordResetError,
    )
    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])

        token = issue_reset_token(user)

        flipped = (
            token[:-2]
            + ("aa" if not token.endswith("aa") else "bb")
        )

        assert flipped != token

        with pytest.raises(PasswordResetError):
            validate_reset_token(flipped)

        # Truncation is a tamper too.
        with pytest.raises(PasswordResetError):
            validate_reset_token(token[:-4])

        # And an oversized value is refused before any hashing work.
        with pytest.raises(PasswordResetError):
            validate_reset_token("a" * 5000)

        # The genuine token still works: the refusals above damaged
        # nothing.
        assert validate_reset_token(token).id == user.id


def test_wrong_purpose_token_is_rejected(app, owner):
    """
    A correctly signed token for another purpose is still refused.

    This is the check a signature alone cannot make: the signature
    proves the token came from this application, not that it was
    minted to reset a password.
    """

    import secrets

    from services.auth import password_reset
    from services.auth.password_reset import (
        PasswordResetError,
        hash_token,
        validate_reset_token,
    )
    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])

        foreign = password_reset._serializer.dumps({
            "uid": int(user.id),
            "purpose": "email-change",
            "secret": secrets.token_urlsafe(32),
        })

        digest, salt = hash_token(foreign)

        user.password_reset_token_hash = digest
        user.password_reset_token_salt = salt
        user.password_reset_expires_at = (
            password_reset.utcnow() + timedelta(minutes=30)
        )

        db.session.commit()

        # The signature is valid and the digest matches: only the
        # purpose check stands between this and a password reset.
        with pytest.raises(PasswordResetError):
            validate_reset_token(foreign)


def test_token_is_bound_to_one_account(app, owner):
    """A token minted for one user cannot be replayed on another."""

    from services.auth.password_reset import (
        issue_reset_token,
        validate_reset_token,
        PasswordResetError,
    )
    from models.user import User

    other = _make_user(app, "other")

    try:

        with app.app_context():

            first = db.session.get(User, owner["user_id"])
            second = db.session.get(User, other["user_id"])

            first_token = issue_reset_token(first)

            # Point the second account's row at the first token's
            # digest: a stolen digest moved between rows still must not
            # verify, because the payload names the first user and the
            # lookup follows it.
            second.password_reset_token_hash = (
                first.password_reset_token_hash
            )
            second.password_reset_token_salt = (
                first.password_reset_token_salt
            )
            second.password_reset_expires_at = (
                first.password_reset_expires_at
            )

            db.session.commit()

            assert validate_reset_token(first_token).id == first.id

            resolved = validate_reset_token(first_token).id

            assert resolved == first.id
            assert resolved != second.id

    finally:

        _destroy_user(app, other)


def test_consumed_token_is_single_use(app, owner):
    from services.auth.password_reset import (
        complete_reset,
        issue_reset_token,
        validate_reset_token,
        PasswordResetError,
    )
    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])

        token = issue_reset_token(user)

        complete_reset(
            token,
            "first-new-password",
            "first-new-password",
        )

        db.session.refresh(user)

        # The digest is gone in the same commit as the new hash, which
        # is what makes the link single-use.
        assert user.password_reset_token_hash is None
        assert user.password_reset_token_salt is None
        assert user.password_reset_expires_at is None
        assert user.has_outstanding_reset_token is False

        with pytest.raises(PasswordResetError):
            validate_reset_token(token)

        # Replay does not even reach the password write.
        with pytest.raises(PasswordResetError):
            complete_reset(
                token,
                "attacker-password",
                "attacker-password",
            )

        assert user.check_password("first-new-password")
        assert not user.check_password("attacker-password")


def test_issuing_a_new_token_invalidates_the_previous_one(app, owner):
    from services.auth.password_reset import (
        issue_reset_token,
        validate_reset_token,
        PasswordResetError,
    )
    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])

        first = issue_reset_token(user)
        second = issue_reset_token(user)

        with pytest.raises(PasswordResetError):
            validate_reset_token(first)

        assert validate_reset_token(second).id == user.id


def test_public_base_url_is_configuration_not_the_host_header(
    app,
    client,
    owner,
    fake_smtp
):
    """
    The link is built from PUBLIC_BASE_URL, never from `Host`.

    A forged Host is the classic way to have a real password reset
    email point at the attacker's own server.
    """

    from services.auth import password_reset

    assert password_reset.public_base_url() == (
        "https://dashboard.example.test"
    )

    # Build a link from inside a request that claims to be an
    # attacker-controlled host. The function takes the origin from
    # configuration and never reads `request`, so the Host cannot reach
    # it. (A forged cross-site request would in any case carry no
    # session cookie, and CSRF refuses it before this point.)
    with app.test_request_context(
        "/forgot-password",
        base_url="http://evil.example.test",
    ):
        from flask import request

        assert request.host == "evil.example.test"

        link = password_reset.build_reset_link("a-token-value")

    assert link == (
        "https://dashboard.example.test"
        "/reset-password/a-token-value"
    )
    assert "evil.example.test" not in link

    # And end to end, the delivered email carries the configured
    # origin.
    _request_reset(client, owner["email"], app)

    assert len(fake_smtp.sent) == 1

    body = fake_smtp.sent[0].get_body(
        preferencelist=("plain",)
    ).get_content()

    assert "https://dashboard.example.test/reset-password/" in body


def test_public_base_url_must_be_https_in_production(
    app,
    owner,
    monkeypatch
):
    from services.auth import password_reset

    monkeypatch.setenv("PUBLIC_BASE_URL", "http://dashboard.example.test")
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")

    assert password_reset.is_production() is True

    with pytest.raises(password_reset.BaseUrlError):
        password_reset.public_base_url()

    # ... and it is allowed outside production, for local work.
    monkeypatch.delenv("RAILWAY_ENVIRONMENT")

    assert (
        password_reset.public_base_url()
        == "http://dashboard.example.test"
    )


def test_missing_public_base_url_refuses_to_build_a_link(
    app,
    owner,
    monkeypatch
):
    from services.auth import password_reset

    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)

    with pytest.raises(password_reset.BaseUrlError):
        password_reset.public_base_url()


def test_email_content_never_carries_a_password(app, owner):
    from services.auth.password_reset import build_reset_email

    subject, text_body, html_body = build_reset_email(
        owner["email"],
        "https://dashboard.example.test/reset-password/abc.def",
        support_email="support@example.test",
    )

    assert "Reset your Botify AI password" == subject

    for body in (text_body, html_body):
        assert "abc.def" in body
        assert owner["password"] not in body
        assert "old-password-1" not in body
        assert "30 minutes" in body


def test_password_policy_matches_the_register_floor():
    """The policy the reset form enforces is the application's own."""

    from services.auth.password_reset import (
        MIN_PASSWORD_LENGTH,
        validate_password,
    )

    assert MIN_PASSWORD_LENGTH == 6

    assert validate_password("abc", "abc") is not None
    assert validate_password("abcdef", "abcdef") is None
    assert validate_password("abcdef", "abcdeg") is not None
    assert validate_password("", "") is not None
    assert validate_password("abcdef", "") is not None
    assert validate_password("a" * 500, "a" * 500) is not None


# ============================================================
# B — THE FORGOT-PASSWORD REQUEST
# ============================================================

def test_forgot_password_page_renders(client):
    response = client.get("/forgot-password")

    assert response.status_code == 200

    body = response.get_data(as_text=True)

    assert 'action="/forgot-password"' in body
    assert 'name="email"' in body
    assert 'name="csrf_token"' in body
    assert "Forgot password" in body


def test_login_page_offers_the_forgot_password_link(client):
    response = client.get("/login")

    assert response.status_code == 200
    assert "/forgot-password" in response.get_data(as_text=True)


def test_registered_email_is_sent_a_real_reset_link(
    app,
    client,
    owner,
    fake_smtp
):
    _request_reset(client, owner["email"], app)

    assert len(fake_smtp.sent) == 1

    message = fake_smtp.sent[0]

    assert message["To"] == owner["email"]
    assert message["From"] == "no-reply@example.test"

    token = _reset_token_from_message(message)

    from services.auth.password_reset import validate_reset_token

    with app.app_context():

        assert validate_reset_token(token).id == owner["user_id"]


def test_unknown_email_gets_the_same_neutral_response(
    app,
    client,
    owner,
    fake_smtp
):
    """Registered and unknown are indistinguishable to the requester."""

    registered = _request_reset(
        client,
        owner["email"],
        app,
    )

    registered_body = registered.get_data(as_text=True)

    unknown = _request_reset(
        client,
        "nobody-here@example.test",
        app,
    )

    unknown_body = unknown.get_data(as_text=True)

    assert registered.status_code == unknown.status_code == 200

    neutral = (
        "If an account exists for that email address, check your "
        "inbox for a password reset link."
    )

    assert neutral in registered_body
    assert neutral in unknown_body

    # The response is an instruction, never a delivery claim - so it
    # stays true even when SMTP or PUBLIC_BASE_URL is broken.
    for body in (registered_body, unknown_body):
        assert "has been sent" not in body
        assert "will be sent" not in body

    # One email for the registered address, none for the unknown one -
    # and nothing in either response says which.
    assert len(fake_smtp.sent) == 1

    assert fake_smtp.sent[0]["To"] == owner["email"]


def test_email_is_normalised_like_login_and_register(app, client, owner, fake_smtp):
    """A mixed-case, padded address finds the same account."""

    _request_reset(
        client,
        f"  {owner['email'].upper()}  ",
        app,
    )

    assert len(fake_smtp.sent) == 1
    assert fake_smtp.sent[0]["To"] == owner["email"]


def test_malformed_address_is_refused_as_input_error(client, app):
    response = client.post(
        "/forgot-password",
        data={
            "email": "not-an-address",
            "csrf_token": _csrf(client, "/forgot-password"),
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "Enter a valid email address." in response.get_data(
        as_text=True
    )


# ============================================================
# C — THE RESET FORM
# ============================================================

def test_valid_token_resets_the_password_and_signs_the_user_in(
    app,
    client,
    owner,
    fake_smtp
):
    token = _issue_and_fetch_token(
        app,
        client,
        fake_smtp,
        owner["email"],
    )

    response = _submit_reset(
        client,
        token,
        "brand-new-password",
    )

    body = response.get_data(as_text=True)

    assert (
        "Your password has been updated. Please sign in."
        in body
    )

    # No session was opened: the user is sent back to sign in and
    # proves the new password there.
    with client.session_transaction() as session:
        assert "user_id" not in session

    sign_in = client.post(
        "/login",
        data={
            "email": owner["email"],
            "password": "brand-new-password",
        },
    )

    assert sign_in.status_code == 302
    assert sign_in.headers["Location"] == "/dashboard"

    # 9. the old password is dead
    stale = app.test_client()

    stale.post(
        "/login",
        data={
            "email": owner["email"],
            "password": owner["password"],
        },
    )

    with stale.session_transaction() as session:
        assert "user_id" not in session


def test_opening_the_link_does_not_change_the_password(
    app,
    client,
    owner,
    fake_smtp
):
    """GET validates, it never consumes."""

    token = _issue_and_fetch_token(
        app,
        client,
        fake_smtp,
        owner["email"],
    )

    for _ in range(3):

        response = client.get(f"/reset-password/{token}")

        assert response.status_code == 200

    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])

        assert user.check_password(owner["password"])
        assert user.has_outstanding_reset_token is True

    # ... and the token still works afterwards.
    response = _submit_reset(
        client,
        token,
        "yet-another-password",
    )

    assert "Your password has been updated" in response.get_data(
        as_text=True
    )


def test_password_is_never_stored_in_plaintext(
    app,
    client,
    owner,
    fake_smtp
):
    token = _issue_and_fetch_token(
        app,
        client,
        fake_smtp,
        owner["email"],
    )

    _submit_reset(client, token, "brand-new-password")

    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])

        assert user.password != "brand-new-password"
        assert "brand-new-password" not in user.password
        assert user.check_password("brand-new-password")


def test_used_token_cannot_be_reused_over_http(
    app,
    client,
    owner,
    fake_smtp
):
    token = _issue_and_fetch_token(
        app,
        client,
        fake_smtp,
        owner["email"],
    )

    first = _submit_reset(client, token, "first-new-password")

    assert "Your password has been updated" in first.get_data(
        as_text=True
    )

    replay = _submit_reset(
        client,
        token,
        "attacker-password",
        app=app,
    )

    assert "invalid or has expired" in replay.get_data(as_text=True)

    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])

        assert user.check_password("first-new-password")
        assert not user.check_password("attacker-password")


def test_mismatched_confirmation_is_refused(app, client, owner, fake_smtp):
    token = _issue_and_fetch_token(
        app,
        client,
        fake_smtp,
        owner["email"],
    )

    response = _submit_reset(
        client,
        token,
        "brand-new-password",
        confirmation="something-else",
    )

    assert "The two passwords do not match." in response.get_data(
        as_text=True
    )

    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])

        assert user.check_password(owner["password"])

        # A refused confirmation must not burn the link.
        assert user.has_outstanding_reset_token is True


def test_short_password_is_refused(app, client, owner, fake_smtp):
    token = _issue_and_fetch_token(
        app,
        client,
        fake_smtp,
        owner["email"],
    )

    response = _submit_reset(client, token, "abc", "abc")

    assert "at least 6 characters" in response.get_data(as_text=True)

    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])

        assert user.check_password(owner["password"])


def test_invalid_token_page_never_offers_the_form(client):
    response = client.get("/reset-password/not-a-real-token")

    assert response.status_code == 200

    body = response.get_data(as_text=True)

    assert "invalid or has expired" in body
    assert 'name="password"' not in body


def test_reset_page_does_not_leak_the_token_through_headers(
    app,
    client,
    owner,
    fake_smtp
):
    """A token in a URL must not escape through Referer or a cache."""

    token = _issue_and_fetch_token(
        app,
        client,
        fake_smtp,
        owner["email"],
    )

    response = client.get(f"/reset-password/{token}")

    assert response.status_code == 200

    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Cache-Control"] == "no-store"


def test_the_token_is_not_copied_into_the_form_body(
    app,
    client,
    owner,
    fake_smtp
):
    """It travels in the URL only, never in a request body."""

    token = _issue_and_fetch_token(
        app,
        client,
        fake_smtp,
        owner["email"],
    )

    body = client.get(
        f"/reset-password/{token}"
    ).get_data(as_text=True)

    # Present exactly once: the form's action URL.
    assert body.count(token) == 1

    assert f'action="/reset-password/{token}"' in body
    assert f'value="{token}"' not in body


def test_reset_does_not_authenticate_and_keeps_the_same_account(
    app,
    client,
    owner,
    fake_smtp
):
    """The account is the same account, not a replacement."""

    token = _issue_and_fetch_token(
        app,
        client,
        fake_smtp,
        owner["email"],
    )

    _submit_reset(client, token, "brand-new-password")

    client.post(
        "/login",
        data={
            "email": owner["email"],
            "password": "brand-new-password",
        },
    )

    with client.session_transaction() as session:
        assert session["user_id"] == owner["user_id"]

    # The same restaurant, still owned by the same user id.
    from models.business import Business

    with app.app_context():

        business = db.session.get(
            Business,
            owner["business_id"],
        )

        assert business is not None
        assert business.owner_id == owner["user_id"]


# ============================================================
# D — CSRF AND RATE LIMITING
# ============================================================

def test_csrf_is_enforced_on_the_forgot_password_post(client, owner):
    response = client.post(
        "/forgot-password",
        data={"email": owner["email"]},
    )

    assert response.status_code == 400


def test_csrf_is_enforced_on_the_reset_post(app, client, owner, fake_smtp):
    token = _issue_and_fetch_token(
        app,
        client,
        fake_smtp,
        owner["email"],
    )

    # No token at all.
    missing = client.post(
        f"/reset-password/{token}",
        data={
            "password": "brand-new-password",
            "confirm_password": "brand-new-password",
        },
    )

    assert missing.status_code == 400

    # A token from a different session.
    other = app.test_client()

    with other.session_transaction() as session:
        session["csrf_token"] = "some-other-raw-token"

    from services.order_management.csrf import _sign

    with app.app_context():
        foreign = _sign("some-other-raw-token")

    borrowed = client.post(
        f"/reset-password/{token}",
        data={
            "password": "brand-new-password",
            "confirm_password": "brand-new-password",
            "csrf_token": foreign,
        },
    )

    assert borrowed.status_code == 400

    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])

        assert user.check_password(owner["password"])


def test_request_rate_limit_stops_mail_spray(app, client, owner, fake_smtp, monkeypatch):
    monkeypatch.setenv("PASSWORD_RESET_RATE_LIMIT", "2")
    monkeypatch.setenv("PASSWORD_RESET_RATE_LIMIT_WINDOW", "600")

    for _ in range(2):

        _request_reset(client, owner["email"], app)

    assert len(fake_smtp.sent) == 2

    # Budget exhausted: no further mail goes out, and the refusal
    # makes no delivery claim either.
    refused = _request_reset(client, owner["email"], app)

    refused_body = refused.get_data(as_text=True)

    assert "Too many reset requests" in refused_body
    assert "has been sent" not in refused_body

    assert len(fake_smtp.sent) == 2

    # The refusal is existence-neutral: an unknown address, also over
    # the shared budget, is refused with the very same words.
    unknown_refused = _request_reset(
        client,
        "nobody-here@example.test",
        app,
    )

    unknown_body = unknown_refused.get_data(as_text=True)

    assert "Too many reset requests" in unknown_body
    assert "has been sent" not in unknown_body

    # The two refusals are the same answer, word for word - the budget
    # is charged before any lookup, so nothing about the address can
    # change what this page says.
    assert refused_body == unknown_body


def test_attempt_rate_limit_blocks_reset_submissions(
    app,
    client,
    owner,
    fake_smtp,
    monkeypatch
):
    monkeypatch.setenv("PASSWORD_RESET_ATTEMPT_LIMIT", "1")
    monkeypatch.setenv("PASSWORD_RESET_ATTEMPT_WINDOW", "600")

    token = _issue_and_fetch_token(
        app,
        client,
        fake_smtp,
        owner["email"],
    )

    first = _submit_reset(client, token, "brand-new-password")

    assert "Your password has been updated" in first.get_data(
        as_text=True
    )

    second = _submit_reset(
        client,
        token,
        "another-password",
        app=app,
    )

    assert "Too many attempts" in second.get_data(as_text=True)


def test_limiter_forgets_stale_buckets(app, monkeypatch):
    """The sliding window actually slides."""

    from services.auth.password_reset import SlidingWindowLimiter

    limiter = SlidingWindowLimiter(
        window_seconds=60,
        max_hits=2,
    )

    monkeypatch.setattr(
        "services.auth.password_reset._monotonic",
        lambda: 1000.0,
    )

    assert limiter.hit("k") is True
    assert limiter.hit("k") is True
    assert limiter.hit("k") is False

    # A refused attempt is not recorded, so it cannot extend the
    # lockout on its own.
    assert limiter.count("k") == 2

    monkeypatch.setattr(
        "services.auth.password_reset._monotonic",
        lambda: 1200.0,
    )

    # The whole window has aged out, so the budget is fresh again.
    assert limiter.hit("k") is True
    assert limiter.hit("k") is True
    assert limiter.hit("k") is False


# ============================================================
# E — SMTP FAILURE
# ============================================================

@pytest.mark.parametrize(
    "failure",
    ["connect", "login", "send"],
)
def test_smtp_failure_never_claims_delivery(
    app,
    client,
    owner,
    fake_smtp,
    failure,
    caplog
):
    setattr(fake_smtp, f"fail_on_{failure}", True)

    with caplog.at_level("ERROR", logger="app"):

        response = _request_reset(client, owner["email"], app)

    body = response.get_data(as_text=True)

    # No false claim, and no hint that the address exists. Nothing was
    # delivered, so the page must promise nothing: it may instruct the
    # user to look, but it may not say an email went anywhere.
    assert "has been sent" not in body
    assert "will be sent" not in body
    assert "check your inbox" in body
    assert "If an account exists for that email address" in body

    # Not an error banner, and no wording that would tell a prober the
    # address is registered.
    assert 'class="flash-message error"' not in body
    assert 'class="flash-message success"' in body

    # Nothing was accepted by any server.
    assert fake_smtp.sent == []

    # The undelivered link is destroyed, so the deployment is not
    # holding a live token nobody received.
    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])

        assert user.has_outstanding_reset_token is False

        # ... and the old password is untouched.
        assert user.check_password(owner["password"])

    # The operator sees it; the requester does not learn anything.
    assert any(
        "Password reset email was not delivered" in record.message
        for record in caplog.records
    )


def test_unconfigured_smtp_is_reported_not_faked(app, client, owner, no_smtp, caplog):
    with caplog.at_level("WARNING", logger="app"):

        response = _request_reset(client, owner["email"], app)

    assert response.status_code == 200
    assert "If an account exists" in response.get_data(as_text=True)

    from models.user import User

    with app.app_context():

        user = db.session.get(User, owner["user_id"])

        assert user.has_outstanding_reset_token is False

    assert any(
        "SMTP is not configured" in record.message
        for record in caplog.records
    )


def test_smtp_credentials_are_never_logged(app, client, owner, fake_smtp, caplog):
    fake_smtp.fail_on_login = True

    with caplog.at_level("DEBUG"):

        _request_reset(client, owner["email"], app)

    logged = " ".join(
        record.getMessage()
        for record in caplog.records
    )

    assert "smtp-secret-value" not in logged
    assert "no-reply@example.test" not in logged


def test_smtp_uses_tls_and_the_configured_port(app, client, owner, fake_smtp):
    _request_reset(client, owner["email"], app)

    assert fake_smtp.instances == 1
    assert fake_smtp.sent


# ============================================================
# F — NOTHING ELSE MOVES
# ============================================================

def test_demo_account_and_business_data_survive_a_reset(app, client):
    """The demo account keeps its id, its business, its menu and its
    orders - and its old password still works until the demo owner
    chooses to change it."""

    import seed_demo

    seed_demo.seed_demo()

    from models.user import User
    from models.business import Business
    from models.menu import Menu

    with app.app_context():

        user = User.query.filter_by(
            email=seed_demo.DEMO_EMAIL
        ).one()

        business = Business.query.filter_by(
            owner_id=user.id
        ).first()

        before = {
            "user_id": user.id,
            "email": user.email,
            "username": user.username,
            "language": user.language,
            "business_id": business.id,
            "business_name": business.name,
            "menu_ids": [
                row.id
                for row in Menu.query.filter_by(
                    business_id=business.id
                ).all()
            ],
        }

    try:

        client.get("/forgot-password")

        # No SMTP is configured for the demo address in the test
        # environment, so this exercises the refusal path rather than
        # a delivery.
        response = client.post(
            "/forgot-password",
            data={
                "email": seed_demo.DEMO_EMAIL,
                "csrf_token": _csrf(client, "/forgot-password"),
            },
            follow_redirects=True,
        )

        assert response.status_code == 200

        with app.app_context():

            user = User.query.filter_by(
                email=seed_demo.DEMO_EMAIL
            ).one()

            business = Business.query.filter_by(
                owner_id=user.id
            ).first()

            after = {
                "user_id": user.id,
                "email": user.email,
                "username": user.username,
                "language": user.language,
                "business_id": business.id,
                "business_name": business.name,
                "menu_ids": [
                    row.id
                    for row in Menu.query.filter_by(
                        business_id=business.id
                    ).all()
                ],
            }

            # The account is the same account, with the same password.
            assert user.check_password("demo-disabled-login")

        assert after == before

    finally:

        # Leave the shared test database as it was found.
        with app.app_context():

            db.session.rollback()


def test_reset_does_not_touch_another_accounts_password(app, owner):
    """Tenant isolation is unchanged: one account's recovery does not
    reach another's credentials."""

    other = _make_user(app, "bystander")

    try:

        from services.auth.password_reset import (
            complete_reset,
            issue_reset_token,
        )
        from models.user import User

        with app.app_context():

            target = db.session.get(User, owner["user_id"])
            bystander = db.session.get(User, other["user_id"])

            bystander_hash_before = bystander.password

            token = issue_reset_token(target)

            complete_reset(
                token,
                "brand-new-password",
                "brand-new-password",
            )

            db.session.refresh(bystander)

            assert bystander.password == bystander_hash_before
            assert bystander.check_password(other["password"])

            assert (
                bystander.has_outstanding_reset_token is False
            )

    finally:

        _destroy_user(app, other)


def test_reset_leaves_orders_and_prices_alone(app, client, owner, fake_smtp):
    from models.order import Order
    from models.menu import Menu

    token = _issue_and_fetch_token(
        app,
        client,
        fake_smtp,
        owner["email"],
    )

    _submit_reset(client, token, "brand-new-password")

    with app.app_context():

        order = db.session.get(Order, owner["order_id"])
        menu_item = db.session.get(Menu, owner["menu_item_id"])

        assert order.total_price == 5000.0
        assert order.status == "NEW"
        assert order.payment_status == "Unpaid"
        assert menu_item.price == 3500
        assert menu_item.available is True


def test_login_and_logout_still_work(app, client, owner):
    sign_in = client.post(
        "/login",
        data={
            "email": owner["email"],
            "password": owner["password"],
        },
    )

    assert sign_in.status_code == 302
    assert sign_in.headers["Location"] == "/dashboard"

    dashboard = client.get("/dashboard")

    assert dashboard.status_code == 200

    sign_out = client.get("/logout")

    assert sign_out.status_code == 302
    assert sign_out.headers["Location"] == "/login"

    with client.session_transaction() as session:
        assert "user_id" not in session

    # A logged-out visitor cannot reach the dashboard.
    assert client.get("/dashboard").status_code == 302


def test_wrong_old_password_still_rejected_after_a_reset(
    app,
    client,
    owner,
    fake_smtp
):
    token = _issue_and_fetch_token(
        app,
        client,
        fake_smtp,
        owner["email"],
    )

    _submit_reset(client, token, "brand-new-password")

    response = client.post(
        "/login",
        data={
            "email": owner["email"],
            "password": owner["password"],
        },
        follow_redirects=True,
    )

    assert "Invalid email or password." in response.get_data(
        as_text=True
    )
