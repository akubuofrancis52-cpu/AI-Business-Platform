"""
Regressions for the canonical order contract.

Every scenario the order pipeline is required to handle is locked in
here against the real database and the real production functions:

    services.ai.order_interpreter   canonical contract
    services.ai.order_extractor     shared entry point
    services.ai.agent_tools         pending-order preview
    services.ai.agent               pending-order follow-ups

Two businesses with deliberately different menus are seeded, so every
test also proves that a product of one business can never be ordered
through another.

The only stubs are the language model, which must be proven not to
choose a product and not to set a price, and a hard offline guard on
the provider so a test that unexpectedly reaches it fails loudly.
"""

import itertools
import json
import os
import sys

from difflib import SequenceMatcher

import pytest

from app import app
from database.db import db
from models.business import Business
from models.customer import Customer
from models.menu import Menu
from models.order import Order
from models.pending_order import PendingOrder
from models.user import User

from services.ai import order_extractor
from services.ai.agent import (
    modify_pending_order,
    update_pending_order_quantity,
)
from services.ai.agent_tools import (
    create_order_preview,
    get_pending_order,
)
from services.ai.menu_intelligence import (
    token_forms,
    token_pair_similarity,
)
from services.ai.order_extractor import (
    extract_order,
    interpret_new_order,
)
from services.ai.order_interpreter import (
    OPERATION_ORDER,
    REASON_AMBIGUOUS,
    REASON_INVALID_QUANTITY,
    REASON_UNGROUNDED,
    REASON_UNMATCHED,
    interpret_and_resolve,
    interpret_order_message,
    interpretation_from_language_model,
    resolve_interpretation,
)


BUSINESS_A_NAME = "Contract Regression Restaurant A"
BUSINESS_B_NAME = "Contract Regression Restaurant B"

# Two chicken products on purpose: the bare word "chicken" must stay
# ambiguous instead of being resolved to whichever row sorts first.
MENU_A = (
    ("Signature Lebanese Shawarma", 2500.0, "Main", True),
    ("Classic Margherita Pizza", 3000.0, "Main", True),
    ("Grilled Chicken Wrap", 2000.0, "Main", True),
    ("Chicken Burger", 2200.0, "Main", True),
    ("Crispy Chicken Wings", 1800.0, "Starters", True),
    ("Fries", 1000.0, "Sides", True),
    ("Lemonade", 900.0, "Drinks", True),
    ("Unavailable Special", 5000.0, "Main", False),
)

MENU_B = (
    ("Sushi Roll", 4000.0, "Main", True),
    ("Miso Soup", 1200.0, "Starters", True),
    ("Attieke Poulet", 2500.0, "Main", True),
    ("Pizza", 3500.0, "Main", True),
    ("Cola", 700.0, "Drinks", True),
)

PHONE_SEQUENCE = itertools.count(1)


def _seed_business(name, username, menu_rows):
    """Create one business with its own menu and return its id."""

    user = User.query.filter_by(username=username).first()

    if not user:
        user = User(
            username=username,
            email=f"{username}@example.com",
        )
        user.set_password("test-password")
        db.session.add(user)
        db.session.flush()

    business = Business.query.filter_by(name=name).first()

    if not business:
        business = Business(
            name=name,
            business_type="Restaurant",
            owner_id=user.id,
        )
        db.session.add(business)
        db.session.flush()

    for item_name, price, category, available in menu_rows:
        existing = Menu.query.filter_by(
            business_id=business.id,
            name=item_name,
        ).first()

        if existing:
            existing.price = price
            existing.category = category
            existing.available = available
            continue

        db.session.add(
            Menu(
                name=item_name,
                description=f"Contract regression item: {item_name}",
                price=price,
                category=category,
                available=available,
                business_id=business.id,
            )
        )

    db.session.commit()

    return business.id


def _new_phone():
    return f"CONTRACT-{next(PHONE_SEQUENCE):04d}"


def _new_customer(business_id):
    """
    Register a customer of this business.

    A pending order belongs to a customer row, so any test that reads
    one back through get_pending_order() needs one to exist.
    """

    phone = _new_phone()

    db.session.add(
        Customer(
            name="Contract Regression Customer",
            phone=phone,
            business_id=business_id,
        )
    )

    db.session.commit()

    return phone


@pytest.fixture(autouse=True)
def seeded_businesses():
    """Seed both businesses once and share their ids with every test."""

    with app.app_context():
        business_a = _seed_business(
            BUSINESS_A_NAME,
            "contract_regression_a",
            MENU_A,
        )
        business_b = _seed_business(
            BUSINESS_B_NAME,
            "contract_regression_b",
            MENU_B,
        )

    yield {
        "a": business_a,
        "b": business_b,
    }


@pytest.fixture(autouse=True)
def no_real_provider(monkeypatch):
    """
    Make any unexpected language-model call fail loudly.

    A test that wants the model patches it itself.
    """

    class UnexpectedProvider(object):

        def __init__(self, *args, **kwargs):
            raise AssertionError(
                "The language model was called unexpectedly."
            )

    monkeypatch.setattr(
        order_extractor,
        "OpenAIProvider",
        UnexpectedProvider,
    )

    yield


def _line_for(resolution, name):
    for line in resolution.lines:
        if line.menu.name == name:
            return line

    return None


def _reasons(resolution):
    return [
        entry.reason
        for entry in resolution.unmatched
    ]


def _quantities(resolution):
    return {
        line.menu.name: line.quantity
        for line in resolution.lines
    }


# ============================================================
# SCENARIO COVERAGE REPORT
# ============================================================

# Every scenario the refactor promised, mapped to the test that locks
# it in. Checked in both directions below, so neither a scenario nor a
# test can quietly disappear.
REQUIRED_SCENARIOS = {
    "single item": (
        "test_single_item_order_uses_the_database_price"
    ),
    "multiple items": (
        "test_multiple_items_keep_their_own_quantities"
    ),
    "French": (
        "test_french_messages_resolve_like_english_ones"
    ),
    "zero and negative quantity": (
        "test_non_positive_quantity_is_reported_and_never_ordered"
    ),
    "typo": (
        "test_typo_still_resolves_to_the_real_product"
    ),
    "ambiguous word": (
        "test_ambiguous_word_is_never_guessed"
    ),
    "unknown product": (
        "test_unknown_product_is_reported_unmatched"
    ),
    "partial match": (
        "test_partial_match_keeps_the_understood_item"
    ),
    "unavailable product": (
        "test_unavailable_product_is_never_ordered"
    ),
    "question": (
        "test_question_is_never_an_order"
    ),
    "duplicate mention": (
        "test_same_product_twice_becomes_one_line"
    ),
    "another business": (
        "test_product_of_another_business_is_never_resolved"
    ),
    "database price": (
        "test_preview_prices_come_from_the_database"
    ),
    "language model": (
        "test_language_model_cannot_invent_a_product"
    ),
    "add": (
        "test_add_uses_the_canonical_path"
    ),
    "remove": (
        "test_remove_uses_the_canonical_path"
    ),
    "set quantity": (
        "test_set_quantity_uses_the_canonical_path"
    ),
    "quantity follow-up": (
        "test_quantity_follow_up_uses_the_canonical_path"
    ),
    "turn replay": (
        "test_replayed_delivery_does_not_apply_a_change_twice"
    ),
}

ADDITIONAL_LOCKED_BEHAVIOUR = {
    "test_ambiguous_word_is_never_guessed": (
        "an ambiguous word is reported, never resolved"
    ),
    "test_language_model_cannot_resolve_an_ambiguity": (
        "the ambiguous word never reaches the language model"
    ),
    "test_same_word_resolves_per_business_menu": (
        "the same word resolves per business menu"
    ),
    "test_language_model_is_not_consulted_when_nothing_is_unknown": (
        "a partly known message is not re-read by the model"
    ),
    "test_language_model_is_not_consulted_for_a_product_not_on_the_menu": (
        "a product that is simply not sold is not re-read"
    ),
    "test_language_model_price_is_ignored_in_favour_of_the_database": (
        "a model price is ignored"
    ),
    "test_language_model_zero_quantity_is_still_invalid": (
        "a model quantity of zero is still refused"
    ),
    "test_language_model_cannot_invent_a_real_menu_item": (
        "an invented candidate matching a real row is still refused"
    ),
    "test_language_model_grounding_requires_a_message": (
        "a candidate with no customer words to ground it is refused"
    ),
    "test_language_model_may_normalise_a_grounded_candidate": (
        "a grounded candidate may be normalised"
    ),
    "test_language_model_may_read_a_french_candidate": (
        "a grounded French candidate still resolves"
    ),
    "test_language_model_spelling_variant_is_grounded": (
        "a misspelled customer word still grounds a candidate"
    ),
    "test_language_model_unknown_grounded_item_stays_unmatched": (
        "a grounded but unsold item is unmatched, not ungrounded"
    ),
    "test_legacy_extract_order_shape_is_preserved": (
        "the legacy result shape is preserved"
    ),
    "test_remove_uses_the_database_price_to_recompute_the_total": (
        "a removal recomputes the total from database prices"
    ),
    "test_remove_of_an_item_not_in_the_order_changes_nothing": (
        "removing an unordered item changes nothing"
    ),
    "test_set_quantity_of_an_unordered_product_is_refused": (
        "setting the quantity of an unordered product is refused"
    ),
    "test_quantity_follow_up_rejects_a_non_positive_number": (
        "a non positive follow-up number is refused"
    ),
    "test_replayed_delivery_keeps_one_preview": (
        "a replayed preview is stored once"
    ),
    "test_scenario_coverage_is_complete": (
        "this coverage map itself"
    ),
    "test_fuzzy_similarity_does_not_depend_on_hash_seed": (
        "fuzzy similarity is stable across processes"
    ),
}


def test_scenario_coverage_is_complete():
    """
    Keep the promised scenario list and this file in step.

    It fails if a required scenario loses its test, and also if a
    test is added without saying which scenario it covers, so the
    coverage report cannot rot.
    """

    defined = {
        name
        for name in dir(sys.modules[__name__])
        if name.startswith("test_")
    }

    mapped = (
        set(REQUIRED_SCENARIOS.values())
        | set(ADDITIONAL_LOCKED_BEHAVIOUR)
    )

    missing_tests = {
        scenario: test_name
        for scenario, test_name in sorted(
            REQUIRED_SCENARIOS.items()
        )
        if test_name not in defined
    }

    assert not missing_tests, (
        f"Scenarios without a test: {missing_tests}"
    )

    unmapped = sorted(defined - mapped)

    assert not unmapped, (
        "These tests are not listed in the coverage report: "
        f"{unmapped}"
    )


# ============================================================
# 1. SINGLE ITEM
# ============================================================

def test_single_item_order_uses_the_database_price(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        resolution = interpret_new_order(
            business_id,
            "I want 2 Signature Lebanese Shawarma",
        )

        assert [
            line.menu.name
            for line in resolution.lines
        ] == ["Signature Lebanese Shawarma"]

        line = resolution.lines[0]

        assert line.quantity == 2
        assert line.price == 2500.0
        assert line.subtotal == 5000.0
        assert resolution.total == 5000.0
        assert not resolution.unmatched


# ============================================================
# 2. MULTIPLE ITEMS
# ============================================================

def test_multiple_items_keep_their_own_quantities(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        resolution = interpret_new_order(
            business_id,
            "I'd like a Classic Margherita Pizza and 3 fries",
        )

        assert _quantities(resolution) == {
            "Classic Margherita Pizza": 1,
            "Fries": 3,
        }

        assert resolution.total == 6000.0


# ============================================================
# 3. FRENCH
# ============================================================

@pytest.mark.parametrize(
    "message,expected",
    [
        (
            "je veux 2 shawarmas",
            {"Signature Lebanese Shawarma": 2},
        ),
        (
            "je voudrais 2 shawarmas et une limonade svp",
            {
                "Signature Lebanese Shawarma": 2,
                "Lemonade": 1,
            },
        ),
        (
            "J'ai envie d'une pizza et 2 frites",
            {
                "Classic Margherita Pizza": 1,
                "Fries": 2,
            },
        ),
    ],
)
def test_french_messages_resolve_like_english_ones(
    message,
    expected,
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        resolution = interpret_new_order(
            business_id,
            message,
        )

        assert _quantities(resolution) == expected


# ============================================================
# 4. ZERO AND NEGATIVE QUANTITIES
# ============================================================

@pytest.mark.parametrize(
    "message",
    [
        "0 lemonades please",
        "give me -2 lemonades",
        "- 2 lemonades",
        "I want lemonades times zero",
        "lemonades x 0",
    ],
)
def test_non_positive_quantity_is_reported_and_never_ordered(
    message,
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        resolution = interpret_new_order(
            business_id,
            message,
        )

        assert not resolution.lines, (
            "A non-positive quantity must never become an order line: "
            f"{message!r} -> {resolution.to_legacy_dict()}"
        )

        assert REASON_INVALID_QUANTITY in _reasons(
            resolution
        ), _reasons(resolution)


# ============================================================
# 5. TYPO
# ============================================================

def test_typo_still_resolves_to_the_real_product(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        resolution = interpret_new_order(
            business_id,
            "one clasic margarita pizza please",
        )

        line = _line_for(
            resolution,
            "Classic Margherita Pizza",
        )

        assert line is not None, (
            resolution.to_diagnostic_dict()
        )

        assert line.quantity == 1
        assert line.price == 3000.0


# ============================================================
# 5b. STABLE SIMILARITY
# ============================================================

def test_fuzzy_similarity_does_not_depend_on_hash_seed():
    """
    Two words are compared by their best pair of surface forms, not
    by one form picked out of a set.

    "fries" has the forms "fri" and "fry", and both are three
    characters, so choosing a single form by length left the score
    dependent on set iteration order, and therefore on the process
    hash seed. The same message then ordered differently from one
    restart to the next.
    """

    def best_possible(first, second):

        return max(
            SequenceMatcher(
                None,
                first_form,
                second_form,
            ).ratio()
            for first_form in token_forms(first)
            for second_form in token_forms(second)
        )

    for first, second in (
        ("frites", "fries"),
        ("limonade", "limonades"),
        ("cheezburger", "cheeseburger"),
        ("pizza", "pizzas"),
        ("frite", "fries"),
    ):

        assert token_pair_similarity(
            first, second
        ) == best_possible(first, second), (
            f"{first!r} vs {second!r} must score its best "
            "surface forms, not an arbitrary one"
        )

    # The pair that used to swing between processes.
    assert token_pair_similarity(
        "frites", "fries"
    ) >= 0.85


# ============================================================
# 6. AMBIGUOUS WORD
# ============================================================

def test_ambiguous_word_is_never_guessed(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        resolution = interpret_new_order(
            business_id,
            "2 chicken please",
        )

        assert not resolution.lines, (
            "An ambiguous word must not become an order line: "
            f"{resolution.to_diagnostic_dict()}"
        )

        assert REASON_AMBIGUOUS in _reasons(
            resolution
        ), _reasons(resolution)

        options = [
            entry.options
            for entry in resolution.unmatched
            if entry.reason == REASON_AMBIGUOUS
        ][0]

        assert "Grilled Chicken Wrap" in options
        assert "Chicken Burger" in options
        assert "Crispy Chicken Wings" in options


# ============================================================
# 7. UNKNOWN PRODUCT
# ============================================================

def test_unknown_product_is_reported_unmatched(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        resolution = interpret_new_order(
            business_id,
            "3 tacos al pastor",
        )

        assert not resolution.lines
        assert REASON_UNMATCHED in _reasons(
            resolution
        ), _reasons(resolution)


# ============================================================
# 8. PARTIAL MATCH
# ============================================================

def test_partial_match_keeps_the_understood_item(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        resolution = interpret_new_order(
            business_id,
            "2 lemonades and 3 tacos al pastor",
        )

        assert _quantities(resolution) == {"Lemonade": 2}
        assert REASON_UNMATCHED in _reasons(
            resolution
        )
        assert resolution.total == 1800.0


# ============================================================
# 9. UNAVAILABLE PRODUCT
# ============================================================

def test_unavailable_product_is_never_ordered(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        resolution = interpret_new_order(
            business_id,
            "2 Unavailable Special",
        )

        assert not resolution.lines
        assert resolution.unmatched_candidates


# ============================================================
# 10. QUESTION
# ============================================================

def test_question_is_never_an_order(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        interpretation = interpret_order_message(
            "do you have 2 shawarmas?",
            business_id=business_id,
            menu_items=order_extractor.load_available_menu(
                business_id
            ),
        )

        assert interpretation.is_question
        assert not interpretation.items

        resolution = interpret_and_resolve(
            "il y a quoi comme pizza",
            business_id,
            menu_items=order_extractor.load_available_menu(
                business_id
            ),
        )

        assert not resolution.lines


# ============================================================
# 11. DUPLICATE MENTION
# ============================================================

def test_same_product_twice_becomes_one_line(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        resolution = interpret_new_order(
            business_id,
            "2 lemonades and 3 more lemonades",
        )

        assert len(resolution.lines) == 1
        assert resolution.lines[0].quantity == 5
        assert resolution.total == 4500.0


# ============================================================
# 12. ANOTHER BUSINESS
# ============================================================

@pytest.mark.parametrize(
    "business_key,message",
    [
        ("a", "2 sushi rolls"),
        ("b", "2 shawarmas"),
        ("b", "one lemonade"),
        ("a", "3 colas"),
    ],
)
def test_product_of_another_business_is_never_resolved(
    business_key,
    message,
    seeded_businesses,
):
    business_id = seeded_businesses[business_key]

    with app.app_context():

        resolution = interpret_new_order(
            business_id,
            message,
        )

        assert not resolution.lines, (
            f"Business {business_key} resolved another "
            f"business's product: {message!r} -> "
            f"{resolution.to_diagnostic_dict()}"
        )

        assert resolution.unmatched_candidates


def test_same_word_resolves_per_business_menu(
    seeded_businesses,
):
    """
    "pizza" is a complete product in business B and only part of a
    product name in business A, so it must resolve differently.
    """

    with app.app_context():

        business_a = interpret_new_order(
            seeded_businesses["a"],
            "one pizza",
        )

        business_b = interpret_new_order(
            seeded_businesses["b"],
            "one pizza",
        )

        assert _quantities(business_a) == {
            "Classic Margherita Pizza": 1
        }
        assert _quantities(business_b) == {"Pizza": 1}


# ============================================================
# 13. DATABASE PRICE
# ============================================================

def test_preview_prices_come_from_the_database(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        phone = _new_customer(business_id)

        result = create_order_preview(
            business_id,
            phone,
            "2 fries and a lemonade",
        )

        assert result.get("success") is True

        preview = get_pending_order(
            business_id,
            phone,
        )

        assert preview.get("success") is True

        stored = preview["preview"]

        items = {
            item["name"]: item
            for item in stored["items"]
        }

        assert items["Fries"]["price"] == 1000.0
        assert items["Fries"]["subtotal"] == 2000.0
        assert items["Lemonade"]["price"] == 900.0

        assert stored["total"] == 2900.0

        # A preview is not an order.
        assert not Order.query.filter_by(
            customer_phone=phone,
        ).all()


# ============================================================
# 14. LANGUAGE MODEL
# ============================================================

def test_language_model_is_not_consulted_when_nothing_is_unknown(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        resolution = interpret_new_order(
            business_id,
            "2 lemonades and 3 tacos al pastor",
        )

        assert _quantities(resolution) == {"Lemonade": 2}

        # The unmatched part is a decision, not a request for help.
        assert resolution.interpretation.source == (
            "deterministic"
        )


def test_language_model_is_not_consulted_for_a_product_not_on_the_menu(
    seeded_businesses,
):
    """
    The customer's words were read correctly. The product simply is
    not sold here, and a model asked to read the sentence again is
    how a language model substitutes something sellable.
    """

    business_id = seeded_businesses["a"]

    with app.app_context():

        resolution = interpret_new_order(
            business_id,
            "3 tacos al pastor",
        )

        assert resolution.interpretation.source == (
            "deterministic"
        )

        assert not resolution.lines
        assert REASON_UNMATCHED in _reasons(resolution)


def test_language_model_cannot_resolve_an_ambiguity(
    seeded_businesses,
    monkeypatch,
):
    business_id = seeded_businesses["a"]

    class DecidingProvider(object):

        def __init__(self, *args, **kwargs):
            raise AssertionError(
                "The language model must never be asked to "
                "choose between three chicken dishes."
            )

    with app.app_context():

        monkeypatch.setattr(
            order_extractor,
            "OpenAIProvider",
            DecidingProvider,
        )

        resolution = interpret_new_order(
            business_id,
            "2 chicken please",
        )

        assert not resolution.lines, (
            "An ambiguous word must be asked about, never decided "
            f"by the model: {resolution.to_diagnostic_dict()}"
        )

        assert REASON_AMBIGUOUS in _reasons(
            resolution
        )


def test_language_model_cannot_invent_a_product(
    seeded_businesses,
):
    """
    Whatever the model proposes is a candidate phrase, never a
    product. A product it invented resolves to nothing.
    """

    business_id = seeded_businesses["a"]

    with app.app_context():

        interpretation = (
            interpretation_from_language_model(
                {
                    "items": [
                        {
                            "candidate": "Truffle Foie Gras",
                            "quantity": 2,
                            "price": 1,
                        },
                    ],
                },
                message="un petit quelque chose de bon",
            )
        )

        resolution = resolve_interpretation(
            interpretation,
            business_id,
        )

        assert not resolution.lines, (
            resolution.to_diagnostic_dict()
        )

        assert resolution.unmatched_candidates


def test_language_model_price_is_ignored_in_favour_of_the_database(
    seeded_businesses,
):
    """
    The model may re-segment a candidate the customer really named,
    but the price is the database price, always.
    """

    business_id = seeded_businesses["a"]

    with app.app_context():

        interpretation = (
            interpretation_from_language_model(
                {
                    "items": [
                        {
                            "candidate": "lemonades",
                            "quantity": 2,
                            "price": 1,
                        },
                    ],
                },
                message="je veux deux lemonades",
            )
        )

        resolution = resolve_interpretation(
            interpretation,
            business_id,
        )

        line = _line_for(resolution, "Lemonade")

        assert line is not None

        # The model said 1. The database says 900.
        assert line.price == 900.0
        assert line.subtotal == 1800.0
        assert resolution.total == 1800.0


def test_language_model_zero_quantity_is_still_invalid(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        interpretation = (
            interpretation_from_language_model(
                {
                    "items": [
                        {
                            "candidate": "lemonades",
                            "quantity": 0,
                        },
                    ],
                },
                message="je veux zero lemonades",
            )
        )

        resolution = resolve_interpretation(
            interpretation,
            business_id,
        )

        assert not resolution.lines
        assert REASON_INVALID_QUANTITY in _reasons(
            resolution
        )


# ============================================================
# 14b. LANGUAGE MODEL GROUNDING
#
# The model may normalise a candidate the customer really named. It
# may never turn a request that named no product into a real menu
# item, however plausible that item looks against this business's
# menu.
# ============================================================

@pytest.mark.parametrize(
    "message,candidate",
    (
        # A real row of business A, proposed for a message that names
        # no product at all.
        (
            "Give me something filling",
            "Crispy Chicken Wings",
        ),
        (
            "I want something spicy",
            "Signature Lebanese Shawarma",
        ),
        (
            "Je veux quelque chose de bon",
            "Classic Margherita Pizza",
        ),
        (
            "surprise me",
            "Lemonade",
        ),
    ),
)
def test_language_model_cannot_invent_a_real_menu_item(
    seeded_businesses,
    message,
    candidate,
):
    """
    An invented candidate that happens to match a real Menu row is
    still an invention. It must resolve to nothing, and it must be
    reported as ungrounded rather than unmatched against the menu.
    """

    business_id = seeded_businesses["a"]

    with app.app_context():

        interpretation = (
            interpretation_from_language_model(
                {
                    "items": [
                        {
                            "candidate": candidate,
                            "quantity": 2,
                        },
                    ],
                },
                message=message,
            )
        )

        resolution = resolve_interpretation(
            interpretation,
            business_id,
        )

        assert not resolution.lines, (
            resolution.to_diagnostic_dict()
        )

        assert REASON_UNGROUNDED in _reasons(
            resolution
        )

        assert candidate.lower() in (
            resolution.unmatched_candidates
        )


def test_language_model_grounding_requires_a_message(
    seeded_businesses,
):
    """
    With no customer words to check against, nothing is grounded.
    """

    business_id = seeded_businesses["a"]

    with app.app_context():

        interpretation = (
            interpretation_from_language_model(
                {
                    "items": [
                        {
                            "candidate": "Lemonade",
                            "quantity": 1,
                        },
                    ],
                },
                message="",
            )
        )

        resolution = resolve_interpretation(
            interpretation,
            business_id,
        )

        assert not resolution.lines
        assert REASON_UNGROUNDED in _reasons(
            resolution
        )


def test_language_model_may_normalise_a_grounded_candidate(
    seeded_businesses,
):
    """
    The model may re-segment, drop a determiner or fix a plural, as
    long as the customer's own words are still there.
    """

    business_id = seeded_businesses["a"]

    with app.app_context():

        interpretation = (
            interpretation_from_language_model(
                {
                    "items": [
                        {
                            "candidate": "le lemonade",
                            "quantity": 2,
                        },
                    ],
                },
                message="je veux deux lemonades",
            )
        )

        resolution = resolve_interpretation(
            interpretation,
            business_id,
        )

        line = _line_for(resolution, "Lemonade")

        assert line is not None
        assert line.quantity == 2


def test_language_model_may_read_a_french_candidate(
    seeded_businesses,
):
    """
    A French message the deterministic grammar could not read, with
    candidates the model derived from it, still resolves.
    """

    business_id = seeded_businesses["a"]

    with app.app_context():

        interpretation = (
            interpretation_from_language_model(
                {
                    "items": [
                        {
                            "candidate": "Frites",
                            "quantity": 2,
                        },
                        {
                            "candidate": "Limonade",
                            "quantity": 1,
                        },
                    ],
                },
                message="deux frites et une limonade",
            )
        )

        resolution = resolve_interpretation(
            interpretation,
            business_id,
        )

        assert _line_for(resolution, "Fries") is not None
        assert _line_for(
            resolution, "Lemonade"
        ) is not None
        assert not resolution.unmatched


def test_language_model_spelling_variant_is_grounded(
    seeded_businesses,
):
    """
    A typo in the customer's message is still the customer's word.
    """

    business_id = seeded_businesses["a"]

    with app.app_context():

        interpretation = (
            interpretation_from_language_model(
                {
                    "items": [
                        {
                            "candidate": "Chicken Burger",
                            "quantity": 1,
                        },
                    ],
                },
                message="i want a chiken burger",
            )
        )

        resolution = resolve_interpretation(
            interpretation,
            business_id,
        )

        line = _line_for(
            resolution, "Chicken Burger"
        )

        assert line is not None


def test_language_model_unknown_grounded_item_stays_unmatched(
    seeded_businesses,
):
    """
    A grounded candidate that simply is not sold here is reported as
    unmatched, not as ungrounded: the customer really named it.
    """

    business_id = seeded_businesses["a"]

    with app.app_context():

        interpretation = (
            interpretation_from_language_model(
                {
                    "items": [
                        {
                            "candidate": "truffle burger",
                            "quantity": 1,
                        },
                    ],
                },
                message="i want a truffle burger",
            )
        )

        resolution = resolve_interpretation(
            interpretation,
            business_id,
        )

        assert not resolution.lines
        assert REASON_UNMATCHED in _reasons(
            resolution
        )
        assert REASON_UNGROUNDED not in _reasons(
            resolution
        )


# ============================================================
# 15. LEGACY RESULT SHAPE
# ============================================================

def test_legacy_extract_order_shape_is_preserved(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        result = extract_order(
            business_id,
            "2 fries",
        )

        assert set(result) == {
            "items",
            "total",
            "currency",
            "status",
            "unmatched",
        }

        assert result["status"] == "pending"
        assert result["currency"] == "FCFA"
        assert result["total"] == 2000.0
        assert result["unmatched"] == []
        assert result["items"] == [
            {
                "name": "Fries",
                "quantity": 2,
                "price": 1000.0,
                "subtotal": 2000.0,
            }
        ]


# ============================================================
# 16. ADD, REMOVE AND SET ON A PENDING ORDER
# ============================================================

def _seed_pending(business_id, items):
    phone = _new_phone()

    customer = Customer(
        name="Contract Regression Customer",
        phone=phone,
        business_id=business_id,
    )

    db.session.add(customer)
    db.session.flush()

    preview = PendingOrder(
        business_id=business_id,
        customer_id=customer.id,
        items_json=json.dumps(items),
        total_price=float(
            sum(
                item["subtotal"]
                for item in items
            )
        ),
        status="pending",
    )

    db.session.add(preview)
    db.session.commit()

    return phone


def _pending_row(business_id, phone):
    """
    Read this customer's pending preview back from the database.

    The session is dropped first, so this is persisted state and not
    the in-memory identity map of the call that wrote it.
    """

    db.session.expire_all()
    db.session.remove()

    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=phone,
    ).first()

    assert customer is not None

    return (
        PendingOrder.query
        .filter_by(
            business_id=business_id,
            customer_id=customer.id,
            status="pending",
        )
        .order_by(PendingOrder.id.desc())
        .first()
    )


def _stored_items(business_id, phone):
    row = _pending_row(business_id, phone)

    assert row is not None

    return json.loads(row.items_json)


def _stored_total(business_id, phone):
    row = _pending_row(business_id, phone)

    assert row is not None

    return float(row.total_price)


def test_add_uses_the_canonical_path(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        phone = _seed_pending(
            business_id,
            [
                {
                    "name": "Fries",
                    "quantity": 1,
                    "price": 1000.0,
                    "subtotal": 1000.0,
                }
            ],
        )

        result = modify_pending_order(
            business_id,
            phone,
            "add 2 lemonades",
            "English",
        )

        assert result is not None

        items = {
            item["name"]: item["quantity"]
            for item in _stored_items(
                business_id,
                phone
            )
        }

        assert items == {
            "Fries": 1,
            "Lemonade": 2,
        }


def test_remove_uses_the_canonical_path(
    seeded_businesses,
):
    """
    A bare "remove the fries" removes one unit, which is the
    established behaviour of the pending-order modifier.
    """

    business_id = seeded_businesses["a"]

    with app.app_context():

        phone = _seed_pending(
            business_id,
            [
                {
                    "name": "Fries",
                    "quantity": 3,
                    "price": 1000.0,
                    "subtotal": 3000.0,
                },
                {
                    "name": "Lemonade",
                    "quantity": 1,
                    "price": 900.0,
                    "subtotal": 900.0,
                },
            ],
        )

        result = modify_pending_order(
            business_id,
            phone,
            "remove the fries",
            "English",
        )

        assert result is not None

        items = {
            item["name"]: item["quantity"]
            for item in _stored_items(
                business_id,
                phone
            )
        }

        assert items == {
            "Fries": 2,
            "Lemonade": 1,
        }


def test_remove_uses_the_database_price_to_recompute_the_total(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        phone = _seed_pending(
            business_id,
            [
                {
                    "name": "Lemonade",
                    "quantity": 2,
                    "price": 900.0,
                    "subtotal": 1800.0,
                }
            ],
        )

        modify_pending_order(
            business_id,
            phone,
            "remove 1 lemonade",
            "English",
        )

        assert _stored_total(business_id, phone) == 900.0


def test_remove_of_an_item_not_in_the_order_changes_nothing(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        phone = _seed_pending(
            business_id,
            [
                {
                    "name": "Fries",
                    "quantity": 2,
                    "price": 1000.0,
                    "subtotal": 2000.0,
                }
            ],
        )

        result = modify_pending_order(
            business_id,
            phone,
            "remove the sushi roll",
            "English",
        )

        assert result is not None

        items = {
            item["name"]: item["quantity"]
            for item in _stored_items(
                business_id,
                phone
            )
        }

        assert items == {"Fries": 2}


def test_set_quantity_uses_the_canonical_path(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        phone = _seed_pending(
            business_id,
            [
                {
                    "name": "Fries",
                    "quantity": 1,
                    "price": 1000.0,
                    "subtotal": 1000.0,
                }
            ],
        )

        result = modify_pending_order(
            business_id,
            phone,
            "set the fries to 4",
            "English",
        )

        assert result is not None

        items = {
            item["name"]: item["quantity"]
            for item in _stored_items(
                business_id,
                phone
            )
        }

        assert items == {"Fries": 4}


def test_set_quantity_of_an_unordered_product_is_refused(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        phone = _seed_pending(
            business_id,
            [
                {
                    "name": "Fries",
                    "quantity": 1,
                    "price": 1000.0,
                    "subtotal": 1000.0,
                }
            ],
        )

        modify_pending_order(
            business_id,
            phone,
            "set the fries to 4",
            "English",
        )

        result = modify_pending_order(
            business_id,
            phone,
            "set the chicken burger to 2",
            "English",
        )

        assert result is not None

        items = {
            item["name"]: item["quantity"]
            for item in _stored_items(
                business_id,
                phone
            )
        }

        assert items == {"Fries": 4}


# ============================================================
# 17. QUANTITY FOLLOW-UP
# ============================================================

def test_quantity_follow_up_uses_the_canonical_path(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        phone = _seed_pending(
            business_id,
            [
                {
                    "name": "Fries",
                    "quantity": 1,
                    "price": 1000.0,
                    "subtotal": 1000.0,
                }
            ],
        )

        result = update_pending_order_quantity(
            business_id,
            phone,
            "make it 3",
        )

        assert result is not None

        items = {
            item["name"]: item["quantity"]
            for item in _stored_items(
                business_id,
                phone
            )
        }

        assert items == {"Fries": 3}


def test_quantity_follow_up_rejects_a_non_positive_number(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        phone = _seed_pending(
            business_id,
            [
                {
                    "name": "Fries",
                    "quantity": 2,
                    "price": 1000.0,
                    "subtotal": 2000.0,
                }
            ],
        )

        update_pending_order_quantity(
            business_id,
            phone,
            "make it 0",
        )

        items = {
            item["name"]: item["quantity"]
            for item in _stored_items(
                business_id,
                phone
            )
        }

        assert items == {"Fries": 2}


# ============================================================
# 18. TURN REPLAY
# ============================================================

def test_replayed_delivery_does_not_apply_a_change_twice(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]

    with app.app_context():

        phone = _seed_pending(
            business_id,
            [
                {
                    "name": "Fries",
                    "quantity": 1,
                    "price": 1000.0,
                    "subtotal": 1000.0,
                }
            ],
        )

        turn_message_id = "wamid.contract.replay"

        for _ in range(2):

            modify_pending_order(
                business_id,
                phone,
                "add 2 lemonades",
                "English",
                turn_message_id=turn_message_id,
            )

        items = {
            item["name"]: item["quantity"]
            for item in _stored_items(
                business_id,
                phone
            )
        }

        assert items == {
            "Fries": 1,
            "Lemonade": 2,
        }, (
            "A replayed WhatsApp delivery must not add the "
            f"same delta twice: {items}"
        )


def test_replayed_delivery_keeps_one_preview(
    seeded_businesses,
):
    business_id = seeded_businesses["a"]
    turn_message_id = "wamid.contract.preview.replay"

    with app.app_context():

        # The price this business sells lemonade at, read from the menu
        # row rather than copied from MENU_A. A line that arrived from
        # any other source would carry that source's price, so pinning
        # it here is what separates "this message wrote this line"
        # from "something else was already in the row".
        lemonade_price = Menu.query.filter_by(
            business_id=business_id,
            name="Lemonade",
        ).first().price

        phone = _new_customer(business_id)

        customer = Customer.query.filter_by(
            business_id=business_id,
            phone=phone,
        ).first()

        assert customer is not None

        # Every draft that exists anywhere in the database, recorded
        # before this message is processed. A replay must write to one
        # row and touch no other; anything that moved underneath here
        # is another tenant's order being read or written by this
        # delivery.
        foreign_before = {
            row.id: (row.items_json, row.total_price, row.revision)
            for row in PendingOrder.query.all()
            if row.id != customer.id
        }

        for _ in range(2):

            create_order_preview(
                business_id,
                phone,
                "2 lemonades",
                turn_message_id=turn_message_id,
            )

        previews = PendingOrder.query.filter_by(
            business_id=business_id,
            customer_id=customer.id,
        ).all()

        assert len(previews) == 1, (
            "A replayed delivery must not create a second "
            f"preview, got {len(previews)}"
        )

        preview = previews[0]

        items = json.loads(preview.items_json)

        # This draft belongs to a phone number this module has just
        # minted, and it is the first thing written to it, so the only
        # line that may be in it is the lemonade the message named.
        #
        # Reading items[0] was right, and the reason it failed in a
        # full-suite run was not a legitimate pre-existing line: a line
        # from another test module was already sitting in this row.
        # That row was an orphaned PendingOrder whose customer and
        # business had been deleted by test_frontend_render.py's
        # teardown, which truncated whole tables. SQLite handed the
        # freed rowids out again, this module allocated the same
        # business_id/customer_id, and the pending-order merge -
        # correctly scoped to (business_id, customer_id) - adopted the
        # orphan. The production code was never reading another
        # tenant's draft; two tenants had been given one identity.
        #
        # The assertions are per name and the length is pinned, so the
        # property survives line ordering and still fails if a line
        # this message never named turns up.
        assert len(items) == 1, (
            "a draft created for this message must hold only what the "
            f"message named, got {items}"
        )

        lemonades = [
            item for item in items
            if str(item.get("name", "")).lower() == "lemonade"
        ]

        assert len(lemonades) == 1, (
            "the replayed delivery must leave exactly one lemonade "
            f"line, got {items}"
        )

        lemonade = lemonades[0]

        assert lemonade["quantity"] == 2, (
            "the replay must not add the quantity a second time, "
            f"got {lemonade['quantity']}"
        )

        # A replay that reaches this row a second time merges into the
        # line already there rather than appending, so quantity still
        # reads 2. It is the *price* that betrays an adopted foreign
        # line: this business sells lemonade at its own price, and a
        # line carried in from a row belonging to some other menu
        # keeps that menu's price. Name and quantity alone cannot tell
        # the two apart.
        assert float(lemonade["price"]) == float(lemonade_price), (
            "the line must be priced from this business's own menu, "
            f"expected {lemonade_price}, got {lemonade['price']}"
        )

        assert float(lemonade["subtotal"]) == float(
            lemonade_price * 2
        ), (
            "the subtotal must be this menu's price times the ordered "
            f"quantity, expected {lemonade_price * 2}, "
            f"got {lemonade['subtotal']}"
        )

        # The stored total is the sum of the stored lines, so it fails
        # for the same reason even if a single line were tampered
        # with.
        assert float(preview.total_price) == float(
            lemonade_price * 2
        ), (
            "the stored total must be this business's price times two, "
            f"expected {lemonade_price * 2}, "
            f"got {preview.total_price}"
        )

        # Cross-tenant containment. This delivery resolved, claimed
        # and merged against exactly one draft. No other draft in the
        # database may have been read into it or written by it.
        foreign_after = {
            row.id: (row.items_json, row.total_price, row.revision)
            for row in PendingOrder.query.all()
            if row.id != preview.id
        }

        assert foreign_after == foreign_before, (
            "a replayed delivery modified a pending order that is not "
            "this customer's own; before/after differ on ids "
            f"{sorted(set(foreign_before) ^ set(foreign_after))} and "
            "on contents for "
            f"{sorted(k for k in set(foreign_before) & set(foreign_after) if foreign_before[k] != foreign_after[k])}"
        )

        # The customer's own draft must belong to this customer of
        # this business, both of which were minted above.
        assert preview.customer_id == customer.id
        assert preview.business_id == business_id
