"""
Pickup verification codes.

What this defends against
-------------------------
A pickup code is the only thing standing between "someone else is at
the counter" and "they walk away with order #1042". The properties
that matter:

  unguessable    secrets.token_hex, never a counter, never the order
                 id, never the phone number.
  unhashed at
  rest           only a salted PBKDF2 hash is stored, so a database
                 leak does not yield usable codes.
  one-time       pickup_verified_at is set inside the same
                 transaction as the transition to PICKED_UP, and the
                 hash is cleared in that same commit. A second
                 verification finds no hash to compare against.
  expiring       pickup_code_expires_at bounds how long a code that
                 was never used stays valid.
  tenant-bound   the lookup is filtered by business_id as well as
                 order_id, so a code for another restaurant's order
                 cannot be verified by guessing its order id.
  order-bound    exactly one order per code; there is no shared or
                 per-customer code.
  attempt-limited  PickupAttempt caps consecutive failures per order.

Why the code is not stored in plaintext
---------------------------------------
It is delivered to the customer exactly once, through the same
channel they asked for. If we stored the plaintext we would have to
protect it forever, including in every backup and every read-only
replica. A hash means a stolen database row is not a stolen order.
"""

import hashlib
import hmac
import logging
import secrets

from sqlalchemy import func

from database.db import db

from models.order import Order
from models.pickup_attempt import PickupAttempt
from services.orders.lifecycle import (
    FULFILLMENT_PICKUP,
    STATUS_CANCELLED,
    STATUS_PICKED_UP,
    STATUS_READY_FOR_PICKUP,
    normalize_status,
    utcnow,
)


logger = logging.getLogger(__name__)


#: Four digits is the operational requirement: it must be typeable on a
#: tablet with gloves on, and it must be readable aloud across a
#: counter. The strength comes from the attempt limit and the short
#: expiry, not from the length.
CODE_DIGITS = 4

#: A code is only useful while the customer is on their way or at the
#: counter. Four hours covers a slow lunch rush; beyond that staff
#: reissue.
CODE_TTL_MINUTES = 240

#: Consecutive wrong codes before the order is locked out of pickup
#: verification. 10 is enough for a genuine typo and not enough to
#: walk a 10,000-code space.
MAX_FAILED_ATTEMPTS = 10

#: PBKDF2 work factor. High enough that recovering a 4-digit code
#: from a stolen hash is not practical in the time an attacker has,
#: low enough that verifying on a tablet is instant.
PBKDF2_ITERATIONS = 240000


class PickupVerificationError(Exception):
    """
    Pickup verification failed.

    The message is deliberately uninformative. It must not reveal
    whether the code was wrong, expired, already used, or belonging to
    another order, because every one of those distinctions tells an
    attacker something about the order they are guessing at.

    `locked_out` is an operator-facing detail and is never rendered to
    the customer.
    """

    def __init__(self, message="INVALID CODE", locked_out=False):
        super().__init__(message)

        self.locked_out = locked_out


# ============================================================
# GENERATION
# ============================================================

def generate_pickup_code():
    """
    A cryptographically random numeric code.

    secrets.randbelow, not random.randint: this is a secret whose
    predictability is a real vulnerability, and the Mersenne Twister
    is not a source of unguessable values.
    """

    lower = 10 ** (CODE_DIGITS - 1)
    upper = (10 ** CODE_DIGITS) - 1

    # Rejection sampling keeps the distribution uniform, so 0001 is
    # no more likely than 9999.
    while True:
        value = secrets.randbelow(upper - lower + 1) + lower

        if CODE_DIGITS == len(str(value)):
            return f"{value:0{CODE_DIGITS}d}"


def hash_pickup_code(code, salt=None):
    """
    Hash a code with a per-order salt.

    The salt is per code, not per tenant, so two customers who happen
    to receive the same four digits do not produce the same hash and a
    precomputed table cannot be built for this deployment.
    """

    if salt is None:
        salt = secrets.token_hex(32)

    digest = hashlib.pbkdf2_hmac(
        "sha256",
        str(code).encode("utf-8"),
        salt.encode("utf-8"),
        PBKDF2_ITERATIONS,
    ).hex()

    return digest, salt


def code_matches(code, stored_hash, stored_salt):
    """
    Constant-time comparison of a candidate code.

    hmac.compare_digest, not ==. A plain comparison leaks how many
    leading characters were correct, which is enough to search a
    10,000-code space quickly against a hash oracle.
    """

    if not stored_hash or not stored_salt:
        return False

    candidate, _ = hash_pickup_code(
        code,
        salt=stored_salt,
    )

    return hmac.compare_digest(
        candidate,
        str(stored_hash),
    )


# ============================================================
# ISSUE
# ============================================================

def issue_pickup_code(order, commit=True):
    """
    Issue (or reissue) the pickup code for an order.

    Called when the order reaches READY_FOR_PICKUP, and available to
    staff to reissue when a customer has lost theirs. Reissuing
    invalidates the previous code, which is the correct behaviour: the
    old one was in the hands of someone who no longer has the order.

    Returns the PLAINTEXT code. The caller must deliver it and must
    not log it, store it, or include it in an exception message.
    """

    if isinstance(order, int):
        order = db.session.get(Order, order)

    if order is None:
        raise PickupVerificationError(
            "Order not found."
        )

    method = order.normalized_fulfillment_method

    if method != FULFILLMENT_PICKUP:
        raise PickupVerificationError(
            "This is not a pickup order."
        )

    status = normalize_status(order.status)

    if status in {STATUS_PICKED_UP, STATUS_CANCELLED}:
        raise PickupVerificationError(
            "This order can no longer be picked up."
        )

    code = generate_pickup_code()
    digest, salt = hash_pickup_code(code)

    order.pickup_code_hash = digest
    order.pickup_code_salt = salt
    order.pickup_code_generated_at = utcnow()
    order.pickup_code_expires_at = utcnow().replace(
        microsecond=0
    ) + _ttl_delta()

    # Reissuing clears any prior verification so a used order cannot
    # be revived by generating a fresh code.
    order.pickup_verified_at = None
    order.pickup_verified_by = None

    if commit:
        db.session.commit()

    logger.info(
        "[PICKUP] issued a code for order=%s business=%s "
        "(the code itself is never logged)",
        order.id,
        order.business_id,
    )

    return code


def _ttl_delta():
    from datetime import timedelta

    return timedelta(minutes=CODE_TTL_MINUTES)


# ============================================================
# VERIFY
# ============================================================

def recent_failed_attempts(order_id, business_id):
    """
    Consecutive failures recorded for this order.

    Counted over the order's whole attempt history rather than a
    rolling window. A rolling window would let an attacker reset the
    counter by waiting it out, which is not the property we want: the
    limit exists so a bored person cannot grind through the space
    while they wait.
    """

    return (
        db.session.query(func.count(PickupAttempt.id))
        .filter(
            PickupAttempt.order_id == order_id,
            PickupAttempt.business_id == business_id,
            PickupAttempt.succeeded.is_(False),
        )
        .scalar()
        or 0
    )


def _record_attempt(order, succeeded, station_id=None, actor=None):
    db.session.add(
        PickupAttempt(
            order_id=order.id,
            business_id=order.business_id,
            station_id=station_id,
            actor=actor,
            succeeded=succeeded,
        )
    )


def find_verifiable_order(order_id, business_id):
    """
    Load the order this verification is for, scoped to the tenant.

    business_id is NOT optional and NOT defaulted. A verification
    endpoint that could look up an order without a tenant would accept
    a code for restaurant A's order at restaurant B's counter.
    """

    return (
        db.session.query(Order)
        .filter(
            Order.id == order_id,
            Order.business_id == business_id,
        )
        .first()
    )


def verify_pickup_code(
    order_id,
    business_id,
    code,
    station_id=None,
    actor=None,
    commit=True,
):
    """
    Check a candidate code and, if it is correct, mark the order
    picked up.

    On success the order moves READY_FOR_PICKUP -> PICKED_UP through
    the lifecycle service, and `pickup_code_hash` is cleared in the
    same commit. That is what makes the code single-use: a second
    attempt has no hash to compare against, so it fails no matter how
    many times it is tried.

    The order is re-read under a row lock before anything is decided,
    so two tablets cannot both verify the same code.

    Raises PickupVerificationError with a deliberately vague message on
    every failure mode. Returns the OrderTransitionResult, the same
    shape every other state-changing service returns.

    That uniformity is load-bearing, not cosmetic. Both station routes
    read `result.status`, `result.previous_status` and
    `result.pickup_code` without knowing which action ran, so an action
    that returned a bare Order instead of a result would make the route
    raise AttributeError on a perfectly valid request - which is how a
    correct staff action turns into a 500.
    """

    code = str(code or "").strip()

    if not code.isdigit() or len(code) != CODE_DIGITS:
        # Recorded as a failure so a script that only sends garbage is
        # still throttled, but nothing is hashed or compared.
        order = find_verifiable_order(order_id, business_id)

        if order is not None:
            _record_attempt(
                order,
                False,
                station_id=station_id,
                actor=actor,
            )

            if commit:
                db.session.commit()

        raise PickupVerificationError()

    from services.orders.state import lock_order_for_update

    order = lock_order_for_update(order_id)

    if order is None or order.business_id != business_id:
        # Deliberately the same exception as a wrong code. Confirming
        # "no such order here" would let someone enumerate order ids.
        raise PickupVerificationError()

    if order.normalized_fulfillment_method != FULFILLMENT_PICKUP:
        raise PickupVerificationError()

    status = normalize_status(order.status)

    if status != STATUS_READY_FOR_PICKUP:
        # Already picked up, cancelled, or not ready yet. All four are
        # the same answer to the person at the counter.
        raise PickupVerificationError()

    if order.pickup_verified_at is not None:
        raise PickupVerificationError()

    locked_out = (
        recent_failed_attempts(order.id, order.business_id)
        >= MAX_FAILED_ATTEMPTS
    )

    if locked_out:
        _record_attempt(
            order,
            False,
            station_id=station_id,
            actor=actor,
        )

        if commit:
            db.session.commit()

        raise PickupVerificationError(
            locked_out=True,
        )

    expires_at = order.pickup_code_expires_at

    if expires_at is not None:
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(
                tzinfo=utcnow().tzinfo
            )

        if utcnow() > expires_at:
            _record_attempt(
                order,
                False,
                station_id=station_id,
                actor=actor,
            )

            if commit:
                db.session.commit()

            raise PickupVerificationError()

    if not code_matches(
        code,
        order.pickup_code_hash,
        order.pickup_code_salt,
    ):
        _record_attempt(
            order,
            False,
            station_id=station_id,
            actor=actor,
        )

        if commit:
            db.session.commit()

        raise PickupVerificationError()

    # ---- Correct code ----

    from services.orders.state import transition_order_status

    # The code hash is cleared BEFORE the commit that performs the
    # transition. transition_order_status() commits, so the clear and
    # the state change become durable together: there is no window in
    # which the order is PICKED_UP and the code still verifies.
    order.pickup_verified_at = utcnow()
    order.pickup_verified_by = actor or "restaurant-staff"
    order.pickup_code_hash = None
    order.pickup_code_salt = None
    order.pickup_code_expires_at = None

    # `code_verified=True` is legal HERE and nowhere else: the code was
    # compared against this order's stored hash on the line above. The
    # service also re-reads the row to confirm the verification is
    # recorded and the code destroyed, so the flag alone cannot open
    # this move.
    transition_result = transition_order_status(
        order,
        STATUS_PICKED_UP,
        actor=actor or "pickup-verification",
        code_verified=True,
    )

    _record_attempt(
        order,
        True,
        station_id=station_id,
        actor=actor,
    )

    db.session.commit()

    logger.info(
        "[PICKUP] order=%s verified by=%s station=%s",
        order.id,
        actor or "restaurant-staff",
        station_id,
    )

    return transition_result


def reveal_pickup_code(order_id, business_id):
    """
    Deliberately absent.

    There is no way to read a pickup code back. It is hashed at rest
    and never recoverable. A support agent who needs a customer to be
    given a new code must REISSUE one, which is the correct behaviour:
    it is a new secret, and the old one stops working.
    """
