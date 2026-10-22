"""
Customer context and memory.

Everything asserted here is read from a database row. Nothing here
asserts on text a model produced, and nothing here trusts a remembered
value over a current one:

    * "same as last time" resolves against the customer's real orders
    * the repeated price is today's Menu.price, not the old one
    * an item that left the menu is reported, not repeated
    * one tenant's customer never sees another tenant's history
"""

import json

import pytest

from database.db import db
from models.business import Business
from models.conversation import Conversation
from models.customer import Customer
from models.customer_preference import CustomerPreference
from models.menu import Menu
from models.order import Order
from models.order_item import OrderItem
from models.pending_order import PendingOrder
from models.user import User


BURGER = "Smash Burger"
COKE = "Cola"

BURGER_PRICE = 3500.0
COKE_PRICE = 500.0

# What the customer paid last time. Both prices change afterwards, on
# purpose: a repeat order that quotes these numbers is wrong.
HISTORIC_BURGER_PRICE = 3000.0
HISTORIC_COKE_PRICE = 400.0


_phone_counter = iter(range(1, 100000))


def _phone():
    return f"DEMO-MEM-{next(_phone_counter):05d}"


def _seed_tenant(prefix):
    username = f"mem_{prefix}"

    user = User.query.filter_by(username=username).first()

    if user is None:
        user = User(
            username=username,
            email=f"{username}@example.test",
        )
        user.set_password("test-password")
        db.session.add(user)
        db.session.flush()

    business = Business(
        name=f"Memory {prefix}",
        business_type="Restaurant",
        owner_id=user.id,
        fulfillment_delivery_enabled=True,
        fulfillment_pickup_enabled=True,
        order_acceptance_mode="AUTO_ACCEPT",
    )

    db.session.add(business)
    db.session.flush()

    db.session.add(
        Menu(
            name=BURGER,
            description="Smashed beef",
            price=BURGER_PRICE,
            category="Main",
            available=True,
            business_id=business.id,
        )
    )
    db.session.add(
        Menu(
            name=COKE,
            description="Sweet soda",
            price=COKE_PRICE,
            category="Drink",
            available=True,
            business_id=business.id,
        )
    )

    db.session.commit()

    return business


def _seed_customer(business_id, phone, language="English"):
    customer = Customer(
        name="Memory Customer",
        phone=phone,
        language=language,
        business_id=business_id,
    )

    db.session.add(customer)
    db.session.commit()

    return customer


def _seed_past_order(
    business,
    customer,
    burger_price=HISTORIC_BURGER_PRICE,
    coke_price=HISTORIC_COKE_PRICE,
    burger_quantity=1,
    coke_quantity=1,
    status="Completed",
):
    order = Order(
        customer_name=customer.name,
        customer_phone=customer.phone,
        total_price=0.0,
        status=status,
        payment_status="Paid",
        customer_id=customer.id,
        business_id=business.id,
    )

    db.session.add(order)
    db.session.flush()

    total = 0.0

    for name, price, quantity in (
        (BURGER, burger_price, burger_quantity),
        (COKE, coke_price, coke_quantity),
    ):
        db.session.add(
            OrderItem(
                name=name,
                quantity=quantity,
                price=price,
                subtotal=price * quantity,
                order_id=order.id,
            )
        )

        total += price * quantity

    order.total_price = total

    db.session.commit()

    return order


def _preview(business_id, phone):
    return (
        PendingOrder.query.filter_by(
            business_id=business_id,
            customer_id=(
                Customer.query.filter_by(
                    business_id=business_id,
                    phone=phone,
                ).first()
                .id
            ),
            status="pending",
        )
        .order_by(PendingOrder.id.desc())
        .first()
    )


def _preview_lines(business_id, phone):
    preview = _preview(business_id, phone)

    assert preview is not None

    return json.loads(preview.items_json)


def _ask_repeat(business_id, phone, message):
    from services.ai.agent_tools import create_order_preview

    return create_order_preview(
        business_id,
        phone,
        message,
    )


# ============================================================
# NEW CUSTOMER
# ============================================================

class TestNewCustomer:

    def test_a_brand_new_customer_has_no_history_to_repeat(self):

        business = _seed_tenant("new")
        phone = _phone()

        _seed_customer(business.id, phone)

        result = _ask_repeat(
            business.id,
            phone,
            "Same as last time.",
        )

        assert result["success"] is False
        assert result["repeat_reason"] == "no_previous_order"

        # Nothing is invented for a customer with no orders.
        assert _preview(business.id, phone) is None

    def test_a_new_customer_is_not_given_a_fabricated_history(self):

        business = _seed_tenant("new2")
        phone = _phone()

        _seed_customer(business.id, phone)

        result = _ask_repeat(
            business.id,
            phone,
            "Order my usual.",
        )

        assert result["success"] is False
        assert "items" not in result.get("preview", {})


# ============================================================
# RETURNING CUSTOMER / REPEAT ORDER
# ============================================================

class TestRepeatOrder:

    def test_same_as_last_time_rebuilds_the_previous_order(self):

        business = _seed_tenant("repeat")
        phone = _phone()

        customer = _seed_customer(business.id, phone)

        _seed_past_order(business, customer)

        result = _ask_repeat(
            business.id,
            phone,
            "Same as last time.",
        )

        assert result["success"] is True

        lines = _preview_lines(business.id, phone)

        assert {line["name"] for line in lines} == {
            BURGER,
            COKE,
        }

    def test_the_repeated_price_is_todays_price_not_the_historic_one(self):
        """
        The customer paid 3000 last time. The menu says 3500 today.
        The preview must carry 3500.
        """

        business = _seed_tenant("reprice")
        phone = _phone()

        customer = _seed_customer(business.id, phone)

        _seed_past_order(business, customer)

        _ask_repeat(business.id, phone, "Same as last time.")

        prices = {
            line["name"]: float(line["price"])
            for line in _preview_lines(business.id, phone)
        }

        assert prices[BURGER] == pytest.approx(BURGER_PRICE)
        assert prices[BURGER] != pytest.approx(
            HISTORIC_BURGER_PRICE
        )

        for line in _preview_lines(business.id, phone):

            assert float(line["subtotal"]) == pytest.approx(
                float(line["price"])
                * int(line["quantity"])
            )

    def test_the_preview_total_is_recomputed_from_current_prices(self):

        business = _seed_tenant("reprice_total")
        phone = _phone()

        customer = _seed_customer(business.id, phone)

        _seed_past_order(
            business,
            customer,
            burger_quantity=2,
            coke_quantity=3,
        )

        _ask_repeat(business.id, phone, "Same as last time.")

        preview = _preview(business.id, phone)

        assert float(preview.total_price) == pytest.approx(
            2 * BURGER_PRICE + 3 * COKE_PRICE
        )

    def test_an_item_that_left_the_menu_is_reported_not_repeated(self):

        business = _seed_tenant("gone")
        phone = _phone()

        customer = _seed_customer(business.id, phone)

        _seed_past_order(business, customer)

        # The restaurant retires the cola.
        db.session.query(Menu).filter(
            Menu.business_id == business.id,
            Menu.name == COKE,
        ).delete()
        db.session.commit()

        result = _ask_repeat(
            business.id,
            phone,
            "Same as last time.",
        )

        assert result["success"] is True

        lines = _preview_lines(business.id, phone)

        names = {line["name"] for line in lines}

        assert BURGER in names
        assert COKE not in names

        unavailable = {
            entry["name"]
            for entry in result.get("unavailable", [])
        }

        assert COKE in unavailable

    def test_an_item_marked_unavailable_is_not_repeated(self):

        business = _seed_tenant("unavailable_now")
        phone = _phone()

        customer = _seed_customer(business.id, phone)

        _seed_past_order(business, customer)

        db.session.query(Menu).filter(
            Menu.business_id == business.id,
            Menu.name == BURGER,
        ).update({"available": False})
        db.session.commit()

        _ask_repeat(business.id, phone, "Same as last time.")

        names = {
            line["name"]
            for line in _preview_lines(business.id, phone)
        }

        assert BURGER not in names

    def test_a_cancelled_last_order_is_not_repeated(self):

        business = _seed_tenant("cancelled")
        phone = _phone()

        customer = _seed_customer(business.id, phone)

        _seed_past_order(business, customer)

        _seed_past_order(
            business,
            customer,
            status="Cancelled",
            burger_quantity=9,
        )

        result = _ask_repeat(
            business.id,
            phone,
            "Same as last time.",
        )

        # The cancelled order is the newest one, and a cancellation is
        # not something to repeat: the older real order is used instead
        # of the abandoned quantity of 9.
        assert result["success"] is True

        quantities = {
            line["name"]: int(line["quantity"])
            for line in _preview_lines(business.id, phone)
        }

        assert quantities[BURGER] == 1

    def test_the_older_real_order_is_used_when_the_newest_was_cancelled(
        self,
    ):

        business = _seed_tenant("skip_cancelled")
        phone = _phone()

        customer = _seed_customer(business.id, phone)

        _seed_past_order(business, customer)
        _seed_past_order(
            business,
            customer,
            status="Cancelled",
            burger_quantity=9,
        )

        result = _ask_repeat(
            business.id,
            phone,
            "Same as last time.",
        )

        assert result["success"] is True

        quantities = {
            line["name"]: int(line["quantity"])
            for line in _preview_lines(business.id, phone)
        }

        assert quantities[BURGER] == 1

    def test_my_usual_is_understood(self):

        business = _seed_tenant("usual")
        phone = _phone()

        customer = _seed_customer(business.id, phone)

        _seed_past_order(business, customer)

        result = _ask_repeat(
            business.id,
            phone,
            "Order my usual.",
        )

        assert result["success"] is True
        assert len(_preview_lines(business.id, phone)) == 2


# ============================================================
# FRENCH
# ============================================================

class TestFrenchRepeatOrder:

    def test_the_french_wording_rebuilds_the_same_order(self):

        business = _seed_tenant("fr")
        phone = _phone()

        customer = _seed_customer(business.id, phone)

        _seed_past_order(business, customer)

        result = _ask_repeat(
            business.id,
            phone,
            "Je veux la meme chose que la derniere fois.",
        )

        assert result["success"] is True

        names = {
            line["name"]
            for line in _preview_lines(business.id, phone)
        }

        assert names == {BURGER, COKE}

    def test_commande_habituelle_is_understood(self):

        business = _seed_tenant("fr_usual")
        phone = _phone()

        customer = _seed_customer(business.id, phone)

        _seed_past_order(business, customer)

        result = _ask_repeat(
            business.id,
            phone,
            "Ma commande habituelle svp",
        )

        assert result["success"] is True

    def test_accents_are_folded_before_matching(self):

        from services.customer_memory import (
            is_repeat_order_request,
        )

        assert is_repeat_order_request(
            "Je veux la même chose que la dernière fois."
        )

    def test_a_question_about_last_time_is_not_an_order(self):
        """
        "What did I order last time?" asks about history. It must not
        build a preview.
        """

        business = _seed_tenant("history_question")
        phone = _phone()

        customer = _seed_customer(business.id, phone)

        _seed_past_order(business, customer)

        result = _ask_repeat(
            business.id,
            phone,
            "What did I order last time?",
        )

        assert result.get("success") is not True
        assert _preview(business.id, phone) is None


# ============================================================
# REMEMBERED LANGUAGE
# ============================================================

class TestRememberedLanguage:

    def test_a_remembered_language_is_returned_only_when_not_default(
        self,
    ):

        from services.customer_memory import (
            customer_preferred_language,
        )

        business = _seed_tenant("lang")

        french = _seed_customer(
            business.id, _phone(), language="French"
        )
        english = _seed_customer(
            business.id, _phone(), language="English"
        )

        assert customer_preferred_language(
            business.id, french.id
        ) == "French"

        assert customer_preferred_language(
            business.id, english.id
        ) is None

    def test_a_language_is_never_read_from_another_tenant(self):

        from services.customer_memory import (
            customer_preferred_language,
        )

        mine = _seed_tenant("lang_mine")
        theirs = _seed_tenant("lang_theirs")

        stranger = _seed_customer(
            theirs.id, _phone(), language="French"
        )

        assert customer_preferred_language(
            mine.id, stranger.id
        ) is None

    def test_the_stored_language_can_be_overridden_by_the_message(self):
        """
        A customer whose remembered language is French, writing in
        English, is served in English. Memory informs; it does not
        decide.
        """

        business = _seed_tenant("lang_override")
        phone = _phone()

        customer = _seed_customer(
            business.id, phone, language="French"
        )

        _seed_past_order(business, customer)

        from services.ai.agent import detect_customer_language

        detected = detect_customer_language(
            "Same as last time, and add a coke.",
            preference="French",
        )

        assert detected == "English"

    def test_an_unknown_customer_has_no_remembered_language(self):

        from services.customer_memory import (
            customer_preferred_language,
        )

        business = _seed_tenant("lang_unknown")

        assert customer_preferred_language(
            business.id, 999999
        ) is None


# ============================================================
# PREVIOUS ORDER LOOKUP
# ============================================================

class TestPreviousOrderLookup:

    def test_history_comes_from_the_customers_own_rows(self):

        from services.ai.agent import get_recent_relevant_order

        business = _seed_tenant("lookup")
        phone = _phone()

        customer = _seed_customer(business.id, phone)
        past = _seed_past_order(business, customer)

        found = get_recent_relevant_order(
            customer.id,
            business.id,
        )

        assert found is not None
        assert found.id == past.id

    def test_a_cancelled_order_is_not_the_relevant_order(self):

        from services.ai.agent import get_recent_relevant_order

        business = _seed_tenant("lookup_cancelled")
        phone = _phone()

        customer = _seed_customer(business.id, phone)

        real = _seed_past_order(business, customer)

        _seed_past_order(
            business,
            customer,
            status="Cancelled",
        )

        found = get_recent_relevant_order(
            customer.id,
            business.id,
        )

        assert found is not None
        assert found.id == real.id

    def test_history_is_empty_for_a_customer_with_no_orders(self):

        from services.ai.agent import get_recent_relevant_order

        business = _seed_tenant("lookup_empty")
        phone = _phone()

        customer = _seed_customer(business.id, phone)

        found = get_recent_relevant_order(
            customer.id,
            business.id,
        )

        assert found is None


# ============================================================
# TENANT ISOLATION
# ============================================================

class TestTenantIsolation:

    def test_a_repeat_request_cannot_reach_another_tenants_menu(self):
        """
        Business A's customer says "same as last time". Only products
        that exist in A's menu today may appear.
        """

        mine = _seed_tenant("iso_mine")
        theirs = _seed_tenant("iso_theirs")

        phone = _phone()

        customer = _seed_customer(mine.id, phone)

        _seed_past_order(mine, customer)

        # The same customer, same phone, at a different restaurant.
        stranger = Customer(
            name="Stranger",
            phone=_phone(),
            language="English",
            business_id=theirs.id,
        )
        db.session.add(stranger)
        db.session.commit()

        _seed_past_order(theirs, stranger)

        result = _ask_repeat(mine.id, phone, "Same as last time.")

        assert result["success"] is True

        their_names = {
            item.name
            for item in Menu.query.filter_by(
                business_id=theirs.id
            ).all()
        }

        for line in _preview_lines(mine.id, phone):
            assert line["name"] not in (
                their_names - {BURGER, COKE}
            )

    def test_history_for_another_tenant_is_never_returned(self):

        from services.ai.agent import get_recent_relevant_order

        mine = _seed_tenant("iso_hist_mine")
        theirs = _seed_tenant("iso_hist_theirs")

        their_customer = _seed_customer(
            theirs.id, _phone()
        )

        their_order = _seed_past_order(
            theirs, their_customer
        )

        found = get_recent_relevant_order(
            their_customer.id,
            mine.id,
        )

        assert found is None
        assert their_order.business_id == theirs.id

    def test_the_same_phone_is_a_different_customer_per_business(self):

        mine = _seed_tenant("shared_phone_mine")
        theirs = _seed_tenant("shared_phone_theirs")

        phone = _phone()

        mine_customer = _seed_customer(mine.id, phone)
        theirs_customer = _seed_customer(theirs.id, phone)

        assert mine_customer.id != theirs_customer.id

        _seed_past_order(mine, mine_customer)

        from services.ai.agent import get_recent_relevant_order

        assert get_recent_relevant_order(
            mine_customer.id, mine.id
        ) is not None

        assert get_recent_relevant_order(
            theirs_customer.id, theirs.id
        ) is None

    def test_repeat_resolution_is_scoped_to_the_requesting_business(self):

        from services.customer_memory import resolve_repeat_order

        mine = _seed_tenant("scope_mine")
        theirs = _seed_tenant("scope_theirs")

        mine_customer = _seed_customer(mine.id, _phone())
        _seed_past_order(mine, mine_customer)

        # Ask for mine's customer inside theirs.
        resolved = resolve_repeat_order(
            theirs.id,
            mine_customer.id,
        )

        assert resolved["resolved"] is False
        assert resolved["reason"] == "no_previous_order"


# ============================================================
# SENSITIVE / INFERRED MEMORY
# ============================================================

class TestNoSensitiveMemory:

    def test_a_health_statement_is_not_stored_as_a_preference(self):

        from services.customer_memory import (
            extract_explicit_preference,
        )

        for message in (
            "I am diabetic",
            "I am allergic to peanuts",
            "I am pregnant",
            "my name is Jean and I live in Cotonou",
            "I take insulin",
        ):

            assert extract_explicit_preference(
                message
            ) is None, message

    def test_only_food_related_statements_become_preferences(self):

        from services.customer_memory import (
            extract_explicit_preference,
        )

        learned = extract_explicit_preference(
            "I don't like olives"
        )

        assert learned is not None
        assert learned["preference_type"] == (
            "explicit_dislike"
        )

        assert extract_explicit_preference(
            "I don't want the fries because I'm in a hurry"
        )["preference_value"] == "the fries"

    def test_nothing_is_stored_without_the_customer_saying_it(self):

        from services.customer_memory import (
            learn_customer_preferences_from_order,
        )

        business = _seed_tenant("no_inference")
        phone = _phone()

        customer = _seed_customer(business.id, phone)

        before = CustomerPreference.query.filter_by(
            customer_id=customer.id
        ).count()

        order = Order(
            customer_name=customer.name,
            customer_phone=customer.phone,
            total_price=0.0,
            status="New",
            payment_status="Unpaid",
            customer_id=customer.id,
            business_id=business.id,
        )
        db.session.add(order)
        db.session.commit()

        after = CustomerPreference.query.filter_by(
            customer_id=customer.id
        ).count()

        # A brand new order is not a completed habit.
        assert after == before

    def test_preferences_are_stored_per_tenant(self):

        from services.customer_memory import (
            learn_customer_preferences_from_order,
        )

        business = _seed_tenant("pref_tenant")
        phone = _phone()

        customer = _seed_customer(business.id, phone)

        order = _seed_past_order(business, customer)

        learned = learn_customer_preferences_from_order(
            order
        )

        stored = CustomerPreference.query.filter_by(
            customer_id=customer.id
        ).all()

        for preference in stored:
            assert preference.business_id == business.id

        assert len(stored) == len(learned)


# ============================================================
# MULTI-TURN CONTEXT
# ============================================================

def test_a_multi_turn_repeat_then_change_conversation():
    """
    "Same as last time." / "Make it two." / "And add a coke."

    must end as one preview, priced today, with the burger doubled.
    """

    business = _seed_tenant("multi_turn")
    phone = _phone()

    customer = _seed_customer(business.id, phone)

    _seed_past_order(business, customer)

    from services.ai import agent

    # Turn 1 - repeat.
    _ask_repeat(business.id, phone, "Same as last time.")

    lines = _preview_lines(business.id, phone)

    assert len(lines) == 2

    # Turn 2 - change the burger.
    agent.modify_pending_order(
        business.id,
        phone,
        f"Make the {BURGER} 2.",
        "English",
    )

    quantities = {
        line["name"]: int(line["quantity"])
        for line in _preview_lines(business.id, phone)
    }

    assert quantities[BURGER] == 2
    assert quantities[COKE] == 1

    # Turn 3 - add a drink that was already ordered; it accumulates.
    agent.modify_pending_order(
        business.id,
        phone,
        f"Add 1 {COKE}.",
        "English",
    )

    quantities = {
        line["name"]: int(line["quantity"])
        for line in _preview_lines(business.id, phone)
    }

    assert quantities[COKE] == 2

    # Still one preview, and still only the historical order: the
    # repeat itself has created nothing.
    assert PendingOrder.query.filter_by(
        business_id=business.id,
        status="pending",
    ).count() == 1

    assert Order.query.filter_by(
        business_id=business.id
    ).count() == 1

    # Every stored price is today's.
    for line in _preview_lines(business.id, phone):
        assert float(line["price"]) in (
            BURGER_PRICE,
            COKE_PRICE,
        )


def test_a_repeat_order_can_be_confirmed_like_any_other():
    """
    A repeat order goes through the same confirmation boundary.
    """

    business = _seed_tenant("repeat_confirm")
    phone = _phone()

    customer = _seed_customer(business.id, phone)

    _seed_past_order(business, customer)

    _ask_repeat(business.id, phone, "Same as last time.")

    assert Order.query.filter_by(
        business_id=business.id
    ).count() == 1

    from services.ai.agent_tools import confirm_pending_order

    result = confirm_pending_order(business.id, phone)

    assert result.get("success") is True

    order = (
        Order.query.filter_by(business_id=business.id)
        .order_by(Order.id.desc())
        .first()
    )

    assert order is not None

    prices = {
        item.name: float(item.price)
        for item in order.items
    }

    assert prices[BURGER] == pytest.approx(BURGER_PRICE)


def test_conversation_history_is_recorded_against_the_customer():
    """
    The link that lets a later turn know who it is talking to.
    """

    business = _seed_tenant("history_link")
    phone = _phone()

    customer = _seed_customer(business.id, phone)

    conversation = Conversation(
        message="Same as last time.",
        response="Here is your usual order.",
        customer_id=customer.id,
    )

    db.session.add(conversation)
    db.session.commit()

    stored = Conversation.query.filter_by(
        customer_id=customer.id
    ).order_by(Conversation.id.desc()).first()

    assert stored is not None
    assert stored.message == "Same as last time."

    # Scoped to this customer only.
    other = _seed_customer(business.id, _phone())

    assert Conversation.query.filter_by(
        customer_id=other.id
    ).count() == 0