"""
Phase 1.6B — forgotten email address and account recovery.

Two flows, split by what can actually be *verified* in this
application:

1. **Authenticated email change** (`/account/email`). The requester is
   signed in and knows the account password — two things a thief with
   only a browser does not have. The new address must then receive a
   confirmation link, so control of the address is proven too. This is
   safe self-service and needs no human.

2. **Manual recovery request** (`/forgot-email`). For the owner who has
   lost the address *and* the password. This application verifies
   nothing else: no confirmed phone number, no backup address, no
   second factor, no external identity provider (see
   `models.account_recovery_request` for the full reasoning). So no
   self-service answer can be given, and none is pretended: the form
   records an auditable request, and a staff member verifies identity
   out-of-band before touching the account.

Every token in this module follows the conventions Phase 1.6A
established and `password_reset` implements: a CSPRNG secret signed by
`itsdangerous`, only a salted PBKDF2 digest stored, one outstanding
link per account, expiry checked twice, and the digest cleared in the
same commit that applies the change. The primitives (`hash_token`,
`token_matches`, `SlidingWindowLimiter`, `public_base_url`) are
imported from there rather than reimplemented, so the two flows cannot
drift apart.
"""

import logging
import os
import re
import secrets
from datetime import timedelta

from itsdangerous import (
    BadSignature,
    SignatureExpired,
    URLSafeTimedSerializer,
)

from database.db import db
from models.account_recovery_request import AccountRecoveryRequest
from models.user import User
from services.auth import password_reset
from services.auth.password_reset import (
    BaseUrlError,
    SlidingWindowLimiter,
    _positive_int,
    hash_token,
    public_base_url,
    token_matches,
    utcnow,
)

logger = logging.getLogger("app")


# ============================================================
# CONSTANTS
# ============================================================

PURPOSE = "email-change"
SIGNING_SALT = "email-change"

EMAIL_CHANGE_TTL_MINUTES = 30

MAX_TOKEN_LENGTH = 512

# Field caps for the public request form. Generous enough for a human
# sentence, small enough that the table cannot become a payload store.
MAX_NAME_LENGTH = 100
MAX_CONTACT_LENGTH = 200
MAX_HINT_LENGTH = 150
MAX_DETAILS_LENGTH = 2000

#: Same shape `/register` and `/login` effectively accept: a local
#: part, an @, and a dotted domain. Rejected before any work happens.
EMAIL_SHAPE = re.compile(
    r"^[^@\s]+@[^@\s.]+(?:\.[^@\s.]+)+$"
)


# ============================================================
# ERRORS
# ============================================================

class EmailChangeError(Exception):
    """
    A refused email change.

    Carries the message shown to the user. The validation failures are
    about *this* account and *this* form — entered data the user just
    typed — so they say exactly what is wrong; none of them can be
    asked of someone who is not already signed in here.
    """


class RecoveryResolutionError(Exception):
    """A refused staff action on a recovery request."""


# ============================================================
# SIGNING KEY AND SERIALIZER
# ============================================================

def _signing_key():
    """
    The key that signs email-change tokens.

      1. `EMAIL_CHANGE_SECRET_KEY`, if a deployment wants an independent
         key so it can rotate one without the other.
      2. Otherwise the same fallback chain the reset tokens use
         (`password_reset._default_secret_key`): `PASSWORD_RESET_SECRET_KEY`
         → `SECRET_KEY` → a per-process random value.

    Chosen once at import, exactly like the reset serializer, so every
    worker sharing the configured secret also shares this one.
    """

    configured = os.environ.get("EMAIL_CHANGE_SECRET_KEY")

    if configured:
        return configured

    return password_reset._default_secret_key()


_serializer = URLSafeTimedSerializer(
    secret_key=_signing_key(),
    salt=SIGNING_SALT,
)


def token_ttl_seconds():
    """Token lifetime in seconds, overridable for tests and tuning."""

    try:

        return int(
            os.environ.get(
                "EMAIL_CHANGE_TTL_SECONDS",
                EMAIL_CHANGE_TTL_MINUTES * 60,
            )
        )

    except (TypeError, ValueError):

        return EMAIL_CHANGE_TTL_MINUTES * 60


# ============================================================
# INPUT HELPERS
# ============================================================

def normalize_email(value):
    """Strip then lower — what `/login` and `/register` both do."""

    return str(value or "").strip().lower()


def is_valid_email(value):
    """True when `value` could be a real, deliverable address."""

    return bool(EMAIL_SHAPE.match(value))


def _clean(value, limit):
    """Trimmed text within its field cap, or empty string."""

    text = str(value or "").strip()

    if len(text) > limit:
        # A cap is a cap: silently keeping the first `limit` characters
        # would store something the user never wrote.
        raise EmailChangeError(
            f"That field is too long (max {limit} characters)."
        )

    return text


def _clean_request_field(value, limit, label):
    """As `_clean`, for the public form, whose errors are ValueError."""

    text = str(value or "").strip()

    if len(text) > limit:
        raise ValueError(
            f"{label} is too long (max {limit} characters)."
        )

    return text


# ============================================================
# ISSUANCE AND VALIDATION
# ============================================================

def issue_email_change_token(user, commit=True):
    """
    Mint an email-change confirmation token and store only its digest.

    Returns the PLAINTEXT token for the link. Issuing replaces any
    digest already on the row, so requesting again invalidates the
    previous link — same single-outstanding-link rule as reset.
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

    user.email_change_token_hash = digest
    user.email_change_token_salt = salt
    user.email_change_expires_at = now + timedelta(
        seconds=token_ttl_seconds()
    )

    if commit:
        db.session.commit()

    # Never the token, never the address: only the account it belongs to.
    logger.info(
        "[EMAIL-CHANGE] issued a confirmation token for user=%s "
        "(the token itself is never logged)",
        user.id,
    )

    return token


def revoke_email_change_token(user, commit=True):
    """
    Destroy any outstanding email-change token for `user`.

    Called when the confirmation email could not be sent: a link
    nobody received must not stay live, and the half-completed change
    must not be left queued against the account.
    """

    user.email_change_token_hash = None
    user.email_change_token_salt = None
    user.email_change_expires_at = None

    if commit:
        db.session.commit()


def _load_payload(token):
    """Signature and age check. Raises `EmailChangeError` on refusal."""

    if not token or not isinstance(token, str) or len(token) > MAX_TOKEN_LENGTH:
        # Refused before any PBKDF2 work, so a huge URL cannot be used
        # to burn CPU.
        raise EmailChangeError(
            "This confirmation link is invalid or has expired."
        )

    try:

        payload = _serializer.loads(
            token,
            max_age=token_ttl_seconds(),
        )

    except (BadSignature, SignatureExpired):
        raise EmailChangeError(
            "This confirmation link is invalid or has expired."
        )

    if not isinstance(payload, dict) or payload.get("purpose") != PURPOSE:
        # A correctly signed token minted for any other purpose — a
        # password reset, for instance — is refused here.
        raise EmailChangeError(
            "This confirmation link is invalid or has expired."
        )

    try:

        return int(payload["uid"])

    except (KeyError, TypeError, ValueError):
        raise EmailChangeError(
            "This confirmation link is invalid or has expired."
        )


def validate_email_change_token(token):
    """
    Resolve a confirmation token to its user, or raise.

    Order mirrors `password_reset.validate_reset_token`: shape and
    signature, purpose, account existence, a digest being present
    (its absence is what "already used" looks like), the row's own
    expiry, then a constant-time digest comparison. Every failure says
    the same thing, because telling a forger *which* check refused
    them is a free step towards the next guess.
    """

    uid = _load_payload(token)

    user = db.session.get(User, uid)

    if user is None:
        raise EmailChangeError(
            "This confirmation link is invalid or has expired."
        )

    if not user.email_change_token_hash:
        raise EmailChangeError(
            "This confirmation link is invalid or has expired."
        )

    expires_at = user.email_change_expires_at

    if expires_at is None:
        raise EmailChangeError(
            "This confirmation link is invalid or has expired."
        )

    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=utcnow().tzinfo)

    if utcnow() > expires_at:
        raise EmailChangeError(
            "This confirmation link is invalid or has expired."
        )

    if not token_matches(
        token,
        user.email_change_token_hash,
        user.email_change_token_salt,
    ):
        raise EmailChangeError(
            "This confirmation link is invalid or has expired."
        )

    return user


def is_valid_email_change_token(token):
    """Whether `token` would be accepted right now. Changes nothing."""

    try:

        validate_email_change_token(token)

    except EmailChangeError:
        return False

    return True


# ============================================================
# STAGING A CHANGE (authenticated self-service)
# ============================================================

def request_email_change(user, new_email, current_password):
    """
    Validate an email change and stage it for confirmation.

    Checks, in order: the account password (possession of the session
    *and* the password the thief with only a browser does not have),
    the address's shape, that it differs from the current one, and that
    no other account holds it — registered or mid-change, so a pending
    address cannot be squatted.

    Then it stores `pending_email` and mints the confirmation token in
    ONE commit. Nothing is delivered here: the caller builds the link
    and sends the mail, so this function has no opinion about SMTP.

    Returns `(token, normalized_new_email)`.
    """

    if not current_password or not user.check_password(current_password):
        raise EmailChangeError("Your current password is incorrect.")

    candidate = normalize_email(new_email)

    if not is_valid_email(candidate):
        raise EmailChangeError("Enter a valid email address.")

    if candidate == normalize_email(user.email):
        raise EmailChangeError(
            "That is already the address on this account."
        )

    # The same message `/register` uses for a taken address. Register
    # already answers this question for anyone, anonymous included, so
    # confirming it here adds no new way to probe: an owner who is
    # already signed in learns nothing they could not learn one page
    # further away.
    taken = User.query.filter(
        (User.email == candidate)
        | (
            (User.pending_email == candidate)
            & (User.id != user.id)
        )
    ).first()

    if taken is not None:
        raise EmailChangeError(
            "An account with that email already exists."
        )

    user.pending_email = candidate

    token = issue_email_change_token(user, commit=True)

    return token, candidate


def cancel_pending_email_change(user, commit=True):
    """Drop any staged change. The address on the account does not move."""

    user.pending_email = None
    user.email_change_token_hash = None
    user.email_change_token_salt = None
    user.email_change_expires_at = None

    if commit:
        db.session.commit()


def confirm_email_change(token):
    """
    Apply a staged change from a valid confirmation token, or raise.

    The new address is written to `email`, the pending state and the
    token digest are cleared, and `email_updated_at` is stamped — all
    inside ONE commit, which is what makes the link single-use: there
    is no moment where the address has moved and the link still works.

    A final race check runs inside this same path: if the target
    address became someone else's between staging and confirmation,
    the change is refused and the pending state is cleared rather than
    stealing the address. (The window is milliseconds wide; the check
    costs one query and removes an account-takeover-shaped outcome.)

    The session is untouched. The caller is sent to the login page
    — the next sign-in is with the new address, exactly as an
    unauthenticated recovery would behave.
    """

    user = validate_email_change_token(token)

    new_email = normalize_email(user.pending_email)

    if not is_valid_email(new_email):
        cancel_pending_email_change(user, commit=False)
        db.session.commit()
        raise EmailChangeError(
            "This confirmation link is invalid or has expired."
        )

    squatter = User.query.filter(
        User.email == new_email,
        User.id != user.id,
    ).first()

    if squatter is not None:
        cancel_pending_email_change(user, commit=False)
        db.session.commit()
        raise EmailChangeError(
            "That email address can no longer be used."
        )

    user.email = new_email
    user.email_updated_at = utcnow()

    user.pending_email = None
    user.email_change_token_hash = None
    user.email_change_token_salt = None
    user.email_change_expires_at = None

    db.session.commit()

    # The address, never the token.
    logger.info(
        "[EMAIL-CHANGE] email address changed for user=%s "
        "(confirmation token consumed)",
        user.id,
    )

    return user


# ============================================================
# STAFF APPLIED CHANGE (manual fallback)
# ============================================================

def apply_recovery_email_change(
    user,
    new_email,
    note,
    handled_by
):
    """
    Change an account's address on staff authority, after out-of-band
    identity verification.

    No token and no confirmation link: the whole point of the manual
    fallback is that the requester cannot receive mail anywhere. What
    makes this safe is not a mechanism in this function but the record
    it forces — a required note saying *what was verified*, the staff
    account that verified it, and the timestamp — plus the fact that
    only the `ADMIN_EMAIL` account can reach this code path at all.

    Also cancels any confirmation the previous owner had pending: a
    link mailed to an address this account no longer controls must not
    still be able to move it later.
    """

    clean_note = str(note or "").strip()

    if not clean_note:
        # A change with no record of what was verified is not an
        # auditable change. Enforced here, not in the template, so it
        # holds for every caller.
        raise RecoveryResolutionError(
            "A note saying what you verified is required before an "
            "address can be changed."
        )

    if len(clean_note) > 2000:
        raise RecoveryResolutionError("The note is too long.")

    if not handled_by:
        raise RecoveryResolutionError("Not authorised.")

    if user is None:
        raise RecoveryResolutionError("Account not found.")

    candidate = normalize_email(new_email)

    if not is_valid_email(candidate):
        raise RecoveryResolutionError("Enter a valid email address.")

    if candidate == normalize_email(user.email):
        raise RecoveryResolutionError(
            "That is already the address on this account."
        )

    squatter = User.query.filter(
        User.email == candidate,
        User.id != user.id,
    ).first()

    if squatter is not None:
        raise RecoveryResolutionError(
            "An account with that email already exists."
        )

    user.email = candidate
    user.email_updated_at = utcnow()

    # The old owner's pending confirmation dies with the old address.
    user.pending_email = None
    user.email_change_token_hash = None
    user.email_change_token_salt = None
    user.email_change_expires_at = None

    db.session.commit()

    # Staff id and note, never the address in free text beyond this.
    logger.info(
        "[ACCOUNT-RECOVERY] staff user=%s changed the address of "
        "user=%s",
        handled_by,
        user.id,
    )

    return user


# ============================================================
# RECOVERY REQUESTS (the public manual-fallback form)
# ============================================================

def _new_reference():
    """
    An unguessable, account-independent reference code.

    `AR-` plus base64url randomness — it is not derived from a user id
    or an email, so learning one reference reveals nothing about any
    account, and guessing one gets nothing but a 404-shaped refusal.
    """

    for _ in range(8):

        candidate = "AR-" + secrets.token_urlsafe(12)

        if len(candidate) <= 40:
            clash = AccountRecoveryRequest.query.filter_by(
                reference=candidate
            ).first()

            if clash is None:
                return candidate

    # 12 bytes of randomness colliding eight times in a row is not a
    # condition worth failing a request over; the uniqueness index
    # would raise on the next collision anyway.
    raise RecoveryResolutionError(
        "Could not issue a reference code. Please try again."
    )


def validate_recovery_request_fields(
    name,
    contact_hint,
    restaurant_hint=None,
    details=None
):
    """
    Clean and check everything the public form accepts, without
    writing anything.

    Kept separate from `submit_recovery_request` so a route can reject
    a malformed submission *before* it charges the rate-limit budget —
    the same order the forgot-password route uses — and so the rules
    cannot exist in two places that drift.

    Returns the cleaned values as a dict; raises `ValueError` with a
    user-facing message when a field fails.
    """

    clean_name = _clean_request_field(
        name,
        MAX_NAME_LENGTH,
        "Your name"
    )
    clean_contact = _clean_request_field(
        contact_hint,
        MAX_CONTACT_LENGTH,
        "Contact details"
    )
    clean_restaurant = _clean_request_field(
        restaurant_hint,
        MAX_HINT_LENGTH,
        "Restaurant name"
    )
    clean_details = _clean_request_field(
        details,
        MAX_DETAILS_LENGTH,
        "Details"
    )

    if not clean_name:
        raise ValueError("Enter your name so support can address you.")

    if not clean_contact:
        raise ValueError(
            "Enter a way for support to reach you (phone, messaging "
            "handle, or an alternate email you can read)."
        )

    return {
        "name": clean_name,
        "contact_hint": clean_contact,
        # Optional fields are stored as NULL when blank rather than as
        # an empty string, so "the requester wrote nothing" and "the
        # requester wrote ''" are the same row forever after.
        "restaurant_hint": clean_restaurant or None,
        "details": clean_details or None,
    }


def submit_recovery_request(
    name,
    contact_hint,
    restaurant_hint=None,
    details=None,
    request_ip=None
):
    """
    Record what a requester wrote, and nothing else.

    This function performs NO lookup of any kind: no query by email,
    no query by name, no existence check. Its result cannot differ
    based on which accounts exist, which is precisely why the public
    page cannot be used as an account oracle.

    Name and contact are required — the request without a way to reach
    the requester is not actionable by anyone — and the details a
    human will need to start verification are simply stored.

    Returns the created row (with `reference` set).
    """

    cleaned = validate_recovery_request_fields(
        name,
        contact_hint,
        restaurant_hint=restaurant_hint,
        details=details,
    )

    row = AccountRecoveryRequest(
        reference=_new_reference(),
        request_ip=str(request_ip or "")[:60] or None,
        **cleaned,
    )

    db.session.add(row)
    db.session.commit()

    # What was stored, never the contact details themselves.
    logger.info(
        "[ACCOUNT-RECOVERY] request received reference=%s",
        row.reference,
    )

    return row


def open_recovery_requests():
    """Open requests, newest first — the staff inbox."""

    return (
        AccountRecoveryRequest.query
        .filter_by(status="open")
        .order_by(AccountRecoveryRequest.created_at.desc())
        .all()
    )


def resolve_recovery_request(
    request_id,
    action,
    note,
    handled_by,
    target_email=None,
    new_email=None
):
    """
    Staff action on one request: `apply`, `close`, or `decline`.

    A note is mandatory for all three — "someone changed an address"
    without a reason attached is the incident this whole table exists
    to prevent. `apply` additionally needs the account as staff
    identified it out-of-band (`target_email`) and the address to move
    it to; the account is then changed through
    `apply_recovery_email_change`, which carries the same note rule.

    Only an open request can be acted on, and a request can only be
    acted on once: the second submission finds `status != "open"` and
    is refused, so two staff members clicking in the same minute
    cannot both apply.

    Returns the updated row.
    """

    clean_note = str(note or "").strip()

    if not clean_note:
        raise RecoveryResolutionError(
            "A note saying what you verified is required."
        )

    if len(clean_note) > 2000:
        raise RecoveryResolutionError("The note is too long.")

    if not handled_by:
        raise RecoveryResolutionError("Not authorised.")

    row = db.session.get(AccountRecoveryRequest, request_id)

    if row is None:
        raise RecoveryResolutionError("Request not found.")

    if row.status != "open":
        raise RecoveryResolutionError(
            "This request has already been handled."
        )

    if action == "apply":

        if not target_email or not new_email:
            raise RecoveryResolutionError(
                "Applying a change needs the account's current email "
                "address and the new one."
            )

        user = User.query.filter_by(
            email=normalize_email(target_email)
        ).first()

        if user is None:
            raise RecoveryResolutionError(
                "No account matches that email address."
            )

        apply_recovery_email_change(
            user,
            new_email,
            clean_note,
            handled_by,
        )

        row.user_id = user.id
        row.status = "resolved"

    elif action == "close":

        # Verified who they are; no address change needed (they now
        # know it, or they will use password reset with it).
        row.status = "resolved"

    elif action == "decline":

        row.status = "declined"

    else:

        raise RecoveryResolutionError("Unknown action.")

    row.resolution_note = clean_note
    row.handled_by = handled_by
    row.handled_at = utcnow()

    db.session.commit()

    logger.info(
        "[ACCOUNT-RECOVERY] request %s %s by staff user=%s",
        row.reference,
        row.status,
        handled_by,
    )

    return row


# ============================================================
# RATE LIMITING
# ============================================================

def recovery_limit_settings():
    """
    Budgets for the two write paths this phase adds, read per call
    (same convention as `password_reset.limit_settings`, so a test or
    a deployment can tune them without a restart).

      EMAIL_CHANGE_RATE_LIMIT         changes per window, per client+account
      EMAIL_CHANGE_RATE_LIMIT_WINDOW  window in seconds
      RECOVERY_REQUEST_LIMIT          public requests per window, per client
      RECOVERY_REQUEST_LIMIT_WINDOW   window in seconds
    """

    return {
        "changes": _positive_int("EMAIL_CHANGE_RATE_LIMIT", 5),
        "change_window": _positive_int(
            "EMAIL_CHANGE_RATE_LIMIT_WINDOW",
            600,
        ),
        "requests": _positive_int("RECOVERY_REQUEST_LIMIT", 5),
        "request_window": _positive_int(
            "RECOVERY_REQUEST_LIMIT_WINDOW",
            600,
        ),
    }


_EMAIL_CHANGE_LIMITER = SlidingWindowLimiter(
    window_seconds=600,
    max_hits=5,
)

_RECOVERY_REQUEST_LIMITER = SlidingWindowLimiter(
    window_seconds=600,
    max_hits=5,
)


def allow_email_change_attempt(client_key, account_key):
    """
    Budget for staging an email change.

    Charged before any password check, so hammering the form is
    refused at the door instead of turning into a PBKDF2 grind against
    one account. Two buckets, charged on every attempt, for the same
    reason the reset request charges two: either alone is skippable by
    changing which key you vary.
    """

    settings = recovery_limit_settings()

    _EMAIL_CHANGE_LIMITER.window_seconds = settings["change_window"]
    _EMAIL_CHANGE_LIMITER.max_hits = settings["changes"]

    return (
        _EMAIL_CHANGE_LIMITER.hit(f"change-client:{client_key}")
        and _EMAIL_CHANGE_LIMITER.hit(
            f"change-account:{account_key}"
        )
    )


def allow_recovery_request(client_key):
    """
    Budget for the public request form.

    One bucket, keyed by client: the form stores nothing about any
    account, so there is no second key to vary, and the abuse it
    stops — flooding the staff inbox with fabricated requests — does
    not care whose address is named.
    """

    settings = recovery_limit_settings()

    _RECOVERY_REQUEST_LIMITER.window_seconds = (
        settings["request_window"]
    )
    _RECOVERY_REQUEST_LIMITER.max_hits = settings["requests"]

    return _RECOVERY_REQUEST_LIMITER.hit(
        f"recovery-request:{client_key}"
    )


def reset_recovery_limits():
    """
    Test helper: forget every bucket this module owns.

    The limiters are process-local module state; without this, one
    test that deliberately exhausts a budget would lock the next test
    out of the form it is trying to exercise.
    """

    _EMAIL_CHANGE_LIMITER.reset()
    _RECOVERY_REQUEST_LIMITER.reset()


# ============================================================
# MESSAGES
# ============================================================

#: Shown after a request is recorded. It states only what the
#: *requester* just did and gave — it is issued for every submission,
#: so it confirms nothing about any account anywhere.
REQUEST_ACKNOWLEDGEMENT = (
    "Your recovery request has been received. Quote reference "
    "{reference} in any follow-up with support. You will be contacted "
    "after your identity is verified."
)

REQUEST_RATE_LIMITED_MESSAGE = (
    "Too many recovery requests. Please wait a few minutes and try "
    "again."
)

EMAIL_CHANGE_RATE_LIMITED_MESSAGE = (
    "Too many attempts. Please wait a few minutes and try again."
)

CONFIRM_LINK_INVALID_MESSAGE = (
    "This confirmation link is invalid or has expired."
)


# ============================================================
# EMAIL CONTENT
# ============================================================

EMAIL_CHANGE_SUBJECT = "Confirm your new Botify AI email address"

CONFIRM_LINK_PATH = "/account/email/confirm"


def build_email_change_link(token, base_url=None):
    """
    The absolute confirmation URL for a token.

    Built from `PUBLIC_BASE_URL` only (via `password_reset.public_base_url`),
    never the Host header: a link minted from a forged host is a
    working confirmation delivered to whoever forged it.
    """

    from urllib.parse import quote

    origin = (base_url or public_base_url()).rstrip("/")

    return (
        f"{origin}{CONFIRM_LINK_PATH}/{quote(str(token), safe='')}"
    )


def build_email_change_email(
    recipient_name,
    new_email,
    confirm_link,
    support_email=""
):
    """
    The confirmation email as `(subject, text_body, html_body)`.

    Sent to the NEW address — that is what makes opening it proof the
    new address receives mail. Both parts carry the same link, so a
    plain-text-only client cannot end up with a different (or missing)
    destination than the HTML one. No password, no digest, no token
    other than the link itself.
    """

    import html as html_module

    minutes = EMAIL_CHANGE_TTL_MINUTES

    safe_name = html_module.escape(str(recipient_name or "there"))
    safe_email = html_module.escape(str(new_email or ""))
    safe_link = html_module.escape(str(confirm_link), quote=True)
    safe_support = html_module.escape(str(support_email or ""))

    text_body = (
        f"Hello {recipient_name or 'there'},\n"
        "\n"
        f"A request was made to change the email address on your "
        f"account to {new_email}.\n"
        "\n"
        f"Confirm it by opening this link (valid for {minutes} "
        f"minutes, and only once):\n"
        f"{confirm_link}\n"
        "\n"
        "If you did not ask for this change, ignore this email - "
        "nothing has changed yet, and the request will expire on its "
        "own.\n"
    )

    if support_email:
        text_body += f"\nQuestions? Contact {support_email}.\n"

    html_body = (
        "<html><body>"
        f"<p>Hello {safe_name},</p>"
        "<p>A request was made to change the email address on "
        f"your account to <strong>{safe_email}</strong>.</p>"
        f'<p><a href="{safe_link}">Confirm the new address</a> '
        f"(valid for {minutes} minutes, and only once).</p>"
        "<p>If you did not ask for this change, ignore this email "
        "&mdash; nothing has changed yet.</p>"
    )

    if safe_support:
        html_body += f"<p>Questions? Contact {safe_support}.</p>"

    html_body += "</body></html>"

    return EMAIL_CHANGE_SUBJECT, text_body, html_body
