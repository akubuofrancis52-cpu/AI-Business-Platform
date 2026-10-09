"""
Regression tests for turn-level idempotency (Stage 1 + Stage 2).

defect:
    One inbound WhatsApp message could execute its business effects
    more than once. message_id existed at webhook receipt and at
    durable claim time but was dropped before run_customer_agent(),
    run_agent() and the mutation layer, so a redelivery of the same
    wamid re-applied every additive mutation.

    Confirmed reproduction, before the fix:
        first execution          -> quantity 2
        same message redelivered -> quantity 4

These tests drive the REAL production functions
(services.ai.agent_tools.create_order_preview,
services.ai.order_executor.execute_order_action,
app.run_customer_agent, app.save_fast_whatsapp_conversation, the
real /webhook/whatsapp claim block, and the real
services.turn_idempotency ledger) against a real database.

The concurrency tests use a real database with real competing
connections, because an in-memory single-connection setup cannot
represent two workers. When BOTIFY_TEST_DATABASE_URL points at
PostgreSQL the main application pool is used; otherwise a temporary
file-backed SQLite database is used, because SQLite's in-memory
database hands every thread a private copy.

The only stubs are hard offline guards that make an accidental
external call fail loudly, a recording executor so dispatch can be
observed without running a turn, and a recording agent stub for the
conversation tests. No payment, provider or WhatsApp network call is
ever made.
"""

import inspect
import itertools
import json
import os
import tempfile
import threading

import pytest
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from flask import Flask

import app as app_module
from app import app

from database.db import db

from models.business import Business
from models.conversation import Conversation
from models.customer import Customer
from models.customer_interaction import CustomerInteraction
from models.customer_preference import CustomerPreference
from models.ingredient import Ingredient
from models.inventory_reservation import InventoryReservation
from models.menu import Menu
from models.menu_ingredient import MenuIngredient
from models.order import Order
from models.order_item import OrderItem
from models.payment import Payment
from models.pending_order import PendingOrder
from models.turn_effect import TurnEffect
from models.user import User
from models.whatsapp_message import WhatsAppMessage

from services.ai import agent
from services.ai import agent_tools
from services.ai import order_executor
from services.ai import order_extractor
from services.ai.agent import modify_pending_order
from services.ai.agent import run_agent
from services.ai.agent_tools import create_order_preview
from services.ai.agent_tools import modify_active_order
from services.ai.order_executor import execute_order_action
from services.turn_idempotency import (
    add_conversation_once,
    build_add_item_effect_key,
    build_order_preview_item_effect_key,
    build_remove_item_from_preview_effect_key,
    claim_turn_effect,
)


BUSINESS_NAME = "TIDEM Turn Idempotency Test Restaurant"

LEMONADE = "Lemonade"
FRIES = "Fries"

MENU_PRICES = {
    LEMONADE: 900.0,
    FRIES: 1000.0,
}

# "I want 2 Lemonade" resolves locally to exactly two units and is
# untouched by the margherita shorthand rewrite in
# create_order_preview(), so the additive delta is unambiguous.
ORDER_MESSAGE = "I want 2 Lemonade"

PHONE_SEQUENCE = itertools.count(1)
MESSAGE_SEQUENCE = itertools.count(1)


def _wamid():
    return f"wamid.TIDEM-{next(MESSAGE_SEQUENCE):04d}"


# ============================================================
# SEEDING
# ============================================================

def _seed_business_and_menu():
    user = User.query.filter_by(
        username="tidem_regression_user",
    ).first()

    if not user:
        user = User(
            username="tidem_regression_user",
            email="tidem-regression@example.com",
        )
        user.set_password("test-password")
        db.session.add(user)
        db.session.flush()

    business = Business.query.filter_by(
        name=BUSINESS_NAME,
    ).first()

    if not business:
        business = Business(
            name=BUSINESS_NAME,
            business_type="Restaurant",
            owner_id=user.id,
        )
        db.session.add(business)
        db.session.flush()

    for name, price in MENU_PRICES.items():
        existing = Menu.query.filter_by(
            business_id=business.id,
            name=name,
        ).first()

        if not existing:
            db.session.add(
                Menu(
                    name=name,
                    description=f"turn idempotency test: {name}",
                    price=price,
                    category="Test",
                    available=True,
                    business_id=business.id,
                )
            )

    db.session.commit()

    return business.id


def _seed_inventory_recipe(business_id, menu_name, stock=1000.0):
    """
    Give one menu item a real recipe so the inventory reservation path
    has something to reserve.
    """

    ingredient = Ingredient.query.filter_by(
        business_id=business_id,
        name="TIDEM Sugar",
    ).first()

    if not ingredient:
        ingredient = Ingredient(
            name="TIDEM Sugar",
            unit="g",
            business_id=business_id,
            active=True,
            stock_quantity=stock,
        )
        db.session.add(ingredient)
        db.session.flush()

    menu = Menu.query.filter_by(
        business_id=business_id,
        name=menu_name,
    ).first()

    recipe = MenuIngredient.query.filter_by(
        menu_id=menu.id,
        ingredient_id=ingredient.id,
    ).first()

    if not recipe:
        db.session.add(
            MenuIngredient(
                menu_id=menu.id,
                ingredient_id=ingredient.id,
                quantity_required=10.0,
            )
        )

    db.session.commit()

    return ingredient.id


def _new_phone():
    return f"DEMO-TIDEM-{next(PHONE_SEQUENCE):04d}"


def _preview_for(phone):
    business_id = _seed_business_and_menu()

    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=phone,
    ).first()

    if not customer:
        customer = Customer(
            name="TIDEM Customer",
            phone=phone,
            business_id=business_id,
        )
        db.session.add(customer)
        db.session.commit()

    return customer.id


def _seed_pending_preview(phone, items):
    """Create a customer with one pending-order preview."""

    business_id = _seed_business_and_menu()
    customer_id = _preview_for(phone)

    preview = PendingOrder(
        business_id=business_id,
        customer_id=customer_id,
        items_json=json.dumps(items),
        total_price=float(
            sum(item["subtotal"] for item in items)
        ),
        status="pending",
    )

    db.session.add(preview)
    db.session.commit()

    return preview.id


def _item(name, quantity):
    """Build a pending-order item exactly like the merge does."""

    price = MENU_PRICES[name]

    return {
        "name": name,
        "quantity": quantity,
        "price": price,
        "subtotal": float(price * quantity),
    }


def _seed_order(phone, items):
    """Create one active order with the given lines."""

    business_id = _seed_business_and_menu()
    customer_id = _preview_for(phone)

    order = Order(
        customer_name="TIDEM Customer",
        customer_phone=phone,
        delivery_address="Test",
        total_price=0.0,
        status="Pending",
        business_id=business_id,
        customer_id=customer_id,
    )

    db.session.add(order)
    db.session.flush()

    for item in items:
        db.session.add(
            OrderItem(
                name=item["name"],
                quantity=item["quantity"],
                price=item["price"],
                subtotal=item["subtotal"],
                order_id=order.id,
            )
        )

    order.total_price = float(
        sum(item["subtotal"] for item in items)
    )

    db.session.commit()

    return order.id


# ============================================================
# READ-BACK HELPERS
# ============================================================

def _read_preview(preview_id):
    """
    Read the PendingOrder row back from the database.

    The session is dropped first so this is persisted state and not
    the in-memory identity map of the call that wrote it.
    """

    db.session.expire_all()
    db.session.remove()

    return db.session.get(PendingOrder, preview_id)


def _preview_state(preview_id):
    preview = _read_preview(preview_id)

    assert preview is not None

    items = json.loads(preview.items_json)

    return {
        item["name"]: item["quantity"]
        for item in items
    }


def _sole_pending_preview(phone):
    business_id = _seed_business_and_menu()
    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=phone,
    ).first()

    previews = (
        PendingOrder.query
        .filter_by(
            business_id=business_id,
            customer_id=customer.id,
            status="pending",
        )
        .order_by(PendingOrder.id.asc())
        .all()
    )

    return previews


def _order_state(order_id):
    db.session.expire_all()
    db.session.remove()

    order = db.session.get(Order, order_id)

    assert order is not None

    return [
        (item.name, int(item.quantity))
        for item in sorted(
            OrderItem.query.filter_by(
                order_id=order.id,
            ).all(),
            key=lambda row: row.id,
        )
    ]


def _load_order(order_id):
    """
    Re-read the Order for a fresh call.

    The read-back helpers deliberately drop the session, so any Order
    object captured earlier is detached and must not be reused.
    """

    db.session.expire_all()
    db.session.remove()

    order = db.session.get(Order, order_id)

    assert order is not None

    return order


def _ledger_rows(message_id=None):
    db.session.expire_all()
    db.session.remove()

    query = TurnEffect.query

    if message_id is not None:
        query = query.filter_by(message_id=message_id)

    return sorted(
        (row.message_id, row.effect_key)
        for row in query.all()
    )


def _conversations_for(phone):
    business_id = _seed_business_and_menu()
    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=phone,
    ).first()

    customer_id = customer.id if customer else None

    db.session.expire_all()
    db.session.remove()

    if not customer_id:
        return []

    return (
        Conversation.query
        .filter_by(customer_id=customer_id)
        .order_by(Conversation.id.asc())
        .all()
    )


# ============================================================
# FIXTURES
# ============================================================

@pytest.fixture(autouse=True)
def forbid_external_services(monkeypatch):
    """
    Hard offline guard.

    Order extraction must resolve locally. If a message ever stopped
    resolving locally this raises instead of silently reaching a
    provider, and the same guard keeps PayDunya and the outbound
    WhatsApp senders out of the test run.
    """

    def forbidden(*args, **kwargs):
        raise AssertionError(
            "Turn idempotency regression tests must not "
            "contact any external service."
        )

    monkeypatch.setattr(
        order_extractor.OpenAIProvider,
        "generate",
        forbidden,
        raising=False,
    )

    monkeypatch.setattr(
        order_extractor.OpenAIProvider,
        "analyze_image",
        forbidden,
        raising=False,
    )

    monkeypatch.setattr(
        agent_tools,
        "create_checkout_invoice",
        forbidden,
        raising=False,
    )

    monkeypatch.setattr(
        app_module,
        "send_whatsapp_message",
        lambda *args, **kwargs: True,
    )

    monkeypatch.setattr(
        app_module,
        "send_whatsapp_response",
        lambda *args, **kwargs: True,
    )


@pytest.fixture(autouse=True)
def clean_test_rows():
    """Leave no rows behind, so each test starts from the same state."""

    yield

    with app.app_context():

        business = Business.query.filter_by(
            name=BUSINESS_NAME,
        ).first()

        if business:
            order_ids = [
                order.id
                for order in Order.query.filter_by(
                    business_id=business.id,
                ).all()
            ]

            if order_ids:
                OrderItem.query.filter(
                    OrderItem.order_id.in_(order_ids)
                ).delete(synchronize_session=False)

                Payment.query.filter(
                    Payment.order_id.in_(order_ids)
                ).delete(synchronize_session=False)

                # The reservations have to go before the orders they
                # point at. This used to delete the orders first and
                # the reservations afterwards, which PostgreSQL rejects
                # outright:
                #
                #   psycopg.errors.ForeignKeyViolation: update or delete
                #   on table "order" violates foreign key constraint
                #   "inventory_reservations_order_id_fkey"
                #
                # SQLite does not enforce foreign keys unless it is
                # asked to (`PRAGMA foreign_keys=ON`), so the same
                # teardown passed there and the whole run was green on
                # the default backend while the same fixture would
                # abort against the real one.
                InventoryReservation.query.filter(
                    InventoryReservation.order_id.in_(order_ids)
                ).delete(synchronize_session=False)

            Order.query.filter_by(
                business_id=business.id,
            ).delete(synchronize_session=False)

            PendingOrder.query.filter_by(
                business_id=business.id,
            ).delete(synchronize_session=False)

            CustomerInteraction.query.filter_by(
                business_id=business.id,
            ).delete(synchronize_session=False)

            CustomerPreference.query.filter_by(
                business_id=business.id,
            ).delete(synchronize_session=False)

            Conversation.query.filter(
                Conversation.customer_id.in_([
                    customer.id
                    for customer in Customer.query.filter_by(
                        business_id=business.id,
                    ).all()
                ])
            ).delete(synchronize_session=False)

            Customer.query.filter_by(
                business_id=business.id,
            ).delete(synchronize_session=False)

        WhatsAppMessage.query.delete(
            synchronize_session=False
        )

        TurnEffect.query.delete(
            synchronize_session=False
        )

        db.session.commit()

        db.session.remove()


@pytest.fixture(scope="session")
def racing_app():
    """
    A real database that can host two competing worker connections.

    PostgreSQL (DATABASE_URL) already provides a real pool, so the main
    application database is used as-is.

    SQLite in-memory does not: SQLAlchemy gives every thread its own
    private copy of a ":memory:" database, which cannot represent two
    workers. A temporary file-backed SQLite database is used instead,
    which gives one real database with one real connection per thread.
    """

    database_url = os.environ.get("DATABASE_URL", "")

    if not database_url.startswith("sqlite"):
        yield app
        return

    directory = tempfile.mkdtemp(
        prefix="botify-turn-idempotency-"
    )
    path = os.path.join(directory, "racing.db")

    racing = Flask("turn_idempotency_racing")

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


# ============================================================
# A. SCHEMA AND LEDGER AUTHORITY
# ============================================================

def test_turn_effect_table_and_unique_constraint_exist():
    """
    The ledger table and UNIQUE(message_id, effect_key) must exist in
    the database the project actually creates.
    """

    with app.app_context():

        inspector = sa_inspect(db.engine)

        assert "turn_effects" in inspector.get_table_names()

        columns = {
            column["name"]
            for column in inspector.get_columns("turn_effects")
        }

        assert {
            "id",
            "message_id",
            "effect_key",
            "created_at",
        } <= columns

        unique_pairs = [
            set(constraint.get("column_names") or [])
            for constraint in (
                inspector.get_unique_constraints("turn_effects")
            )
        ]

        assert {"message_id", "effect_key"} in unique_pairs


def test_conversation_carries_the_inbound_message_identity():
    with app.app_context():

        inspector = sa_inspect(db.engine)

        columns = {
            column["name"]
            for column in inspector.get_columns("conversation")
        }

        assert "whatsapp_message_id" in columns

        unique_columns = [
            set(constraint.get("column_names") or [])
            for constraint in (
                inspector.get_unique_constraints("conversation")
            )
        ]

        assert {"whatsapp_message_id"} in unique_columns


def test_duplicate_ledger_row_is_rejected_by_the_database():
    """
    The database, not the application, is the final authority.
    """

    with app.app_context():

        message_id = _wamid()

        db.session.add(
            TurnEffect(
                message_id=message_id,
                effect_key="test.duplicate",
            )
        )
        db.session.commit()

        db.session.add(
            TurnEffect(
                message_id=message_id,
                effect_key="test.duplicate",
            )
        )

        with pytest.raises(IntegrityError):
            db.session.commit()

        db.session.rollback()

        assert _ledger_rows(message_id) == [
            (message_id, "test.duplicate")
        ]


# ============================================================
# B. create_order_preview (M-A)
# ============================================================

def test_first_delivery_applies_the_quantity_once():
    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()
        message_id = _wamid()

        result = create_order_preview(
            business_id,
            phone,
            ORDER_MESSAGE,
            turn_message_id=message_id,
        )

        assert result["success"] is True

        previews = _sole_pending_preview(phone)

        assert len(previews) == 1
        assert _preview_state(previews[0].id) == {
            LEMONADE: 2
        }

        assert _ledger_rows(message_id) == [(
            message_id,
            build_order_preview_item_effect_key(LEMONADE),
        )]


def test_replaying_the_same_message_does_not_add_the_quantity_again():
    """
    The confirmed defect, in reverse.

    Before the fix the second delivery turned quantity 2 into
    quantity 4. After the fix the same message is a no-op.
    """

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()
        message_id = _wamid()

        create_order_preview(
            business_id,
            phone,
            ORDER_MESSAGE,
            turn_message_id=message_id,
        )

        previews = _sole_pending_preview(phone)
        preview_id = previews[0].id

        # Second delivery of the SAME message identity.
        replay = create_order_preview(
            business_id,
            phone,
            ORDER_MESSAGE,
            turn_message_id=message_id,
        )

        assert replay["success"] is True

        assert _preview_state(preview_id) == {
            LEMONADE: 2
        }, "a replayed message must not add quantity again"

        assert len(_sole_pending_preview(phone)) == 1

        assert _ledger_rows(message_id) == [(
            message_id,
            build_order_preview_item_effect_key(LEMONADE),
        )]


def test_a_different_message_can_still_add_quantity():
    """
    A genuinely separate customer message must keep working. This is
    why the additive merge is guarded by turn identity instead of
    being replaced with max().
    """

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()

        first_message = _wamid()
        second_message = _wamid()

        create_order_preview(
            business_id,
            phone,
            ORDER_MESSAGE,
            turn_message_id=first_message,
        )

        previews = _sole_pending_preview(phone)
        preview_id = previews[0].id

        create_order_preview(
            business_id,
            phone,
            ORDER_MESSAGE,
            turn_message_id=second_message,
        )

        assert _preview_state(preview_id) == {
            LEMONADE: 4
        }

        assert len(_ledger_rows()) == 2


def test_additive_merge_into_an_existing_preview_is_guarded():
    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()

        preview_id = _seed_pending_preview(
            phone,
            [_item(LEMONADE, 2)],
        )

        message_id = _wamid()

        create_order_preview(
            business_id,
            phone,
            ORDER_MESSAGE,
            turn_message_id=message_id,
        )

        assert _preview_state(preview_id) == {
            LEMONADE: 4
        }

        create_order_preview(
            business_id,
            phone,
            ORDER_MESSAGE,
            turn_message_id=message_id,
        )

        assert _preview_state(preview_id) == {
            LEMONADE: 4
        }

        create_order_preview(
            business_id,
            phone,
            ORDER_MESSAGE,
            turn_message_id=_wamid(),
        )

        assert _preview_state(preview_id) == {
            LEMONADE: 6
        }


def test_without_a_turn_identity_the_pre_fix_arithmetic_is_unchanged():
    """
    Non-vacuity control.

    The very same merge, with no turn identity, still doubles the
    quantity. This proves the additive delta is real and observable,
    so the assertions above are guarding something and not passing
    because the merge became a no-op.
    """

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()

        preview_id = _seed_pending_preview(
            phone,
            [_item(LEMONADE, 2)],
        )

        create_order_preview(
            business_id,
            phone,
            ORDER_MESSAGE,
        )

        assert _preview_state(preview_id) == {
            LEMONADE: 4
        }

        create_order_preview(
            business_id,
            phone,
            ORDER_MESSAGE,
        )

        assert _preview_state(preview_id) == {
            LEMONADE: 6
        }

        assert _ledger_rows() == []


def test_replay_after_the_preview_was_consumed_creates_nothing():
    """
    A replay must never resurrect state the customer already moved on
    from. This message already built its preview once, so a later
    delivery reports the current state and writes nothing, even though
    no pending preview is left to merge into.
    """

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()
        message_id = _wamid()

        create_order_preview(
            business_id,
            phone,
            ORDER_MESSAGE,
            turn_message_id=message_id,
        )

        previews = _sole_pending_preview(phone)

        assert len(previews) == 1

        preview = previews[0]
        preview.status = "confirmed"
        db.session.commit()

        replay = create_order_preview(
            business_id,
            phone,
            ORDER_MESSAGE,
            turn_message_id=message_id,
        )

        assert replay["success"] is True
        assert replay.get("already_applied") is True
        assert replay["preview"]["id"] is None
        assert replay["preview"]["items"] == []

        assert _sole_pending_preview(phone) == [], (
            "a replayed message must not rebuild a "
            "preview the customer already left"
        )

        assert _ledger_rows(message_id) == [(
            message_id,
            build_order_preview_item_effect_key(LEMONADE),
        )]


def test_ledger_row_and_mutation_are_committed_together():
    """
    The ledger participates in the same transaction as the mutation.

    Rolled back: neither survives.
    Committed: both survive.
    """

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()

        preview_id = _seed_pending_preview(
            phone,
            [_item(LEMONADE, 2)],
        )

        message_id = _wamid()
        effect_key = build_order_preview_item_effect_key(LEMONADE)

        preview = db.session.get(PendingOrder, preview_id)

        items = json.loads(preview.items_json)
        items[0]["quantity"] = 4
        preview.items_json = json.dumps(items)

        assert claim_turn_effect(message_id, effect_key) is True

        db.session.rollback()

        assert _ledger_rows(message_id) == []
        assert _preview_state(preview_id) == {
            LEMONADE: 2
        }

        preview = db.session.get(PendingOrder, preview_id)

        items = json.loads(preview.items_json)
        items[0]["quantity"] = 4
        preview.items_json = json.dumps(items)

        assert claim_turn_effect(message_id, effect_key) is True

        db.session.commit()

        assert _ledger_rows(message_id) == [
            (message_id, effect_key)
        ]
        assert _preview_state(preview_id) == {
            LEMONADE: 4
        }


# ============================================================
# C. CONCURRENCY
# ============================================================

def test_concurrent_deliveries_of_one_message_apply_the_delta_once(
    racing_app,
):
    """
    Two workers, same wamid, real competing database connections.

    Before the fix both workers applied the additive delta and the
    quantity ended at 6. Exactly one may apply it, so it ends at 4.
    """

    with racing_app.app_context():
        db.create_all()

        phone = _new_phone()
        business_id = _seed_business_and_menu()

        preview_id = _seed_pending_preview(
            phone,
            [_item(LEMONADE, 2)],
        )

    message_id = _wamid()

    outcomes = {}
    errors = []
    start = threading.Barrier(2)

    def worker(name):
        try:
            with racing_app.app_context():
                start.wait(timeout=30)

                result = create_order_preview(
                    business_id,
                    phone,
                    ORDER_MESSAGE,
                    turn_message_id=message_id,
                )

                outcomes[name] = result.get("success")

                db.session.remove()
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    threads = [
        threading.Thread(target=worker, args=(name,))
        for name in ("worker-a", "worker-b")
    ]

    for thread in threads:
        thread.start()

    for thread in threads:
        thread.join(timeout=60)

    assert not errors, errors
    assert outcomes == {
        "worker-a": True,
        "worker-b": True,
    }

    with racing_app.app_context():
        assert _preview_state(preview_id) == {
            LEMONADE: 4
        }, "the additive delta must be applied at most once"

        assert _ledger_rows(message_id) == [(
            message_id,
            build_order_preview_item_effect_key(LEMONADE),
        )]

        db.session.remove()


def test_only_one_of_two_racing_claims_wins(
    racing_app,
):
    """
    The unique constraint, not a read, decides the winner, and the
    losing session stays usable.
    """

    with racing_app.app_context():
        db.create_all()

    message_id = _wamid()
    effect_key = "test.racing.claim"

    results = {}
    start = threading.Barrier(2)

    def worker(name):
        with racing_app.app_context():
            start.wait(timeout=30)

            results[name] = claim_turn_effect(
                message_id,
                effect_key,
            )

            # The caller owns the commit, exactly like
            # create_order_preview() and modify_pending_order().
            if results[name]:
                db.session.commit()

            # The losing session must still be able to work.
            if not results[name]:
                db.session.add(
                    TurnEffect(
                        message_id=f"{message_id}-{name}",
                        effect_key="test.after.loss",
                    )
                )
                db.session.commit()

            db.session.remove()

    threads = [
        threading.Thread(target=worker, args=(name,))
        for name in ("a", "b")
    ]

    for thread in threads:
        thread.start()

    for thread in threads:
        thread.join(timeout=60)

    assert sorted(results.values()) == [False, True]

    with racing_app.app_context():
        rows = _ledger_rows()

        db.session.remove()

    matching = [
        row for row in rows
        if row[0] == message_id
    ]

    assert matching == [(message_id, effect_key)]

    # The losing session kept working after the conflict.
    assert len([
        row for row in rows
        if row[1] == "test.after.loss"
    ]) == 1


def test_unrelated_integrity_error_is_not_swallowed():
    """
    Only the expected idempotency conflict is absorbed. Any other
    constraint violation must surface instead of being mistaken for
    "already applied".
    """

    with app.app_context():

        phone = _new_phone()
        customer_id = _preview_for(phone)

        conversation = Conversation(
            customer_id=customer_id,
            message=ORDER_MESSAGE,
            response=None,
        )

        with pytest.raises(IntegrityError):
            add_conversation_once(
                conversation,
                turn_message_id=_wamid(),
            )

        db.session.rollback()

        # The savepoint protected the session, so it still works.
        assert _conversations_for(phone) == []


# ============================================================
# D. execute_order_action(action="add_item") (M-B)
# ============================================================

def test_add_item_is_guarded_per_inbound_message():
    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()

        order_id = _seed_order(
            phone,
            [_item(LEMONADE, 2)],
        )

        order = _load_order(order_id)

        command = {
            "action": "add_item",
            "item_name": LEMONADE,
            "quantity": 2,
        }

        message_id = _wamid()

        first = execute_order_action(
            business_id,
            order,
            command,
            turn_message_id=message_id,
        )

        assert first["success"] is True
        assert _order_state(order_id) == [(LEMONADE, 4)]

        replay = execute_order_action(
            business_id,
            _load_order(order_id),
            command,
            turn_message_id=message_id,
        )

        assert replay["success"] is True
        assert _order_state(order_id) == [
            (LEMONADE, 4)
        ], "a replayed message must not re-add the delta"

        later = execute_order_action(
            business_id,
            _load_order(order_id),
            command,
            turn_message_id=_wamid(),
        )

        assert later["success"] is True
        assert _order_state(order_id) == [
            (LEMONADE, 6)
        ], "a different message must still change the quantity"

        assert _ledger_rows(message_id) == [(
            message_id,
            build_add_item_effect_key(order_id, LEMONADE),
        )]


def test_add_item_replay_does_not_append_a_second_line():
    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()

        order_id = _seed_order(
            phone,
            [_item(FRIES, 1)],
        )

        order = _load_order(order_id)

        command = {
            "action": "add_item",
            "item_name": LEMONADE,
            "quantity": 2,
        }

        message_id = _wamid()

        execute_order_action(
            business_id,
            order,
            command,
            turn_message_id=message_id,
        )

        assert _order_state(order_id) == [
            (FRIES, 1),
            (LEMONADE, 2),
        ]

        execute_order_action(
            business_id,
            _load_order(order_id),
            command,
            turn_message_id=message_id,
        )

        assert _order_state(order_id) == [
            (FRIES, 1),
            (LEMONADE, 2),
        ], "a replayed message must not append a second line"


def test_add_item_without_a_turn_identity_is_unchanged():
    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()

        order_id = _seed_order(
            phone,
            [_item(LEMONADE, 2)],
        )

        order = _load_order(order_id)

        command = {
            "action": "add_item",
            "item_name": LEMONADE,
            "quantity": 2,
        }

        execute_order_action(business_id, order, command)
        assert _order_state(order_id) == [(LEMONADE, 4)]

        execute_order_action(
            business_id,
            _load_order(order_id),
            command,
        )
        assert _order_state(order_id) == [(LEMONADE, 6)]

        assert _ledger_rows() == []


def test_modify_active_order_threads_the_turn_identity(monkeypatch):
    """
    The identity must survive the whole public path:
    modify_active_order -> execute_order_action.

    Only the LLM interpretation of the sentence is stubbed, because the
    sentence is not what is under test here. The ledger, the executor
    and the database are all real.
    """

    with app.app_context():

        monkeypatch.setattr(
            agent_tools,
            "interpret_order_request",
            lambda message, order: {
                "action": "add_item",
                "item_name": LEMONADE,
                "quantity": 2,
                "new_item_name": None,
            },
        )

        phone = _new_phone()
        business_id = _seed_business_and_menu()

        order_id = _seed_order(
            phone,
            [_item(LEMONADE, 2)],
        )

        message = f"add 2 {LEMONADE}"

        message_id = _wamid()

        modify_active_order(
            business_id,
            phone,
            message,
            turn_message_id=message_id,
        )

        assert _order_state(order_id) == [(LEMONADE, 4)]

        modify_active_order(
            business_id,
            phone,
            message,
            turn_message_id=message_id,
        )

        assert _order_state(order_id) == [
            (LEMONADE, 4)
        ]

        assert _ledger_rows(message_id) == [(
            message_id,
            build_add_item_effect_key(order_id, LEMONADE),
        )]


# ============================================================
# E. CONVERSATION PERSISTENCE (M-D)
# ============================================================

@pytest.fixture
def recording_agent(monkeypatch):
    """
    Replace only the LLM-facing agent call.

    run_customer_agent itself is the real production function, so the
    identity plumbing and the Conversation write are exercised for
    real.
    """

    seen = {}

    def fake_run_agent(
        business_id,
        phone,
        message,
        language="English",
        history=None,
        image_context=None,
        turn_message_id=None,
    ):
        seen["turn_message_id"] = turn_message_id
        seen["phone"] = phone
        seen["message"] = message

        return {
            "type": "response",
            "message": "Noted.",
        }

    monkeypatch.setattr(
        app_module,
        "run_agent",
        fake_run_agent,
    )

    return seen


def _business_ref(business_id):
    return type(
        "TurnIdempotencyBusinessRef",
        (),
        {"id": business_id},
    )()


def test_the_turn_identity_reaches_run_agent(recording_agent):
    with app.app_context():

        business_id = _seed_business_and_menu()
        phone = _new_phone()
        message_id = _wamid()

        app_module.run_customer_agent(
            _business_ref(business_id),
            phone,
            ORDER_MESSAGE,
            "TIDEM Customer",
            turn_message_id=message_id,
        )

        assert recording_agent["turn_message_id"] == message_id


def test_conversation_is_recorded_once_per_inbound_message(
    recording_agent,
):
    with app.app_context():

        business_id = _seed_business_and_menu()
        phone = _new_phone()
        message_id = _wamid()

        for _ in range(3):

            app_module.run_customer_agent(
                _business_ref(business_id),
                phone,
                ORDER_MESSAGE,
                "TIDEM Customer",
                turn_message_id=message_id,
            )

        rows = _conversations_for(phone)

        assert len(rows) == 1
        assert rows[0].whatsapp_message_id == message_id


def test_a_different_message_records_its_own_conversation(
    recording_agent,
):
    with app.app_context():

        business_id = _seed_business_and_menu()
        phone = _new_phone()

        for _ in range(2):

            app_module.run_customer_agent(
                _business_ref(business_id),
                phone,
                ORDER_MESSAGE,
                "TIDEM Customer",
                turn_message_id=_wamid(),
            )

        rows = _conversations_for(phone)

        assert len(rows) == 2
        assert len({
            row.whatsapp_message_id for row in rows
        }) == 2


def test_conversations_without_a_turn_identity_are_never_blocked(
    recording_agent,
):
    """
    Non-WhatsApp conversation creation must be untouched: a NULL
    identity never conflicts.
    """

    with app.app_context():

        business_id = _seed_business_and_menu()
        phone = _new_phone()

        for _ in range(3):

            app_module.run_customer_agent(
                _business_ref(business_id),
                phone,
                ORDER_MESSAGE,
                "TIDEM Customer",
            )

        rows = _conversations_for(phone)

        assert len(rows) == 3
        assert all(
            row.whatsapp_message_id is None
            for row in rows
        )


def test_fast_path_conversation_is_guarded_by_the_same_identity():
    with app.app_context():

        business_id = _seed_business_and_menu()
        phone = _new_phone()
        message_id = _wamid()

        for _ in range(2):

            app_module.save_fast_whatsapp_conversation(
                business_id=business_id,
                phone=phone,
                message="make it two",
                response_message="Done.",
                customer_name="TIDEM Customer",
                turn_message_id=message_id,
            )

        rows = _conversations_for(phone)

        assert len(rows) == 1
        assert rows[0].whatsapp_message_id == message_id


def test_concurrent_conversation_writes_yield_one_row(racing_app):
    with racing_app.app_context():
        db.create_all()

        phone = _new_phone()
        business_id = _seed_business_and_menu()
        customer_id = _preview_for(phone)

    message_id = _wamid()
    results = {}
    start = threading.Barrier(2)

    def worker(name):
        try:
            with racing_app.app_context():
                start.wait(timeout=30)

                results[name] = add_conversation_once(
                    Conversation(
                        customer_id=customer_id,
                        message=ORDER_MESSAGE,
                        response="Noted.",
                    ),
                    turn_message_id=message_id,
                )

                db.session.commit()
                db.session.remove()
        except Exception as exc:  # noqa: BLE001
            results[name] = repr(exc)

    threads = [
        threading.Thread(target=worker, args=(name,))
        for name in ("a", "b")
    ]

    for thread in threads:
        thread.start()

    for thread in threads:
        thread.join(timeout=60)

    assert sorted(results.values()) == [False, True]

    with racing_app.app_context():
        rows = (
            Conversation.query
            .filter_by(
                customer_id=customer_id,
                whatsapp_message_id=message_id,
            )
            .all()
        )

        assert len(rows) == 1

        db.session.remove()


# ============================================================
# F. EXISTING BEHAVIOR THAT MUST NOT CHANGE
# ============================================================

class _RecordingExecutor:

    def __init__(self):
        self.calls = []

    def submit(self, fn, *args, **kwargs):
        self.calls.append((fn, args, kwargs))
        return object()


@pytest.fixture
def webhook_client(monkeypatch):
    """
    Drive the REAL /webhook/whatsapp claim block.

    Only the signature check and the background executor are replaced
    so dispatch is observable without running a turn.
    """

    monkeypatch.setattr(
        app_module,
        "verify_whatsapp_webhook_signature",
        lambda: True,
    )

    monkeypatch.delenv("N8N_WEBHOOK_URL", raising=False)

    executor = _RecordingExecutor()

    monkeypatch.setattr(
        app_module,
        "WHATSAPP_EXECUTOR",
        executor,
    )

    app.config["TESTING"] = True

    with app.test_client() as client:
        yield client, executor


def _webhook_payload(message_id, body):
    # The production route only dispatches a text turn when the payload
    # carries a contact entry whose wa_id matches the sender.
    return {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messaging_product": "whatsapp",
                            "contacts": [
                                {
                                    "wa_id": "+229TIDEM",
                                    "profile": {
                                        "name": "TIDEM Customer"
                                    },
                                }
                            ],
                            "messages": [
                                {
                                    "id": message_id,
                                    "from": "+229TIDEM",
                                    "type": "text",
                                    "text": {
                                        "body": body
                                    },
                                }
                            ]
                        }
                    }
                ]
            }
        ]
    }


def test_completed_message_short_circuit_is_unchanged(webhook_client):
    client, executor = webhook_client

    with app.app_context():

        business_id = _seed_business_and_menu()
        message_id = _wamid()

        record = WhatsAppMessage(
            message_id=message_id,
            business_id=business_id,
            from_phone="+229TIDEM",
            status="completed",
            attempts=1,
        )
        db.session.add(record)
        db.session.commit()

    response = client.post(
        "/webhook/whatsapp",
        json=_webhook_payload(
            message_id,
            ORDER_MESSAGE,
        ),
    )

    assert response.status_code == 200
    assert executor.calls == [], (
        "a completed message must never be dispatched again"
    )


def test_failed_message_redelivery_still_dispatches(webhook_client):
    """
    Unchanged on purpose.

    A failed turn is still retried, which is exactly why the business
    effects had to become turn-idempotent.
    """

    client, executor = webhook_client

    with app.app_context():

        business_id = _seed_business_and_menu()
        message_id = _wamid()

        record = WhatsAppMessage(
            message_id=message_id,
            business_id=business_id,
            from_phone="+229TIDEM",
            status="failed",
            attempts=1,
            error="provider unavailable",
        )
        db.session.add(record)
        db.session.commit()

    response = client.post(
        "/webhook/whatsapp",
        json=_webhook_payload(
            message_id,
            ORDER_MESSAGE,
        ),
    )

    assert response.status_code == 200

    assert len(executor.calls) == 1
    assert executor.calls[0][0] is (
        app_module.process_whatsapp_message_async
    )
    assert message_id in executor.calls[0][1]


def test_payment_and_inventory_guards_are_unchanged():
    """
    Requirement: payment and inventory behavior must not change.
    """

    from services.inventory import reserve_inventory_for_order

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()

        order_id = _seed_order(
            phone,
            [_item(LEMONADE, 1)],
        )

        _seed_inventory_recipe(
            business_id,
            LEMONADE,
        )

        order = _load_order(order_id)

        first = reserve_inventory_for_order(order)

        second = reserve_inventory_for_order(order)

        assert first["success"] is True
        assert first.get("already_reserved") is False
        assert first.get("reservations"), (
            "the first reservation must actually reserve "
            "the configured recipe"
        )
        assert second["success"] is True
        assert second.get("already_reserved") is True
        assert second.get("reservations") == []

        order = _load_order(order_id)

        db.session.add(
            Payment(
                order_id=order.id,
                business_id=business_id,
                amount=900.0,
                status="Pending",
                transaction_id="TIDEM-TRANSACTION-1",
            )
        )
        db.session.commit()

        db.session.add(
            Payment(
                order_id=order.id,
                business_id=business_id,
                amount=900.0,
                status="Pending",
                transaction_id="TIDEM-TRANSACTION-2",
            )
        )

        with pytest.raises(IntegrityError):
            db.session.commit()

        db.session.rollback()


def test_non_whatsapp_call_sites_keep_their_previous_signature():
    """
    Every caller that is not driven by an inbound WhatsApp turn must
    keep working, and the new identity parameter must be optional.
    """

    from services.ai.agent import run_agent

    for function, parameter in (
        (app_module.run_customer_agent, "turn_message_id"),
        (run_agent, "turn_message_id"),
        (create_order_preview, "turn_message_id"),
        (modify_active_order, "turn_message_id"),
        (execute_order_action, "turn_message_id"),
    ):

        signature = inspect.signature(function)

        assert parameter in signature.parameters

        assert (
            signature.parameters[parameter].default is None
        ), f"{function.__name__}.{parameter} must be optional"


def test_the_http_order_modify_route_keeps_its_behavior():
    """
    backend/app.py calls execute_order_action with three positional
    arguments and is not subject to turn replay.
    """

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()

        order_id = _seed_order(
            phone,
            [_item(LEMONADE, 2)],
        )

        order = db.session.get(Order, order_id)

        command = {
            "action": "add_item",
            "item_name": LEMONADE,
            "quantity": 2,
        }

        # The exact call shape used by the HTTP route.
        first = order_executor.execute_order_action(
            business_id,
            order,
            command
        )

        second = order_executor.execute_order_action(
            business_id,
            order,
            command
        )

        assert first["success"] is True
        assert second["success"] is True

        assert _order_state(order_id) == [
            (LEMONADE, 6)
        ]


# ============================================================
# G. modify_pending_order ADD BRANCH (M-E)
# ============================================================
#
# modify_pending_order() is the third WhatsApp-reachable entry point
# that adds to a PendingOrder. It was reached from two call sites
# that both dropped the turn identity:
#
#   run_agent              -> modify_pending_order   (full path)
#   process_whatsapp_message_async
#     -> fast_whatsapp_response
#       -> modify_pending_order                        (fast path)
#
# Only the ADD branch is additive: the REMOVE branch is subtractive
# and the SET-QUANTITY branch is absolute, so replaying either is
# already harmless. Those two branches are deliberately left
# untouched, and a test pins that.
#
# These tests drive the real modify_pending_order(), the real
# run_agent() pending-modification boundary and the real
# fast_whatsapp_response() boundary.

MODIFY_ADD_MESSAGE = "add 2 lemonade"


def _add_to_pending(phone, preview_id, message_id, message=MODIFY_ADD_MESSAGE):
    business_id = _seed_business_and_menu()

    result = modify_pending_order(
        business_id,
        phone,
        message,
        "English",
        turn_message_id=message_id,
    )

    return result


def test_modify_pending_order_add_applies_the_delta_once():
    """
    A genuine first delivery still adds. This is the non-vacuity
    anchor for the tests below: without it, "the replay changed
    nothing" could mean the branch stopped working.
    """

    with app.app_context():

        phone = _new_phone()
        preview_id = _seed_pending_preview(
            phone,
            [_item(LEMONADE, 2)],
        )

        message_id = _wamid()

        result = _add_to_pending(
            phone,
            preview_id,
            message_id,
        )

        assert result is not None
        assert result["type"] == "response"

        assert _preview_state(preview_id) == {
            LEMONADE: 4
        }

        assert _ledger_rows(message_id) == [(
            message_id,
            build_order_preview_item_effect_key(LEMONADE),
        )]


def test_modify_pending_order_replay_does_not_add_again():
    """
    The confirmed hole, closed.

    Before the fix the same wamid delivered twice walked the pending
    preview 2 -> 4 -> 6. The second delivery must now be a no-op.
    """

    with app.app_context():

        phone = _new_phone()
        preview_id = _seed_pending_preview(
            phone,
            [_item(LEMONADE, 2)],
        )

        message_id = _wamid()

        first = _add_to_pending(phone, preview_id, message_id)

        assert first is not None
        assert _preview_state(preview_id) == {LEMONADE: 4}

        second = _add_to_pending(phone, preview_id, message_id)

        # The customer still gets a coherent answer.
        assert second is not None
        assert second["type"] == "response"

        assert _preview_state(preview_id) == {
            LEMONADE: 4
        }, "a replayed message must not add quantity again"

        assert _ledger_rows(message_id) == [(
            message_id,
            build_order_preview_item_effect_key(LEMONADE),
        )]


def test_modify_pending_order_different_message_can_add_again():
    """
    The guard keys on the message, not on the item. A second, real
    customer message asking for more lemonade must still work.
    """

    with app.app_context():

        phone = _new_phone()
        preview_id = _seed_pending_preview(
            phone,
            [_item(LEMONADE, 2)],
        )

        first_message = _wamid()
        second_message = _wamid()

        _add_to_pending(phone, preview_id, first_message)

        assert _preview_state(preview_id) == {LEMONADE: 4}

        _add_to_pending(phone, preview_id, second_message)

        assert _preview_state(preview_id) == {
            LEMONADE: 6
        }, "a different message must still change the quantity"

        assert len(_ledger_rows()) == 2


def test_modify_pending_order_replay_does_not_append_a_second_line():
    """
    The append form of the same additive effect is guarded too.

    "Fries" is not in the preview, so the first delivery appends a
    new line instead of growing an existing one.
    """

    with app.app_context():

        phone = _new_phone()
        preview_id = _seed_pending_preview(
            phone,
            [_item(LEMONADE, 2)],
        )

        message_id = _wamid()

        _add_to_pending(
            phone,
            preview_id,
            message_id,
            message="add 2 fries",
        )

        assert _preview_state(preview_id) == {
            LEMONADE: 2,
            FRIES: 2,
        }

        _add_to_pending(
            phone,
            preview_id,
            message_id,
            message="add 2 fries",
        )

        assert _preview_state(preview_id) == {
            LEMONADE: 2,
            FRIES: 2,
        }, "a replayed message must not append a second line"

        assert _ledger_rows(message_id) == [(
            message_id,
            build_order_preview_item_effect_key(FRIES),
        )]


def test_modify_pending_order_without_a_turn_identity_is_unchanged():
    """
    Non-vacuity control, and the behavior-preservation requirement.

    Without an identity the branch is not a WhatsApp turn and keeps
    the exact pre-fix arithmetic: 2 -> 4 -> 6, with no ledger rows.
    """

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()
        preview_id = _seed_pending_preview(
            phone,
            [_item(LEMONADE, 2)],
        )

        first = modify_pending_order(
            business_id,
            phone,
            MODIFY_ADD_MESSAGE,
            "English",
        )

        assert first is not None
        assert _preview_state(preview_id) == {LEMONADE: 4}

        second = modify_pending_order(
            business_id,
            phone,
            MODIFY_ADD_MESSAGE,
            "English",
        )

        assert second is not None
        assert _preview_state(preview_id) == {
            LEMONADE: 6
        }, "a caller with no turn identity must keep the old behavior"

        assert _ledger_rows() == []


def test_modify_pending_order_replay_does_not_clobber_a_later_change():
    """
    A delivery that lost every claim must write nothing at all.

    Re-serializing the row from its own (possibly stale) read would
    discard the change a later, different message committed.
    """

    with app.app_context():

        phone = _new_phone()
        preview_id = _seed_pending_preview(
            phone,
            [_item(LEMONADE, 2)],
        )

        replayed_message = _wamid()
        later_message = _wamid()

        _add_to_pending(phone, preview_id, replayed_message)

        assert _preview_state(preview_id) == {LEMONADE: 4}

        _add_to_pending(phone, preview_id, later_message)

        assert _preview_state(preview_id) == {LEMONADE: 6}

        before = _read_preview(preview_id)
        before_items_json = before.items_json
        before_total = float(before.total_price)

        _add_to_pending(phone, preview_id, replayed_message)

        # Snapshot the attributes first: _preview_state() below drops
        # the session these objects belong to.
        after = _read_preview(preview_id)
        after_items_json = after.items_json
        after_total = float(after.total_price)

        assert _preview_state(preview_id) == {
            LEMONADE: 6
        }, "a replay must not restore an older quantity"

        assert after_items_json == before_items_json
        assert after_total == before_total


def test_modify_pending_order_replay_survives_a_deleted_preview(
    monkeypatch,
):
    """
    Losing every claim must not depend on the row still existing.

    A pending order can be cancelled or deleted while a duplicate
    delivery is already in flight, after the turn has read the row but
    before it writes. The turn has nothing to write, so it must report
    what it can and return instead of raising.
    """

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()
        preview_id = _seed_pending_preview(
            phone,
            [_item(LEMONADE, 2)],
        )

        message_id = _wamid()

        _add_to_pending(phone, preview_id, message_id)

        assert _preview_state(preview_id) == {LEMONADE: 4}

        real_claim = agent.claim_turn_effect

        def claim_and_cancel(message_id_, effect_key):
            # Cancelled in the window the turn is already committed to
            # reporting on it.
            preview = db.session.get(PendingOrder, preview_id)
            db.session.delete(preview)
            db.session.commit()

            return real_claim(message_id_, effect_key)

        monkeypatch.setattr(
            agent,
            "claim_turn_effect",
            claim_and_cancel,
        )

        result = modify_pending_order(
            business_id,
            phone,
            MODIFY_ADD_MESSAGE,
            "English",
            turn_message_id=message_id,
        )

        monkeypatch.undo()

        assert result is not None
        assert result.get("type") == "response"

        db.session.remove()

        assert _read_preview(preview_id) is None
        assert _ledger_rows(message_id) == [(
            message_id,
            build_order_preview_item_effect_key(LEMONADE),
        )]


def test_modify_pending_order_remove_branch_claims_turn_effect():
    """
    Removing units from a pending preview is subtractive, so a
    replayed delivery of the same inbound message removes a second
    time. The remove branch is therefore claimed against the turn
    effect ledger, exactly like the additive branch.

    This replaces the previous test, which pinned the unguarded
    behaviour: a WhatsApp retry really did take a second unit.
    """

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()
        preview_id = _seed_pending_preview(
            phone,
            [_item(LEMONADE, 4)],
        )

        message_id = _wamid()

        modify_pending_order(
            business_id,
            phone,
            "enleve 1 lemonade",
            "English",
            turn_message_id=message_id,
        )

        assert _preview_state(preview_id) == {LEMONADE: 3}

        modify_pending_order(
            business_id,
            phone,
            "enleve 1 lemonade",
            "English",
            turn_message_id=message_id,
        )

        assert _preview_state(preview_id) == {
            LEMONADE: 3
        }, "a replayed remove must not take a second unit"

        assert _ledger_rows(message_id) == [(
            message_id,
            build_remove_item_from_preview_effect_key(
                LEMONADE,
                1,
            ),
        )]


def test_modify_pending_order_distinct_remove_messages_still_apply():
    """
    Turn-level idempotency must only suppress replays of one
    inbound message. A genuinely different follow-up request to
    remove more units has a different requested quantity and must
    still be applied.
    """

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()
        preview_id = _seed_pending_preview(
            phone,
            [_item(LEMONADE, 4)],
        )

        modify_pending_order(
            business_id,
            phone,
            "enleve 1 lemonade",
            "English",
            turn_message_id=_wamid(),
        )

        assert _preview_state(preview_id) == {LEMONADE: 3}

        modify_pending_order(
            business_id,
            phone,
            "enleve 1 lemonade",
            "English",
            turn_message_id=_wamid(),
        )

        assert _preview_state(preview_id) == {LEMONADE: 2}, (
            "a second, different remove request still applies"
        )


def test_modify_pending_order_set_quantity_branch_is_unchanged():
    """
    The set-quantity branch is an absolute assignment, so replaying
    it is already idempotent and is not guarded.
    """

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()
        preview_id = _seed_pending_preview(
            phone,
            [_item(LEMONADE, 4)],
        )

        message_id = _wamid()

        for _ in range(2):

            modify_pending_order(
                business_id,
                phone,
                "mets 2 lemonade",
                "English",
                turn_message_id=message_id,
            )

        assert _preview_state(preview_id) == {LEMONADE: 2}

        assert _ledger_rows() == []


def test_modify_pending_order_ledger_row_commits_with_the_mutation(
    monkeypatch,
):
    """
    Transaction boundary.

    The claim is only flushed, so the ledger row and the quantity
    change become durable together or not at all.

    A turn that fails after mutating but before committing is the real
    risk: if the ledger row survived that rollback, the retry would see
    its own record and skip the mutation, silently losing the
    customer's request. So both directions are checked.
    """

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()
        preview_id = _seed_pending_preview(
            phone,
            [_item(LEMONADE, 2)],
        )

        message_id = _wamid()

        def fail_commit(self, *args, **kwargs):
            raise RuntimeError(
                "simulated failure after the mutation"
            )

        # Seeded first: the patch must only affect the turn.
        monkeypatch.setattr(Session, "commit", fail_commit)

        with pytest.raises(RuntimeError):

            modify_pending_order(
                business_id,
                phone,
                MODIFY_ADD_MESSAGE,
                "English",
                turn_message_id=message_id,
            )

        db.session.rollback()

        monkeypatch.undo()

        assert _ledger_rows(message_id) == [], (
            "a rolled-back turn must not leave an "
            "'already applied' ledger row behind"
        )

        assert _preview_state(preview_id) == {
            LEMONADE: 2
        }

        # Committed: both survive.
        _add_to_pending(phone, preview_id, message_id)

        assert _ledger_rows(message_id) == [(
            message_id,
            build_order_preview_item_effect_key(LEMONADE),
        )]

        assert _preview_state(preview_id) == {LEMONADE: 4}


def test_modify_pending_order_concurrent_deliveries_apply_the_delta_once(
    racing_app,
):
    """
    Two workers, same wamid, real competing database connections.

    Before the fix both workers applied the additive delta and the
    quantity ended at 6. Exactly one may apply it, so it ends at 4.
    """

    with racing_app.app_context():
        db.create_all()

        phone = _new_phone()
        business_id = _seed_business_and_menu()

        preview_id = _seed_pending_preview(
            phone,
            [_item(LEMONADE, 2)],
        )

    message_id = _wamid()

    outcomes = {}
    errors = []
    start = threading.Barrier(2)

    def worker(name):
        try:
            with racing_app.app_context():
                start.wait(timeout=30)

                result = modify_pending_order(
                    business_id,
                    phone,
                    MODIFY_ADD_MESSAGE,
                    "English",
                    turn_message_id=message_id,
                )

                outcomes[name] = result is not None

                db.session.remove()
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    threads = [
        threading.Thread(target=worker, args=(name,))
        for name in ("worker-a", "worker-b")
    ]

    for thread in threads:
        thread.start()

    for thread in threads:
        thread.join(timeout=60)

    assert not errors, errors
    assert outcomes == {
        "worker-a": True,
        "worker-b": True,
    }

    with racing_app.app_context():
        assert _preview_state(preview_id) == {
            LEMONADE: 4
        }, "the additive delta must be applied at most once"

        assert _ledger_rows(message_id) == [(
            message_id,
            build_order_preview_item_effect_key(LEMONADE),
        )]

        db.session.remove()



def test_two_different_pending_mutations_survive_cas_retry(
    racing_app,
    monkeypatch,
):
    """
    Deterministically reproduce the pending-order CAS retry race.

    Worker A claims its own turn effect, then its first PendingOrder
    CAS is forced to lose. The production code must roll back that
    turn-effect reservation.

    Worker B then commits its legitimate mutation.

    Worker A retries against the fresh revision, reclaims its turn
    effect, and successfully applies its own mutation.

    Final quantity must contain both legitimate messages.
    """

    with racing_app.app_context():
        db.create_all()

        phone = _new_phone()
        business_id = _seed_business_and_menu()

        preview_id = _seed_pending_preview(
            phone,
            [_item(LEMONADE, 2)],
        )

        db.session.remove()

    message_a = _wamid()
    message_b = _wamid()

    import models.pending_order as pending_order_module

    pending_order_model = pending_order_module.PendingOrder
    query_type = type(pending_order_model.query)
    original_update = query_type.update

    original_claim = agent.claim_turn_effect

    state_lock = threading.Lock()
    thread_state = threading.local()

    a_first_cas_lost = threading.Event()
    b_finished = threading.Event()

    def patched_claim(message_id, effect_key, session=None):
        """
        Let worker A pause on its retry claim until worker B has
        committed. This guarantees A retries against B's revision.
        """
        worker = getattr(thread_state, "worker", None)
        claim_count = getattr(thread_state, "claim_count", 0)

        if worker == "A":
            thread_state.claim_count = claim_count + 1

            if thread_state.claim_count >= 2:
                if not b_finished.wait(timeout=30):
                    raise AssertionError(
                        "worker B did not finish before worker A retry"
                    )

        return original_claim(
            message_id,
            effect_key,
            session=session,
        )

    def patched_update(self, *args, **kwargs):
        """
        Force only worker A's first PendingOrder CAS to lose.

        Returning 0 without executing SQL is intentional: it lets A
        immediately roll back its transaction, releasing any SQLite
        write lock before B runs.
        """
        worker = getattr(thread_state, "worker", None)
        forced = getattr(thread_state, "forced_cas_loss", False)

        entity = None
        try:
            for description in self.column_descriptions:
                candidate = description.get("entity")
                if candidate is not None:
                    entity = candidate
                    break
        except Exception:
            entity = None

        if (
            worker == "A"
            and not forced
            and entity is pending_order_model
        ):
            thread_state.forced_cas_loss = True
            a_first_cas_lost.set()
            return 0

        return original_update(self, *args, **kwargs)

    monkeypatch.setattr(agent, "claim_turn_effect", patched_claim)
    monkeypatch.setattr(query_type, "update", patched_update)

    outcomes = {}
    errors = []

    def worker_a():
        try:
            with racing_app.app_context():
                thread_state.worker = "A"
                thread_state.claim_count = 0
                thread_state.forced_cas_loss = False

                result = modify_pending_order(
                    business_id,
                    phone,
                    MODIFY_ADD_MESSAGE,
                    "English",
                    turn_message_id=message_a,
                )

                outcomes["worker-a"] = result is not None
                db.session.remove()

        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    def worker_b():
        try:
            with racing_app.app_context():
                thread_state.worker = "B"
                thread_state.claim_count = 0
                thread_state.forced_cas_loss = False

                if not a_first_cas_lost.wait(timeout=30):
                    raise AssertionError(
                        "worker A never reached the forced CAS collision"
                    )

                result = modify_pending_order(
                    business_id,
                    phone,
                    MODIFY_ADD_MESSAGE,
                    "English",
                    turn_message_id=message_b,
                )

                outcomes["worker-b"] = result is not None
                db.session.remove()

        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))
        finally:
            b_finished.set()

    threads = [
        threading.Thread(target=worker_a),
        threading.Thread(target=worker_b),
    ]

    for thread in threads:
        thread.start()

    for thread in threads:
        thread.join(timeout=60)

    assert not errors, errors

    assert outcomes == {
        "worker-a": True,
        "worker-b": True,
    }

    with racing_app.app_context():
        assert _preview_state(preview_id) == {
            LEMONADE: 6
        }, (
            "both different WhatsApp messages must survive the "
            "CAS collision and retry"
        )

        expected_effect = build_order_preview_item_effect_key(
            LEMONADE
        )

        assert _ledger_rows(message_a) == [
            (message_a, expected_effect)
        ]

        assert _ledger_rows(message_b) == [
            (message_b, expected_effect)
        ]

        db.session.remove()



# ============================================================
# H. IDENTITY PROPAGATION INTO THIS PATH
# ============================================================

def test_run_agent_threads_the_turn_identity_into_pending_modification():
    """
    Full path: run_agent -> modify_pending_order.

    run_agent is driven for real. Only the LLM is out of scope here,
    because "add 2 lemonade" is answered locally before the LLM is
    ever consulted.
    """

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()
        preview_id = _seed_pending_preview(
            phone,
            [_item(LEMONADE, 2)],
        )

        message_id = _wamid()

        first = run_agent(
            business_id,
            phone,
            MODIFY_ADD_MESSAGE,
            language="English",
            turn_message_id=message_id,
        )

        assert first is not None
        assert _preview_state(preview_id) == {LEMONADE: 4}

        run_agent(
            business_id,
            phone,
            MODIFY_ADD_MESSAGE,
            language="English",
            turn_message_id=message_id,
        )

        assert _preview_state(preview_id) == {
            LEMONADE: 4
        }, "run_agent must not drop the identity on the way in"


def test_fast_whatsapp_response_threads_the_turn_identity():
    """
    Fast path: process_whatsapp_message_async
             -> fast_whatsapp_response
             -> modify_pending_order.
    """

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()
        preview_id = _seed_pending_preview(
            phone,
            [_item(LEMONADE, 2)],
        )

        message_id = _wamid()

        first = app_module.fast_whatsapp_response(
            business_id,
            phone,
            MODIFY_ADD_MESSAGE,
            turn_message_id=message_id,
        )

        assert first is not None
        assert _preview_state(preview_id) == {LEMONADE: 4}

        app_module.fast_whatsapp_response(
            business_id,
            phone,
            MODIFY_ADD_MESSAGE,
            turn_message_id=message_id,
        )

        assert _preview_state(preview_id) == {
            LEMONADE: 4
        }, "the fast path must not drop the identity"


def test_the_fast_path_signature_keeps_the_identity_optional():
    """
    fast_whatsapp_response is called from the worker with the wamid
    and may be called from anywhere without one.
    """

    for function in (
        app_module.fast_whatsapp_response,
        modify_pending_order,
    ):

        signature = inspect.signature(function)

        assert "turn_message_id" in signature.parameters

        assert (
            signature.parameters["turn_message_id"].default is None
        ), f"{function.__name__}.turn_message_id must be optional"


# ============================================================
# I. STATE MUTATION vs CUSTOMER RESPONSE
# ============================================================

def _orders_for_phone(phone):
    return Order.query.filter_by(
        customer_phone=phone,
    ).all()


def test_confirmed_order_is_not_reported_as_failed_when_the_reply_fails(
    monkeypatch,
):
    """
    defect:
        confirm_pending_order() and build_tool_response() shared one
        try/except in run_agent(). A failure in the second step was
        reported to the customer as "I couldn't confirm the order
        right now. Please try again." even though the first step had
        already committed the Order and marked the preview confirmed.

        The customer was told to retry, and the retry created a
        second order for the same basket.

    Confirmed reproduction, before the fix:
        orders before         -> 0
        response              -> "I couldn't confirm the order ..."
        orders after          -> 1

    run_agent is driven for real. The only stub is the response
    builder, which is the step under test, and the DEMO- phone takes
    the simulated-payment path so no payment provider is contacted.
    """

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()
        _seed_inventory_recipe(business_id, LEMONADE)
        _seed_pending_preview(
            phone,
            [_item(LEMONADE, 1)],
        )

        assert _orders_for_phone(phone) == []

        def exploding_build(*args, **kwargs):
            raise RuntimeError(
                "response builder exploded"
            )

        monkeypatch.setattr(
            agent,
            "build_tool_response",
            exploding_build,
        )

        response = run_agent(
            business_id,
            phone,
            "yes please confirm my order",
            language="English",
        )

        # The order really was created.
        assert len(
            _orders_for_phone(phone)
        ) == 1

        # The customer must not be told the confirmation failed.
        message = (response or {}).get("message") or ""

        assert "couldn't confirm" not in message.lower()
        assert "try again" not in message.lower()
        assert "confirmed" in message.lower()


def test_a_failed_confirmation_still_reports_that_nothing_happened(
    monkeypatch,
):
    """
    The inverse must hold: when the mutation itself fails, the
    customer is told the confirmation did not happen and no order
    exists. This keeps the fixed wording honest in both directions.
    """

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()
        _seed_pending_preview(
            phone,
            [_item(LEMONADE, 1)],
        )

        def failing_confirm(*args, **kwargs):
            raise RuntimeError(
                "confirmation failed"
            )

        monkeypatch.setattr(
            agent,
            "confirm_pending_order",
            failing_confirm,
        )

        response = run_agent(
            business_id,
            phone,
            "yes please confirm my order",
            language="English",
        )

        assert _orders_for_phone(phone) == []

        message = (response or {}).get("message") or ""

        assert "couldn't confirm" in message.lower()


class _OfflineProvider:
    """
    A provider that answers locally and never leaves the process.

    Only the deterministic wording is exercised here; the point of
    these tests is the state mutation, not the prose.
    """

    provider_name = "offline"

    def generate(self, *args, **kwargs):
        return "OK"

    def analyze_image(self, *args, **kwargs):
        return "OK"


def _offline_provider(*args, **kwargs):
    return _OfflineProvider()


def _interactions_for(phone):
    business_id = _seed_business_and_menu()

    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=phone,
    ).first()

    if not customer:
        return []

    return (
        CustomerInteraction.query
        .filter_by(customer_id=customer.id)
        .all()
    )


def _preference_strength(phone, preference_value):
    business_id = _seed_business_and_menu()

    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=phone,
    ).first()

    if not customer:
        return None

    preference = (
        CustomerPreference.query
        .filter_by(
            customer_id=customer.id,
            preference_value=preference_value,
        )
        .first()
    )

    if not preference:
        return None

    return int(preference.strength or 0)


def _seed_customer(phone):
    business_id = _seed_business_and_menu()
    _preview_for(phone)

    return business_id


def test_replayed_message_does_not_inflate_preference_strength(
    monkeypatch,
):
    """
    defect:
        run_agent() called learn_explicit_customer_preference() before
        any turn-effect claim. Learning a preference the customer
        already expressed increments its strength, so a redelivered
        WhatsApp message strengthened the preference a second time
        although the customer had said nothing new.

        Confirmed reproduction, before the fix:
            strength after first delivery  -> 1
            strength after redelivery      -> 2
    """

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_customer(phone)

        # Keep the turn local and offline.
        monkeypatch.setattr(
            agent,
            "OpenAIProvider",
            _offline_provider,
        )

        message_id = _wamid()

        for _ in range(2):

            run_agent(
                business_id,
                phone,
                "i love shawarma",
                language="English",
                turn_message_id=message_id,
            )

        assert _preference_strength(
            phone,
            "shawarma",
        ) == 1, (
            "a redelivered message must not strengthen the "
            "preference again"
        )


def test_a_new_message_still_strengthens_the_preference():
    """
    The guard must only suppress replays of one inbound message. A
    genuinely new message that repeats the preference is the
    customer reinforcing it, and must still be learned.
    """

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_customer(phone)

        agent.OpenAIProvider = _offline_provider

        for _ in range(2):

            run_agent(
                business_id,
                phone,
                "i love shawarma",
                language="English",
                turn_message_id=_wamid(),
            )

        assert _preference_strength(
            phone,
            "shawarma",
        ) == 2


def test_replayed_message_does_not_duplicate_the_interaction_log(
    monkeypatch,
):
    """
    defect:
        save_customer_interaction() appended a row unconditionally.
        The interaction history feeds the relationship stage and the
        recommendation prompts, so a redelivered feedback message
        was counted twice.

        Only the response builder is stubbed. The write itself is the
        behaviour under test.
    """

    with app.app_context():

        phone = _new_phone()
        business_id = _seed_business_and_menu()
        _preview_for(phone)

        # "c'est carre" is casual French feedback, resolved locally.
        monkeypatch.setattr(
            agent,
            "OpenAIProvider",
            _offline_provider,
        )
        message_id = _wamid()

        for _ in range(2):

            run_agent(
                business_id,
                phone,
                "c'est carre",
                language="French",
                turn_message_id=message_id,
            )

        interactions = _interactions_for(phone)

        assert len(interactions) == 1, (
            "a redelivered message must not append the same "
            "interaction twice"
        )
