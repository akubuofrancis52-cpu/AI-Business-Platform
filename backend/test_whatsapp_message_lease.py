"""
D-04 — database backed message lease.

What these tests are for
------------------------
`OPENCODE_REPORTS/TURN_LEVEL_IDEMPOTENCY_VERIFICATION.md` confirmed a
cross-process race: WHATSAPP_IN_FLIGHT is a per-process `set()`, and
the only cross-process signal was a 10 minute old `updated_at`, which
nothing refreshed. So a second process could reclaim a message that a
first process was still actively running.

These tests pin down the replacement: the `whatsapp_messages` row is
the lease, a compare-and-set on that row is the only authority, and
every write after the claim is conditional on `owner_token`.

Strategy, and its limits
------------------------
The cross-worker cases need two genuinely separate database
connections, otherwise they prove nothing about concurrency.

The default test database is SQLite in-memory, which SQLAlchemy gives
each thread its own private copy of. That cannot represent two
workers, and the task explicitly forbids faking it with one in-memory
connection. The `lease_app` fixture therefore uses a temporary
FILE backed SQLite database, which is one real database with one real
connection per thread, and every competing worker is a real OS thread.

Limitation, stated plainly: the database is SQLite, not the
production PostgreSQL, because no PostgreSQL server exists in this
environment. The migration refuses to run against anything but
PostgreSQL, so the PostgreSQL path is unverified here. What the SQL
below has in common with PostgreSQL is the part that matters: a single
conditional UPDATE whose WHERE clause decides ownership. That is
atomic on both engines, and no SQLite-only construct is used.
"""

import os
import tempfile
import threading
import time
from datetime import timedelta

import pytest
from flask import Flask

from database.db import db

import services.whatsapp_lease as lease_module
from models.whatsapp_message import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_PROCESSING,
    WhatsAppMessage,
)


# ============================================================
# FIXTURES
# ============================================================

#: The WhatsApp number this module's tenant answers on. The inbound
#: payloads name it, and the tenant is mapped to it, so the two always
#: agree. They used to be `"1"` and unset respectively.
LEASE_PHONE_NUMBER_ID = "1"

@pytest.fixture
def lease_app():
    """
    A real database that can host competing worker connections.

    PostgreSQL already provides that, so the main application database
    is used as-is. SQLite in-memory cannot, so a temporary file backed
    database is used instead, which gives one real database with one
    real connection per thread.
    """

    database_url = os.environ.get("DATABASE_URL", "")

    if not database_url.startswith("sqlite"):

        from app import app

        with app.app_context():
            db.create_all()

        yield app

        return

    directory = tempfile.mkdtemp(
        prefix="botify-d04-lease-"
    )
    path = os.path.join(directory, "lease.db")

    racing = Flask("d04_lease")

    racing.config["SQLALCHEMY_DATABASE_URI"] = (
        f"sqlite:///{path}"
    )
    racing.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

    db.init_app(racing)

    with racing.app_context():
        db.create_all()

    yield racing

    with racing.app_context():
        db.session.remove()
        db.engine.dispose()


@pytest.fixture
def claim(lease_app):
    """
    Claim helper bound to the current app context.
    """

    def _claim(message_id, **kwargs):
        kwargs.setdefault("business_id", 1)

        return lease_module.claim_whatsapp_message(
            message_id,
            **kwargs,
        )

    return _claim


@pytest.fixture
def row(lease_app):
    """
    Read the durable row back as a plain dict, through a fresh
    session, so no identity-map copy can hide a write.
    """

    def _row(message_id):
        db.session.remove()

        record = WhatsAppMessage.query.filter_by(
            message_id=message_id
        ).first()

        if record is None:
            return None

        lease_expires_at = record.lease_expires_at

        if (
            lease_expires_at is not None
            and lease_expires_at.tzinfo is None
        ):
            lease_expires_at = lease_expires_at.replace(
                tzinfo=__import__("datetime").timezone.utc
            )

        return {
            "status": record.status,
            "attempts": record.attempts,
            "owner_token": record.owner_token,
            "lease_expires_at": lease_expires_at,
            "error": record.error,
            "completed_at": record.completed_at,
        }

    return _row


def age_claim_timestamp(message_id, seconds=1800):
    """
    Age only `updated_at`, leaving the lease alone.

    This is what the old build's clock saw, and the reason the old
    build was wrong: it had no signal other than "when was this row
    last written", so a worker that was demonstrably alive and
    heartbeating still looked abandoned once 10 minutes passed.
    """

    from sqlalchemy import update as sa_update

    aged = lease_module.utcnow() - timedelta(seconds=seconds)

    db.session.execute(
        sa_update(WhatsAppMessage)
        .where(
            WhatsAppMessage.message_id == message_id,
        )
        .values(
            updated_at=aged,
        )
        .execution_options(
            synchronize_session=False,
        )
    )

    db.session.commit()


def expire_lease(message_id, seconds=1800):
    """
    Model a worker that stopped heartbeating.

    The row is aged directly rather than by sleeping, which is what a
    stalled worker looks like from the database's point of view.
    """

    from sqlalchemy import update as sa_update

    aged = lease_module.utcnow() - timedelta(seconds=seconds)

    db.session.execute(
        sa_update(WhatsAppMessage)
        .where(
            WhatsAppMessage.message_id == message_id,
        )
        .values(
            lease_expires_at=aged,
            updated_at=aged,
        )
        .execution_options(
            synchronize_session=False,
        )
    )

    db.session.commit()


# ============================================================
# 1 + 2. A LIVE WORKER CANNOT BE RECLAIMED
# ============================================================

def test_same_process_active_worker_cannot_be_reclaimed(
    lease_app,
    claim,
    row,
):
    """
    A second delivery on the same connection is refused while the
    lease is live, and it does not even cost an attempt.
    """

    with lease_app.app_context():

        first = claim("wamid-live-same")

        assert first.claimed is True
        assert first.reason == lease_module.CLAIM_NEW

        second = claim("wamid-live-same")

        assert second.claimed is False
        assert second.reason == lease_module.CLAIM_REJECTED_LIVE

        state = row("wamid-live-same")

        assert state["status"] == STATUS_PROCESSING
        assert state["attempts"] == 1
        assert state["owner_token"] == first.owner_token


def test_second_process_cannot_reclaim_a_live_heartbeat(
    lease_app,
    claim,
    row,
):
    """
    The reported race, closed.

    Process A claims the wamid and keeps its lease fresh. Process B is
    a real second thread with its own connection. B must not dispatch.
    """

    with lease_app.app_context():

        owner_a = claim("wamid-race").owner_token

    barrier = threading.Barrier(2)
    outcome = {}

    def process_b():
        with lease_app.app_context():
            barrier.wait(timeout=30)

            # A live lease that keeps being refreshed, exactly as a
            # worker mid-turn would.
            outcome["refreshed"] = (
                lease_module.heartbeat_lease(
                    "wamid-race",
                    owner_a,
                )
            )

            outcome["claim"] = claim("wamid-race")

    thread = threading.Thread(target=process_b)
    thread.start()
    barrier.wait(timeout=30)
    thread.join(timeout=60)

    assert outcome["refreshed"] is True
    assert outcome["claim"].claimed is False
    assert (
        outcome["claim"].reason
        == lease_module.CLAIM_REJECTED_LIVE
    )

    with lease_app.app_context():
        state = row("wamid-race")

        # The owner did not change and no extra attempt was spent.
        assert state["owner_token"] == owner_a
        assert state["attempts"] == 1


def test_two_processes_racing_the_same_live_lease_yield_one_dispatch(
    lease_app,
    claim,
):
    """
    Competing claims against a live lease: at most one winner, ever.
    """

    with lease_app.app_context():
        claim("wamid-two-racers")

    barrier = threading.Barrier(2)
    results = {}
    names = ["a", "b"]

    def process(name):
        with lease_app.app_context():
            barrier.wait(timeout=30)
            results[name] = claim("wamid-two-racers")

    threads = [
        threading.Thread(target=process, args=(name,))
        for name in names
    ]

    for thread in threads:
        thread.start()

    for thread in threads:
        thread.join(timeout=60)

    winners = [
        name
        for name, result in results.items()
        if result.claimed
    ]

    assert winners == []


# ============================================================
# 3 + 12. AN EXPIRED LEASE IS RECLAIMABLE
# ============================================================

def test_expired_lease_can_be_reclaimed(
    lease_app,
    claim,
    row,
):
    with lease_app.app_context():

        first = claim("wamid-expired").owner_token

        expire_lease("wamid-expired")

        second = claim("wamid-expired")

        assert second.claimed is True
        assert (
            second.reason
            == lease_module.CLAIM_RECLAIMED_EXPIRED
        )
        assert second.owner_token != first

        state = row("wamid-expired")

        assert state["status"] == STATUS_PROCESSING
        assert state["owner_token"] == second.owner_token


def test_abandoned_worker_recovers_and_the_new_owner_completes(
    lease_app,
    claim,
    row,
):
    """
    A genuinely abandoned turn must still be recoverable end to end:
    A dies silently, B reclaims, B completes, and A's late writes are
    refused.
    """

    with lease_app.app_context():

        owner_a = claim("wamid-abandoned").owner_token

        # A stalls. No heartbeat, no terminal write.

        expire_lease("wamid-abandoned")

        reclaimed = claim("wamid-abandoned")
        owner_b = reclaimed.owner_token

        assert owner_b != owner_a

        assert lease_module.complete_message(
            "wamid-abandoned",
            owner_b,
        ) is True

        state = row("wamid-abandoned")

        assert state["status"] == STATUS_COMPLETED
        assert state["owner_token"] is None
        assert state["lease_expires_at"] is None
        assert state["completed_at"] is not None


def test_legacy_processing_row_without_a_lease_is_reclaimable(
    lease_app,
    claim,
    row,
):
    """
    A row written by the previous build has no lease at all. It must
    not stay locked forever.
    """

    with lease_app.app_context():

        db.session.add(
            WhatsAppMessage(
                message_id="wamid-legacy",
                business_id=1,
                status=STATUS_PROCESSING,
                attempts=1,
            )
        )
        db.session.commit()

        result = claim("wamid-legacy")

        assert result.claimed is True
        assert (
            result.reason
            == lease_module.CLAIM_RECLAIMED_EXPIRED
        )

        assert row("wamid-legacy")["attempts"] == 2


# ============================================================
# 4. AN OLD OWNER CANNOT HEARTBEAT
# ============================================================

def test_old_owner_cannot_heartbeat_after_being_reclaimed(
    lease_app,
    claim,
    row,
):
    with lease_app.app_context():

        owner_a = claim("wamid-stale-heartbeat").owner_token

        expire_lease("wamid-stale-heartbeat")

        owner_b = claim("wamid-stale-heartbeat").owner_token

        assert owner_a != owner_b

        before = row("wamid-stale-heartbeat")

        assert lease_module.heartbeat_lease(
            "wamid-stale-heartbeat",
            owner_a,
        ) is False

        after = row("wamid-stale-heartbeat")

        # The dead owner's write changed nothing at all, including
        # the lease it tried to push forward.
        assert after["owner_token"] == owner_b
        assert (
            after["lease_expires_at"]
            == before["lease_expires_at"]
        )

        # The live owner still can.
        assert lease_module.heartbeat_lease(
            "wamid-stale-heartbeat",
            owner_b,
        ) is True


def test_completed_row_rejects_a_heartbeat(
    lease_app,
    claim,
):
    with lease_app.app_context():

        token = claim("wamid-hb-done").owner_token

        assert lease_module.complete_message(
            "wamid-hb-done",
            token,
        ) is True

        # A terminal state needs no lease, and the heartbeat thread
        # stops rather than resurrecting the row.
        assert lease_module.heartbeat_lease(
            "wamid-hb-done",
            token,
        ) is False


# ============================================================
# 5. AN OLD OWNER CANNOT WRITE TERMINAL STATE
# ============================================================

def test_old_owner_cannot_fail_a_new_owners_turn(
    lease_app,
    claim,
    row,
):
    """
    A claims, stalls, B reclaims, B is mid-turn, A wakes up and fails.
    B's turn must survive untouched.
    """

    with lease_app.app_context():

        owner_a = claim("wamid-late-fail").owner_token

        expire_lease("wamid-late-fail")

        owner_b = claim("wamid-late-fail").owner_token

        assert lease_module.fail_message(
            "wamid-late-fail",
            owner_a,
            "A woke up and gave up",
        ) is False

        state = row("wamid-late-fail")

        assert state["status"] == STATUS_PROCESSING
        assert state["owner_token"] == owner_b
        assert state["error"] is None
        assert state["attempts"] == 2

        # B can still finish its own turn.
        assert lease_module.complete_message(
            "wamid-late-fail",
            owner_b,
        ) is True

        assert row("wamid-late-fail")["status"] == STATUS_COMPLETED


def test_old_owner_cannot_complete_a_new_owners_turn(
    lease_app,
    claim,
    row,
):
    with lease_app.app_context():

        owner_a = claim("wamid-late-complete").owner_token

        expire_lease("wamid-late-complete")

        owner_b = claim("wamid-late-complete").owner_token

        assert lease_module.complete_message(
            "wamid-late-complete",
            owner_a,
        ) is False

        state = row("wamid-late-complete")

        assert state["status"] == STATUS_PROCESSING
        assert state["owner_token"] == owner_b
        assert state["completed_at"] is None


def test_failed_owner_cannot_overwrite_a_completed_turn(
    lease_app,
    claim,
    row,
):
    with lease_app.app_context():

        owner_a = claim("wamid-late-both").owner_token

        expire_lease("wamid-late-both")

        owner_b = claim("wamid-late-both").owner_token

        assert lease_module.complete_message(
            "wamid-late-both",
            owner_b,
        ) is True

        assert lease_module.fail_message(
            "wamid-late-both",
            owner_a,
            "stale owner",
        ) is False

        state = row("wamid-late-both")

        assert state["status"] == STATUS_COMPLETED
        assert state["error"] is None


def test_release_claim_cannot_clear_a_new_owners_lease(
    lease_app,
    claim,
    row,
):
    with lease_app.app_context():

        owner_a = claim("wamid-release").owner_token

        expire_lease("wamid-release")

        owner_b = claim("wamid-release").owner_token

        assert lease_module.release_claim(
            "wamid-release",
            owner_a,
        ) is False

        assert row("wamid-release")["owner_token"] == owner_b

        # The current owner can release its own claim, which makes the
        # row immediately reclaimable again.
        assert lease_module.release_claim(
            "wamid-release",
            owner_b,
        ) is True

        state = row("wamid-release")

        assert state["owner_token"] is None
        assert state["lease_expires_at"] is None

        assert claim("wamid-release").claimed is True


# ============================================================
# 6. ATTEMPTS INCREMENT ONCE PER DELIVERY
# ============================================================

def test_attempts_increment_once_per_delivery(
    lease_app,
    claim,
    row,
):
    """
    The confirmed 1 -> 3 defect. A stale reclaim used to commit an
    increment and then fall through into the failed-retry block for a
    second one.
    """

    with lease_app.app_context():

        assert claim("wamid-attempts").reason == (
            lease_module.CLAIM_NEW
        )

        assert row("wamid-attempts")["attempts"] == 1

        for expected in (2, 3, 4):

            expire_lease("wamid-attempts")

            result = claim("wamid-attempts")

            assert result.claimed is True

            assert row("wamid-attempts")["attempts"] == expected


def test_refused_deliveries_never_cost_an_attempt(
    lease_app,
    claim,
    row,
):
    with lease_app.app_context():

        claim("wamid-no-attempt")

        for _ in range(5):

            assert claim("wamid-no-attempt").claimed is False

        assert row("wamid-no-attempt")["attempts"] == 1


def test_racing_reclaims_of_one_expired_row_cost_one_attempt(
    lease_app,
    claim,
    row,
):
    """
    Four threads race the same expired row. Exactly one may win, and
    exactly one attempt may be spent.
    """

    with lease_app.app_context():
        claim("wamid-attempt-race")

        expire_lease("wamid-attempt-race")

    barrier = threading.Barrier(4)
    results = {}

    def process(name):
        with lease_app.app_context():
            barrier.wait(timeout=30)
            results[name] = claim("wamid-attempt-race")

    threads = [
        threading.Thread(target=process, args=(f"w{index}",))
        for index in range(4)
    ]

    for thread in threads:
        thread.start()

    for thread in threads:
        thread.join(timeout=60)

    winners = [
        name
        for name, result in results.items()
        if result.claimed
    ]

    assert len(winners) == 1

    with lease_app.app_context():
        assert row("wamid-attempt-race")["attempts"] == 2


# ============================================================
# 7 + 8. TERMINAL STATES
# ============================================================

def test_completed_message_remains_a_no_op_on_redelivery(
    lease_app,
    claim,
    row,
):
    with lease_app.app_context():

        token = claim("wamid-done").owner_token

        assert lease_module.complete_message(
            "wamid-done",
            token,
        ) is True

        before = row("wamid-done")

        for _ in range(3):

            result = claim("wamid-done")

            assert result.claimed is False
            assert (
                result.reason
                == lease_module.CLAIM_REJECTED_COMPLETED
            )

        after = row("wamid-done")

        assert after["status"] == STATUS_COMPLETED
        assert after["attempts"] == before["attempts"] == 1
        assert after["owner_token"] is None
        assert (
            after["completed_at"] == before["completed_at"]
        )


def test_completed_message_survives_a_lease_expiry(
    lease_app,
    claim,
    row,
):
    """
    Ageing a completed row must not reopen it. The completed
    short-circuit is checked before the lease rule.
    """

    with lease_app.app_context():

        token = claim("wamid-done-aged").owner_token

        lease_module.complete_message(
            "wamid-done-aged",
            token,
        )

        expire_lease("wamid-done-aged", seconds=100000)

        result = claim("wamid-done-aged")

        assert result.claimed is False
        assert row("wamid-done-aged")["status"] == STATUS_COMPLETED


def test_failed_message_remains_retryable(
    lease_app,
    claim,
    row,
):
    with lease_app.app_context():

        token = claim("wamid-retry").owner_token

        assert lease_module.fail_message(
            "wamid-retry",
            token,
            "provider exploded",
        ) is True

        state = row("wamid-retry")

        assert state["status"] == STATUS_FAILED
        assert "provider exploded" in state["error"]
        assert state["owner_token"] is None
        assert state["lease_expires_at"] is None

        retry = claim("wamid-retry")

        assert retry.claimed is True
        assert (
            retry.reason
            == lease_module.CLAIM_RECLAIMED_FAILED
        )

        after = row("wamid-retry")

        assert after["status"] == STATUS_PROCESSING
        assert after["attempts"] == 2
        assert after["error"] is None


# ============================================================
# 9. THE HEARTBEAT STOPS AND DOES NOT LEAK
# ============================================================

def test_heartbeat_refreshes_then_stops_without_leaking(
    lease_app,
    claim,
    row,
):
    with lease_app.app_context():

        assert lease_module.active_lease_count() == 0

        token = claim("wamid-beat").owner_token

        before = row("wamid-beat")["lease_expires_at"]

        # A short interval so the test does not wait 60 seconds.
        heartbeat = lease_module.acquire_message_lease(
            "wamid-beat",
            token,
            interval_seconds=0.05,
            app_context_factory=lease_app.app_context,
        )

        try:

            assert heartbeat is not None
            assert lease_module.active_lease_count() == 1

            deadline = time.monotonic() + 10

            while time.monotonic() < deadline:
                if row("wamid-beat")["lease_expires_at"] > before:
                    break
                time.sleep(0.05)

            refreshed = row("wamid-beat")["lease_expires_at"]

            assert refreshed > before, (
                "the heartbeat must move the durable lease forward"
            )

            assert heartbeat.ownership_lost is False

        finally:

            lease_module.release_message_lease(
                "wamid-beat",
                token,
            )

        # Stopped cleanly: no registry entry, no live thread.
        assert lease_module.active_lease_count() == 0
        assert heartbeat.alive is False

        frozen = row("wamid-beat")["lease_expires_at"]

        time.sleep(0.2)

        assert (
            row("wamid-beat")["lease_expires_at"] == frozen
        ), "no heartbeat may run after release"


def test_heartbeat_thread_exits_when_ownership_is_lost(
    lease_app,
    claim,
):
    """
    A worker whose lease was taken away must not keep hammering the
    row. The thread notices and exits.
    """

    with lease_app.app_context():

        token = claim("wamid-beat-lost").owner_token

        heartbeat = lease_module.acquire_message_lease(
            "wamid-beat-lost",
            token,
            interval_seconds=0.05,
            app_context_factory=lease_app.app_context,
        )

        try:

            expire_lease("wamid-beat-lost")
            claim("wamid-beat-lost")

            deadline = time.monotonic() + 10

            while time.monotonic() < deadline:
                if heartbeat.ownership_lost:
                    break
                time.sleep(0.05)

            assert heartbeat.ownership_lost is True

            deadline = time.monotonic() + 10

            while time.monotonic() < deadline:
                if not heartbeat.alive:
                    break
                time.sleep(0.05)

            assert heartbeat.alive is False, (
                "the heartbeat thread must exit once it has lost "
                "the lease"
            )

        finally:

            lease_module.release_message_lease(
                "wamid-beat-lost",
                token,
            )

        assert lease_module.active_lease_count() == 0


def test_nested_holders_share_one_heartbeat(
    lease_app,
    claim,
):
    """
    The image and audio workers hand off to the text worker. Only one
    heartbeat thread may exist for that turn, and it must outlive the
    inner holder.
    """

    with lease_app.app_context():

        token = claim("wamid-nested").owner_token

        outer = lease_module.acquire_message_lease(
            "wamid-nested",
            token,
            interval_seconds=0.05,
            app_context_factory=lease_app.app_context,
        )

        inner = lease_module.acquire_message_lease(
            "wamid-nested",
            token,
            interval_seconds=0.05,
            app_context_factory=lease_app.app_context,
        )

        assert outer is inner
        assert lease_module.active_lease_count() == 1

        # The inner holder leaving must not stop the outer's thread.
        lease_module.release_message_lease(
            "wamid-nested",
            token,
        )

        assert outer.alive is True
        assert lease_module.active_lease_count() == 1

        lease_module.release_message_lease(
            "wamid-nested",
            token,
        )

        assert lease_module.active_lease_count() == 0
        assert outer.alive is False


def test_lease_helpers_are_inert_without_an_owner(
    lease_app,
):
    """
    Callers that never had a token (non-webhook tests, direct calls)
    must not crash or accidentally claim anything.
    """

    with lease_app.app_context():

        assert lease_module.claim_whatsapp_message("").claimed is False
        assert lease_module.claim_whatsapp_message(None).claimed is False

        assert lease_module.acquire_message_lease(
            "wamid-no-token",
            None,
        ) is None

        assert lease_module.release_message_lease(
            "wamid-no-token",
            None,
        ) is False

        assert lease_module.heartbeat_lease(
            "wamid-no-token",
            None,
        ) is False

        assert lease_module.complete_message(
            "wamid-no-token",
            None,
        ) is False

        assert lease_module.fail_message(
            "wamid-no-token",
            None,
        ) is False

        assert lease_module.active_lease_count() == 0


def test_lease_duration_and_heartbeat_interval_are_documented_values():
    """
    Guard the operational contract: the window stays at the
    pre-existing 10 minutes, and the heartbeat leaves a wide margin.
    """

    assert lease_module.LEASE_DURATION_SECONDS == 600

    assert (
        lease_module.HEARTBEAT_INTERVAL_SECONDS == 60
    )

    # At least nine consecutive missed heartbeats must be survivable.
    assert (
        lease_module.LEASE_DURATION_SECONDS
        // lease_module.HEARTBEAT_INTERVAL_SECONDS
    ) >= 9


def test_lease_deadline_is_written_in_the_future(
    lease_app,
    claim,
    row,
):
    with lease_app.app_context():

        claim("wamid-deadline")

        expires_at = row("wamid-deadline")["lease_expires_at"]

        assert expires_at is not None

        remaining = (
            expires_at - lease_module.utcnow()
        ).total_seconds()

        # A brand new claim must be a full window away from expiry,
        # not already stale.
        assert (
            lease_module.LEASE_DURATION_SECONDS - 60
            < remaining
            <= lease_module.LEASE_DURATION_SECONDS + 60
        )


def test_is_lease_expired_agrees_with_the_claim_rule(
    lease_app,
    claim,
    row,
):
    """
    The Python helper is only used for logging and tests; it must not
    disagree with the SQL that actually decides.
    """

    with lease_app.app_context():

        claim("wamid-agree")

        record = WhatsAppMessage.query.filter_by(
            message_id="wamid-agree"
        ).first()

        assert record.is_lease_expired() is False

        expire_lease("wamid-agree")

        db.session.remove()

        record = WhatsAppMessage.query.filter_by(
            message_id="wamid-agree"
        ).first()

        assert record.is_lease_expired() is True


# ============================================================
# THE REPORTED RACE, THROUGH THE REAL WEBHOOK
# ============================================================

class _RecordingExecutor:
    """
    Stands in for WHATSAPP_EXECUTOR.

    The point of these tests is which turns get dispatched, not what
    they do, so nothing is actually run. The previous build's race was
    visible at exactly this boundary.
    """

    def __init__(self):
        self.submitted = []
        self._lock = threading.Lock()

    def submit(self, fn, *args, **kwargs):
        with self._lock:
            self.submitted.append((fn.__name__, args, kwargs))

        class _Done:
            def result(self, *a, **kw):
                return None

        return _Done()

    def turn_names(self, message_id):
        with self._lock:
            return [
                name
                for name, args, kwargs in self.submitted
                if message_id in args
            ]


@pytest.fixture
def webhook_env(lease_app, monkeypatch):
    """
    A webhook environment that resolves a business, skips Meta
    signature verification and records dispatch instead of running it.
    """

    from models.business import Business
    from models.user import User
    import app as app_module

    with lease_app.app_context():

        user = User.query.filter_by(
            username="d04_lease_user",
        ).first()

        if user is None:

            user = User(
                username="d04_lease_user",
                email="d04-lease@example.com",
            )
            user.set_password("test-password")
            db.session.add(user)
            db.session.flush()

        business = Business.query.filter_by(
            name="D04 Lease Restaurant",
        ).first()

        if business is None:

            business = Business(
                name="D04 Lease Restaurant",
                business_type="Restaurant",
                owner_id=user.id,
                whatsapp_phone_number_id=LEASE_PHONE_NUMBER_ID,
            )
            db.session.add(business)
            db.session.flush()

        else:
            # A row left over from an earlier run has to carry the
            # mapping too, or the inbound event below resolves to no
            # tenant and is recorded as unroutable instead of
            # dispatched. See `_payload`.
            business.whatsapp_phone_number_id = (
                LEASE_PHONE_NUMBER_ID
            )

        business_id = business.id

        db.session.commit()

    executor = _RecordingExecutor()

    monkeypatch.setattr(
        app_module,
        "WHATSAPP_EXECUTOR",
        executor,
    )
    monkeypatch.setattr(
        app_module,
        "verify_whatsapp_webhook_signature",
        lambda: True,
    )
    monkeypatch.setattr(
        app_module,
        "send_n8n_webhook_async",
        lambda *a, **kw: None,
    )
    monkeypatch.setenv("N8N_WEBHOOK_URL", "")

    return {
        "app_module": app_module,
        "executor": executor,
        "business_id": business_id,
    }


def simulate_new_process(app_module):
    """
    Model a delivery handled by a different OS process.

    WHATSAPP_IN_FLIGHT is per-process, so a genuinely separate process
    starts with an empty set. Clearing it here is what makes these
    tests about the durable lease rather than about that local
    short circuit, which is the whole point of D-04.
    """

    with app_module.WHATSAPP_IN_FLIGHT_LOCK:
        app_module.WHATSAPP_IN_FLIGHT.clear()


def _payload(message_id, phone="+22999000001"):
    """
    A real-shaped Meta webhook body.

    `metadata.phone_number_id` has to match the mapping on this
    module's tenant, or `find_whatsapp_business` resolves nothing and
    the message is recorded as unroutable and never dispatched — which
    is a different code path entirely, and made these tests fail
    depending on what state an earlier module had left behind:

        [WA ROUTING] Unroutable WhatsApp message wamid=... : no
        business is mapped to this WhatsApp number.
    """

    return {
        "entry": [{
            "changes": [{
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {
                        "phone_number_id": LEASE_PHONE_NUMBER_ID,
                    },
                    "contacts": [{
                        "profile": {
                            "name": "D04 Tester",
                        },
                        "wa_id": phone,
                    }],
                    "messages": [{
                        "id": message_id,
                        "from": phone,
                        "type": "text",
                        "text": {
                            "body": "hello",
                        },
                    }],
                },
            }],
        }],
    }


def test_webhook_does_not_redispatch_a_live_turn_to_a_second_process(
    lease_app,
    webhook_env,
    row,
):
    """
    The exact defect from the verification report, through the real
    webhook handler.

    Process A receives the wamid and its worker is still running. A
    redelivery arrives at a genuinely different process, which is how
    the old build ended up with two concurrent workers on one message.
    """

    app_module = webhook_env["app_module"]
    executor = webhook_env["executor"]

    with lease_app.test_request_context(
        json=_payload("wamid-webhook-live"),
        method="POST",
    ):
        app_module.whatsapp_webhook()

    first_dispatch = executor.turn_names("wamid-webhook-live")

    assert first_dispatch == [
        "process_whatsapp_message_async"
    ]

    # The worker is alive and heartbeating.
    with lease_app.app_context():

        state = row("wamid-webhook-live")
        owner = state["owner_token"]

        lease_module.heartbeat_lease(
            "wamid-webhook-live",
            owner,
        )

        # Well past the old 10 minute window, as would happen for a
        # slow turn. The lease is still fresh, because the worker is
        # refreshing it. The old build had no other signal, so this is
        # precisely the moment it used to steal a live turn.
        age_claim_timestamp("wamid-webhook-live", seconds=1800)

    # A second process handles the redelivery.
    barrier = threading.Barrier(1)

    def process_b():
        with lease_app.test_request_context(
            json=_payload("wamid-webhook-live"),
            method="POST",
        ):
            barrier.wait(timeout=30)
            app_module.whatsapp_webhook()

    thread = threading.Thread(target=process_b)
    thread.start()
    thread.join(timeout=60)

    assert executor.turn_names("wamid-webhook-live") == first_dispatch, (
        "a live lease must survive a cross-process redelivery"
    )

    with lease_app.app_context():
        assert row("wamid-webhook-live")["attempts"] == 1


def test_webhook_redelivers_once_the_lease_really_expires(
    lease_app,
    webhook_env,
    row,
):
    """
    The other half of the requirement: a worker that abandoned its
    turn must not block the customer forever.
    """

    app_module = webhook_env["app_module"]
    executor = webhook_env["executor"]

    with lease_app.test_request_context(
        json=_payload("wamid-webhook-expired"),
        method="POST",
    ):
        app_module.whatsapp_webhook()

    assert executor.turn_names("wamid-webhook-expired") == [
        "process_whatsapp_message_async"
    ]

    # Worker A is gone: no heartbeat, no terminal write.
    with lease_app.app_context():
        expire_lease("wamid-webhook-expired")

    simulate_new_process(app_module)

    with lease_app.test_request_context(
        json=_payload("wamid-webhook-expired"),
        method="POST",
    ):
        app_module.whatsapp_webhook()

    assert executor.turn_names("wamid-webhook-expired") == [
        "process_whatsapp_message_async",
        "process_whatsapp_message_async",
    ]

    with lease_app.app_context():
        state = row("wamid-webhook-expired")

        # One delivery, one attempt. The old code reached 3 here.
        assert state["attempts"] == 2
        assert state["status"] == STATUS_PROCESSING


def test_webhook_does_not_redispatch_a_completed_message(
    lease_app,
    webhook_env,
    row,
):
    app_module = webhook_env["app_module"]
    executor = webhook_env["executor"]

    with lease_app.test_request_context(
        json=_payload("wamid-webhook-done"),
        method="POST",
    ):
        app_module.whatsapp_webhook()

    with lease_app.app_context():

        token = row("wamid-webhook-done")["owner_token"]

        assert lease_module.complete_message(
            "wamid-webhook-done",
            token,
        ) is True

    for _ in range(3):

        with lease_app.test_request_context(
            json=_payload("wamid-webhook-done"),
            method="POST",
        ):
            app_module.whatsapp_webhook()

    assert executor.turn_names("wamid-webhook-done") == [
        "process_whatsapp_message_async"
    ]

    with lease_app.app_context():
        assert row("wamid-webhook-done")["attempts"] == 1


def test_webhook_retries_a_failed_message(
    lease_app,
    webhook_env,
    row,
):
    app_module = webhook_env["app_module"]
    executor = webhook_env["executor"]

    with lease_app.test_request_context(
        json=_payload("wamid-webhook-failed"),
        method="POST",
    ):
        app_module.whatsapp_webhook()

    with lease_app.app_context():

        token = row("wamid-webhook-failed")["owner_token"]

        assert lease_module.fail_message(
            "wamid-webhook-failed",
            token,
            "worker blew up",
        ) is True

    simulate_new_process(app_module)

    with lease_app.test_request_context(
        json=_payload("wamid-webhook-failed"),
        method="POST",
    ):
        app_module.whatsapp_webhook()

    assert executor.turn_names("wamid-webhook-failed") == [
        "process_whatsapp_message_async",
        "process_whatsapp_message_async",
    ]

    with lease_app.app_context():
        state = row("wamid-webhook-failed")

        assert state["status"] == STATUS_PROCESSING
        assert state["attempts"] == 2
        assert state["error"] is None


def test_webhook_passes_the_owner_token_to_the_worker(
    lease_app,
    webhook_env,
    row,
):
    """
    The lease is worthless unless the token reaches the worker that
    has to heartbeat and complete.
    """

    app_module = webhook_env["app_module"]
    executor = webhook_env["executor"]

    with lease_app.test_request_context(
        json=_payload("wamid-webhook-token"),
        method="POST",
    ):
        app_module.whatsapp_webhook()

    with lease_app.app_context():
        owner = row("wamid-webhook-token")["owner_token"]

    dispatched = [
        (name, args, kwargs)
        for name, args, kwargs in executor.submitted
        if "wamid-webhook-token" in args
    ]

    assert len(dispatched) == 1

    name, args, kwargs = dispatched[0]

    assert name == "process_whatsapp_message_async"
    assert owner is not None

    # Submitted as a keyword on the text path, so the worker can
    # heartbeat and complete only as the current owner.
    assert kwargs.get("owner_token") == owner

