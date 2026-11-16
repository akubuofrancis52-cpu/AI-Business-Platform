"""
CSRF support for the test client.

State-changing routes are protected by a session-bound CSRF token (see
`services.order_management.csrf`). A real browser gets the token from
the rendered form, or from the `meta[name=csrf-token]` tag that the
page's script copies onto every fetch and XMLHttpRequest. A Flask test
client runs none of that, so a test that drives a protected route the
way a browser would has to carry the token itself.

`make_csrf_client` returns a client that does exactly that: it keeps
the same cookie jar and session as a normal `app.test_client()`, but
ensures the session holds a raw token and attaches the signed value to
every unsafe request (as a form field for form data, as the
`X-CSRF-Token` header otherwise).

Tests that assert the protection itself — missing, malformed, expired,
cross-session tokens — deliberately use a plain `app.test_client()` so
that no token is added.
"""

import secrets


class CsrfAwareClient:
    """A test client that carries this session's CSRF token."""

    def __init__(self, app):
        self._app = app
        self._client = app.test_client()

    # -- token plumbing -------------------------------------------------

    def _token(self):
        from services.order_management import csrf

        with self._client.session_transaction() as session:
            raw = session.get(csrf.SESSION_KEY)

            if not raw:
                raw = secrets.token_urlsafe(16)
                session[csrf.SESSION_KEY] = raw

        return csrf._sign(raw)

    def _with_token(self, kwargs):
        token = self._token()

        payload = kwargs.get("json")

        if payload is not None:
            self._set_header(kwargs, token)
            return kwargs

        data = kwargs.get("data")

        if data is None:
            kwargs["data"] = {"csrf_token": token}
            return kwargs

        if isinstance(data, dict):
            data = dict(data)
            data.setdefault("csrf_token", token)
            kwargs["data"] = data
            return kwargs

        # bytes / str / file-like / generator: send the header instead.
        self._set_header(kwargs, token)

        return kwargs

    @staticmethod
    def _set_header(kwargs, token):
        headers = kwargs.get("headers")

        if headers is None:
            kwargs["headers"] = {"X-CSRF-Token": token}
        elif isinstance(headers, dict):
            headers.setdefault("X-CSRF-Token", token)
        else:
            # list of (name, value) tuples
            kwargs["headers"] = list(headers) + [
                ("X-CSRF-Token", token)
            ]

    # -- unsafe methods -------------------------------------------------

    def post(self, *args, **kwargs):
        return self._client.post(
            *args, **self._with_token(kwargs)
        )

    def put(self, *args, **kwargs):
        return self._client.put(
            *args, **self._with_token(kwargs)
        )

    def patch(self, *args, **kwargs):
        return self._client.patch(
            *args, **self._with_token(kwargs)
        )

    def delete(self, *args, **kwargs):
        return self._client.delete(
            *args, **self._with_token(kwargs)
        )

    # -- everything else delegates --------------------------------------

    def __getattr__(self, name):
        return getattr(self._client, name)

    def __enter__(self):
        self._client.__enter__()
        return self

    def __exit__(self, *exc):
        return self._client.__exit__(*exc)


def make_csrf_client(app):
    """A client whose unsafe requests carry a valid CSRF token."""

    return CsrfAwareClient(app)


def login_csrf_client(app, user_id):
    """A CSRF-aware client already logged in as `user_id`."""

    client = CsrfAwareClient(app)

    with client.session_transaction() as session:
        session["user_id"] = user_id

    return client
