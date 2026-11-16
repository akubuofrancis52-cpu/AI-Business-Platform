"""
Inbound WhatsApp voice-note regressions found by a real runtime trace.

Each test here corresponds to a defect that was observed against the
running application, not to a hypothetical one.

    1. An inbound message whose phone_number_id maps to no tenant used
       to be discarded by a bare `continue`: HTTP 200 to Meta, no log,
       no durable row, no worker. A real customer's voice note
       vanished with no trace anywhere.

    2. find_whatsapp_business() fell back to "the first business by
       id" for an unmapped number, so once a deployment configured
       the mapping, real traffic for an unmapped number was answered
       by an arbitrary tenant: another restaurant's menu, prices and
       WhatsApp number.

    3. The pre-audio language prior is the STT decoder's `language`
       field when nothing is known about the speaker, which pins
       decoding to the default language. A first-time French customer
       had their opening voice note decoded as English.

    4. The inbound media lookup spelled out the Graph host and version
       itself, i.e. a second WhatsApp client that could drift from the
       shared constant.

    5. A deployed SQLite database could never be brought up to the
       model schema, because the production migrations refuse to run
       against SQLite. The live database was missing `turn_effects`,
       `conversation.whatsapp_message_id`, `order.revision` and
       `pending_order.revision`, all of which the running code uses on
       an ordinary (including voice) turn.
"""

import hashlib
import hmac
import inspect
import json
import os
import sqlite3
import tempfile

import pytest
import sqlalchemy

from database.db import db


# ============================================================
# HELPERS
# ============================================================

REAL_PHONE_NUMBER_ID = "1031303756736279"

#: Tables that reference `business` directly or through a customer or
#: an order. Only these are cleared and restored, because they are the
#: only ones whose rows can stop a `business` row from being deleted.
#: Tables such as `menu` also carry a `business_id`, but nothing here
#: creates menu rows and clearing them would be gratuitous.
_CLEARED_ROOT_TABLES = ("business", "customer", "order")


def _model(name):
    """The mapped class for a table name, imported on demand."""

    import importlib

    return getattr(
        importlib.import_module(f"models.{name}"),
        "".join(part.capitalize() for part in name.split("_")),
    )


def _tables_ordered_by_dependence():
    """
    Mapped classes for the cleared tables, parents before children.

    Ordering is read from the schema's own foreign keys rather than
    listed by hand, so it stays correct when a model is added. A
    topological sort is done here because the references form a chain
    (`business` <- `customer` <- `order` <- `order_items`), not a
    single level, and a child several levels down still has to be
    written and deleted before its parent.

    Returns parents-first, so callers delete in reverse to get
    children-first.
    """

    import importlib
    import pkgutil

    import models

    for info in pkgutil.iter_modules(models.__path__):

        if info.name == "nano customer":
            # A stray file, not a module: importing it redefines the
            # `customer` table and SQLAlchemy refuses the duplicate.
            continue

        importlib.import_module(f"models.{info.name}")

    # The registry rather than a scan of module globals: asking a model
    # for `hasattr(cls, "query")` evaluates Flask-SQLAlchemy's
    # descriptor, which needs an application context that a plain
    # helper should not require.
    classes = {
        mapper.local_table.name: mapper.class_
        for mapper in db.Model.registry.mappers
        if mapper.local_table is not None
    }

    wanted = {
        name for name in classes
        if name in _CLEARED_ROOT_TABLES
    }

    # Anything reachable from a root through a foreign key.
    def _children_of(table_name):
        found = set()

        for name, model in classes.items():
            for column in model.__table__.columns:
                for fk in column.foreign_keys:
                    if fk.column.table.name == table_name:
                        found.add(name)

        return found

    selected = set()
    frontier = set(wanted)

    while frontier:
        selected |= frontier
        nxt = set()

        for name in frontier:
            nxt |= _children_of(name)

        frontier = nxt - selected

    selected &= set(classes)

    ordered = []
    placed = set()

    while len(placed) < len(selected):

        progressed = False

        for name in sorted(selected - placed):

            depends_on = set()

            for column in classes[name].__table__.columns:
                for fk in column.foreign_keys:
                    parent = fk.column.table.name
                    if parent in selected and parent != name:
                        depends_on.add(parent)

            if depends_on <= placed:
                ordered.append(classes[name])
                placed.add(name)
                progressed = True

        if not progressed:
            raise RuntimeError(
                "circular foreign keys among "
                f"{sorted(selected - placed)}; cannot order the clear"
            )

    return ordered


@pytest.fixture(autouse=True)
def _restore_shared_state():
    """
    These tests configure tenant mappings and change the language of a
    customer, and the whole session shares one database. Both of those
    are global facts about the deployment: a business left behind here
    with a WhatsApp number mapped would make an unmapped number look
    routable in every suite that runs afterwards.

    Everything created by a test here is removed again, so this module
    cannot change the answer of a suite it does not own.
    """

    from models.unroutable_whatsapp_message import (
        UnroutableWhatsAppMessage,
    )
    from models.whatsapp_message import WhatsAppMessage

    Business = _model("business")
    Customer = _model("customer")

    wamids = {
        row.message_id
        for row in WhatsAppMessage.query.all()
    }
    unroutable = {
        row.message_id
        for row in UnroutableWhatsAppMessage.query.all()
    }

    # Two tests here assert the *legacy fallback*, which is defined as
    # "the first business by id" — so they are only meaningful when the
    # deployment really does contain nothing but the businesses the test
    # itself creates. They cannot be made true by narrowing the table
    # to this module's own tenants: a leftover tenant from an earlier
    # module still sorts first and still wins the fallback.
    #
    # So the deployment is cleared for the duration of the test and put
    # back afterwards. The rows are captured as plain column values
    # here and re-inserted with their original primary keys below,
    # which is what makes the clear reversible: nothing another
    # module created is lost, and the ids it was relying on are the
    # ones it still sees.
    #
    # Which tables those are, and in what order they have to be written
    # and deleted, is read out of the schema rather than written down
    # here. A hand-maintained list was wrong twice: it left out
    # `ingredients`, which holds a foreign key into `business`, so the
    # clear raised
    #
    #   psycopg.errors.ForeignKeyViolation: update or delete on table
    #   "business" violates foreign key constraint
    #   "ingredients_business_id_fkey" on table "ingredients"
    #
    # and it was wrong again the moment Phase 1.1 or 1.2 added a table
    # with the same kind of reference. Deriving it means a new model
    # cannot reintroduce the bug by existing.
    ordered = _tables_ordered_by_dependence()

    snapshot = [
        (
            model,
            [
                {
                    column.name: getattr(row, column.name)
                    for column in model.__table__.columns
                }
                for row in model.query.all()
            ],
        )
        for model in ordered
    ]

    yield

    # The deployment is put back exactly as it was found: whatever the
    # test left behind goes, and the rows captured before it ran are
    # re-inserted with their original ids.
    #
    # Deleting walks children before parents, because the rows hold
    # foreign keys into `business` and `customer`:
    #
    #   psycopg.errors.ForeignKeyViolation: update or delete on table
    #   "business" violates foreign key constraint
    #   "customer_business_id_fkey" on table "customer"
    #
    # That error used to surface from the blanket `Business.query
    # .delete()` in `_clear_businesses`, and because this fixture is
    # autouse it was attributed to whichever test ran next, so a whole
    # module was reported failing for a reason that belonged to the
    # fixture. SQLite does not enforce foreign keys unless asked to,
    # which is why the default backend stayed green throughout.

    for model in reversed(ordered):
        model.query.delete(synchronize_session=False)

    db.session.flush()

    for model, rows in snapshot:
        for values in rows:
            db.session.execute(
                sqlalchemy.insert(model.__table__).values(**values)
            )

    WhatsAppMessage.query.filter(
        WhatsAppMessage.message_id.notin_(wamids)
    ).delete(synchronize_session=False)

    UnroutableWhatsAppMessage.query.filter(
        UnroutableWhatsAppMessage.message_id.notin_(unroutable)
    ).delete(synchronize_session=False)

    _OWNED_BUSINESS_IDS.clear()

    db.session.commit()


def _delete_children(
    model,
    business_ids,
    customer_ids,
):
    """
    Remove the rows of `model` that belong to the given businesses or
    customers, whichever columns that model actually has.
    """

    filters = []

    if business_ids and hasattr(model, "business_id"):
        filters.append(model.business_id.in_(business_ids))

    if customer_ids and hasattr(model, "customer_id"):
        filters.append(model.customer_id.in_(customer_ids))

    if not filters:
        return

    condition = filters[0]

    for extra in filters[1:]:
        condition = sqlalchemy.or_(condition, extra)

    db.session.query(model).filter(
        condition
    ).delete(synchronize_session=False)


def _audio_event(phone_number_id, message_id, media_id,
                 from_phone="22900000001", message_type="audio"):
    """A real-shaped Meta webhook body for one inbound message."""

    message = {
        "from": from_phone,
        "id": message_id,
        "timestamp": "1700000000",
        "type": message_type,
    }

    if message_type == "audio":
        message["audio"] = {
            "mime_type": "audio/ogg; codecs=opus",
            "sha256": "0" * 64,
            "id": media_id,
            "voice": True,
        }

    metadata = {"display_phone_number": "15550001111"}

    if phone_number_id is not None:
        metadata["phone_number_id"] = phone_number_id

    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "WABA",
            "changes": [{
                "field": "messages",
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": metadata,
                    "contacts": [{
                        "profile": {"name": "Customer"},
                        "wa_id": from_phone,
                    }],
                    "messages": [message],
                },
            }],
        }],
    }


def _change_value(payload):
    """The `value` object the webhook passes to the tenant resolver."""

    return payload["entry"][0]["changes"][0]["value"]


def _post_signed(app_module, payload, secret="test-app-secret"):
    body = json.dumps(payload).encode()
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    return app_module.app.test_client().post(
        "/webhook/whatsapp",
        data=body,
        content_type="application/json",
        headers={"X-Hub-Signature-256": f"sha256={digest}"},
    )


@pytest.fixture
def app_module(monkeypatch):
    """
    The real application, with an inbound audio worker that records
    its submission instead of doing network work.

    The webhook is driven through the real routing stack, the real
    signature check and the real durable claim. Only the audio worker
    body is replaced, because it would otherwise try to reach Meta and
    Groq.
    """

    import app as module

    monkeypatch.setattr(module, "META_APP_SECRET", "test-app-secret")

    submitted = []

    def recorder(business_id, from_phone, media_id, contact_name,
                 message_id, owner_token=None):
        submitted.append({
            "business_id": business_id,
            "from_phone": from_phone,
            "media_id": media_id,
            "message_id": message_id,
            "owner_token": owner_token,
        })

    monkeypatch.setattr(module, "process_whatsapp_audio_async", recorder)

    # Run dispatch inline: the default test database is SQLite
    # in-memory, which gives each thread its own private copy, so a
    # real background thread could not see the durable row at all.
    class _InlineExecutor:
        def submit(self, fn, *args, **kwargs):
            fn(*args, **kwargs)

    monkeypatch.setattr(module, "WHATSAPP_EXECUTOR", _InlineExecutor())

    module.submitted_audio_workers = submitted

    yield module

    module.submitted_audio_workers = []


#: Ids of the businesses this module created. `_clear_businesses`
#: removes exactly these, and nothing else.
_OWNED_BUSINESS_IDS = set()


def _make_business(name, phone_number_id):
    from models.business import Business
    from models.user import User

    owner = User.query.filter_by(
        email="owner@example.test"
    ).first()

    if owner is None:

        owner = User(
            username="owner",
            email="owner@example.test",
            password="x",
        )

        db.session.add(owner)
        db.session.flush()

    business = Business(
        name=name,
        business_type="restaurant",
        whatsapp_phone_number_id=phone_number_id,
        owner_id=owner.id,
    )

    db.session.add(business)
    db.session.commit()

    _OWNED_BUSINESS_IDS.add(business.id)

    return business


def _clear_businesses():
    """
    Empty the deployment for the duration of the calling test.

    These tests need the deployment to hold no business other than the
    ones they set up, because what is under test is which tenant an
    inbound number resolves to. That was expressed as
    `Business.query.delete()` — every row in the table — which was both
    a cross-module deletion (the whole session shares one database) and
    an outright failure on any database that enforces foreign keys,
    because customers created by other modules still referenced those
    businesses:

      psycopg.errors.ForeignKeyViolation: update or delete on table
      "business" violates foreign key constraint
      "customer_business_id_fkey" on table "customer"

    SQLite does not enforce foreign keys unless asked to, so the same
    call passed on the default backend and aborted on PostgreSQL,
    failing whichever test happened to call it.

    Narrowing the clear to this module's own businesses fixes the
    foreign keys but not the tests: two of them assert the legacy
    fallback, which *is* "the first business by id", so a leftover
    tenant from an earlier module still sorts first and still wins.

    So the table is emptied here, children first, and the
    `_restore_shared_state` fixture puts the previous rows back with
    their original ids. The clear is real while the test runs and
    leaves nothing behind afterwards.
    """

    for model in reversed(_tables_ordered_by_dependence()):
        model.query.delete(synchronize_session=False)

    _OWNED_BUSINESS_IDS.clear()

    db.session.commit()


def _message_row(message_id):
    from models.whatsapp_message import WhatsAppMessage

    return WhatsAppMessage.query.filter_by(
        message_id=message_id
    ).first()


def _unroutable_row(message_id):
    from models.unroutable_whatsapp_message import (
        UnroutableWhatsAppMessage,
    )

    return UnroutableWhatsAppMessage.query.filter_by(
        message_id=message_id
    ).first()


# ============================================================
# 1 + 2. TENANT RESOLUTION
# ============================================================

def test_a_mapped_number_wins_over_the_first_business(app_module):
    """
    Two tenants exist and the inbound number belongs to the second.
    The first business by id is not the answer.
    """

    with app_module.app.app_context():

        _clear_businesses()

        first = _make_business("First By Id", None)
        second = _make_business("Mapped Tenant", REAL_PHONE_NUMBER_ID)

        resolved = app_module.find_whatsapp_business(
            _change_value(
                _audio_event(REAL_PHONE_NUMBER_ID, "wamid.A", "M1")
            )
        )

        assert resolved is not None
        assert resolved.id == second.id
        assert resolved.id != first.id


def test_an_unmapped_number_never_borrows_another_tenant(app_module):
    """
    The defect.

    Once a deployment has configured the mapping, a number that is
    not in it belongs to no tenant this application may answer.
    Guessing here answers a real customer with another restaurant's
    menu, prices and WhatsApp number.
    """

    with app_module.app.app_context():

        _clear_businesses()

        _make_business("First By Id", None)
        _make_business("Mapped Tenant", REAL_PHONE_NUMBER_ID)

        assert app_module.find_whatsapp_business(
            _change_value(
                _audio_event("999999999999999", "wamid.B", "M2")
            )
        ) is None


def test_a_deployment_with_no_mappings_keeps_the_legacy_fallback(app_module):
    """
    A deployment that has never used the column has no mapping to
    violate, so the previous behaviour must not change under it.
    """

    with app_module.app.app_context():

        _clear_businesses()

        first = _make_business("Only Business", None)
        _make_business("Second Business", None)

        resolved = app_module.find_whatsapp_business(
            _change_value(
                _audio_event("123456789", "wamid.C", "M3")
            )
        )

        assert resolved is not None
        assert resolved.id == first.id


def test_an_event_without_a_number_keeps_the_legacy_fallback(app_module):
    """Legacy and locally constructed payloads carry no number id."""

    with app_module.app.app_context():

        _clear_businesses()

        first = _make_business("Only Business", None)

        assert app_module.find_whatsapp_business(
            _change_value(
                _audio_event(None, "wamid.D", "M4")
            )
        ).id == first.id


# ============================================================
# 1. THE UNROUTABLE MESSAGE IS NOT LOST
# ============================================================

def test_an_unroutable_voice_message_is_recorded_and_never_dispatched(
    app_module, caplog
):
    """
    The reported failure, as a test.

    Before: HTTP 200, no log, no durable row, no worker. The real
    audio wamid never appeared in whatsapp_messages, which is exactly
    what made the pipeline look dead.

    Now: the message is refused loudly and recorded durably as
    failed, so it is visible and reclaimable, and nothing is
    dispatched for a tenant that does not exist.
    """

    wamid = "wamid.UNROUTABLE-REAL-AUDIO"

    with app_module.app.app_context():

        _clear_businesses()
        _make_business("Mapped Tenant", REAL_PHONE_NUMBER_ID)

        with caplog.at_level("ERROR", logger="app"):
            response = _post_signed(
                app_module,
                _audio_event("999999999999999", wamid, "MEDIA_UNROUTABLE"),
            )

        assert response.status_code == 200

        # Loud: searchable, with the identifiers an operator needs.
        routing = [
            record.getMessage()
            for record in caplog.records
            if "[WA ROUTING]" in record.getMessage()
        ]

        assert routing, "an unroutable message must be logged"
        assert wamid in routing[0]
        assert "999999999999999" in routing[0]

        # Durable: the message exists, and no tenant owns it.
        row = _unroutable_row(wamid)

        assert row is not None, (
            "an unroutable message must leave a durable row, otherwise "
            "it is indistinguishable from one that was never sent"
        )
        assert row.status == "unroutable"
        assert row.business_id is None
        assert row.phone_number_id == "999999999999999"
        assert row.message_type == "audio"
        assert "999999999999999" in (row.error or "")

        # It is not in the tenant turn log, because no tenant owns it.
        assert _message_row(wamid) is None

        # And nothing ran for a tenant that does not exist.
        assert app_module.submitted_audio_workers == []


def test_a_routable_voice_message_is_still_claimed_and_dispatched(app_module):
    """
    The control: the fix must not stop real traffic.
    """

    wamid = "wamid.ROUTABLE-REAL-AUDIO"

    with app_module.app.app_context():

        _clear_businesses()
        business = _make_business("Mapped Tenant", REAL_PHONE_NUMBER_ID)

        response = _post_signed(
            app_module,
            _audio_event(REAL_PHONE_NUMBER_ID, wamid, "MEDIA_ROUTABLE"),
        )

        assert response.status_code == 200

        assert len(app_module.submitted_audio_workers) == 1

        dispatched = app_module.submitted_audio_workers[0]

        assert dispatched["message_id"] == wamid
        assert dispatched["media_id"] == "MEDIA_ROUTABLE"
        assert dispatched["business_id"] == business.id
        assert dispatched["owner_token"], (
            "the durable claim's owner token must reach the worker"
        )

        # The row exists and is owned by that token.
        row = _message_row(wamid)

        assert row is not None
        assert row.owner_token == dispatched["owner_token"]


def test_an_unsupported_type_for_an_unmapped_number_is_also_recorded(
    app_module, caplog
):
    """
    The record is not audio-specific: a sticker or a location from an
    unmapped number is just as invisible if it is dropped.
    """

    wamid = "wamid.UNROUTABLE-STICKER"

    with app_module.app.app_context():

        _clear_businesses()
        _make_business("Mapped Tenant", REAL_PHONE_NUMBER_ID)

        with caplog.at_level("ERROR", logger="app"):
            _post_signed(
                app_module,
                _audio_event("999999999999999", wamid, None,
                             message_type="sticker"),
            )

        row = _unroutable_row(wamid)

        assert row is not None
        assert row.status == "unroutable"
        assert row.message_type == "sticker"


# ============================================================
# 3. THE STT DECODER MUST NOT BE PINNED BY ABSENCE OF KNOWLEDGE
# ============================================================

def test_the_stt_decoder_is_not_pinned_when_nothing_is_known():
    """
    Whisper's `language` field constrains decoding; it is not a hint.

    A customer whose language has never been established resolved to
    source="default" with confidence 0.00, which is the absence of a
    decision. Passing its code pinned a first-time French speaker's
    opening voice note to the English decoder.
    """

    from services.language_state import (
        resolve_turn_language,
        to_stt_language_value,
    )

    unknown = resolve_turn_language("", preference=None)

    assert unknown.source == "default"
    assert to_stt_language_value(unknown) is None, (
        "nothing is known about this speaker, so the decoder must be "
        "left unconstrained"
    )


def test_an_established_customer_language_still_hints_the_decoder():
    """The hint is still sent when we really do know the language."""

    from services.language_state import (
        resolve_turn_language,
        to_stt_language_value,
    )

    french = resolve_turn_language("", preference="French")
    english = resolve_turn_language("", preference="English")

    assert french.source == "preference"
    assert to_stt_language_value(french) == "fr"
    assert to_stt_language_value(english) == "en"


def test_a_mixed_turn_is_still_not_pinned():
    from services.language_state import (
        resolve_turn_language,
        to_stt_language_value,
    )

    mixed = resolve_turn_language(
        "je veux two pizzas delivery please"
    )

    assert mixed.code == "mixed"
    assert to_stt_language_value(mixed) is None


@pytest.fixture
def voice_worker_app(monkeypatch):
    """
    The real application with the real audio worker.

    Only the two external boundaries are replaced: the WhatsApp media
    download (a real HTTP call to Meta) and the STT provider. The
    worker itself, its lease acquisition, its language prior and its
    durable lifecycle all run for real.
    """

    import app as module

    downloaded = []

    def fake_download(media_id):
        handle = tempfile.NamedTemporaryFile(
            suffix=".ogg", delete=False
        )
        handle.write(b"OggS" + b"\x00" * 512)
        handle.close()
        downloaded.append(handle.name)
        return handle.name

    captured = {}

    def capture(*args, **kwargs):
        captured.update(kwargs)
        raise RuntimeError("stop once the STT inputs are captured")

    monkeypatch.setattr(
        module, "download_whatsapp_audio", fake_download
    )
    monkeypatch.setattr(module, "transcribe_audio", capture)

    module.captured_stt_inputs = captured
    module.downloaded_audio_files = downloaded

    yield module

    for path in downloaded:
        try:
            os.remove(path)
        except OSError:
            pass

    module.captured_stt_inputs = {}
    module.downloaded_audio_files = []


def test_the_voice_worker_withholds_the_hint_for_an_unknown_customer(
    voice_worker_app
):
    """
    The same guarantee at the point it matters: the value handed to
    the STT provider for a customer with no established language.
    """

    from models.customer import Customer

    with voice_worker_app.app.app_context():

        _clear_businesses()
        business = _make_business(
            "Mapped Tenant", REAL_PHONE_NUMBER_ID
        )

        customer = Customer(
            name="New",
            phone="22900000002",
            business_id=business.id,
        )

        db.session.add(customer)
        db.session.commit()

        # `Customer.language` has an "English" column default, so an
        # unknown language has to be written as an explicit NULL.
        customer.language = None
        db.session.commit()

        assert Customer.query.filter_by(
            phone="22900000002"
        ).first().language is None

        voice_worker_app.process_whatsapp_audio_async(
            business.id,
            "22900000002",
            "MEDIA_HINT",
            "Customer",
            "wamid.HINT-1",
            "owner-token-hint",
        )

        captured = voice_worker_app.captured_stt_inputs

        assert captured, "the STT provider must have been reached"
        assert captured.get("language") is None, (
            "an unknown customer must not pin the STT decoder"
        )
        assert captured.get("code_switch") is False

        # Nothing was leased or dispatched: this calls the worker
        # directly, exactly as the executor does after the webhook
        # has already claimed the turn.
        assert _message_row("wamid.HINT-1") is None
        assert voice_worker_app.submitted_audio_workers == []


# ============================================================
# 4. ONE GRAPH CLIENT
# ============================================================

def test_the_inbound_media_lookup_uses_the_shared_graph_client():
    """
    The inbound download used to build its own host and version, a
    second client next to the shared one.
    """

    import app as module

    for function in (
        module.download_whatsapp_audio,
        module.download_whatsapp_image,
    ):
        body = inspect.getsource(function)

        assert "graph.facebook.com" not in body, (
            f"{function.__name__} built its own Graph host"
        )
        assert "WHATSAPP_GRAPH_API_VERSION" not in body, (
            f"{function.__name__} spelled out the Graph version"
        )
        assert "whatsapp_graph_api_url" in body, (
            f"{function.__name__} did not use the shared URL builder"
        )
        assert "whatsapp_bearer_headers" in body, (
            f"{function.__name__} did not use the shared auth helper"
        )


def test_the_graph_host_is_configurable_for_the_whole_client():
    """One host for every endpoint this application calls."""

    import app as module

    assert module.whatsapp_graph_api_url("12345") == (
        f"{module.WHATSAPP_GRAPH_HOST}/"
        f"{module.WHATSAPP_GRAPH_API_VERSION}/12345"
    )

    assert module.whatsapp_graph_base_url() == (
        f"{module.WHATSAPP_GRAPH_HOST}/"
        f"{module.WHATSAPP_GRAPH_API_VERSION}/"
        f"{module.WHATSAPP_PHONE_NUMBER_ID}"
    )


def test_an_inbound_media_lookup_reaches_the_configured_host(
    app_module, monkeypatch
):
    """
    End to end over real HTTP: the media metadata request goes to the
    configured host, with the shared bearer header.
    """

    import app as module

    seen = {}

    class _Response:
        ok = False
        status_code = 404
        text = "not found"

        @staticmethod
        def json():
            return {}

    def fake_get(url, headers=None, timeout=None):
        seen["url"] = url
        seen["headers"] = headers
        return _Response()

    monkeypatch.setattr(module.requests, "get", fake_get)
    monkeypatch.setattr(module, "WHATSAPP_TOKEN", "test-token")
    monkeypatch.setattr(
        module,
        "WHATSAPP_GRAPH_HOST",
        "http://127.0.0.1:9",
    )

    with module.app.app_context():

        with pytest.raises(RuntimeError):
            module.download_whatsapp_audio("MEDIA_LOOKUP")

    assert seen["url"] == (
        "http://127.0.0.1:9/"
        f"{module.WHATSAPP_GRAPH_API_VERSION}/MEDIA_LOOKUP"
    )
    assert seen["headers"] == {"Authorization": "Bearer test-token"}


# ============================================================
# 5. THE DEPLOYED SQLITE SCHEMA
# ============================================================

#: The four things a deployed database created before these models
#: existed does not have. Everything else is created from the models
#: below, so this test cannot drift away from them.
STALE_MISSING = (
    ("table", "turn_effects"),
    ("column", ("conversation", "whatsapp_message_id")),
    ("column", ("order", "revision")),
    ("column", ("pending_order", "revision")),
)


def _build_stale_database(url):
    """
    Create the current schema, then remove exactly what a deployment
    that predates these models would not have.

    A column is removed by recreating its table from a throwaway copy
    of the metadata with that column left out. SQLite cannot drop a
    column that a UNIQUE constraint indexes, and this database is
    empty, so there is no data to preserve.
    """

    import app as module

    from sqlalchemy.schema import CreateTable

    engine = sqlalchemy.create_engine(url)
    try:
        module.db.metadata.create_all(bind=engine)
    finally:
        engine.dispose()

    stale_metadata = sqlalchemy.MetaData()

    for source_table in module.db.metadata.sorted_tables:
        source_table.to_metadata(stale_metadata)

    connection = sqlite3.connect(url.replace("sqlite:///", ""))
    try:

        for kind, target in STALE_MISSING:

            if kind == "table":

                connection.execute(
                    f"DROP TABLE IF EXISTS {target}"
                )
                continue

            table_name, column_name = target

            reduced = stale_metadata.tables[table_name]

            reduced._columns.remove(reduced.c[column_name])

            for index in list(reduced.indexes):

                if column_name in [
                    column.name
                    for column in index.columns
                ]:
                    reduced.indexes.remove(index)

            for key in list(reduced.foreign_keys):

                if key.parent.name == column_name:
                    reduced.foreign_keys.remove(key)

            for constraint in list(reduced.constraints):

                if column_name in [
                    column.name
                    for column in constraint.columns
                ]:
                    reduced.constraints.remove(constraint)

            connection.execute(
                f'DROP TABLE IF EXISTS "{table_name}"'
            )
            connection.execute(
                str(CreateTable(reduced).compile(
                    dialect=engine.dialect
                )).strip()
            )

        connection.commit()
    finally:
        connection.close()


def _model_columns(table):
    """Column names the SQLAlchemy models declare for one table."""

    import app as module  # registers every model on db.metadata

    return {
        column.name
        for column in module.db.metadata.tables[table].columns
    }


def test_the_deployment_migration_converges_with_the_models(tmp_path):
    """
    A database created before these columns existed is brought up to
    the model schema, using SQLite-compatible DDL only.
    """

    import upgrade_sqlite_deployment_schema as migration

    database_path = tmp_path / "business.db"
    url = f"sqlite:///{database_path}"

    _build_stale_database(url)

    reference_turn_effect = _model_columns("turn_effects")
    reference_conversation = _model_columns("conversation")
    reference_order = _model_columns("order")
    reference_pending = _model_columns("pending_order")

    os.environ["DATABASE_URL"] = url
    try:
        migration.migrate()
        # Safe to run more than once.
        migration.migrate()
    finally:
        os.environ.pop("DATABASE_URL", None)

    engine = sqlalchemy.create_engine(url)
    try:
        inspector = sqlalchemy.inspect(engine)
        tables = set(inspector.get_table_names())

        assert "turn_effects" in tables

        def columns(table):
            return {
                column["name"]
                for column in inspector.get_columns(table)
            }

        assert columns("turn_effects") == reference_turn_effect
        assert columns("conversation") == reference_conversation
        assert columns("order") == reference_order
        assert columns("pending_order") == reference_pending

        turn_effect_indexes = {
            index["name"]
            for index in inspector.get_indexes("turn_effects")
        }

        assert (
            "uq_turn_effects_message_id_effect_key"
            in turn_effect_indexes
        ), (
            "the turn-effect uniqueness guarantee must be enforced by "
            "the database, not by application code"
        )

        conversation_indexes = {
            index["name"]
            for index in inspector.get_indexes("conversation")
        }

        assert (
            "uq_conversations_whatsapp_message_id"
            in conversation_indexes
        )
    finally:
        engine.dispose()


def test_the_migration_refuses_to_run_without_a_database_url(monkeypatch):
    import upgrade_sqlite_deployment_schema as migration

    monkeypatch.delenv("DATABASE_URL", raising=False)

    with pytest.raises(RuntimeError):
        migration.get_database_url()


def test_the_migration_is_registered_for_the_sqlite_deployment():
    """
    A migration nobody runs does not fix anything, and one that is
    registered behind a PostgreSQL-only migration never runs at all:
    the runner stops at the first migration that refuses the backend.
    """

    import run_production_migrations as runner

    sqlite_migrations = runner.migrations_for_backend("sqlite")

    assert (
        "upgrade_sqlite_deployment_schema.py"
        in sqlite_migrations
    )

    # Everything before it must be runnable against SQLite.
    position = sqlite_migrations.index(
        "upgrade_sqlite_deployment_schema.py"
    )

    assert not any(
        name in runner.POSTGRESQL_MIGRATIONS
        for name in sqlite_migrations[:position]
    ), (
        "a migration that refuses SQLite placed before the SQLite "
        "migration aborts the run, leaving the deployed schema stale"
    )


def test_the_production_runner_never_aborts_before_its_own_backend():
    """
    Both backend lists must be executable end to end: the runner
    aborts on the first non-zero exit, so a single incompatible entry
    makes every later migration unreachable.
    """

    import run_production_migrations as runner

    for backend in ("sqlite", "postgresql"):

        for name in runner.migrations_for_backend(backend):

            assert (runner.BACKEND_DIR / name).exists(), (
                f"{backend} migration list names a missing file: {name}"
            )


def test_the_production_runner_refuses_an_unknown_backend():
    """
    Guessing here would pick a migration set that cannot possibly
    apply, and the deployment would keep its old schema.
    """

    import run_production_migrations as runner

    with pytest.raises(SystemExit):
        runner.detect_backend("mysql://user@host/database")

    assert runner.detect_backend("") == "postgresql"
    assert (
        runner.detect_backend("sqlite:////tmp/business.db")
        == "sqlite"
    )
    assert (
        runner.detect_backend("postgresql://user@host/db")
        == "postgresql"
    )


def test_the_runner_executes_the_sqlite_migration_end_to_end(
    tmp_path, monkeypatch
):
    """
    The deployed case, not a registration list: the runner is pointed
    at a stale SQLite database and must leave it matching the models.
    """

    import run_production_migrations as runner

    database_path = tmp_path / "business.db"
    url = f"sqlite:///{database_path}"

    _build_stale_database(url)

    monkeypatch.setenv("DATABASE_URL", url)

    assert runner.detect_backend(url) == "sqlite"

    runner.main()

    engine = sqlalchemy.create_engine(url)
    try:

        inspector = sqlalchemy.inspect(engine)
        tables = set(inspector.get_table_names())

        assert "turn_effects" in tables
        assert "unroutable_whatsapp_messages" in tables

        assert "whatsapp_message_id" in {
            column["name"]
            for column in inspector.get_columns("conversation")
        }

        for table in ("order", "pending_order"):

            assert "revision" in {
                column["name"]
                for column in inspector.get_columns(table)
            }

        assert _model_columns("turn_effects") == {
            column["name"]
            for column in inspector.get_columns("turn_effects")
        }

        assert _model_columns(
            "unroutable_whatsapp_messages"
        ) == {
            column["name"]
            for column in inspector.get_columns(
                "unroutable_whatsapp_messages"
            )
        }
    finally:
        engine.dispose()


# ============================================================
# GET HANDSHAKE
# ============================================================
#
# Meta's subscription handshake echoes a challenge when, and only
# when, the caller presents the configured verify token. The check
# must fail closed: an unconfigured (empty) token must never be
# satisfiable, and the comparison is constant-time like the POST
# signature.


def _handshake(app_module, verify_token, presented, challenge="abc123"):

    return app_module.app.test_client().get(
        "/webhook/whatsapp"
        "?hub.mode=subscribe"
        f"&hub.verify_token={presented}"
        f"&hub.challenge={challenge}"
    )


def test_handshake_echoes_the_challenge_for_the_right_token(
    app_module, monkeypatch
):
    monkeypatch.setattr(
        app_module, "WHATSAPP_VERIFY_TOKEN", "handshake-secret"
    )

    response = _handshake(
        app_module, "handshake-secret", "handshake-secret"
    )

    assert response.status_code == 200
    assert response.get_data(as_text=True) == "abc123"


def test_handshake_refuses_a_wrong_token(app_module, monkeypatch):
    monkeypatch.setattr(
        app_module, "WHATSAPP_VERIFY_TOKEN", "handshake-secret"
    )

    response = _handshake(
        app_module, "handshake-secret", "not-the-token"
    )

    assert response.status_code == 403


def test_handshake_fails_closed_when_the_token_is_unconfigured(
    app_module, monkeypatch
):
    """
    With no configured token, a caller presenting an empty token must
    not pass. Before this was tightened, `token == ""` matched the
    empty configured value and the endpoint echoed the challenge.
    """

    monkeypatch.setattr(app_module, "WHATSAPP_VERIFY_TOKEN", "")

    empty = _handshake(app_module, "", "")

    assert empty.status_code == 403

    supplied = _handshake(app_module, "", "anything")

    assert supplied.status_code == 403
