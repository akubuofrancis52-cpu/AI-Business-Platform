"""
Database backed ownership lease for inbound WhatsApp messages (D-04).

The problem
-----------
Ownership of an inbound WhatsApp message used to be tracked by
`WHATSAPP_IN_FLIGHT`, a plain `set()` in `backend/app.py`. That set only
exists inside one Python process, so it cannot answer the only question
that matters when a redelivery arrives:

    is the worker that claimed this wamid still running?

The old code approximated that with "has the row not been touched for
10 minutes". `updated_at` was written once, at claim time, and nothing
refreshed it during execution. The result was a confirmed cross-process
race:

    process A claims the wamid and is still mid-turn
    process B receives a stale redelivery
    B sees a 10 minute old row and reclaims it
    A and B now run the same turn concurrently

Two further problems fell out of the same design:

  * the 10 minute budget started before the executor submit, so queue
    wait burned the same budget as execution. `WHATSAPP_EXECUTOR` has
    two workers, so a turn could be declared stale before it started.
  * a stale reclaim committed `attempts += 1` and then fell through
    into the failed-retry block, which incremented again. One
    redelivery cost two attempts (1 -> 3).

The model
---------
The existing `whatsapp_messages` row is the lease. No second ownership
table is needed, because the row already exists, is already unique on
`message_id`, and is already consulted on every delivery.

    status              processing | completed | failed
    owner_token         unique per successful claim, NULL otherwise
    lease_expires_at    now() + LEASE_DURATION, refreshed by heartbeat

`lease_expires_at` is a deadline rather than a "last seen" stamp, so
the reclaim rule is one comparison with no arithmetic:

    reclaim  <=>  lease_expires_at IS NULL
                 or lease_expires_at < now()

Values
------
LEASE_DURATION_SECONDS keeps the pre-existing 10 minute window so no
operational behaviour changes at the boundary. HEARTBEAT_INTERVAL_SECONDS
is 60s, so a worker gets roughly nine consecutive missed heartbeats
before its lease can be judged expired. A turn is never assumed to
finish in 10 minutes: the lease is refreshed for as long as the worker
runs, however long that is.

Where the clock comes from
--------------------------
The reclaim decision is made by the database, in the WHERE clause of a
single atomic UPDATE, using the server's `now()`. App clock skew
therefore cannot cause a premature reclaim. The deadline value itself
is a bound parameter computed by the claiming app, and a heartbeat
rewrites it every 60s, so bounded skew is absorbed many times over.

Atomicity
---------
The claim is a compare-and-set, not a read-then-write:

    UPDATE whatsapp_messages
       SET status='processing', owner_token=:new, lease_expires_at=:new,
           attempts = attempts + 1, error = NULL, updated_at = now
     WHERE message_id = :id
       AND status <> 'completed'
       AND (status <> 'processing'
            OR lease_expires_at IS NULL
            OR lease_expires_at < now())

If the row is live, the WHERE clause does not match, `rowcount` is 0,
and the caller must not dispatch. Two processes racing the same
expired row are serialised by the row lock the UPDATE takes, so exactly
one of them gets `rowcount == 1` and exactly one `attempts` increment
happens per delivery. There is no read-then-write window to lose, and
`attempts` can no longer be double counted.

Nothing here depends on Python globals, `WHATSAPP_IN_FLIGHT`, or any
other process-local state, so the guarantee holds across worker
processes, restarts and deployments.

Ownership on terminal writes
----------------------------
`complete_message()` and `fail_message()` are conditional on

    owner_token = :token AND status = 'processing'

so a worker that stalled, was reclaimed, and woke up afterwards cannot
overwrite the new owner's state. Terminal states are final for the
same reason: a second completion is a no-op, not a rewrite.
"""

import logging
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func
from sqlalchemy import or_
from sqlalchemy import select as sa_select
from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError

from database.db import db
from models.whatsapp_message import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_PROCESSING,
    WhatsAppMessage,
)


logger = logging.getLogger(__name__)


# Kept at the pre-existing 10 minute window so the operational
# boundary does not move.
LEASE_DURATION_SECONDS = 600

# Nine consecutive misses before a live worker can be judged expired.
HEARTBEAT_INTERVAL_SECONDS = 60


# Why a claim was accepted or refused. Returned to the caller so the
# webhook can log precisely instead of guessing.
CLAIM_NEW = "claimed_new"
CLAIM_RECLAIMED_EXPIRED = "reclaimed_expired_lease"
CLAIM_RECLAIMED_FAILED = "reclaimed_failed"
CLAIM_REJECTED_COMPLETED = "rejected_completed"
CLAIM_REJECTED_LIVE = "rejected_live_lease"
CLAIM_REJECTED_CONTENDED = "rejected_contended"


def utcnow():
    return datetime.now(timezone.utc)


def new_owner_token():
    """
    A unique owner token for one worker execution.

    uuid4 is used deliberately: it is regenerated on every claim, so
    two owners of the same wamid can never collide, and an old token
    can never match a newer one.
    """

    return uuid.uuid4().hex


def _expiry():
    return utcnow() + timedelta(seconds=LEASE_DURATION_SECONDS)


@dataclass(frozen=True)
class ClaimResult:
    claimed: bool
    reason: str
    owner_token: str = None


def _reclaimable_conditions():
    """
    The "may I take this row?" predicate.

    A row is reclaimable when it is not completed and either is not
    currently processing, or is processing with no lease, or is
    processing with an expired lease.
    """

    return or_(
        WhatsAppMessage.status != STATUS_PROCESSING,
        WhatsAppMessage.lease_expires_at.is_(None),
        WhatsAppMessage.lease_expires_at < func.now(),
    )


def _read_row(message_id):
    """
    Read status and lease for the caller's log line.

    Deliberately a Core select that loads no ORM object, so a later
    conditional UPDATE in the same session cannot be confused by a
    stale identity-map copy. Reclaimability is *not* decided here; the
    atomic UPDATE below is the only authority.
    """

    return db.session.execute(
        sa_select(
            WhatsAppMessage.status,
            WhatsAppMessage.lease_expires_at,
        ).where(
            WhatsAppMessage.message_id == message_id,
        )
    ).first()


def claim_whatsapp_message(
    message_id,
    business_id=None,
    from_phone=None,
):
    """
    Take durable ownership of an inbound message, or refuse.

    Returns a ClaimResult. `claimed` is the only field that authorises
    dispatch.
    """

    if not message_id:

        return ClaimResult(
            claimed=False,
            reason=CLAIM_REJECTED_CONTENDED,
        )

    token = new_owner_token()
    now = utcnow()

    # Read first, for the log line only.
    observed = _read_row(message_id)
    observed_status = observed[0] if observed else None

    # ------------------------------------------------
    # 1. Atomic compare-and-set on the existing row.
    # ------------------------------------------------
    #
    # This single statement decides reclaimability using the database
    # clock, and it is also what increments attempts, so a redelivery
    # can never be counted twice.

    updated = db.session.execute(
        sa_update(WhatsAppMessage)
        .where(
            WhatsAppMessage.message_id == message_id,
        )
        .where(
            WhatsAppMessage.status != STATUS_COMPLETED,
        )
        .where(
            _reclaimable_conditions(),
        )
        .values(
            status=STATUS_PROCESSING,
            owner_token=token,
            lease_expires_at=_expiry(),
            attempts=WhatsAppMessage.attempts + 1,
            updated_at=now,
            error=None,
        )
        .execution_options(
            synchronize_session=False,
        )
    ).rowcount

    if updated:

        db.session.commit()

        if observed_status == STATUS_PROCESSING:

            reason = CLAIM_RECLAIMED_EXPIRED

        else:

            reason = CLAIM_RECLAIMED_FAILED

        return ClaimResult(
            claimed=True,
            reason=reason,
            owner_token=token,
        )

    # The row was not reclaimable, or does not exist yet.

    if observed is not None:

        db.session.rollback()

        return ClaimResult(
            claimed=False,
            reason=(
                CLAIM_REJECTED_COMPLETED
                if observed_status == STATUS_COMPLETED
                else CLAIM_REJECTED_LIVE
            ),
        )

    # ------------------------------------------------
    # 2. First delivery: insert the row.
    # ------------------------------------------------

    db.session.add(
        WhatsAppMessage(
            message_id=message_id,
            business_id=business_id,
            from_phone=from_phone,
            status=STATUS_PROCESSING,
            attempts=1,
            owner_token=token,
            lease_expires_at=_expiry(),
            updated_at=now,
        )
    )

    try:

        db.session.commit()

    except IntegrityError:

        # Another process inserted the same wamid first. It now owns
        # the lease, so this delivery must not dispatch.
        db.session.rollback()

        return ClaimResult(
            claimed=False,
            reason=CLAIM_REJECTED_CONTENDED,
        )

    return ClaimResult(
        claimed=True,
        reason=CLAIM_NEW,
        owner_token=token,
    )


def _conditional_terminal_update(message_id, owner_token, values):
    """
    Shared shape for every terminal write.

    Ownership is part of the WHERE clause, so a worker that lost the
    lease can never write over the new owner's turn. Requiring
    status='processing' also makes terminal states final: a repeated
    completion is a no-op rather than a rewrite.
    """

    result = db.session.execute(
        sa_update(WhatsAppMessage)
        .where(
            WhatsAppMessage.message_id == message_id,
        )
        .where(
            WhatsAppMessage.status == STATUS_PROCESSING,
        )
        .where(
            WhatsAppMessage.owner_token == owner_token,
        )
        .values(**values)
        .execution_options(
            synchronize_session=False,
        )
    )

    return result.rowcount == 1


def heartbeat_lease(message_id, owner_token):
    """
    Refresh the durable lease.

    Returns False when the caller no longer owns the message, which is
    the signal to stop heartbeating and to stop trusting the turn.
    """

    if not message_id or not owner_token:

        return False

    try:

        refreshed = _conditional_terminal_update(
            message_id,
            owner_token,
            {
                "lease_expires_at": _expiry(),
                "updated_at": utcnow(),
            },
        )

        db.session.commit()

    except Exception:

        db.session.rollback()

        logger.exception(
            "Failed to refresh WhatsApp message lease: %s",
            message_id,
        )

        # A failed heartbeat is not proof the lease was lost, but it
        # must not be treated as proof it was kept either. Report
        # lost so the caller surfaces it.
        return False

    return refreshed


def complete_message(message_id, owner_token):
    """
    Mark the message completed, but only for the current owner.
    """

    if not message_id or not owner_token:

        return False

    try:

        completed = _conditional_terminal_update(
            message_id,
            owner_token,
            {
                "status": STATUS_COMPLETED,
                "completed_at": utcnow(),
                "updated_at": utcnow(),
                "error": None,
                "owner_token": None,
                "lease_expires_at": None,
            },
        )

        db.session.commit()

    except Exception:

        db.session.rollback()

        logger.exception(
            "Failed to mark WhatsApp message %s as completed",
            message_id,
        )

        return False

    if not completed:

        logger.warning(
            "Ignoring completion for %s: worker no longer owns it.",
            message_id,
        )

    return completed


def fail_message(message_id, owner_token, error=None):
    """
    Mark the message failed so a redelivery can retry it, but only for
    the current owner.
    """

    if not message_id or not owner_token:

        return False

    try:

        failed = _conditional_terminal_update(
            message_id,
            owner_token,
            {
                "status": STATUS_FAILED,
                "updated_at": utcnow(),
                "error": str(error)[:4000] if error else None,
                "owner_token": None,
                "lease_expires_at": None,
            },
        )

        db.session.commit()

    except Exception:

        db.session.rollback()

        logger.exception(
            "Failed to mark WhatsApp message %s as failed",
            message_id,
        )

        return False

    if not failed:

        logger.warning(
            "Ignoring failure for %s: worker no longer owns it.",
            message_id,
        )

    return failed


def release_claim(message_id, owner_token):
    """
    Hand a claim back without running the turn.

    Used when a claim succeeded but this process decided not to
    dispatch after all. Clearing the lease makes the row immediately
    reclaimable, so the refusal cannot block a genuine retry for the
    rest of the lease window. Ownership is still checked, so a caller
    that has already lost the claim cannot clear the new owner's lease.
    """

    if not message_id or not owner_token:

        return False

    try:

        released = db.session.execute(
            sa_update(WhatsAppMessage)
            .where(
                WhatsAppMessage.message_id == message_id,
            )
            .where(
                WhatsAppMessage.status == STATUS_PROCESSING,
            )
            .where(
                WhatsAppMessage.owner_token == owner_token,
            )
            .values(
                owner_token=None,
                lease_expires_at=None,
                updated_at=utcnow(),
            )
            .execution_options(
                synchronize_session=False,
            )
        ).rowcount

        db.session.commit()

    except Exception:

        db.session.rollback()

        logger.exception(
            "Failed to release WhatsApp message claim: %s",
            message_id,
        )

        return False

    return released == 1


# ============================================================
# HEARTBEAT
# ============================================================
#
# One lease is held by a chain of nested helpers: the image worker
# downloads and analyses, then calls the text worker, which calls the
# agent. The lease must cover the whole chain, but there must never be
# two heartbeat threads for one turn.
#
# A registry keyed by (message_id, owner_token) with a reference count
# gives exactly that: the outermost worker starts the thread, nested
# workers join the existing one, and the thread is joined and removed
# when the last holder releases it. Nothing is left running after a
# turn reaches a terminal state.


def default_app_context_factory():
    """
    Push a Flask application context for a background thread.

    Imported here rather than at module load, because the worker
    module imports this one, and a heartbeat thread does not inherit
    the worker's context.
    """

    from app import app as flask_app

    return flask_app.app_context()


class _Heartbeat:
    def __init__(
        self,
        message_id,
        owner_token,
        interval_seconds,
        app_context_factory=None,
    ):

        self.message_id = message_id
        self.owner_token = owner_token
        self.interval_seconds = interval_seconds
        self.app_context_factory = (
            app_context_factory or default_app_context_factory
        )

        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._refcount = 0
        self._ownership_lost = False
        self._thread = None

    # ------------------------------------------------

    @property
    def ownership_lost(self):
        with self._lock:
            return self._ownership_lost

    @property
    def alive(self):
        thread = self._thread
        return thread is not None and thread.is_alive()

    # ------------------------------------------------

    def acquire(self):
        with self._lock:
            self._refcount += 1

            if self._thread is not None:
                return False

            self._thread = threading.Thread(
                target=self._run,
                name=(
                    f"wa-lease-{self.message_id[:16]}"
                ),
                daemon=True,
            )

            self._thread.start()

            return True

    def release(self):
        with self._lock:
            self._refcount -= 1

            if self._refcount > 0:
                return False

            self._stop_event.set()

        thread = self._thread

        if thread is not None:
            # Bounded so a wedged database cannot hang the worker.
            thread.join(timeout=max(5, self.interval_seconds))

        with self._lock:
            self._refcount = 0
            self._thread = None

        _forget(self.message_id, self.owner_token)

        return True

    # ------------------------------------------------

    def _run(self):

        while not self._stop_event.wait(self.interval_seconds):

            try:

                with self.app_context_factory():

                    refreshed = heartbeat_lease(
                        self.message_id,
                        self.owner_token,
                    )

            except Exception:

                logger.exception(
                    "WhatsApp lease heartbeat raised for %s",
                    self.message_id,
                )

                continue

            if not refreshed:

                with self._lock:
                    self._ownership_lost = True

                logger.warning(
                    "WhatsApp lease lost for %s "
                    "(owner=%s); another worker owns this turn.",
                    self.message_id,
                    self.owner_token,
                )

                # Nothing to keep refreshing.
                return


_ACTIVE_LEASES = {}
_ACTIVE_LEASES_LOCK = threading.Lock()


def _forget(message_id, owner_token):
    key = (message_id, owner_token)

    with _ACTIVE_LEASES_LOCK:
        _ACTIVE_LEASES.pop(key, None)


def hold_message_lease(
    message_id,
    owner_token,
    interval_seconds=HEARTBEAT_INTERVAL_SECONDS,
    app_context_factory=None,
):
    """
    Context manager that holds the durable lease for the duration of a
    block.

    Nesting is safe: an inner `with` on the same (message_id,
    owner_token) joins the running heartbeat instead of starting a
    second one, and the thread is stopped only when the outermost
    holder leaves.
    """

    return _LeaseHolder(
        message_id,
        owner_token,
        interval_seconds,
        app_context_factory,
    )


class _LeaseHolder:
    def __init__(
        self,
        message_id,
        owner_token,
        interval_seconds,
        app_context_factory=None,
    ):

        self.message_id = message_id
        self.owner_token = owner_token
        self.interval_seconds = interval_seconds
        self.app_context_factory = app_context_factory
        self._heartbeat = None

    def __enter__(self):

        if not self.message_id or not self.owner_token:

            return None

        key = (self.message_id, self.owner_token)

        with _ACTIVE_LEASES_LOCK:

            heartbeat = _ACTIVE_LEASES.get(key)

            if heartbeat is None:

                heartbeat = _Heartbeat(
                    self.message_id,
                    self.owner_token,
                    self.interval_seconds,
                    self.app_context_factory,
                )

                _ACTIVE_LEASES[key] = heartbeat

        self._heartbeat = heartbeat

        heartbeat.acquire()

        return heartbeat

    def __exit__(self, exc_type, exc_value, traceback):

        if self._heartbeat is not None:
            self._heartbeat.release()

        return False


def acquire_message_lease(
    message_id,
    owner_token,
    interval_seconds=HEARTBEAT_INTERVAL_SECONDS,
    app_context_factory=None,
):
    """
    Start (or join) the heartbeat for a turn.

    Exposed as a plain acquire/release pair so a worker can hold the
    lease across its existing try/finally without re-indenting its
    body. Reference counted, so the nested text worker joins the lease
    the image or audio worker already holds instead of starting a
    second heartbeat.
    """

    holder = _LeaseHolder(
        message_id,
        owner_token,
        interval_seconds,
        app_context_factory,
    )

    return holder.__enter__()


def release_message_lease(message_id, owner_token):
    """
    Give back a lease taken by acquire_message_lease().

    The heartbeat thread is stopped only when the last holder of this
    (message_id, owner_token) releases, so a turn handed from one
    nested worker to another is never left unrefreshed.
    """

    if not message_id or not owner_token:

        return False

    with _ACTIVE_LEASES_LOCK:
        heartbeat = _ACTIVE_LEASES.get((message_id, owner_token))

    if heartbeat is None:

        return False

    return heartbeat.release()


def active_lease_count():
    """
    Number of running heartbeats. Used by the test suite to prove no
    thread or task is leaked.
    """

    with _ACTIVE_LEASES_LOCK:
        return len(_ACTIVE_LEASES)


def lease_ownership_lost(message_id, owner_token):
    with _ACTIVE_LEASES_LOCK:
        heartbeat = _ACTIVE_LEASES.get((message_id, owner_token))

    if heartbeat is None:
        return False

    return heartbeat.ownership_lost

