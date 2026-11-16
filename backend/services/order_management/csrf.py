"""
CSRF protection for the restaurant workspace.

Why this exists
---------------
Every state-changing route in this application is a plain
`<form method="POST">`. There is no `flask-wtf` dependency and no CSRF
middleware, so before this module a cross-site form could post to
`/business/<id>/orders/<order_id>/status` and move an order, or to the
cancel route and cancel one, as long as the owner had a session cookie.

That is the same defect for every state-changing route in the
application, so the hook that calls `csrf_protect` is installed
globally and denies by default (see `_csrf_protection` in app.py). A
small, explicit exemption set covers only endpoints where a browser
CSRF token is the wrong control: external integrations that verify
their own authenticity, pre-authentication/public forms, and the
station device API that authenticates with a bearer station id rather
than the session cookie.

How it works
------------
A token is minted per session using `itsdangerous`, which Flask already
depends on, and is compared with `hmac.compare_digest`. No new
dependency is introduced.

The check is deliberately *not* on GET/HEAD/OPTIONS (safe methods). On
any other method against a non-exempt endpoint it enforces for a
request that carries a signed-in session: a missing, unsigned,
wrong-session or expired token is refused with 400. The global hook
stands down only when there is no `user_id` in the session, because a
cross-site forgery still carries the victim's cookies automatically —
so an authenticated victim is covered, and an unauthenticated one has
no session-bound privilege to borrow. The entry point is
`csrf_protect`.
"""

import hmac
import os
import secrets

from flask import abort, request, session

from itsdangerous import BadSignature, URLSafeTimedSerializer


#: Where the token lives on the session.
SESSION_KEY = "csrf_token"

#: How long a token stays valid. Long enough for a long shift on a
#: slow tablet, short enough that a leaked session cookie has a
#: bounded window.
MAX_AGE_SECONDS = 12 * 60 * 60


def _default_secret_key():
    """
    A stable secret key for signing CSRF tokens.

    The key is chosen once at import time and never changes for the
    life of the process:

    1. `ORDER_MGMT_CSRF_SECRET_KEY`, a dedicated key for this feature
       if a deployment wants one.
    2. The application's own `SECRET_KEY`, which signs the session
       cookie (see app.py). Reusing it keeps every worker and every
       restart verifying tokens against the same key, following the
       application's existing configuration convention.
    3. A per-process random key, only for throwaway environments with
       no configured secret at all. A deployment that reaches this
       branch has already lost the session cookie's own signing
       guarantee, and the CSRF check fails closed, so the only cost is
       a re-render when a request is routed to a different worker.
    """

    configured = os.environ.get("ORDER_MGMT_CSRF_SECRET_KEY")

    if configured:
        return configured

    session_secret = os.environ.get("SECRET_KEY")

    if session_secret and session_secret != "dev-only-change-me":
        return session_secret

    return secrets.token_urlsafe(48)


_serializer = URLSafeTimedSerializer(secret_key=_default_secret_key())


def get_csrf_token():
    """
    This session's token, minting one if it has none.

    The raw random value stays in the session; what is returned is the
    signed, expiring form that a form field or `X-CSRF-Token` header
    must present back. Verification decodes the signed value with
    `_serializer` and compares it against the raw session value, so a
    token from another session, an unsigned token, or an expired one
    all fail.

    Called from a template, so it has to be safe to call on every
    render: it does not rotate, because rotating on each render would
    invalidate the token in a form the user is looking at.
    """

    raw = session.get(SESSION_KEY)

    if not raw:
        raw = _mint()
        session[SESSION_KEY] = raw

    return _sign(raw)


def _mint():
    return secrets.token_urlsafe(32)


def _sign(token):
    return _serializer.dumps(token, salt="csrf")


def _read(token):
    if not token:
        return None

    try:
        return _serializer.loads(
            token,
            salt="csrf",
            max_age=MAX_AGE_SECONDS,
        )
    except (BadSignature, TypeError, ValueError):
        return None


def csrf_protect():
    """
    Refuse a state-changing request that does not prove it came from
    this application.

    Called by the global `before_request` hook (`_csrf_protection` in
    app.py) for every unsafe request that carries a signed-in session,
    minus the documented exemptions, and unconditionally by the
    password-recovery hook. A failure aborts with 400 rather than
    redirecting, because a redirect would look like success to the
    browser and the operator would not learn that their action was
    refused.
    """

    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None

    expected = session.get(SESSION_KEY)

    if not expected:
        # No token in the session at all. Either the session is brand
        # new or something tried to post without ever loading a form.
        # Either way there is nothing to compare against.
        abort(400, "Missing CSRF token. Reload the page and try again.")

    supplied = (
        request.form.get("csrf_token")
        or request.headers.get("X-CSRF-Token")
        or ""
    )

    if not supplied:
        abort(
            400,
            "Missing CSRF token. Reload the page and try again.",
        )

    verified = _read(supplied)

    if verified is None or not hmac.compare_digest(
        str(verified), str(expected)
    ):
        abort(
            400,
            "Invalid or expired CSRF token. Reload the page and "
            "try again.",
        )

    return None


def hidden_csrf_field():
    """
    The hidden input every POST form needs.

    Rendered from `get_csrf_token`, so a template never has to think
    about where the token comes from.
    """

    return (
        '<input type="hidden" name="csrf_token" value="'
        f'{get_csrf_token()}">'
    )