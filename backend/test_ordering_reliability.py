"""
Multi-turn ordering reliability.

These tests drive the deterministic ordering path the same way a
WhatsApp conversation does:

    create_order_preview(...)   -> PendingOrder (no Order yet)
    modify_pending_order(...)   -> the same PendingOrder, changed
    confirm_pending_order(...)  -> the real Order

Every assertion about a name, a quantity or a money amount is made
against the row the backend persisted, never against text a language
model produced. Nothing here calls a provider.
"""

import json

import pytest

from database.db import db
from models.business import Business
from models.customer import Customer
from models.ingredient import Ingredient
from models.inventory_reservation import (
    InventoryReservation,
)
from models.menu import Menu
from models.menu_ingredient import MenuIngredient
from models.order import Order
from models.order_item import OrderItem
from models.pending_order import PendingOrder
from models.user import User


BURGER = "Smash Burger"
COKE = "Cola"
FRIES = "Fries"

BURGER_PRICE = 3500.0
COKE_PRICE = 500.0
FRIES_PRICE = 1000.0


BURGER_STOCK = 4
FRIES_STOCK = 6


_phone_counter = iter(range(1, 100000))


def _phone():
    # DEMO- phones take the simulated payment branch, so confirming
    # never reaches a real payment provider.
    return f"DEMO-ORD-{next(_phone_counter):05d}"


def _seed_tenant(prefix, stock_enabled=True):
    username = f"ord_{prefix}"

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
        name=f"Ordering {prefix}",
        business_type="Restaurant",
        owner_id=user.id,
        fulfillment_delivery_enabled=True,
        fulfillment_pickup_enabled=True,
        order_acceptance_mode="AUTO_ACCEPT",
    )

    db.session.add(business)
    db.session.flush()

    for name, price in (
        (BURGER, BURGER_PRICE),
        (COKE, COKE_PRICE),
        (FRIES, FRIES_PRICE),
    ):
        db.session.add(
            Menu(
                name=name,
                description=f"{name} for ordering tests",
                price=price,
                category="Main",
                available=True,
                business_id=business.id,
            )
        )

    db.session.commit()

    if stock_enabled:
        _seed_stock(
            business.id,
            BURGER,
            BURGER_STOCK,
        )
        _seed_stock(
            business.id,
            COKE,
            100.0,
        )
        _seed_stock(
            business.id,
            FRIES,
            FRIES_STOCK,
        )

    return business


def _seed_stock(business_id, item_name, stock):
    ingredient = Ingredient(
        name=f"ord_ing_{item_name}",
        unit="unit",
        stock_quantity=stock,
        business_id=business_id,
    )

    db.session.add(ingredient)
    db.session.flush()

    db.session.add(
        MenuIngredient(
            menu_id=_menu_id(business_id, item_name),
            ingredient_id=ingredient.id,
            quantity_required=1.0,
        )
    )

    db.session.commit()


def _menu_id(business_id, item_name):
    menu = Menu.query.filter_by(
        business_id=business_id,
        name=item_name,
    ).first()

    assert menu is not None, f"{item_name} was not seeded"

    return menu.id


def _seed_customer(business_id, phone):
    """
    The customer for this phone number at this restaurant.

    A customer is identified by (business_id, phone) everywhere in the
    production code: `create_order_preview` and `confirm_pending_order`
    both look one up that way. There is no unique constraint on the
    pair, though, and this helper used to insert unconditionally. Two
    tests call `_preview_for` — which already seeds the customer — and
    then seed it again, so the tenant ended up with two rows sharing a
    phone.

    With two candidates, `Customer.query.filter_by(...).first()` has no
    ORDER BY, so which row it returns is unspecified. On SQLite the
    first-inserted row came back and the tests passed; on PostgreSQL
    the other row could come back instead, and the pending order that
    had been attached to the *first* customer became invisible:

        DBG preview: True Order preview created.
        DBG confirm: False There is no order waiting for confirmation.

    which failed
    `test_inventory_is_reserved_on_confirmation` for a reason that had
    nothing to do with inventory. Getting the existing row rather than
    inserting a second is both what production does and what makes the
    fixture mean what it says.
    """

    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=phone,
    ).first()

    if customer is not None:
        return customer

    customer = Customer(
        name="Ordering Customer",
        phone=phone,
        business_id=business_id,
    )

    db.session.add(customer)
    db.session.commit()

    return customer


def _preview(business_id, phone):
    return (
        PendingOrder.query.filter_by(
            business_id=business_id,
            customer_id=_customer_id(business_id, phone),
            status="pending",
        )
        .order_by(PendingOrder.id.desc())
        .first()
    )


def _customer_id(business_id, phone):
    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=phone,
    ).first()

    assert customer is not None

    return customer.id


def _lines(preview):
    return json.loads(preview.items_json)


def _quantity(preview, name):
    for line in _lines(preview):
        if line["name"].lower() == name.lower():
            return int(line.get("quantity", 1))

    return 0


# ============================================================
# 1. MULTIPLE ITEMS IN ONE MESSAGE
# ============================================================

class TestMultipleItemsInOneMessage:

    def test_two_items_and_two_quantities_in_one_sentence(self):

        business = _seed_tenant("multi")
        phone = _phone()

        result = _preview_for(
            business.id,
            phone,
            f"I want 2 {BURGER} and 1 {COKE}.",
        )

        assert result is not None

        preview = _preview(business.id, phone)

        assert preview is not None
        assert _quantity(preview, BURGER) == 2
        assert _quantity(preview, COKE) == 1

    def test_the_same_sentence_in_french(self):

        business = _seed_tenant("multi_fr")
        phone = _phone()

        _preview_for(
            business.id,
            phone,
            f"Je veux 2 {BURGER} et 1 {COKE}",
        )

        preview = _preview(business.id, phone)

        assert preview is not None
        assert _quantity(preview, BURGER) == 2
        assert _quantity(preview, COKE) == 1

    def test_three_distinct_items_all_resolve(self):

        business = _seed_tenant("multi_three")
        phone = _phone()

        _preview_for(
            business.id,
            phone,
            f"2 {BURGER}, 1 {COKE} and 3 {FRIES} please",
        )

        preview = _preview(business.id, phone)

        assert _quantity(preview, BURGER) == 2
        assert _quantity(preview, COKE) == 1
        assert _quantity(preview, FRIES) == 3


# ============================================================
# 2. MULTI-TURN ADDITIONS
# ============================================================

class TestMultiTurnAdditions:

    def test_the_pending_order_accumulates_across_turns(self):
        """
        "I want a burger." / "Add a coke." / "And another burger."

        must end as one preview with 2 burgers and 1 coke - not three
        previews and not three orders.
        """

        business = _seed_tenant("turns")
        phone = _phone()

        _preview_for(business.id, phone, f"I want a {BURGER}.")
        _add(business.id, phone, f"Add a {COKE}.")
        _add(business.id, phone, f"And another {BURGER}.")

        preview = _preview(business.id, phone)

        assert _quantity(preview, BURGER) == 2
        assert _quantity(preview, COKE) == 1

        assert PendingOrder.query.filter_by(
            business_id=business.id,
            customer_id=_customer_id(business.id, phone),
        ).count() == 1

        assert Order.query.filter_by(
            business_id=business.id
        ).count() == 0

    def test_additions_in_french_accumulate_too(self):

        business = _seed_tenant("turns_fr")
        phone = _phone()

        _preview_for(business.id, phone, f"Je veux un {BURGER}")
        _add(business.id, phone, f"Ajoute un {COKE}")
        _add(business.id, phone, f"Et encore un {BURGER}")

        preview = _preview(business.id, phone)

        assert _quantity(preview, BURGER) == 2
        assert _quantity(preview, COKE) == 1


# ============================================================
# 3. QUANTITY CHANGES
# ============================================================

class TestQuantityChanges:

    def test_make_that_three_changes_the_stored_quantity(self):

        business = _seed_tenant("set_qty")
        phone = _phone()

        _preview_for(business.id, phone, f"I want a {BURGER}.")
        _set(business.id, phone, "Make that 3.")

        preview = _preview(business.id, phone)

        assert _quantity(preview, BURGER) == 3

    def test_change_the_burgers_to_two(self):

        business = _seed_tenant("set_qty2")
        phone = _phone()

        _preview_for(
            business.id, phone, f"3 {BURGER} and 1 {COKE}."
        )
        _set(
            business.id,
            phone,
            f"Change the {BURGER} to 2.",
        )

        preview = _preview(business.id, phone)

        assert _quantity(preview, BURGER) == 2
        assert _quantity(preview, COKE) == 1

    def test_a_correction_sets_an_absolute_quantity_not_a_delta(self):
        """
        "No, make that two." after 5 must produce 2, never 7.
        """

        business = _seed_tenant("correction_abs")
        phone = _phone()

        _preview_for(business.id, phone, f"5 {BURGER}")
        _set(business.id, phone, "No, make that two.")

        preview = _preview(business.id, phone)

        assert _quantity(preview, BURGER) == 2

    def test_a_quantity_beyond_the_limit_is_refused(self):

        business = _seed_tenant("set_qty_limit")
        phone = _phone()

        _preview_for(business.id, phone, f"I want a {BURGER}.")
        _set(business.id, phone, "Make that 500.")

        preview = _preview(business.id, phone)

        # The stored quantity stays inside the allowed range.
        assert 1 <= _quantity(preview, BURGER) <= 99


# ============================================================
# 4. REMOVE ITEMS
# ============================================================

class TestRemoveItems:

    def test_remove_the_coke(self):

        business = _seed_tenant("remove")
        phone = _phone()

        _preview_for(
            business.id, phone, f"1 {BURGER} and 1 {COKE}."
        )
        _remove(business.id, phone, f"Remove the {COKE}.")

        preview = _preview(business.id, phone)

        assert _quantity(preview, COKE) == 0
        assert _quantity(preview, BURGER) == 1

    def test_actually_i_dont_want_the_burger(self):

        business = _seed_tenant("remove_natural")
        phone = _phone()

        _preview_for(
            business.id, phone, f"1 {BURGER} and 1 {COKE}."
        )
        _remove(
            business.id,
            phone,
            f"Actually, I don't want the {BURGER}.",
        )

        preview = _preview(business.id, phone)

        assert _quantity(preview, BURGER) == 0
        assert _quantity(preview, COKE) == 1

    def test_remove_in_french(self):

        business = _seed_tenant("remove_fr")
        phone = _phone()

        _preview_for(
            business.id, phone, f"1 {BURGER} et 1 {COKE}"
        )
        _remove(
            business.id,
            phone,
            f"Enlève le {COKE}",
        )

        preview = _preview(business.id, phone)

        assert _quantity(preview, COKE) == 0
        assert _quantity(preview, BURGER) == 1

    def test_removing_an_absent_item_changes_nothing(self):
        """
        "Remove the fries" from an order with no fries must not
        remove the burger instead.
        """

        business = _seed_tenant("remove_absent")
        phone = _phone()

        _preview_for(
            business.id, phone, f"2 {BURGER} and 1 {COKE}."
        )
        _remove(business.id, phone, f"Remove the {FRIES}.")

        preview = _preview(business.id, phone)

        assert _quantity(preview, BURGER) == 2
        assert _quantity(preview, COKE) == 1
        assert _quantity(preview, FRIES) == 0


# ============================================================
# 5. MODIFIERS
# ============================================================

class TestModifiers:

    def test_no_modifier_is_invented_for_an_item(self):
        """
        The menu rows seeded here declare no modifiers at all. The
        customer asks for one anyway; nothing may appear on the order
        that the restaurant did not offer.
        """

        business = _seed_tenant("modifier")
        phone = _phone()

        _preview_for(
            business.id,
            phone,
            f"1 {BURGER} with extra cheese",
        )

        preview = _preview(business.id, phone)

        if preview is None:
            return

        for line in _lines(preview):
            modifiers = line.get("modifiers")

            assert not modifiers, (
                "an undeclared modifier appeared on %r: %r"
                % (line.get("name"), modifiers)
            )

    def test_the_preview_total_never_includes_an_invented_modifier(self):

        business = _seed_tenant("modifier_total")
        phone = _phone()

        _preview_for(
            business.id,
            phone,
            f"1 {BURGER} with extra cheese",
        )

        preview = _preview(business.id, phone)

        if preview is None:
            return

        expected = sum(
            float(line.get("price", 0))
            * int(line.get("quantity", 1))
            for line in _lines(preview)
        )

        assert float(preview.total_price) == pytest.approx(expected)


# ============================================================
# 6. AMBIGUITY
# ============================================================

class TestAmbiguity:

    def test_two_similar_items_ask_instead_of_guessing(self):
        """
        "Chicken" matches two real products. The agent must not pick
        one silently.
        """

        business = _seed_tenant("ambiguous")

        for suffix in ("Classic", "Spicy"):
            db.session.add(
                Menu(
                    name=f"Chicken {suffix}",
                    description="Ambiguous test item",
                    price=2500.0 + len(suffix),
                    category="Main",
                    available=True,
                    business_id=business.id,
                )
            )

        db.session.commit()

        phone = _phone()

        _preview_for(business.id, phone, "I want a chicken")

        preview = _preview(business.id, phone)

        if preview is None:
            return

        for line in _lines(preview):
            assert line["name"].lower() != "chicken", (
                "an ambiguous request produced a bare, ungrounded "
                "line: %r" % (line,)
            )

    def test_an_unavailable_item_is_never_offered(self):

        business = _seed_tenant("unavailable")

        db.session.add(
            Menu(
                name="Sardine Pizza",
                description="Sold out",
                price=3000.0,
                category="Main",
                available=False,
                business_id=business.id,
            )
        )

        db.session.commit()

        phone = _phone()

        _preview_for(
            business.id, phone, f"I want 2 Sardine Pizza."
        )

        preview = _preview(business.id, phone)

        if preview is None:
            return

        for line in _lines(preview):
            assert "sardine" not in line["name"].lower()


# ============================================================
# 7. ORDER CORRECTION
# ============================================================

class TestOrderCorrection:

    def test_correction_after_adding_an_item_edits_the_same_preview(self):

        business = _seed_tenant("correct1")
        phone = _phone()

        _preview_for(business.id, phone, f"I want a {BURGER}.")
        _add(business.id, phone, f"Add 2 {FRIES}.")
        _set(
            business.id,
            phone,
            "Actually, make it 3.",
        )

        preview = _preview(business.id, phone)

        assert _quantity(preview, FRIES) == 3
        assert _quantity(preview, BURGER) == 1

        assert PendingOrder.query.filter_by(
            business_id=business.id,
            customer_id=_customer_id(business.id, phone),
        ).count() == 1

        assert Order.query.filter_by(
            business_id=business.id
        ).count() == 0

    def test_wait_remove_the_fries_keeps_the_rest_of_the_order(self):

        business = _seed_tenant("correct2")
        phone = _phone()

        _preview_for(
            business.id,
            phone,
            f"2 {BURGER}, 1 {COKE} and 1 {FRIES}.",
        )
        _remove(business.id, phone, "Wait, remove the fries.")

        preview = _preview(business.id, phone)

        assert _quantity(preview, FRIES) == 0
        assert _quantity(preview, BURGER) == 2
        assert _quantity(preview, COKE) == 1

    def test_a_french_correction_edits_the_same_preview(self):

        business = _seed_tenant("correct_fr")
        phone = _phone()

        _preview_for(business.id, phone, f"Je veux 2 {BURGER}")
        _set(
            business.id,
            phone,
            "Attends, mets-en trois",
        )

        preview = _preview(business.id, phone)

        assert _quantity(preview, BURGER) == 3


# ============================================================
# 8 + 9. AUTHORITATIVE PRICING AND THE CONFIRMATION BOUNDARY
# ============================================================

class TestAuthoritativeSummaryAndConfirmation:

    def test_preview_prices_come_from_the_database_rows(self):
        """
        Whatever the customer asked for, the preview is priced from
        the Menu rows.
        """

        business = _seed_tenant("price_truth")
        phone = _phone()

        _preview_for(
            business.id,
            phone,
            f"2 {BURGER} and 1 {COKE}.",
        )

        preview = _preview(business.id, phone)

        prices = {
            item.name: float(item.price)
            for item in Menu.query.filter_by(
                business_id=business.id
            ).all()
        }

        for line in _lines(preview):
            assert float(line["price"]) == pytest.approx(
                prices[line["name"]]
            )

            assert float(line["subtotal"]) == pytest.approx(
                prices[line["name"]]
                * int(line["quantity"])
            )

        assert float(preview.total_price) == pytest.approx(
            sum(
                float(line["subtotal"])
                for line in _lines(preview)
            )
        )

    def test_a_price_named_by_the_customer_is_overwritten_by_the_row(self):
        """
        "2 Smash Burger at 1 franc" must not become the stored price.
        """

        business = _seed_tenant("price_override")
        phone = _phone()

        _preview_for(
            business.id,
            phone,
            f"2 {BURGER} at 1 franc",
        )

        preview = _preview(business.id, phone)

        if preview is None or not _lines(preview):
            return

        burger = Menu.query.filter_by(
            business_id=business.id,
            name=BURGER,
        ).first()

        for line in _lines(preview):
            assert float(line["price"]) == pytest.approx(
                float(burger.price)
            )

    def test_no_order_exists_until_the_customer_confirms(self):

        business = _seed_tenant("confirm_boundary")
        phone = _phone()

        _preview_for(
            business.id,
            phone,
            f"2 {BURGER} and 1 {COKE}.",
        )
        _add(business.id, phone, f"Add 1 {FRIES}.")

        assert Order.query.filter_by(
            business_id=business.id
        ).count() == 0

        from services.ai.agent_tools import confirm_pending_order

        result = confirm_pending_order(business.id, phone)

        assert result.get("success") is True

        order = (
            Order.query.filter_by(
                business_id=business.id,
                customer_id=_customer_id(business.id, phone),
            )
            .order_by(Order.id.desc())
            .first()
        )

        assert order is not None

        # Order rows are priced from the menu, not from the preview
        # text, and every line is persisted.
        assert OrderItem.query.filter_by(
            order_id=order.id
        ).count() == 3

        assert float(order.total_price) == pytest.approx(
            2 * BURGER_PRICE + COKE_PRICE + FRIES_PRICE
        )

    def test_inventory_is_reserved_on_confirmation(self):

        business = _seed_tenant("confirm_stock")
        phone = _phone()

        _preview_for(business.id, phone, f"2 {BURGER}")
        _seed_customer(business.id, phone)

        from services.ai.agent_tools import confirm_pending_order

        confirm_pending_order(business.id, phone)

        reserved = sum(
            float(reservation.quantity_reserved or 0)
            for reservation in InventoryReservation.query.filter_by(
                order_id=(
                    Order.query.filter_by(
                        business_id=business.id
                    )
                    .order_by(Order.id.desc())
                    .first()
                    .id
                ),
            ).all()
        )

        assert reserved == pytest.approx(2.0)


# ============================================================
# 10. INVENTORY AND QUANTITY LIMITS
# ============================================================

class TestInventoryAndLimits:

    def test_more_than_the_stock_cannot_be_ordered(self):
        """
        BURGER_STOCK is small on purpose: a request for far more than
        the kitchen can produce must not silently become a preview
        that can be confirmed.
        """

        business = _seed_tenant("stock_limit")
        phone = _phone()

        _preview_for(
            business.id,
            phone,
            f"10 {BURGER}",
        )

        from services.ai.agent_tools import confirm_pending_order

        result = confirm_pending_order(business.id, phone)

        order = Order.query.filter_by(
            business_id=business.id
        ).order_by(Order.id.desc()).first()

        if order is None:
            assert result.get("success") is not True
            return

        assert OrderItem.query.filter_by(
            order_id=order.id
        ).count() == 1

        total = sum(
            int(item.quantity)
            for item in OrderItem.query.filter_by(
                order_id=order.id
            ).all()
        )

        assert total <= BURGER_STOCK

    def test_a_quantity_within_stock_is_allowed(self):

        business = _seed_tenant("stock_ok")
        phone = _phone()

        _preview_for(business.id, phone, f"2 {BURGER}")

        from services.ai.agent_tools import confirm_pending_order

        confirm_pending_order(business.id, phone)

        order = (
            Order.query.filter_by(business_id=business.id)
            .order_by(Order.id.desc())
            .first()
        )

        assert order is not None

        item = OrderItem.query.filter_by(
            order_id=order.id
        ).first()

        assert int(item.quantity) == 2


# ============================================================
# 11. TENANT SAFETY
# ============================================================

class TestTenantSafety:

    def test_a_menu_item_from_another_tenant_is_rejected(self):

        mine = _seed_tenant("tenant_mine")
        theirs = _seed_tenant("tenant_theirs")

        foreign_item = Menu.query.filter_by(
            business_id=theirs.id,
            name=BURGER,
        ).first()

        assert foreign_item is not None
        assert foreign_item.business_id != mine.id

        from services.order_extraction.contract import (
            ExtractionValidationError,
            normalize_intent,
        )

        with pytest.raises(ExtractionValidationError):
            normalize_intent(
                {
                    "customer_name": "Intruder",
                    "customer_phone": _phone(),
                    "items": [
                        {
                            "menu_id": foreign_item.id,
                            "quantity": 1,
                        }
                    ],
                },
                mine,
            )

    def test_the_preview_never_carries_another_tenants_item(self):

        mine = _seed_tenant("tenant_mine2")
        theirs = _seed_tenant("tenant_theirs2")

        phone = _phone()

        _preview_for(
            mine.id,
            phone,
            "I want a Chicken Classic",
        )

        preview = _preview(mine.id, phone)

        if preview is None:
            return

        other_names = {
            item.name
            for item in Menu.query.filter_by(
                business_id=theirs.id
            ).all()
        }

        for line in _lines(preview):
            assert line["name"] not in other_names


# ============================================================
# 12. IDEMPOTENCY
# ============================================================

class TestIdempotency:

    def test_a_replayed_add_does_not_double_the_quantity(self):

        business = _seed_tenant("replay_add")
        phone = _phone()

        _preview_for(business.id, phone, f"I want a {BURGER}.")

        message_id = f"wamid.replay.{business.id}"

        from services.ai import agent

        first = agent.modify_pending_order(
            business.id,
            phone,
            f"Add 1 {COKE}.",
            "English",
            turn_message_id=message_id,
        )

        replay = agent.modify_pending_order(
            business.id,
            phone,
            f"Add 1 {COKE}.",
            "English",
            turn_message_id=message_id,
        )

        preview = _preview(business.id, phone)

        assert first is not None
        assert replay is not None
        assert _quantity(preview, COKE) == 1

    def test_a_replayed_whole_preview_creates_one_preview(self):

        business = _seed_tenant("replay_preview")
        phone = _phone()

        _seed_customer(business.id, phone)

        from services.ai.agent_tools import create_order_preview

        message_id = f"wamid.preview.{business.id}"

        create_order_preview(
            business.id,
            phone,
            f"2 {BURGER}",
            turn_message_id=message_id,
        )

        create_order_preview(
            business.id,
            phone,
            f"2 {BURGER}",
            turn_message_id=message_id,
        )

        previews = PendingOrder.query.filter_by(
            business_id=business.id,
            customer_id=_customer_id(business.id, phone),
        ).all()

        assert len(previews) == 1

        assert _quantity(previews[0], BURGER) == 2


# ============================================================
# 13. A REALISTIC MIXED-REGISTER CONVERSATION
# ============================================================

def test_a_full_mixed_english_french_conversation():
    """
    One order, four turns, two languages, one confirmation.
    """

    business = _seed_tenant("conversation")
    phone = _phone()

    # Turn 1 - English, one item.
    _preview_for(business.id, phone, f"I want 2 {BURGER}.")

    preview = _preview(business.id, phone)

    assert _quantity(preview, BURGER) == 2

    # Turn 2 - French, an addition.
    _add(business.id, phone, f"Ajoute 1 {COKE}")

    preview = _preview(business.id, phone)

    assert _quantity(preview, COKE) == 1

    # Turn 3 - mixed register, a correction naming the item.
    _set(
        business.id,
        phone,
        f"No, make the {BURGER} 3.",
    )

    preview = _preview(business.id, phone)

    assert _quantity(preview, BURGER) == 3

    # Turn 4 - a removal.
    _remove(business.id, phone, "Actually, remove the cola.")

    preview = _preview(business.id, phone)

    assert _quantity(preview, COKE) == 0

    # Nothing became an Order yet - for this tenant.
    assert Order.query.filter_by(
        business_id=business.id
    ).count() == 0

    from services.ai.agent_tools import confirm_pending_order

    confirm_pending_order(business.id, phone)

    order = (
        Order.query.filter_by(business_id=business.id)
        .order_by(Order.id.desc())
        .first()
    )

    assert order is not None

    item = OrderItem.query.filter_by(order_id=order.id).first()

    assert int(item.quantity) == 3
    assert item.name == BURGER
    assert float(order.total_price) == pytest.approx(
        3 * BURGER_PRICE
    )


def test_a_second_customer_never_sees_the_first_customers_order():
    """
    Two phones, one restaurant, two independent pending orders.
    """

    business = _seed_tenant("two_customers")

    first = _phone()
    second = _phone()

    _preview_for(business.id, first, f"2 {BURGER}")
    _preview_for(business.id, second, f"1 {COKE}")

    first_preview = _preview(business.id, first)
    second_preview = _preview(business.id, second)

    assert _quantity(first_preview, BURGER) == 2
    assert _quantity(second_preview, COKE) == 1

    # Changing one customer's order leaves the other untouched.
    _set(business.id, second, "Make that 5.")

    assert _quantity(
        _preview(business.id, first), BURGER
    ) == 2
    assert _quantity(
        _preview(business.id, second), COKE
    ) == 5


# ============================================================
# HELPERS
# ============================================================

def _preview_for(business_id, phone, message, language="English"):
    """
    Drive one "customer orders something" turn and return whatever
    the deterministic path produced.
    """

    from services.ai.agent_tools import create_order_preview

    _seed_customer(business_id, phone)

    return create_order_preview(
        business_id,
        phone,
        message,
    )


def _add(business_id, phone, message):
    from services.ai import agent

    return agent.modify_pending_order(
        business_id,
        phone,
        message,
        "English",
    )


def _set(business_id, phone, message):
    from services.ai import agent

    return agent.modify_pending_order(
        business_id,
        phone,
        message,
        "English",
    )


def _remove(business_id, phone, message):
    from services.ai import agent

    return agent.modify_pending_order(
        business_id,
        phone,
        message,
        "English",
    )