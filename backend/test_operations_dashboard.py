"""
Phase 1.4 — restaurant operations dashboard: focused tests.

The dashboard's whole claim is that it reports what is actually in
this restaurant's database. So the tests are arranged around ways
that claim could be false:

  A  It renders, and it renders for a restaurant with nothing in it.
  B  Today's numbers come from today's rows, and the day boundary is
     the one the service states out loud.
  C  Revenue counts a paid, uncancelled order once, and never counts
     an unpaid, failed or cancelled one.
  D  Legacy rows written before the order lifecycle are on the board,
     in the column their status actually means.
  E  The board groups by lifecycle state and the cards carry real
     values — and nothing sensitive.
  F  Attention appears only for conditions that exist, and the
     conditions it declines to invent are reported as missing.
  G  One failing widget does not take the page down.
  H  Tenant isolation: another restaurant's orders, customers, revenue
     and alerts are invisible, and guessing an id changes nothing.
  I  The workspace navigation links to pages that exist.
  J  The query count is bounded: the board does not fan out per order.
  K  The live endpoint is the same tenant-scoped data as the page.

No test contacts a language model, a payment provider or a printer.
"""

import re
from datetime import datetime, timedelta, timezone

import pytest

from app import app as flask_app
from database.db import db

from models.business import Business
from models.conversation import Conversation
from models.customer import Customer
from models.ingredient import Ingredient
from models.inventory_reservation import InventoryReservation
from models.order import Order
from models.order_item import OrderItem
from models.order_notification import OrderNotification
from models.user import User

from services.dashboard import service as dashboard
from services.orders.lifecycle import (
    STATUS_ACCEPTED,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_DELIVERED,
    STATUS_NEW,
    STATUS_OUT_FOR_DELIVERY,
    STATUS_PICKED_UP,
    STATUS_PREPARING,
    STATUS_READY,
    STATUS_READY_FOR_PICKUP,
)


# ============================================================
# FIXTURES
# ============================================================

_counter = {"n": 0}


def _suffix():
    _counter["n"] += 1
    return f"{_counter['n']}"


@pytest.fixture(autouse=True)
def context():
    """
    Every test runs inside an app context with a clean session.
    """

    flask_app.config.update(TESTING=True)

    with flask_app.app_context():
        db.session.remove()
        try:
            yield
        finally:
            db.session.rollback()
            db.session.remove()


def _seed_tenant(prefix="ops", **config):
    username = f"ops_{prefix}_{_suffix()}"

    user = User(username=username, email=f"{username}@example.test")
    user.set_password("test-password")

    db.session.add(user)
    db.session.flush()

    business = Business(
        name=f"OPS {prefix} Restaurant {_suffix()}",
        business_type="Restaurant",
        owner_id=user.id,
    )

    for key, value in config.items():
        setattr(business, key, value)

    db.session.add(business)
    db.session.commit()

    return business


def _seed_order(
    business,
    status=STATUS_NEW,
    payment_status="Paid",
    total=2500.0,
    customer_name="Ama Kossi",
    customer_phone="+229 90 12 34 56",
    created_at=None,
    fulfillment_method="DELIVERY",
    items=(("Jollof Rice", 2, 1250.0),),
):
    order = Order(
        business_id=business.id,
        customer_name=customer_name,
        customer_phone=customer_phone,
        total_price=total,
        status=status,
        payment_status=payment_status,
        fulfillment_method=fulfillment_method,
    )

    if created_at is not None:
        order.created_at = created_at

    db.session.add(order)
    db.session.flush()

    for name, quantity, price in items:

        db.session.add(OrderItem(
            order_id=order.id,
            name=name,
            quantity=quantity,
            price=price,
            subtotal=quantity * price,
        ))

    db.session.commit()

    return order


def _seed_unconstrained_status_order(business, status):
    """
    Create an order whose status the CHECK constraint does not permit.

    Some tests need a row whose status is outside the vocabulary the
    database now enforces, because the dashboard has to survive one:
    the constraint is added by a *migration*, so any row written before
    that migration ran is still there afterwards, and a status from a
    future release, or a value a previous release wrote, is exactly
    what the board has to keep showing.

    Inserting such a row through the ORM cannot work on a database that
    enforces the constraint — PostgreSQL raises CheckViolation. That is
    the constraint working correctly, not the test being unreasonable.
    The way such a row exists in production is that it was written when
    nothing forbade it, so it is produced here the same way: with the
    constraint dropped for the duration of the insert and restored
    immediately afterwards, leaving the schema exactly as it was.

    On a backend with no such constraint (SQLite never gets one from
    this migration) this is an ordinary insert.
    """

    from sqlalchemy import text

    constraint = "ck_order_status_canonical"

    def _constraint_exists(conn):
        return any(
            row[0] == constraint
            for row in conn.execute(
                text(
                    "SELECT conname FROM pg_constraint "
                    "WHERE conrelid = '\"order\"'::regclass"
                )
            )
        ) if db.engine.dialect.name == "postgresql" else False

    if db.engine.dialect.name == "postgresql":
        with db.engine.begin() as conn:
            if _constraint_exists(conn):
                conn.execute(
                    text(
                        f'ALTER TABLE "order" '
                        f'DROP CONSTRAINT "{constraint}"'
                    )
                )

    try:
        order = _seed_order(business, status=status)
    finally:
        if db.engine.dialect.name == "postgresql":
            with db.engine.begin() as conn:
                if _constraint_exists(conn):
                    from upgrade_phase1_operations_schema import (
                        CANONICAL_STATUSES,
                        LEGACY_STATUSES,
                        STATUS_CHECK_NAME,
                        _check_constraint_sql,
                    )

                    conn.execute(
                        text(
                            f'ALTER TABLE "order" ADD CONSTRAINT '
                            f'"{STATUS_CHECK_NAME}" '
                            + _check_constraint_sql(
                                CANONICAL_STATUSES + LEGACY_STATUSES
                            )
                        )
                    )

    return order


def _seed_conversation(business, name="Ama Kossi", message="I want jollof"):
    customer = Customer(
        name=name,
        phone=f"+229 {7 + _counter['n']} 00 00 00",
        business_id=business.id,
    )

    db.session.add(customer)
    db.session.flush()

    conversation = Conversation(
        customer_id=customer.id,
        message=message,
        response="One jollof rice, coming up.",
    )

    db.session.add(conversation)
    db.session.commit()

    return customer, conversation


def _login(user):
    client = flask_app.test_client()

    with client.session_transaction() as session:
        session["user_id"] = user.id

    return client


def _hours_ago(hours):
    """
    A UTC timestamp `hours` in the past, as a *naive* UTC value.

    Correct for `created_at` and `paid_at`, which are plain
    `db.DateTime` and therefore store naive UTC. It must not be used
    for the lifecycle status columns (`accepted_at`, `preparing_at`,
    ...), which are `DateTime(timezone=True)` — use `_aware_hours_ago`
    for those. Writing a naive value into a `timestamptz` column makes
    PostgreSQL read it in the session time zone instead of as UTC, so
    the row silently lands hours away from where the test meant it.
    """

    return datetime.now(timezone.utc).replace(
        tzinfo=None
    ) - timedelta(hours=hours)


def _aware_hours_ago(hours):
    """
    A UTC timestamp `hours` in the past, as an *aware* UTC value.

    This is what production writes into the status columns
    (`services.orders.state._stamp_status_time` stamps `utcnow()`),
    so it is what the lifecycle columns must be given in a test too.
    """

    return datetime.now(timezone.utc) - timedelta(hours=hours)


def _cards(board):
    """
    Every card on the board, keyed by canonical status.
    """

    return {
        column["key"]: column["orders"]
        for column in board["columns"]
    }


def _query_counter():
    """
    Count the SQL a block of work issues.

    The dashboard's promise is a bounded number of queries regardless
    of how many orders there are, so the assertion is on the count,
    not on the shape of any one statement.
    """

    from sqlalchemy import event

    from database.db import db as database

    statements = []

    def record(_conn, _cursor, statement, *_rest):
        statements.append(statement)

    engine = database.engine

    event.listen(engine, "before_cursor_execute", record)

    try:
        yield statements

    finally:
        event.remove(engine, "before_cursor_execute", record)


# ============================================================
# A. IT RENDERS
# ============================================================

class TestDashboardRenders:

    def test_the_dashboard_renders_for_a_new_restaurant(
        self, client=None
    ):
        """
        A restaurant with no orders, no customers and no alerts must
        still get a page, and the page must say so rather than showing
        zeros as though they were findings.
        """

        business = _seed_tenant("empty")
        owner = User.query.get(business.owner_id)

        response = _login(owner).get(f"/business/{business.id}")

        assert response.status_code == 200

        body = response.get_data(as_text=True)

        assert "Ops dashboard" in body or "Operations" in body
        assert "Open right now" in body
        assert "Nothing needs you right now" in body
        assert (
            "Your first order or" in body
        ), "an empty restaurant must be told what will appear here"

    def test_the_page_carries_no_fake_numbers(self):
        """
        With no rows at all, no metric may show a nonzero figure.
        """

        business = _seed_tenant("blank")
        owner = User.query.get(business.owner_id)

        body = _login(owner).get(
            f"/business/{business.id}"
        ).get_data(as_text=True)

        metrics = dashboard.today_metrics(business.id)

        assert metrics["orders"] == 0
        assert metrics["revenue"] == 0.0
        assert metrics["active_customers"] == 0

        assert dashboard.live_board(business.id)["total"] == 0
        assert dashboard.recent_activity(business.id) == []

    def test_the_dashboard_names_its_time_boundary(self):
        """
        The page states that today's figures are a UTC day rather than
        implying it knows the restaurant's local time.
        """

        business = _seed_tenant("tz")
        owner = User.query.get(business.owner_id)

        body = _login(owner).get(
            f"/business/{business.id}"
        ).get_data(as_text=True)

        assert "UTC" in body

    def test_no_page_crash_leaks_a_traceback(self):
        business = _seed_tenant("clean")
        owner = User.query.get(business.owner_id)

        body = _login(owner).get(
            f"/business/{business.id}"
        ).get_data(as_text=True)

        assert "Traceback" not in body


# ============================================================
# B + C. TODAY AND REVENUE
# ============================================================

class TestTodayMetrics:

    def test_only_todays_orders_are_counted(self):
        business = _seed_tenant("today")

        _seed_order(business, total=1000.0)
        _seed_order(business, total=2000.0)
        _seed_order(
            business, total=500.0, created_at=_hours_ago(30)
        )

        metrics = dashboard.today_metrics(business.id)

        assert metrics["orders"] == 2

    def test_revenue_counts_paid_uncancelled_orders_once(self):
        business = _seed_tenant("revenue")

        _seed_order(business, total=1000.0, payment_status="Paid")
        _seed_order(business, total=2000.0, payment_status="Paid")

        metrics = dashboard.today_metrics(business.id)

        assert metrics["revenue"] == 3000.0
        assert metrics["paid_orders"] == 2

    @pytest.mark.parametrize(
        "payment_status",
        ["Unpaid", "Pending", "Failed", "Refunded"],
    )
    def test_unpaid_orders_are_never_revenue(self, payment_status):
        business = _seed_tenant(f"rev-{payment_status.lower()}")

        _seed_order(
            business, total=5000.0,
            payment_status=payment_status,
        )

        metrics = dashboard.today_metrics(business.id)

        assert metrics["revenue"] == 0.0

    @pytest.mark.parametrize(
        "status", [STATUS_CANCELLED, "Cancelled", "canceled"]
    )
    def test_a_cancelled_paid_order_is_not_revenue(self, status):
        business = _seed_tenant("cancelled")

        _seed_order(
            business, total=7500.0,
            status=status, payment_status="Paid",
        )

        metrics = dashboard.today_metrics(business.id)

        assert metrics["revenue"] == 0.0
        assert metrics["closed_orders"] == 1

    def test_a_completed_paid_order_is_revenue(self):
        business = _seed_tenant("completed")

        _seed_order(
            business, total=4200.0,
            status=STATUS_COMPLETED, payment_status="Paid",
        )

        assert dashboard.today_metrics(
            business.id
        )["revenue"] == 4200.0

    def test_open_and_closed_counts_agree_with_the_rows(self):
        business = _seed_tenant("counts")

        _seed_order(business)
        _seed_order(business, status=STATUS_PREPARING)
        _seed_order(business, status=STATUS_COMPLETED)
        _seed_order(business, status=STATUS_CANCELLED)

        metrics = dashboard.today_metrics(business.id)

        assert metrics["orders"] == 4
        assert metrics["closed_orders"] == 2
        assert metrics["open_orders"] == 2

    def test_customer_activity_is_counted_from_conversations(self):
        business = _seed_tenant("customers")

        _seed_conversation(business, name="One")
        _seed_conversation(business, name="Two")

        metrics = dashboard.today_metrics(business.id)

        assert metrics["messages"] == 2
        assert metrics["active_customers"] == 2

    def test_yesterdays_conversations_are_not_todays_activity(self):
        business = _seed_tenant("yesterday")

        _customer, conversation = _seed_conversation(business)

        conversation.created_at = _hours_ago(30)
        db.session.commit()

        metrics = dashboard.today_metrics(business.id)

        assert metrics["messages"] == 0
        assert metrics["active_customers"] == 0


# ============================================================
# D + E. THE BOARD
# ============================================================

class TestLiveBoard:

    def test_orders_are_grouped_by_lifecycle_state(self):
        business = _seed_tenant("grouping")

        _seed_order(business, status=STATUS_NEW, customer_name="A")
        _seed_order(business, status=STATUS_NEW, customer_name="B")
        _seed_order(business, status=STATUS_ACCEPTED, customer_name="C")
        _seed_order(business, status=STATUS_PREPARING, customer_name="D")
        _seed_order(business, status=STATUS_READY, customer_name="E")
        _seed_order(
            business, status=STATUS_OUT_FOR_DELIVERY, customer_name="F"
        )

        board = dashboard.live_board(business.id)

        counts = {
            column["key"]: len(column["orders"])
            for column in board["columns"]
        }

        assert counts[STATUS_NEW] == 2
        assert counts[STATUS_ACCEPTED] == 1
        assert counts[STATUS_PREPARING] == 1
        assert counts[STATUS_READY] == 1
        assert counts[STATUS_OUT_FOR_DELIVERY] == 1
        assert board["total"] == 6

    def test_the_five_core_columns_are_always_present(self):
        """
        A board with one order still has to read as a board.
        """

        business = _seed_tenant("columns")

        _seed_order(business, status=STATUS_PREPARING)

        labels = [
            column["label"]
            for column in dashboard.live_board(
                business.id
            )["columns"]
        ]

        for label in ("New", "Confirmed", "Preparing", "Ready",
                      "Out for delivery"):
            assert label in labels

    def test_closed_orders_are_not_on_the_board(self):
        business = _seed_tenant("closed")

        _seed_order(business, status=STATUS_COMPLETED)
        _seed_order(business, status=STATUS_CANCELLED)

        board = dashboard.live_board(business.id)

        assert board["total"] == 0

    @pytest.mark.parametrize(
        "legacy,canonical",
        [
            ("Pending", STATUS_NEW),
            ("Preparing", STATUS_PREPARING),
            ("Ready", STATUS_READY),
            ("Completed", STATUS_COMPLETED),
            ("Cancelled", STATUS_CANCELLED),
        ],
    )
    def test_rows_written_before_the_lifecycle_are_still_shown(
        self, legacy, canonical
    ):
        """
        Orders created by the older dashboard and AI order routes hold
        legacy status strings. They are real orders and the board has
        to place them in the column their status means, not drop them
        because the literal does not match the canonical set.
        """

        business = _seed_tenant("legacy")

        _seed_order(business, status=legacy, customer_name="Legacy")

        board = dashboard.live_board(business.id)

        if canonical in (STATUS_COMPLETED, STATUS_CANCELLED):
            assert board["total"] == 0
            return

        placed = [
            card
            for column in board["columns"]
            for card in column["orders"]
        ]

        assert len(placed) == 1
        assert placed[0]["status"] == canonical
        assert placed[0]["customer_name"] == "Legacy"

    def test_every_card_on_the_board_is_also_counted(self):
        """
        An order must not be counted in the total and then be
        invisible on the board, which is what happens if a status has
        no column and is dropped instead of shown.
        """

        business = _seed_tenant("coverage")

        for status in (
            STATUS_NEW, STATUS_ACCEPTED, STATUS_PREPARING,
            STATUS_READY, STATUS_OUT_FOR_DELIVERY,
            STATUS_READY_FOR_PICKUP, STATUS_PICKED_UP,
            STATUS_DELIVERED, "Pending",
        ):
            _seed_order(business, status=status, customer_name="X")

        board = dashboard.live_board(business.id)

        assert sum(
            len(column["orders"]) for column in board["columns"]
        ) == board["total"]

    def test_a_card_reports_real_values(self):
        business = _seed_tenant("card")

        order = _seed_order(
            business,
            status=STATUS_PREPARING,
            payment_status="Unpaid",
            total=3200.0,
            customer_name="Ama Kossi",
            customer_phone="+229 90 12 34 56",
            fulfillment_method="PICKUP",
            items=(("Jollof Rice", 2, 1600.0),),
        )

        board = dashboard.live_board(business.id)

        card = _cards(board)[STATUS_PREPARING][0]

        assert card["id"] == order.id
        assert card["reference"] == f"#{order.id}"
        assert card["customer_name"] == "Ama Kossi"
        assert card["item_count"] == 2
        assert card["total"] == 3200.0
        assert card["fulfillment"] == "Pickup"
        assert card["payment_status"] == "Unpaid"
        assert card["status"] == STATUS_PREPARING
        assert card["age"]
        assert card["time_of_day"]

    def test_a_card_never_shows_a_full_phone_number(self):
        business = _seed_tenant("masked")

        _seed_order(
            business, customer_phone="+229 90 12 34 56"
        )

        board = dashboard.live_board(business.id)

        card = _cards(board)[STATUS_NEW][0]

        assert card["customer_phone_masked"] == "···3456"
        assert "9012" not in card["customer_phone_masked"]

        owner = User.query.get(business.owner_id)

        body = _login(owner).get(
            f"/business/{business.id}"
        ).get_data(as_text=True)

        assert "9012" not in body
        assert "···3456" in body

    def test_the_board_is_bounded(self):
        """
        An unbounded `.all()` on a growing table is how a dashboard
        takes the site down, so the limit is part of the contract.
        """

        business = _seed_tenant("bounded")

        for _ in range(6):
            _seed_order(business, status=STATUS_PREPARING)

        board = dashboard.live_board(business.id, limit=4)

        assert board["total"] == 4
        assert board["truncated"] is True

    def test_an_unknown_state_is_shown_not_dropped(self):
        """
        A status the board has no column for must still appear, or the
        owner sees a smaller number than the restaurant actually has.

        The status here is deliberately one no CHECK constraint
        permits, because that is the only way this situation arises in
        production: the row was written before the constraint existed,
        or by a release that used a vocabulary this one has not been
        taught yet. See `_seed_unconstrained_status_order`.
        """

        business = _seed_tenant("unknown")

        _seed_unconstrained_status_order(
            business, "TOTALLY_UNKNOWN_STATE"
        )

        board = dashboard.live_board(business.id)

        assert board["total"] == 1
        assert sum(
            len(column["orders"]) for column in board["columns"]
        ) == 1


# ============================================================
# F. ATTENTION
# ============================================================

class TestAttention:

    def test_a_quiet_restaurant_has_no_alerts(self):
        business = _seed_tenant("quiet")

        _seed_order(
            business, status=STATUS_PREPARING, payment_status="Paid"
        )

        assert dashboard.attention(business)["alerts"] == []

    def test_an_unacknowledged_order_is_reported(self):
        business = _seed_tenant("unack")

        _seed_order(business, status=STATUS_NEW)

        alerts = dashboard.attention(business)["alerts"]

        assert any(
            alert["kind"] == "unacknowledged" for alert in alerts
        )

    def test_a_completed_unpaid_order_is_reported(self):
        """
        The food has already gone out and no money arrived. This is the
        alert that matters most, so it is the critical one.
        """

        business = _seed_tenant("unpaid")

        _seed_order(
            business, status=STATUS_COMPLETED,
            payment_status="Unpaid",
        )

        alerts = dashboard.attention(business)

        unpaid = [
            alert for alert in alerts["alerts"]
            if alert["kind"] == "unpaid"
        ]

        assert len(unpaid) == 1
        assert unpaid[0]["severity"] == "critical"
        assert alerts["critical"] == 1

    def test_a_failed_payment_is_reported(self):
        business = _seed_tenant("failedpay")

        _seed_order(
            business, status=STATUS_PREPARING,
            payment_status="Failed",
        )

        assert any(
            alert["kind"] == "payment_failed"
            for alert in dashboard.attention(business)["alerts"]
        )

    def test_low_stock_is_reported_against_the_owners_threshold(self):
        business = _seed_tenant("stock")

        db.session.add(Ingredient(
            business_id=business.id,
            name="Tomatoes",
            unit="kg",
            stock_quantity=2.0,
            low_stock_threshold=5.0,
        ))

        db.session.add(Ingredient(
            business_id=business.id,
            name="Rice",
            unit="kg",
            stock_quantity=50.0,
            low_stock_threshold=5.0,
        ))

        db.session.commit()

        alerts = [
            alert for alert in dashboard.attention(
                business
            )["alerts"]
            if alert["kind"] == "low_stock"
        ]

        assert len(alerts) == 1
        assert "Tomatoes" in alerts[0]["detail"]

    def test_reserved_stock_counts_against_what_is_available(self):
        business = _seed_tenant("reserved")

        ingredient = Ingredient(
            business_id=business.id,
            name="Fish",
            unit="kg",
            stock_quantity=6.0,
            low_stock_threshold=5.0,
        )

        db.session.add(ingredient)
        db.session.flush()

        order = _seed_order(
            business, status=STATUS_PREPARING
        )

        db.session.add(InventoryReservation(
            order_id=order.id,
            ingredient_id=ingredient.id,
            quantity_reserved=3.0,
            status="reserved",
        ))

        db.session.commit()

        # 6 - 3 = 3 available, which is below the threshold of 5.
        assert any(
            alert["kind"] == "low_stock"
            for alert in dashboard.attention(business)["alerts"]
        )

    def test_an_inactive_ingredient_is_not_an_alert(self):
        business = _seed_tenant("inactive")

        db.session.add(Ingredient(
            business_id=business.id,
            name="Old spice",
            unit="kg",
            stock_quantity=0.0,
            low_stock_threshold=5.0,
            active=False,
        ))

        db.session.commit()

        assert not any(
            alert["kind"] == "low_stock"
            for alert in dashboard.attention(business)["alerts"]
        )

    def test_a_zero_threshold_ingredient_is_not_an_alert(self):
        """
        A threshold of zero means "not configured", not "critical".
        """

        business = _seed_tenant("nothreshold")

        db.session.add(Ingredient(
            business_id=business.id,
            name="Salt",
            unit="kg",
            stock_quantity=0.0,
            low_stock_threshold=0.0,
        ))

        db.session.commit()

        assert not any(
            alert["kind"] == "low_stock"
            for alert in dashboard.attention(business)["alerts"]
        )

    def test_a_delivered_notification_is_not_reported(self):
        business = _seed_tenant("notified")

        order = _seed_order(business, status=STATUS_COMPLETED)

        db.session.add(OrderNotification(
            order_id=order.id,
            business_id=business.id,
            event="OrderCompleted",
            claimed_at=datetime.now(timezone.utc),
            delivered_at=datetime.now(timezone.utc),
        ))

        db.session.commit()

        assert not any(
            alert["kind"] == "notification_pending"
            for alert in dashboard.attention(business)["alerts"]
        )

    def test_a_claimed_undelivered_notification_is_reported(self):
        business = _seed_tenant("undelivered")

        order = _seed_order(business, status=STATUS_COMPLETED)

        db.session.add(OrderNotification(
            order_id=order.id,
            business_id=business.id,
            event="OrderCompleted",
            claimed_at=datetime.now(timezone.utc),
            delivered_at=None,
        ))

        db.session.commit()

        assert any(
            alert["kind"] == "notification_pending"
            for alert in dashboard.attention(business)["alerts"]
        )

    def test_no_preparation_time_means_no_overdue_alert(self):
        """
        Without the owner's own stated preparation time there is no
        honest threshold, so the dashboard says the capability is
        missing instead of inventing a number.
        """

        business = _seed_tenant("nopreptime")

        _seed_order(business, status=STATUS_NEW)

        result = dashboard.attention(business)

        assert not any(
            alert["kind"] == "overdue"
            for alert in result["alerts"]
        )

        missing = [
            capability["capability"]
            for capability in result["capabilities"]
        ]

        assert "orders_waiting_too_long" in missing

    def test_a_slow_order_against_the_owners_own_threshold(self):
        business = _seed_tenant(
            "preptime", estimated_preparation_minutes=20
        )

        order = _seed_order(business, status=STATUS_PREPARING)

        order.preparing_at = _aware_hours_ago(3)
        db.session.commit()

        overdue = [
            alert for alert in dashboard.attention(
                business
            )["alerts"]
            if alert["kind"] == "overdue"
        ]

        assert len(overdue) == 1
        assert "20 min" in overdue[0]["title"]

    def test_an_order_inside_the_threshold_is_not_overdue(self):
        business = _seed_tenant(
            "withintime", estimated_preparation_minutes=45
        )

        order = _seed_order(business, status=STATUS_PREPARING)

        # Written aware, because `preparing_at` is one of the lifecycle
        # timestamp columns and those are `DateTime(timezone=True)` —
        # `TIMESTAMP WITH TIME ZONE` on PostgreSQL.
        #
        # This used to strip the tzinfo, on the assumption that stored
        # timestamps are naive UTC everywhere. That is true of
        # `created_at` and `paid_at`, which are plain `DateTime`, and
        # false of the status columns. On SQLite, where no column
        # distinguishes the two, the mistake is invisible. On
        # PostgreSQL a naive value handed to a `timestamptz` column is
        # interpreted in the *session* time zone rather than as UTC,
        # so on a host that is not set to UTC this "5 minutes ago" was
        # stored as much older than that — far enough to be reported
        # overdue against a 45 minute threshold.
        #
        # The test's meaning does not change: five minutes into a
        # forty-five minute preparation is not overdue. It is now
        # expressed in the same awareness production uses
        # (`state._stamp_status_time` writes `utcnow()`), so the
        # assertion tests the dashboard instead of the host's clock.
        order.preparing_at = datetime.now(
            timezone.utc
        ) - timedelta(minutes=5)

        db.session.commit()

        assert not any(
            alert["kind"] == "overdue"
            for alert in dashboard.attention(business)["alerts"]
        )

    def test_missing_capabilities_are_reported_not_invented(self):
        business = _seed_tenant("capabilities")

        capabilities = {
            capability["capability"]: capability["reason"]
            for capability in dashboard.attention(
                business
            )["capabilities"]
        }

        assert "new_customers_today" in capabilities
        assert "restaurant_local_day" in capabilities

        for reason in capabilities.values():
            assert reason

    def test_an_alert_only_points_at_a_real_page(self):
        business = _seed_tenant("links")

        _seed_order(
            business, status=STATUS_COMPLETED,
            payment_status="Unpaid",
        )

        owner = User.query.get(business.owner_id)

        body = _login(owner).get(
            f"/business/{business.id}"
        ).get_data(as_text=True)

        rules = {
            str(rule)
            for rule in flask_app.url_map.iter_rules()
            if rule.endpoint != "static"
        }

        def shape(path):
            # `<int:business_id>` in a rule is `45` in a rendered link.
            return re.sub(r"\d+", "*", re.sub(r"<[^>]+>", "*", path))

        for href in set(re.findall(r'href="(/[^"#?]*)"', body)):

            if href.startswith("/static/"):
                continue

            assert any(
                shape(rule) == shape(href) for rule in rules
            ), f"the dashboard links to {href}, which is not a route"


# ============================================================
# G. WIDGET FAILURES ARE CONTAINED
# ============================================================

class TestWidgetIsolation:

    def test_one_failing_widget_does_not_break_the_page(
        self, monkeypatch
    ):
        """
        A dashboard is the first screen an owner opens. A single
        failing query must degrade to "not available", not to a 500
        that loses every other real number.
        """

        business = _seed_tenant("broken")

        _seed_order(business, status=STATUS_PREPARING)

        def explode(*_args, **_kwargs):
            raise RuntimeError("analytics backend unavailable")

        monkeypatch.setattr(
            dashboard, "today_metrics", explode
        )

        owner = User.query.get(business.owner_id)

        response = _login(owner).get(f"/business/{business.id}")

        assert response.status_code == 200

        body = response.get_data(as_text=True)

        assert "could not be loaded" in body
        # The board, which did not fail, is still real.
        assert "Open right now" in body

    def test_the_view_records_which_widget_failed(
        self, monkeypatch
    ):
        business = _seed_tenant("broken2")

        monkeypatch.setattr(
            dashboard,
            "recent_activity",
            lambda *a, **k: (_ for _ in ()).throw(
                RuntimeError("feed down")
            ),
        )

        view = dashboard.build_view(business)

        assert "activity" in view["errors"]
        assert view["metrics"] is not None
        assert view["board"] is not None


# ============================================================
# H. TENANT ISOLATION
# ============================================================

class TestTenantIsolation:

    def test_another_restaurants_orders_are_invisible(self):
        mine = _seed_tenant("mine")
        theirs = _seed_tenant("theirs")

        _seed_order(
            theirs, customer_name="Their Customer",
            total=9999.0,
        )

        board = dashboard.live_board(mine.id)

        assert board["total"] == 0

        for column in board["columns"]:
            assert column["orders"] == []

    def test_another_restaurants_revenue_is_invisible(self):
        mine = _seed_tenant("mine2")
        theirs = _seed_tenant("theirs2")

        _seed_order(
            theirs, total=9999.0, payment_status="Paid",
            status=STATUS_COMPLETED,
        )

        assert dashboard.today_metrics(mine.id)["revenue"] == 0.0

    def test_another_restaurants_alerts_are_invisible(self):
        mine = _seed_tenant("mine3")
        theirs = _seed_tenant("theirs3")

        _seed_order(
            theirs, status=STATUS_COMPLETED,
            payment_status="Unpaid",
        )

        db.session.add(Ingredient(
            business_id=theirs.id,
            name="Their tomatoes",
            unit="kg",
            stock_quantity=0.0,
            low_stock_threshold=10.0,
        ))

        db.session.commit()

        assert dashboard.attention(mine)["alerts"] == []

    def test_another_restaurants_customers_are_invisible(self):
        mine = _seed_tenant("mine4")
        theirs = _seed_tenant("theirs4")

        _seed_conversation(theirs, name="Their Customer")

        assert dashboard.today_metrics(
            mine.id
        )["active_customers"] == 0

    def test_an_unauthenticated_visitor_is_refused(self):
        business = _seed_tenant("anon")

        anonymous = flask_app.test_client()

        response = anonymous.get(f"/business/{business.id}")

        assert response.status_code in (302, 404)

        if response.status_code == 302:
            assert "/login" in response.headers["Location"]

    def test_the_live_endpoint_is_refused_without_a_session(self):
        business = _seed_tenant("anon2")

        response = flask_app.test_client().get(
            f"/business/{business.id}/dashboard/live"
        )

        assert response.status_code in (302, 404)

    def test_guessing_another_restaurants_id_gets_a_404(self):
        mine = _seed_tenant("mine5")
        theirs = _seed_tenant("theirs5")

        _seed_order(theirs, customer_name="Secret Customer")

        client = _login(User.query.get(mine.owner_id))

        for path in (
            "",
            "/dashboard/live",
            "/orders",
        ):
            response = client.get(
                f"/business/{theirs.id}{path}"
            )

            assert response.status_code == 404, path
            assert "Secret Customer" not in (
                response.get_data(as_text=True)
            )


# ============================================================
# I. NAVIGATION
# ============================================================

class TestWorkspaceNavigation:

    def test_the_workspace_navigation_is_present_inside_a_restaurant(
        self
    ):
        business = _seed_tenant("nav")
        owner = User.query.get(business.owner_id)

        body = _login(owner).get(
            f"/business/{business.id}"
        ).get_data(as_text=True)

        assert "workspace-nav" in body

        for label in (
            "Dashboard", "Orders", "Menu", "Menu import", "Customers"
        ):
            assert f">{label}</a>" in body or label in body

    def test_the_workspace_navigation_is_absent_from_public_pages(self):
        """
        The workspace belongs to a restaurant. The public site keeps
        the navigation it has always had.
        """

        response = flask_app.test_client().get("/")

        assert "workspace-nav" not in response.get_data(as_text=True)

    def test_the_workspace_navigation_is_absent_when_signed_out(self):
        business = _seed_tenant("nav2")

        response = flask_app.test_client().get(
            f"/business/{business.id}"
        )

        assert "workspace-nav" not in response.get_data(as_text=True)

    def test_the_station_opts_out_of_the_workspace_navigation(self):
        """
        The order station is a tablet surface, not a page in the
        workspace, and a second row of links above the orders would be
        in the way on a pass.
        """

        business = _seed_tenant("nav3")
        owner = User.query.get(business.owner_id)

        response = _login(owner).get(
            f"/business/{business.id}/order-station"
        )

        assert response.status_code == 200
        assert "workspace-nav" not in response.get_data(as_text=True)

    def test_every_workspace_link_resolves(self):
        business = _seed_tenant("nav4")
        owner = User.query.get(business.owner_id)

        body = _login(owner).get(
            f"/business/{business.id}"
        ).get_data(as_text=True)

        navigation = body.split("workspace-nav", 1)[1]
        navigation = navigation.split("</nav>", 1)[0]

        hrefs = re.findall(r'href="(/business/[^"]*)"', navigation)

        assert len(hrefs) >= 5

        for href in hrefs:
            path = href.replace(
                str(business.id), str(business.id)
            )
            response = _login(User.query.get(business.owner_id)).get(
                path
            )
            assert response.status_code in (200, 302), path

    def test_menu_import_is_discoverable_from_the_dashboard(self):
        """
        Phase 1.3 shipped the import with no entry point in the
        product. The dashboard is where an owner starts, so it is
        where the import belongs.
        """

        business = _seed_tenant("nav5")
        owner = User.query.get(business.owner_id)

        body = _login(owner).get(
            f"/business/{business.id}"
        ).get_data(as_text=True)

        assert f"/business/{business.id}/menu/imports" in body


# ============================================================
# J. PERFORMANCE
# ============================================================

class TestQueryBehaviour:

    def test_the_board_does_not_fan_out_per_order(self):
        """
        One order is one query and twenty orders are still a fixed
        number of queries. A board that issues a query per card is a
        board that falls over on a busy Saturday.
        """

        business = _seed_tenant("queries")

        for _ in range(20):
            _seed_order(
                business, status=STATUS_PREPARING,
                items=(("Jollof Rice", 2, 1250.0),),
            )

        counter = _query_counter()

        next(counter)

        board = dashboard.live_board(business.id)

        assert board["total"] == 20

        statements = list(counter)

        # Two queries: the orders, and one grouped item-count query.
        assert len(statements) <= 3, statements

    def test_the_item_count_is_a_single_query_for_every_card(self):
        business = _seed_tenant("queries2")

        orders = [
            _seed_order(business, status=STATUS_PREPARING)
            for _ in range(5)
        ]

        counts = dashboard._item_counts([o.id for o in orders])

        assert set(counts) == {order.id for order in orders}

        # Each order was seeded with two of one item.
        assert sum(counts.values()) == 10

    def test_the_whole_view_is_a_bounded_number_of_queries(self):
        business = _seed_tenant("queries3")

        for _ in range(5):
            _seed_order(business, status=STATUS_PREPARING)

        counter = _query_counter()

        next(counter)

        dashboard.build_view(business)

        assert len(list(counter)) <= 20

    def test_the_board_does_not_load_the_whole_order_table(self):
        """
        The old dashboard read every order this restaurant has ever
        had. The board reads only open ones, and says so when it
        truncates.
        """

        business = _seed_tenant("queries4")

        for _ in range(4):
            _seed_order(business, status=STATUS_COMPLETED)

        _seed_order(business, status=STATUS_PREPARING)

        board = dashboard.live_board(business.id)

        assert board["total"] == 1
        assert board["truncated"] is False


# ============================================================
# K. THE LIVE ENDPOINT
# ============================================================

class TestLiveEndpoint:

    def test_the_endpoint_returns_the_same_numbers_as_the_page(self):
        business = _seed_tenant("live")
        owner = User.query.get(business.owner_id)

        order = _seed_order(
            business, status=STATUS_PREPARING, total=4400.0
        )

        client = _login(owner)

        payload = client.get(
            f"/business/{business.id}/dashboard/live"
        ).get_json()

        assert payload["board_total"] == 1

        card = payload["board"][2]["orders"][0]

        assert card["reference"] == f"#{order.id}"
        assert card["total"] == 4400.0

        metrics = dashboard.today_metrics(business.id)

        assert payload["metrics"]["orders"] == metrics["orders"]
        assert payload["metrics"]["revenue"] == metrics["revenue"]
        assert payload["timezone_label"] == "UTC"

    def test_the_page_polls_that_endpoint(self):
        """
        The endpoint is only worth having if the page uses it, and the
        page must not open a socket or pull in a framework to do so.
        """

        business = _seed_tenant("live2")
        owner = User.query.get(business.owner_id)

        body = _login(owner).get(
            f"/business/{business.id}"
        ).get_data(as_text=True)

        assert "/dashboard/live" in body
        assert "setInterval" in body

    def test_the_endpoint_does_not_leak_another_restaurant(self):
        mine = _seed_tenant("live3")
        theirs = _seed_tenant("live4")

        _seed_order(
            theirs, customer_name="Hidden Customer", total=8888.0
        )

        payload = _login(User.query.get(mine.owner_id)).get(
            f"/business/{mine.id}/dashboard/live"
        ).get_json()

        assert payload["board_total"] == 0
        assert payload["metrics"]["revenue"] == 0.0

        rendered = str(payload)

        assert "Hidden Customer" not in rendered
        assert "8888" not in rendered


# ============================================================
# L. RECENT ACTIVITY
# ============================================================

class TestRecentActivity:

    def test_activity_lists_real_events(self):
        business = _seed_tenant("activity")

        order = _seed_order(
            business, status=STATUS_COMPLETED,
            payment_status="Paid", total=3100.0,
        )

        order.paid_at = datetime.now(
            timezone.utc
        ).replace(tzinfo=None)
        db.session.commit()

        _seed_conversation(business, message="Two jollof please")

        events = dashboard.recent_activity(business.id)

        kinds = {event["kind"] for event in events}

        assert "order" in kinds
        assert "conversation" in kinds

    def test_activity_is_capped_and_newest_first(self):
        business = _seed_tenant("activity2")

        for index in range(12):
            order = _seed_order(
                business, status=STATUS_COMPLETED,
                customer_name=f"Guest {index}",
            )
            order.created_at = _hours_ago(12 - index)
            db.session.commit()

        events = dashboard.recent_activity(
            business.id, limit=dashboard.ACTIVITY_LIMIT
        )

        assert len(events) <= dashboard.ACTIVITY_LIMIT

        moments = [event["at"] for event in events]

        assert moments == sorted(moments, reverse=True)

        # The most recent order is the last one seeded.
        assert "Guest 11" in events[0]["title"]

    def test_activity_never_shows_another_restaurants_events(self):
        mine = _seed_tenant("activity3")
        theirs = _seed_tenant("activity4")

        _seed_order(
            theirs, status=STATUS_COMPLETED,
            customer_name="Their Guest",
        )

        assert dashboard.recent_activity(mine.id) == []


# ============================================================
# ACCEPTANCE
# ============================================================

def test_the_acceptance_scenario():
    """
    One restaurant with real traffic, checked end to end through the
    HTTP route, and a second restaurant that must see none of it.

    This is the claim the phase makes, asserted the way a person would
    check it: read the page and compare it with the rows.
    """

    first = _seed_tenant("accept")

    new_order = _seed_order(
        first, status=STATUS_NEW, total=2500.0,
        customer_name="New Customer",
    )
    preparing = _seed_order(
        first, status=STATUS_PREPARING, total=3300.0,
        customer_name="Preparing Customer",
    )
    ready = _seed_order(
        first, status=STATUS_READY, total=1500.0,
        payment_status="Unpaid", customer_name="Ready Customer",
    )
    completed = _seed_order(
        first, status=STATUS_COMPLETED, total=4700.0,
        payment_status="Paid", customer_name="Done Customer",
    )
    cancelled = _seed_order(
        first, status=STATUS_CANCELLED, total=9900.0,
        payment_status="Paid", customer_name="Cancelled Customer",
    )

    unpaid_closed = _seed_order(
        first, status=STATUS_COMPLETED, total=6100.0,
        payment_status="Unpaid", customer_name="Owes Money",
    )

    db.session.add(Ingredient(
        business_id=first.id,
        name="Tomatoes",
        unit="kg",
        stock_quantity=1.0,
        low_stock_threshold=4.0,
    ))
    db.session.commit()

    _seed_conversation(first, name="Chatty Customer")

    first_client = _login(User.query.get(first.owner_id))

    body = first_client.get(
        f"/business/{first.id}"
    ).get_data(as_text=True)

    # --- real data, not decoration ---------------------------------

    assert f"#{new_order.id}" in body
    assert f"#{preparing.id}" in body
    assert f"#{ready.id}" in body
    assert "New Customer" in body
    assert "Preparing Customer" in body

    # Cancelled and completed orders are not on the live board, even
    # though recent activity is allowed to mention them.
    board_region = body.split('id="live"', 1)[1].split(
        'id="activity"', 1
    )[0]

    assert f"#{completed.id}" not in board_region
    assert f"#{cancelled.id}" not in board_region

    # Revenue follows the rule the application has always used: paid
    # and not cancelled. That is 2500 + 3300 + 4700 — the two open
    # orders were paid up front — and it excludes the cancelled 9900
    # and the unpaid 6100 and 1500. The closed-only figure is shown
    # beside it so neither number is ambiguous.
    metrics = dashboard.today_metrics(first.id)

    assert metrics["revenue"] == 10500.0
    assert metrics["revenue_completed"] == 4700.0

    assert "10,500" in body
    assert "4,700" in body

    # --- the attention panel reflects real conditions ---------------

    assert "Needs you" in body or "Attention" in body
    assert "Tomatoes" in body
    assert "Owes Money" in body

    # --- a second restaurant sees none of it ------------------------

    second = _seed_tenant("accept-other")

    _seed_order(
        second, status=STATUS_PREPARING, total=7700.0,
        customer_name="Other Restaurant Customer",
    )
    _seed_conversation(second, name="Second Tenant Chatty")

    db.session.add(Ingredient(
        business_id=second.id,
        name="Second Tenant Stock",
        unit="kg",
        stock_quantity=0.0,
        low_stock_threshold=9.0,
    ))
    db.session.commit()

    second_body = _login(User.query.get(second.owner_id)).get(
        f"/business/{second.id}"
    ).get_data(as_text=True)

    for secret in (
        "New Customer",
        "Preparing Customer",
        "Ready Customer",
        "Owes Money",
        "Chatty Customer",
        "4,700",
        "10,500",
        "Tomatoes",
    ):
        assert secret not in second_body, secret

    # The other way round as well: the first restaurant sees none of
    # the second one's data either.
    for secret in (
        "Other Restaurant Customer",
        "Second Tenant Chatty",
        "Second Tenant Stock",
    ):
        assert secret not in body, secret

    # And the first restaurant cannot reach the second's dashboard.
    assert first_client.get(
        f"/business/{second.id}"
    ).status_code == 404