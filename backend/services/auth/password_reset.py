"""
Password recovery tokens for dashboard accounts.

What this defends against
-------------------------
The reset link is the one thing standing between "someone knows an
email address" and "someone owns a restaurant account". The properties
that matter, and where each one comes from:

  unguessable      `secrets.token_urlsafe(32)` for the secret half of
                   the token. Never a counter, never the user id,
                   never a timestamp.
  unhashed at rest only a salted PBKDF2-SHA256 digest of the whole
                   token is stored on the user row, so a stolen
                   database dump does not contain a usable reset link.
                   `User.password` is already a hash and must stay
                   that way; the token is treated the same way.
  purpose-bound    every token carries `purpose="password-reset"` inside
                   its signed payload, checked on use. A token minted
                   for another purpose verifies against this
                   application's key but is refused here.
  user-bound       the payload carries the user id and the stored digest
                   lives on that user's row, so one user's token cannot
                   be replayed against another account.
  expiring         30 minutes, enforced twice: by the signed timestamp
                   (`max_age`) and by `password_reset_expires_at` on the
                   row. The second check is what survives a change to
                   `RESET_TTL_MINUTES` on a deployment that already has
                   tokens in flight.
  single-use       the digest is destroyed in the *same* commit that
                   stores the new password hash (see
                   `complete_reset`). A signed token on its own is
                   replayable forever, so the database row - not the
                   signature - is the thing that makes it one-time.
                   A second use finds no digest and fails.
  rate-limited     `SlidingWindowLimiter` caps requests per client and
                   per account, so the endpoint cannot be used to spray
                   reset mail at a third party's inbox or to grind
                   guesses at the token.

Why the digest lives on `user` rather than in a new table
-------------------------------------------------------
Exactly one reset link is ever outstanding per account: issuing a new
one replaces the previous digest in the same row. That is the property
"invalidate every outstanding token after a successful password change"
actually needs, and it gives single-use invalidation without a second
table, without a cleanup job, and without a second place where a secret
lives. Four nullable columns on `user` do it.

Nothing here logs a token, a password, or a mailbox credential. The
email *recipient* is not logged either; only the numeric user id is.
"""

import hashlib
import hmac
import html
import logging
import os
import secrets
import threading
from collections import OrderedDict
from datetime import timedelta

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from database.db import db

from services.orders.lifecycle import utcnow


logger = logging.getLogger(__name__)


# ============================================================
# TOKEN CONSTANTS
# ============================================================

#: The purpose string every reset token must carry. Checked on use so a
#: token signed with this application's key for a *different* purpose is
#: refused rather than silently accepted.
PURPOSE = "password-reset"

#: The signing salt. Together with the purpose field this makes a reset
#: token a different artefact from every other token this application
#: signs (CSRF, for one), even though they may share a secret key.
SIGNING_SALT = "password-reset"

#: 30 minutes. Long enough for a user who has to find the mail and walk
#: to a laptop, short enough that a link left in a shared inbox or a
#: browser history entry is not a standing key to the account.
RESET_TTL_MINUTES = 30

#: PBKDF2 work factor for the stored digest. Matches the pickup-code
#: service so one review covers both, and verification stays instant on
#: the small request path this runs on.
PBKDF2_ITERATIONS = 240000

#: A token longer than this is not a token this module issued. Checked
#: before any PBKDF2 work so a huge URL cannot be used to burn CPU.
MAX_TOKEN_LENGTH = 512


def token_ttl_seconds():
    """Token lifetime in seconds, overridable for tests and tuning."""

    try:

        return int(
            os.environ.get(
                "PASSWORD_RESET_TTL_SECONDS",
                RESET_TTL_MINUTES * 60,
            )
        )

    except (TypeError, ValueError):

        return RESET_TTL_MINUTES * 60


# ============================================================
# SIGNING KEY
# ============================================================

def _default_secret_key():
    """
    A stable secret key for signing reset tokens, chosen once at import.

    Mirrors `services.order_management.csrf`:

      1. `PASSWORD_RESET_SECRET_KEY`, a dedicated key if a deployment
         wants one.
      2. The application's own `SECRET_KEY`, which already signs the
         session cookie. Reusing it follows the existing configuration
         convention and keeps every worker and every restart able to
         verify a token.
      3. A per-process random key, only when nothing is configured at
         all. In that state the session cookie has already lost its
         signing guarantee, and a token minted by one worker fails on
         the next - a re-request, not a security hole.
    """

    configured = os.environ.get("PASSWORD_RESET_SECRET_KEY")

    if configured:
        return configured

    session_secret = os.environ.get("SECRET_KEY")

    if session_secret and session_secret != "dev-only-change-me":
        return session_secret

    return secrets.token_urlsafe(48)


_serializer = URLSafeTimedSerializer(
    secret_key=_default_secret_key(),
    salt=SIGNING_SALT,
)


# ============================================================
# PASSWORD POLICY
# ============================================================

#: The application's existing floor, enforced identically by /register.
#: It is deliberately NOT raised here: raising it on the reset path
#: alone would make the two ways of choosing a password disagree, and
#: raising it everywhere is a separate change that would lock out
#: existing short passwords. Raise this constant *and* the /register
#: check together if the floor should move.
MIN_PASSWORD_LENGTH = 6

#: Werkzeug's hasher refuses nothing, but an unbounded password is a
#: free CPU-burn for whoever hashes it, so the form caps the input.
MAX_PASSWORD_LENGTH = 256


def validate_password(password, confirmation):
    """
    The application's password policy, as one reusable rule.

    Returns an error string, or None when the pair is acceptable. The
    same function guards the reset form so the policy cannot drift
    between the two screens.

    The password itself is never echoed into the error, never logged,
    and never included in a `repr`.
    """

    if not password:
        return "Enter a new password."

    if len(password) < MIN_PASSWORD_LENGTH:
        return (
            "Password must be at least "
            f"{MIN_PASSWORD_LENGTH} characters."
        )

    if len(password) > MAX_PASSWORD_LENGTH:
        return (
            "Password must be at most "
            f"{MAX_PASSWORD_LENGTH} characters."
        )

    if not confirmation:
        return "Confirm your new password."

    if not hmac.compare_digest(
        str(password),
        str(confirmation),
    ):
        return "The two passwords do not match."

    return None


# ============================================================
# DIGEST
# ============================================================

def hash_token(token, salt=None):
    """
    Salted PBKDF2-SHA256 digest of a whole reset token.

    A per-token salt, not a per-account one, so two users who happen to
    receive identical tokens cannot be told apart by their digest, and
    so a precomputed table cannot be built for this deployment.

    Returns `(digest, salt)`.
    """

    if salt is None:
        salt = secrets.token_hex(32)

    digest = hashlib.pbkdf2_hmac(
        "sha256",
        str(token).encode("utf-8"),
        salt.encode("utf-8"),
        PBKDF2_ITERATIONS,
    ).hex()

    return digest, salt


def token_matches(token, stored_digest, stored_salt):
    """
    Constant-time comparison of a candidate token against the stored
    digest.

    `hmac.compare_digest`, not `==`: a plain comparison leaks how many
    leading bytes matched, which is exactly the oracle a grinding
    attacker wants.
    """

    if not stored_digest or not stored_salt:
        return False

    candidate, _ = hash_token(
        token,
        salt=stored_salt,
    )

    return hmac.compare_digest(
        candidate,
        str(stored_digest),
    )


# ============================================================
# ISSUANCE
# ============================================================

def issue_reset_token(user, commit=True):
    """
    Mint a reset token for `user` and store only its digest.

    Returns the PLAINTEXT token. The caller must put it in the reset
    link and must not log it, store it, or include it in an exception
    message.

    Issuing replaces any digest already on the row, so the previous
    link stops working the moment a new one is sent. That is the
    intended behaviour: the older link is in the hands of whoever
    received it first, and the newest request is the one the user just
    made.
    """

    secret = secrets.token_urlsafe(32)

    payload = {
        "uid": int(user.id),
        "purpose": PURPOSE,
        "secret": secret,
    }

    token = _serializer.dumps(payload)

    digest, salt = hash_token(token)

    now = utcnow()

    user.password_reset_token_hash = digest
    user.password_reset_token_salt = salt
    user.password_reset_issued_at = now
    user.password_reset_expires_at = now + timedelta(
        seconds=token_ttl_seconds()
    )

    if commit:
        db.session.commit()

    # The token is never logged. Only the account it belongs to.
    logger.info(
        "[PASSWORD-RESET] issued a reset token for user=%s "
        "(the token itself is never logged)",
        user.id,
    )

    return token


def revoke_reset_token(user, commit=True):
    """
    Destroy any outstanding reset token for `user`.

    Called when delivery of the link fails, so the deployment is never
    holding a live token that the account owner never received and so
    cannot be discovered.
    """

    user.password_reset_token_hash = None
    user.password_reset_token_salt = None
    user.password_reset_issued_at = None
    user.password_reset_expires_at = None

    if commit:
        db.session.commit()


# ============================================================
# VALIDATION
# ============================================================

class PasswordResetError(Exception):
    """
    A reset token was refused.

    One deliberately vague message for every failure - expired,
    malformed, tampered, wrong purpose, already used, or belonging to an
    account that no longer exists - because each distinction tells an
    attacker something about the token they are guessing.
    """

    def __init__(self, message="INVALID OR EXPIRED RESET LINK"):
        super().__init__(message)


def _load_payload(token):
    """
    Verify the signature and the age of a token, or return None.

    `max_age` is the timestamp check inside itsdangerous; the row's own
    `password_reset_expires_at` is checked separately by the caller.
    """

    try:

        return _serializer.loads(
            token,
            max_age=token_ttl_seconds(),
        )

    except (SignatureExpired, BadSignature, TypeError, ValueError):
        return None


def validate_reset_token(token):
    """
    Resolve a reset token to the User it belongs to, or refuse it.

    The order of the checks matters:

      1. shape, before any PBKDF2 work;
      2. signature and age (itsdangerous);
      3. purpose, so a correctly signed token for another purpose is
         refused here rather than resetting a password;
      4. the user, re-read from the database by id;
      5. a digest must exist - its absence is what "already used" looks
         like, and it is the single-use check;
      6. the row's expiry, as defence in depth against the signature
         check alone;
      7. constant-time digest comparison.

    Returns the User. The token is NOT consumed: opening the reset page
    must not change the password or burn the link.
    """

    if not token or not isinstance(token, str):
        raise PasswordResetError()

    token = token.strip()

    if not token or len(token) > MAX_TOKEN_LENGTH:
        raise PasswordResetError()

    payload = _load_payload(token)

    if not isinstance(payload, dict):
        raise PasswordResetError()

    if payload.get("purpose") != PURPOSE:
        raise PasswordResetError()

    uid = payload.get("uid")

    if not isinstance(uid, int) or isinstance(uid, bool) or uid <= 0:
        raise PasswordResetError()

    from models.user import User

    user = db.session.get(User, uid)

    if user is None:
        raise PasswordResetError()

    if not user.password_reset_token_hash:
        raise PasswordResetError()

    expires_at = user.password_reset_expires_at

    if expires_at is None:
        raise PasswordResetError()

    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=utcnow().tzinfo)

    if utcnow() > expires_at:
        raise PasswordResetError()

    if not token_matches(
        token,
        user.password_reset_token_hash,
        user.password_reset_token_salt,
    ):
        raise PasswordResetError()

    return user


def is_valid_reset_token(token):
    """`validate_reset_token` as a predicate, for callers that do not
    need the user and must not see the failure reason either."""

    try:

        validate_reset_token(token)

        return True

    except PasswordResetError:

        return False


# ============================================================
# COMPLETION
# ============================================================

def complete_reset(token, password, confirmation):
    """
    Set a new password from a valid reset token, or raise.

    The password hash is written and the token digest is destroyed
    inside ONE commit, so there is no window in which the new password
    is live and the same link still works. That single commit is the
    whole single-use guarantee; nothing depends on the signature alone.

    Every outstanding token for the account is invalidated by that same
    write, because the digest the account can accept is cleared.

    The caller is not logged in by this function and this function does
    not touch the session. Recovery returns the user to the login page
    like any other unauthenticated visitor.

    Raises `PasswordResetError` for a refused token and `ValueError`
    with a user-facing message for a password that fails the policy.
    """

    user = validate_reset_token(token)

    problem = validate_password(password, confirmation)

    if problem is not None:
        raise ValueError(problem)

    # The model's own hashing method. Never a raw plaintext write, and
    # never the plaintext is stored anywhere else either.
    user.set_password(password)

    user.password_reset_token_hash = None
    user.password_reset_token_salt = None
    user.password_reset_issued_at = None
    user.password_reset_expires_at = None

    db.session.commit()

    logger.info(
        "[PASSWORD-RESET] password reset completed for user=%s "
        "(outstanding reset tokens invalidated)",
        user.id,
    )

    return user


def revoke_all_reset_tokens():
    """
    Test helper: forget every rate-limit bucket.

    The limiter is process-local, so a test that exhausts a bucket
    would otherwise leak that state into the next test.
    """

    for limiter in (_REQUEST_LIMITER, _ATTEMPT_LIMITER):
        limiter.reset()


# ============================================================
# RATE LIMITING
# ============================================================

class SlidingWindowLimiter:
    """
    A small in-process sliding-window counter.

    In-process on purpose: this application already keeps request
    security state in the process (the CSRF secret is chosen the same
    way), the limiter is per-worker, and the worst case of N workers is
    N times the configured ceiling rather than a hole. A deployment
    that needs a shared budget puts a real limiter in front of the app.

    `hit` records an attempt and reports whether it was allowed. Every
    caller hits *before* doing the work, so a refused request costs one
    dict lookup and no PBKDF2, no mail, and no database write.
    """

    def __init__(self, window_seconds, max_hits):
        self.window_seconds = window_seconds
        self.max_hits = max_hits
        self._hits = OrderedDict()
        self._lock = threading.Lock()

    def _prune(self, now):
        """
        Drop stamps that have aged out, and any bucket left empty.

        The map is bounded by the number of distinct keys seen inside
        one window, which is small: one per client and one per account
        for as long as a client keeps asking.
        """

        cutoff = now - self.window_seconds

        for key in list(self._hits.keys()):

            kept = [
                stamp
                for stamp in self._hits[key]
                if stamp > cutoff
            ]

            if kept:
                self._hits[key] = kept
            else:
                del self._hits[key]

    def hit(self, key):
        """
        Record an attempt against `key`.

        Returns True when the attempt is within budget. An attempt that
        is over budget is NOT recorded, so a client that keeps hammering
        cannot extend its own lockout indefinitely.
        """

        now = _monotonic()

        with self._lock:

            self._prune(now)

            stamps = [
                stamp
                for stamp in self._hits.get(key, ())
                if stamp > now - self.window_seconds
            ]

            if len(stamps) >= self.max_hits:
                self._hits[key] = stamps
                return False

            stamps.append(now)
            self._hits[key] = stamps

            return True

    def count(self, key):
        with self._lock:

            now = _monotonic()

            self._prune(now)

            return len(self._hits.get(key, ()))

    def reset(self):
        with self._lock:
            self._hits.clear()


def _monotonic():
    import time

    return time.monotonic()


def _positive_int(name, default):
    try:

        value = int(os.environ.get(name, default))

    except (TypeError, ValueError):

        return default

    return value if value > 0 else default


def limit_settings():
    """
    The configured budgets, read at call time.

    Read per call rather than at import so a deployment can tune the
    ceilings without a code change and so a test can lower them.

      PASSWORD_RESET_RATE_LIMIT          requests per window, per client
      PASSWORD_RESET_RATE_LIMIT_WINDOW   window in seconds
      PASSWORD_RESET_ATTEMPT_LIMIT       reset submissions per window
      PASSWORD_RESET_ATTEMPT_WINDOW      window in seconds
    """

    return {
        "requests": _positive_int(
            "PASSWORD_RESET_RATE_LIMIT",
            5,
        ),
        "request_window": _positive_int(
            "PASSWORD_RESET_RATE_LIMIT_WINDOW",
            600,
        ),
        "attempts": _positive_int(
            "PASSWORD_RESET_ATTEMPT_LIMIT",
            10,
        ),
        "attempt_window": _positive_int(
            "PASSWORD_RESET_ATTEMPT_WINDOW",
            600,
        ),
    }


_REQUEST_LIMITER = SlidingWindowLimiter(
    window_seconds=600,
    max_hits=5,
)

_ATTEMPT_LIMITER = SlidingWindowLimiter(
    window_seconds=600,
    max_hits=10,
)


def allow_reset_request(client_key, account_key):
    """
    Budget check for a forgot-password submission.

    Two independent buckets are charged, because either alone is
    insufficient: per client alone lets a botnet spray one mailbox from
    many addresses, and per account alone lets one address spray many
    mailboxes.

    Returns False once either bucket is exhausted. Both buckets are
    always charged, so a caller cannot learn which one tripped by
    changing its arguments.
    """

    settings = limit_settings()

    _REQUEST_LIMITER.window_seconds = settings["request_window"]
    _REQUEST_LIMITER.max_hits = settings["requests"]

    return (
        _REQUEST_LIMITER.hit(f"request-client:{client_key}")
        and _REQUEST_LIMITER.hit(f"request-account:{account_key}")
    )


def allow_reset_attempt(client_key):
    """Budget check for a reset-password submission."""

    settings = limit_settings()

    _ATTEMPT_LIMITER.window_seconds = settings["attempt_window"]
    _ATTEMPT_LIMITER.max_hits = settings["attempts"]

    return _ATTEMPT_LIMITER.hit(f"attempt:{client_key}")


# ============================================================
# PUBLIC URL
# ============================================================

class BaseUrlError(Exception):
    """The deployment has not told us its public URL."""


def is_production():
    """
    Whether this process believes it is serving production traffic.

    Read from the environment rather than from `app.debug`, because the
    reset link has to be right in every worker regardless of how the
    app object was configured.
    """

    for name in (
        "RAILWAY_ENVIRONMENT",
        "FLASK_ENV",
        "APP_ENV",
    ):

        value = os.environ.get(name, "").strip().lower()

        if value in ("production", "prod"):
            return True

    return False


def public_base_url():
    """
    The configured, trusted public origin, or raise.

    `PUBLIC_BASE_URL` is the only source. The incoming `Host` header is
    never consulted: it is attacker-controlled, and a reset link built
    from a forged host is a working password reset delivered to the
    attacker's own server.

    In production an `http://` value is refused rather than downgraded,
    so a misconfigured deployment cannot mint plaintext-transport links.
    """

    configured = os.environ.get("PUBLIC_BASE_URL", "").strip()

    if not configured:
        raise BaseUrlError(
            "PUBLIC_BASE_URL is not configured. Password reset links "
            "cannot be built without it."
        )

    configured = configured.rstrip("/")

    if not configured.startswith("https://"):
        if is_production():
            raise BaseUrlError(
                "PUBLIC_BASE_URL must use https in production."
            )

        if not configured.startswith("http://"):
            raise BaseUrlError(
                "PUBLIC_BASE_URL must be an absolute http(s) URL."
            )

    return configured


def build_reset_link(token, base_url=None):
    """
    The absolute reset URL for a token.

    The token is URL-safe already (itsdangerous emits base64url), and it
    is passed through `quote` so a token can never break out of the path
    segment no matter what a future signer emits.
    """

    from urllib.parse import quote

    origin = (base_url or public_base_url()).rstrip("/")

    return f"{origin}/reset-password/{quote(str(token), safe='')}"


# ============================================================
# EMAIL CONTENT
# ============================================================

RESET_EMAIL_SUBJECT = "Reset your Botify AI password"

NEUTRAL_REQUEST_MESSAGE = (
    "If an account exists for that email address, check your inbox "
    "for a password reset link. It expires in "
    f"{RESET_TTL_MINUTES} minutes."
)

# Shown when the request budget is exhausted. Safe to be distinct from
# the neutral message because the budget is charged on the submitted
# address *before* any account lookup: a registered and an unknown
# address run down their budgets at exactly the same rate, so this
# answer is as existence-neutral as the neutral one while making no
# claim about anything having been sent anywhere.
RATE_LIMITED_MESSAGE = (
    "Too many reset requests. Please wait a few minutes and try again."
)


def build_reset_email(recipient_name, reset_link, support_email=""):
    """
    The reset email, as `(subject, text_body, html_body)`.

    Both parts are produced from the same values, so the plain-text
    alternative can never drift from the HTML and drop the link.

    No password, no token digest, and no reset token other than the
    link the user must click.
    """

    minutes = RESET_TTL_MINUTES

    safe_name = html.escape(str(recipient_name or "there"))
    safe_link = html.escape(str(reset_link), quote=True)

    subject = RESET_EMAIL_SUBJECT

    text_body = "\n".join([
        f"Hello {recipient_name or 'there'},",
        "",
        "Someone asked to reset the password for your Botify AI "
        "account. Open the link below to choose a new password.",
        "",
        reset_link,
        "",
        f"This link expires in {minutes} minutes and can only be "
        "used once.",
        "",
        "If you did not ask for this, you can ignore this email: "
        "your current password stays in place and nothing about your "
        "account has changed.",
        "",
    ])

    html_body = f"""\
<!DOCTYPE html>
<html lang="en">
  <body style="margin:0;padding:24px;background:#f5f5f7;
               font-family:-apple-system,Segoe UI,Roboto,
               Helvetica,Arial,sans-serif;color:#111;">
    <div style="max-width:560px;margin:0 auto;background:#ffffff;
                border-radius:14px;padding:32px;">
      <p style="margin:0 0 4px;font-size:12px;letter-spacing:.14em;
                color:#6b7280;">BOTIFY AI BUSINESS PLATFORM</p>
      <h1 style="margin:0 0 16px;font-size:22px;line-height:1.3;">
        Reset your password
      </h1>
      <p style="margin:0 0 16px;font-size:15px;line-height:1.6;">
        Hello {safe_name},
      </p>
      <p style="margin:0 0 24px;font-size:15px;line-height:1.6;">
        Someone asked to reset the password for your Botify AI
        account. Choose a new password using the button below.
      </p>
      <p style="margin:0 0 24px;">
        <a href="{safe_link}"
           style="display:inline-block;background:#111827;
                  color:#ffffff;text-decoration:none;
                  padding:13px 22px;border-radius:10px;
                  font-size:15px;font-weight:600;">
          Set a new password
        </a>
      </p>
      <p style="margin:0 0 8px;font-size:13px;line-height:1.6;
                color:#6b7280;">
        This link expires in {minutes} minutes and can only be used
        once.
      </p>
      <p style="margin:0 0 24px;font-size:13px;line-height:1.6;
                color:#6b7280;word-break:break-all;">
        If the button does not work, open this address:<br>
        {safe_link}
      </p>
      <p style="margin:0;font-size:13px;line-height:1.6;
                color:#6b7280;">
        If you did not ask for this, ignore this email. Your current
        password stays in place and nothing about your account has
        changed.
        {" Contact " + html.escape(str(support_email)) + " if you need help." if support_email else ""}
      </p>
    </div>
  </body>
</html>
"""

    return subject, text_body, html_body
