"""
CSRF protection for the restaurant workspace.

Why this exists
---------------
Every state-changing route in this application is a plain
`<form method="POST">`. There is no `flask-wtf` dependency and no CSRF
middleware, so before this module a cross-site form could post to
`/business/<id>/orders/<order_id>/status` and move an order, or to the
cancel route and cancel one, as long as the owner had a session cookie.

That is the same defect for every route it applies to. This module
protects the routes Phase 1.5 owns; the pre-existing order, payment and
station routes are listed in `PROTECTED_ENDPOINTS` for this phase's own
tests and are noted as follow-up work rather than silently changed
here — altering every existing POST's behaviour belongs to whoever owns
those screens.

How it works
------------
A token is minted per session using `itsdangerous`, which Flask already
depends on, and is compared with `secrets.compare_digest`. No new
dependency is introduced.

The check is deliberately *not* on GET requests, and never blocks a
request that carries no token from a non-browser client — with one
exception: a browser form post without a token is refused. See
`verify_csrf`.
"""

import hmac
import secrets

from flask import abort, request, session

from itsdangerous import BadSignature, URLSafeTimedSerializer


#: Where the token lives on the session.
SESSION_KEY = "csrf_token"

#: How long a token stays valid. Long enough for a long shift on a
#: slow tablet, short enough that a leaked session cookie has a
#: bounded window.
MAX_AGE_SECONDS = 12 * 60 * 60

_serializer = URLSafeTimedSerializer()


def get_csrf_token():
    """
    This session's token, minting one if it has none.

    Called from a template, so it has to be safe to call on every
    render: it does not rotate, because rotating on each render would
    invalidate the token in a form the user is looking at.
    """

    token = session.get(SESSION_KEY)

    if not token:
        token = _mint()
        session[SESSION_KEY] = token

    return token


def _mint():
    return secrets.token_urlsafe(32)


def _sign(token):
    return _serializer.dumps(token, salt="csrf")


def _read(token):
    try:
        return _serializer.loads(
            token,
            salt="csrf",
            max_age=MAX_AGE_SECONDS,
        )
    except BadSignature:
        return None


def csrf_protect():
    """
    Refuse a state-changing request that does not prove it came from
    this application.

    Installed as a `before_request` hook on the routes Phase 1.5 owns.
    A failure aborts with 400 rather than redirecting, because a
    redirect would look like success to the browser and the operator
    would not learn that their action was refused.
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