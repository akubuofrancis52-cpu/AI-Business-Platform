"""
MULTIMODAL FOUNDATION — regression tests for two confirmed defects.

What these tests are for
------------------------
`OPENCODE_REPORTS/MULTIMODAL_VOICE_EMOTION_AUDIT.md` confirmed two
defects that would interfere with any future voice or vision work.
Both are regressions, not new features, so each test names the
confirmed finding it pins down.

Defect 1 — C29: `/api/agent/chat` always returned HTTP 500.
    The route called `run_agent(..., customer=customer)`, but
    `run_agent` (`services/ai/agent.py:8333-8341`) has no `customer`
    parameter, so the call raised `TypeError` on every invocation and
    the handler's `except` turned it into a 500. The route had no
    frontend caller, so it failed silently.

Defect 2 — C7: the image no-media-id failure write skipped the D-04
    owner token.
    Every other terminal write in the webhook passes
    `owner_token=owner_token`, which routes it through
    `services.whatsapp_lease`, whose conditional UPDATE refuses a
    writer that no longer owns the row. The image no-media-id branch
    (`app.py:6654-6657`) omitted the token, so it fell into the legacy
    read-then-unconditional-write branch and could overwrite a newer
    owner's live turn. That was the only unguarded terminal write left
    in the whole webhook.

Strategy, and its limits
------------------------
The ownership test does not rely on winning a timing race. It
fabricates the exact situation D-04 exists to prevent: the handler
believes it owns the row while the durable row is owned by somebody
else. That is deterministic, and it is the real hazard, because the
legacy write is unconditional rather than merely slow.

The audit test (`test_every_terminal_write_passes_the_owner_token`)
parses `app.py` and asserts the invariant across every call site, so
this class of defect cannot reappear in a new branch unnoticed.
"""

import ast
import inspect
import os
import tempfile

import pytest
from flask import Flask, session as flask_session

from database.db import db

import services.whatsapp_lease as lease_module
from models.whatsapp_message import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_PROCESSING,
    WhatsAppMessage,
)

from services.ai.agent import run_agent


# ============================================================
# FIXTURES
# ============================================================

@pytest.fixture
def foundation_app():
    """
    A real database for the real webhook code to write to.

    This mirrors the `lease_app` fixture in
    `test_whatsapp_message_lease.py` deliberately. The webhook code in
    `app.py` reaches the database through the shared `db` object, so
    binding a second, private database here would silently split the
    application away from the rows the assertions read, and the tests
    would pass or fail for the wrong reason.

    When `DATABASE_URL` is PostgreSQL, the real application database is
    used and these tests run against it. Otherwise the application
    falls back to its own `sqlite:///business.db`, which is the
    behaviour the D-04 suite already relies on.
    """

    database_url = os.environ.get("DATABASE_URL", "")

    if not database_url.startswith("sqlite"):

        from app import app

        with app.app_context():
            db.create_all()

        yield app

        return

    directory = tempfile.mkdtemp(
        prefix="botify-multimodal-foundation-"
    )
    path = os.path.join(directory, "foundation.db")

    racing = Flask("multimodal_foundation")

    racing.config["SQLALCHEMY_DATABASE_URI"] = (
        f"sqlite:///{path}"
    )
    racing.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

    # The D-04 lease app does not need this because no test there
    # touches `flask.session`. `/api/agent/chat` authorizes through the
    # session, so this stand-in app needs a key to have one at all.
    racing.config["SECRET_KEY"] = "multimodal-foundation-test"

    db.init_app(racing)

    with racing.app_context():
        db.create_all()

    yield racing

    with racing.app_context():
        db.session.remove()
        db.engine.dispose()


@pytest.fixture
def row(foundation_app):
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

        return {
            "status": record.status,
            "attempts": record.attempts,
            "owner_token": record.owner_token,
            "lease_expires_at": record.lease_expires_at,
            "error": record.error,
            "completed_at": record.completed_at,
        }

    return _row


@pytest.fixture
def claim(foundation_app):
    def _claim(message_id, **kwargs):
        kwargs.setdefault("business_id", 1)

        return lease_module.claim_whatsapp_message(
            message_id,
            **kwargs,
        )

    return _claim


def expire_lease(message_id, seconds=1800):
    """
    Model a worker that stopped heartbeating.

    The row is aged directly rather than by sleeping, which is what a
    stalled worker looks like from the database's point of view.
    """

    from sqlalchemy import update as sa_update

    aged = lease_module.utcnow() - __import__(
        "datetime"
    ).timedelta(seconds=seconds)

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


class _RecordingExecutor:
    """
    Stands in for WHATSAPP_EXECUTOR.

    These tests are about which terminal write happens, not about what
    the workers do, so nothing is actually run.
    """

    def __init__(self):
        self.submitted = []

    def submit(self, fn, *args, **kwargs):
        self.submitted.append((fn.__name__, args, kwargs))

        class _Done:
            def result(self, *a, **kw):
                return None

        return _Done()

    def turn_names(self, message_id):
        return [
            name
            for name, args, kwargs in self.submitted
            if message_id in args
        ]


@pytest.fixture
def webhook_env(foundation_app, monkeypatch):
    """
    A webhook environment that resolves a business, skips Meta
    signature verification, and records dispatch instead of running it.
    """

    from models.business import Business
    from models.user import User
    import app as app_module

    with foundation_app.app_context():

        user = User.query.filter_by(
            username="multimodal_foundation_user",
        ).first()

        if user is None:

            user = User(
                username="multimodal_foundation_user",
                email="multimodal-foundation@example.com",
            )
            user.set_password("test-password")
            db.session.add(user)
            db.session.flush()

        business = Business.query.filter_by(
            name="Multimodal Foundation Restaurant",
        ).first()

        if business is None:

            business = Business(
                name="Multimodal Foundation Restaurant",
                business_type="Restaurant",
                owner_id=user.id,
                whatsapp_phone_number_id=FOUNDATION_PHONE_NUMBER_ID,
            )
            db.session.add(business)
            db.session.flush()

        else:
            # A row from an earlier run must carry the mapping too, so
            # that the inbound payloads below resolve to this tenant.
            business.whatsapp_phone_number_id = (
                FOUNDATION_PHONE_NUMBER_ID
            )

        business_id = business.id
        user_id = user.id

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
        "user_id": user_id,
    }


#: The WhatsApp number this module's tenant answers on. The inbound
#: payloads name it and the tenant is mapped to it, so the two always
#: agree.
#:
#: The payload said `"1"` while the tenant carried no mapping at all,
#: so whether an inbound event resolved to this restaurant depended on
#: what an earlier module had left in the table:
#:
#:   [WA ROUTING] Unroutable WhatsApp message wamid=... : no business
#:   is mapped to this WhatsApp number.
#:
#: On a run where nothing else had claimed that number, the webhook
#: recorded the message as unroutable and never dispatched it, and the
#: assertions below failed for a reason that had nothing to do with the
#: behaviour they are about.
#: Distinct from the other modules that map a tenant, because
#: `business.whatsapp_phone_number_id` is UNIQUE: two tenants claiming
#: the same number made every later `webhook_env` setup fail with
#:
#:   psycopg.errors.UniqueViolation: duplicate key value violates
#:   unique constraint "business_whatsapp_phone_number_id_key"
#:
#: Which is the same lesson as the mapping itself: a tenant has to
#: answer on a number no other tenant in the session claims.
FOUNDATION_PHONE_NUMBER_ID = "foundation-1001"


def _image_payload(message_id, phone="+22999000002", media_id=None):
    """
    A WhatsApp image message. With `media_id=None` the image carries no
    id, which is the branch that had the unguarded terminal write.
    """

    image = {"caption": "look at this"}

    if media_id is not None:
        image["id"] = media_id

    return {
        "entry": [{
            "changes": [{
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {
                        "phone_number_id": FOUNDATION_PHONE_NUMBER_ID,
                    },
                    "contacts": [{
                        "profile": {
                            "name": "Foundation Tester",
                        },
                        "wa_id": phone,
                    }],
                    "messages": [{
                        "id": message_id,
                        "from": phone,
                        "type": "image",
                        "image": image,
                    }],
                },
            }],
        }],
    }


# ============================================================
# DEFECT 1 — /api/agent/chat ALWAYS RETURNED 500
# ============================================================

def test_run_agent_has_no_customer_parameter():
    """
    The root cause, stated as an invariant.

    `run_agent` is reached positionally from every WhatsApp path. It
    takes no `customer` object, so a caller that assumes it can pass
    one is wrong regardless of what the caller intends to do with it.
    """

    parameters = inspect.signature(run_agent).parameters

    assert "customer" not in parameters, (
        "run_agent gained a 'customer' parameter; if the agent now "
        "needs the customer object, fix the signature deliberately "
        "and update this test, do not let a caller invent it."
    )

    assert list(parameters) == [
        "business_id",
        "phone",
        "message",
        "language",
        "history",
        "image_context",
        "turn_message_id",
    ]


def test_no_call_site_passes_an_unknown_keyword_to_run_agent():
    """
    Structural guard for defect 1, covering every call site in the
    application rather than just the one that was broken.

    A keyword that is not in the target signature is a `TypeError` at
    the first request, so this is checked statically instead of
    waiting for a user to find it.
    """

    import app as app_module

    app_path = inspect.getsourcefile(app_module)

    with open(app_path, "r", encoding="utf-8") as handle:
        tree = ast.parse(handle.read())

    accepted = set(inspect.signature(run_agent).parameters)

    offenders = []

    for node in ast.walk(tree):

        if not isinstance(node, ast.Call):
            continue

        func = node.func

        name = None

        if isinstance(func, ast.Name):
            name = func.id
        elif isinstance(func, ast.Attribute):
            name = func.attr

        if name != "run_agent":
            continue

        for keyword in node.keywords:

            if keyword.arg is None:
                offenders.append(
                    (node.lineno, "**kwargs splat")
                )
                continue

            if keyword.arg not in accepted:
                offenders.append(
                    (node.lineno, keyword.arg)
                )

    assert offenders == [], (
        "these run_agent call sites pass keywords the function does "
        "not accept, which makes every request through them fail: "
        f"{offenders}"
    )


def test_agent_chat_reaches_the_agent_instead_of_returning_500(
    foundation_app,
    webhook_env,
    monkeypatch,
):
    """
    The end-to-end symptom.

    The stand-in below deliberately carries the *real* `run_agent`
    signature instead of `*args, **kwargs`, because a permissive fake
    would hide exactly the defect being tested. With the real
    signature, passing `customer=` raises `TypeError` and the route
    returns 500.
    """

    app_module = webhook_env["app_module"]

    calls = []

    def strict_run_agent(
        business_id,
        phone,
        message,
        language="English",
        history=None,
        image_context=None,
        turn_message_id=None,
    ):
        calls.append({
            "business_id": business_id,
            "phone": phone,
            "message": message,
            "language": language,
        })

        return {
            "type": "response",
            "message": "Here is the menu.",
        }

    monkeypatch.setattr(
        app_module,
        "run_agent",
        strict_run_agent,
    )

    # The view is called directly rather than through the test client,
    # which is how the D-04 suite drives the webhook, and it keeps the
    # session handling identical between the two suites.
    with foundation_app.test_request_context(
        json={
            "business_id": webhook_env["business_id"],
            "phone": "+22999000077",
            "message": "what is on the menu?",
        },
        method="POST",
    ):
        flask_session["user_id"] = webhook_env["user_id"]

        returned = app_module.agent_chat()

    if isinstance(returned, tuple):
        payload, status = returned
    else:
        payload, status = returned, 200

    assert status == 200, (
        f"/api/agent/chat returned {status} with body {payload!r}; "
        "the agent call was rejected."
    )

    assert payload["success"] is True
    assert payload["message"] == "Here is the menu."

    # The route must still reach the agent with the real arguments.
    assert len(calls) == 1
    assert calls[0]["message"] == "what is on the menu?"
    assert calls[0]["phone"] == "+22999000077"
    assert calls[0]["business_id"] == webhook_env["business_id"]


# ============================================================
# DEFECT 2 — IMAGE TERMINAL WRITE SKIPPED THE OWNER TOKEN
# ============================================================

def test_image_without_media_id_marks_the_message_failed_for_its_owner(
    foundation_app,
    webhook_env,
    row,
):
    """
    The positive case, which must keep working.

    A fix that simply skipped the unguarded write would leave an image
    with no media id stuck in `processing` forever, which is worse than
    the original defect. The legitimate owner must still be able to
    fail its own turn.
    """

    app_module = webhook_env["app_module"]

    with foundation_app.test_request_context(
        json=_image_payload("wamid-image-no-media"),
        method="POST",
    ):
        app_module.whatsapp_webhook()

    with foundation_app.app_context():

        state = row("wamid-image-no-media")

        assert state is not None
        assert state["status"] == STATUS_FAILED
        assert state["error"] == "Image message has no media ID."
        assert state["owner_token"] is None


def test_image_without_media_id_cannot_clobber_a_newer_owner(
    foundation_app,
    webhook_env,
    row,
    claim,
    monkeypatch,
):
    """
    The defect itself.

    A claims the wamid and stalls. B reclaims the expired lease and is
    now mid-turn. A wakes up on the no-media-id branch and tries to
    fail the message.

    With the owner token enforced, A's write is refused and B's turn
    survives. Without it, A's legacy unconditional write overwrites B's
    live `processing` row, and B's in-flight turn is destroyed.
    """

    app_module = webhook_env["app_module"]

    with foundation_app.app_context():

        owner_a = claim("wamid-image-race").owner_token

        expire_lease("wamid-image-race")

        owner_b = claim("wamid-image-race").owner_token

        assert owner_b != owner_a

        before = row("wamid-image-race")

        assert before["status"] == STATUS_PROCESSING
        assert before["owner_token"] == owner_b

    # A is still running the request it started before B took over, so
    # it believes it still owns the row. That belief is what the
    # conditional UPDATE has to overrule.
    stale_claim = lease_module.ClaimResult(
        claimed=True,
        reason=lease_module.CLAIM_RECLAIMED_EXPIRED,
        owner_token=owner_a,
    )

    monkeypatch.setattr(
        lease_module,
        "claim_whatsapp_message",
        lambda *a, **kw: stale_claim,
    )

    with foundation_app.test_request_context(
        json=_image_payload("wamid-image-race"),
        method="POST",
    ):
        app_module.whatsapp_webhook()

    with foundation_app.app_context():

        after = row("wamid-image-race")

        assert after["status"] == STATUS_PROCESSING, (
            "a previous owner marked a newer owner's live turn as "
            f"failed (status={after['status']!r}, "
            f"error={after['error']!r}); the terminal write was not "
            "ownership checked."
        )

        assert after["owner_token"] == owner_b
        assert after["error"] is None
        assert after["completed_at"] is None

        # B is untouched and can still finish its own turn.
        assert lease_module.complete_message(
            "wamid-image-race",
            owner_b,
        ) is True

        assert row("wamid-image-race")["status"] == STATUS_COMPLETED


def test_image_without_media_id_never_dispatches_a_worker(
    foundation_app,
    webhook_env,
):
    """
    A missing media id has nothing to hand to a worker, so the image
    must fail rather than submit. This pins the branch the fix lives on
    so a future refactor cannot move the write somewhere else silently.
    """

    app_module = webhook_env["app_module"]
    executor = webhook_env["executor"]

    with foundation_app.test_request_context(
        json=_image_payload("wamid-image-no-dispatch"),
        method="POST",
    ):
        app_module.whatsapp_webhook()

    assert executor.turn_names("wamid-image-no-dispatch") == []


def test_every_terminal_write_passes_the_owner_token():
    """
    The audit guard, and the answer to "does any other media path
    bypass owner-token enforcement".

    Every call to the two terminal helpers in `app.py` must pass
    `owner_token`. Omitting it selects the legacy read-then-write
    branch, which has no ownership check, and D-04's guarantee is void
    for that write.

    This is asserted over the whole file rather than at the one known
    site, because a new branch is exactly where the same mistake would
    be repeated.
    """

    import app as app_module

    app_path = inspect.getsourcefile(app_module)

    with open(app_path, "r", encoding="utf-8") as handle:
        source = handle.read()

    tree = ast.parse(source)

    terminals = {
        "_mark_whatsapp_message_completed",
        "_mark_whatsapp_message_failed",
    }

    definitions = set()
    offenders = []
    guarded = []

    for node in ast.walk(tree):

        if isinstance(node, ast.FunctionDef):
            definitions.add(node.name)

    for node in ast.walk(tree):

        if not isinstance(node, ast.Call):
            continue

        func = node.func

        name = None

        if isinstance(func, ast.Name):
            name = func.id
        elif isinstance(func, ast.Attribute):
            name = func.attr

        if name not in terminals:
            continue

        keywords = {
            keyword.arg
            for keyword in node.keywords
        }

        if "owner_token" in keywords:
            guarded.append((node.lineno, name))
            continue

        # Anything that reaches a terminal helper without a token has
        # selected the legacy unconditional write. That is an offender
        # whether it is a bug today or a new branch added tomorrow.
        offenders.append((node.lineno, name))

    assert offenders == [], (
        "these terminal writes omit owner_token, so they use the "
        "legacy unconditional write and can clobber a newer owner: "
        f"{offenders}"
    )

    # Guards against the audit silently becoming vacuous, e.g. if the
    # helpers were renamed and the loop above started matching nothing.
    assert len(guarded) >= 10, (
        f"only {len(guarded)} guarded terminal write(s) found at "
        f"{guarded}; the webhook and its three workers are expected to "
        "have many more, so this test is probably no longer looking at "
        "the file it was written for."
    )

    assert terminals.issubset(definitions), (
        "app.py no longer defines the terminal helpers this audit "
        "inspects; update this test deliberately."
    )
