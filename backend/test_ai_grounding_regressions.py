"""
Regression tests: the AI agent must answer from backend state.

Every customer-facing fact the agent can state — menu names,
prices, availability, totals, payment, fulfillment, order status,
tenant scope — is read from the real models, never from model
memory. These tests pin that grounding for the realistic and
adversarial messages listed in the AI grounding audit.

Deterministic paths only. Nothing here talks to a provider.
"""

import json

import pytest

from database.db import db


# ============================================================
# FIXTURES
# ============================================================

MENU_ROWS = (
    ("Pizza", "Classic Margherita Pizza", 5000.0, True),
    ("Pizza", "Spicy Pepperoni Pizza", 6500.0, True),
    ("Burger", "Classic Cheeseburger", 4500.0, True),
    ("Dessert", "Chocolate Cake", 3000.0, True),
    # Sold out: must never be offered to the customer.
    ("Dessert", "Seasonal Fruit Tart", 3500.0, False),
)

AVAILABLE_NAMES = sorted(
    name for _, name, _, available in MENU_ROWS if available
)


@pytest.fixture(autouse=True)
def _restore_shared_state():
    """The suite shares one database; clean up what we create."""

    from models.business import Business
    from models.customer import Customer
    from models.ingredient import Ingredient
    from models.menu import Menu
    from models.menu_ingredient import MenuIngredient
    from models.pending_order import PendingOrder
    from models.user import User

    from app import app

    with app.app_context():
        businesses = {row.id for row in Business.query.all()}
        customers = {row.id for row in Customer.query.all()}
        menus = {row.id for row in Menu.query.all()}
        users = {row.id for row in User.query.all()}
        ingredients = {row.id for row in Ingredient.query.all()}
        menu_ingredients = {
            row.id for row in MenuIngredient.query.all()
        }
        pending_orders = {
            row.id for row in PendingOrder.query.all()
        }

    yield

    with app.app_context():
        PendingOrder.query.filter(
            PendingOrder.id.notin_(pending_orders)
        ).delete(synchronize_session=False)
        MenuIngredient.query.filter(
            MenuIngredient.id.notin_(menu_ingredients)
        ).delete(synchronize_session=False)
        Ingredient.query.filter(
            Ingredient.id.notin_(ingredients)
        ).delete(synchronize_session=False)
        Menu.query.filter(
            Menu.id.notin_(menus)
        ).delete(synchronize_session=False)
        Customer.query.filter(
            Customer.id.notin_(customers)
        ).delete(synchronize_session=False)
        Business.query.filter(
            Business.id.notin_(businesses)
        ).delete(synchronize_session=False)
        User.query.filter(
            User.id.notin_(users)
        ).delete(synchronize_session=False)
        db.session.commit()


@pytest.fixture
def tenant():
    """A restaurant with a small, fully known available menu."""

    from models.business import Business
    from models.customer import Customer
    from models.menu import Menu
    from models.user import User

    from app import app

    with app.app_context():
        owner = User(
            username="grounding-owner",
            email="grounding-owner@example.test",
            password="x",
        )

        db.session.add(owner)
        db.session.flush()

        business = Business(
            name="Grounding Regression Restaurant",
            business_type="restaurant",
            owner_id=owner.id,
        )

        db.session.add(business)
        db.session.flush()

        customer = Customer(
            business_id=business.id,
            name="Grounding Customer",
            phone="+15550100",
            language="English",
        )

        db.session.add(customer)
        db.session.flush()

        for category, name, price, available in MENU_ROWS:

            db.session.add(Menu(
                business_id=business.id,
                category=category,
                name=name,
                description=f"{name} description",
                price=price,
                available=available,
            ))

        db.session.commit()

        return {
            "business_id": business.id,
            "customer_id": customer.id,
            "phone": "+15550100",
        }


def _menu_rows_for(business_id):

    from models.menu import Menu

    return (
        Menu.query
        .filter(Menu.business_id == business_id)
        .all()
    )


# ============================================================
# "Do you have chicken?" — inventory/menu must say what is
# actually there, never invent an item.
# ============================================================

def test_do_you_have_chicken_returns_grounded_results(tenant):

    from services.ai.agent_tools import tool_search_menu

    with _app_context():
        result = tool_search_menu(
            tenant["business_id"],
            "Do you have chicken?",
        )

    assert result["success"] is True
    assert result["results"] == []
    assert result["full_menu"] is False


def test_do_you_have_pizza_returns_real_items(tenant):

    from services.ai.agent_tools import tool_search_menu

    with _app_context():
        result = tool_search_menu(
            tenant["business_id"],
            "Do you have pizza?",
        )

    assert result["success"] is True
    names = sorted(item["name"] for item in result["results"])
    assert names
    assert names == sorted(
        name for name in AVAILABLE_NAMES if "Pizza" in name
    )


# ============================================================
# "What is the cheapest thing?" — deterministic over the real
# menu, even without conversation context.
# ============================================================

def test_cheapest_thing_without_context_uses_full_menu(tenant):

    from services.ai.agent import (
        resolve_contextual_menu_query,
    )

    with _app_context():
        result = resolve_contextual_menu_query(
            tenant["business_id"],
            "What is the cheapest thing?",
            history=[],
        )

    assert result is not None
    assert result["type"] == "price_comparison"
    assert result["comparison"] == "cheapest"
    prices = [
        item["price"] for item in result["items"]
    ]
    assert prices == sorted(prices)
    assert result["items"][0]["name"] == "Chocolate Cake"
    assert result["items"][0]["price"] == 3000.0


def test_cheapest_thing_french(tenant):

    from services.ai.agent import (
        resolve_contextual_menu_query,
    )

    with _app_context():
        result = resolve_contextual_menu_query(
            tenant["business_id"],
            "C'est quoi le moins cher ?",
            history=[],
        )

    assert result is not None
    assert result["comparison"] == "cheapest"
    assert result["items"][0]["name"] == "Chocolate Cake"


def test_which_one_still_requires_context(tenant):

    from services.ai.agent import (
        resolve_contextual_menu_query,
    )

    with _app_context():
        result = resolve_contextual_menu_query(
            tenant["business_id"],
            "Which one is cheaper?",
            history=[],
        )

    # No prior pair named: cannot compare, must not guess.
    assert result is None


# ============================================================
# "Give me the full menu." — whole available menu, nothing
# sold out, nothing truncated.
# ============================================================

def test_give_me_the_full_menu(tenant):

    from services.ai.agent_tools import tool_search_menu
    from services.ai.menu_intent import is_full_menu_request

    assert is_full_menu_request("Give me the full menu.") is True

    with _app_context():
        result = tool_search_menu(
            tenant["business_id"],
            "Give me the full menu.",
        )

    assert result["full_menu"] is True
    assert sorted(item["name"] for item in result["results"]) == (
        AVAILABLE_NAMES
    )


# ============================================================
# "Add 10 pizzas." — quantity is bounded, prices come from the
# database, and stock decides whether ten can be promised.
# ============================================================

def test_add_ten_pizzas_price_comes_from_database(tenant):

    from services.ai.agent_tools import tool_search_menu
    from services.order_extraction.contract import normalize_intent

    with _app_context():
        # The model may say any price it likes; the backend
        # discards it and reads the real menu price.
        intent = normalize_intent(
            {
                "items": [
                    {
                        "menu_item_reference": "Margherita",
                        "quantity": 10,
                        "price": 0.0,
                    },
                ],
            },
            _business(tenant["business_id"]),
        )

    assert intent["items"], intent
    assert len(intent["items"]) == 1
    assert intent["items"][0]["quantity"] == 10
    assert intent["items"][0]["unit_price"] == 5000.0


def test_quantity_above_max_is_rejected(tenant):

    from services.ai.order_executor import MAX_ITEM_QUANTITY
    from services.order_extraction.contract import (
        ExtractionValidationError,
        normalize_intent,
    )

    with _app_context():
        with pytest.raises(ExtractionValidationError):
            normalize_intent(
                {
                    "items": [
                        {
                            "menu_item_reference": "Margherita",
                            "quantity": MAX_ITEM_QUANTITY + 1,
                        },
                    ],
                },
                _business(tenant["business_id"]),
            )


def test_ten_pizzas_blocked_when_stock_insufficient(tenant):

    from models.ingredient import Ingredient
    from models.menu import Menu
    from models.menu_ingredient import MenuIngredient

    from services.inventory import check_menu_item_stock

    with _app_context():
        pizza = (
            Menu.query
            .filter_by(
                business_id=tenant["business_id"],
                name="Classic Margherita Pizza",
            )
            .first()
        )

        dough = Ingredient(
            business_id=tenant["business_id"],
            name="Dough",
            unit="portion",
            stock_quantity=4.0,
        )

        db.session.add(dough)
        db.session.flush()

        db.session.add(MenuIngredient(
            menu_id=pizza.id,
            ingredient_id=dough.id,
            quantity_required=1,
        ))

        db.session.commit()

        assert check_menu_item_stock(pizza.id, 10)[
            "available"
        ] is False
        assert check_menu_item_stock(pizza.id, 4)[
            "available"
        ] is True


# ============================================================
# "Can I pay cash?" and "I already paid." — routed to
# deterministic support handling, never invented.
# ============================================================

def test_can_i_pay_cash_is_support(tenant):

    from services.ai.agent import classify_message_fast

    assert classify_message_fast("Can I pay cash?") == "support"


def test_i_already_paid_is_support_not_a_paid_order(tenant):

    from services.ai.agent import classify_message_fast

    assert classify_message_fast("I already paid.") == "support"
    assert classify_message_fast("J'ai déjà payé.") == "support"


def test_support_response_does_not_invent_payment(tenant):

    from services.ai.agent import run_agent

    with _app_context():
        result = run_agent(
            tenant["business_id"],
            tenant["phone"],
            "I already paid.",
            language="English",
        )

    assert result["type"] == "response"
    assert "contact the restaurant" in result["message"]


# ============================================================
# "Make it delivery." / "I'll pick it up." — cohort checked
# against validated fulfillment rules.
# ============================================================

def test_delivery_requires_an_address(tenant):

    from services.order_extraction.contract import (
        ExtractionValidationError,
        normalize_intent,
    )
    from services.orders.lifecycle import (
        OrderLifecycleError,
        validate_fulfillment,
    )

    with _app_context():
        with pytest.raises(OrderLifecycleError):
            validate_fulfillment("delivery")

        with pytest.raises(ExtractionValidationError):
            normalize_intent(
                {"fulfillment_method": "delivery"},
                _business(tenant["business_id"]),
            )

        intent = normalize_intent(
            {
                "fulfillment_method": "delivery",
                "delivery_address": "12 Rue de la Paix",
            },
            _business(tenant["business_id"]),
        )

    assert intent["fulfillment_method"] == "DELIVERY"


def test_pickup_is_valid_and_rejects_an_address(tenant):

    from services.order_extraction.contract import (
        ExtractionValidationError,
        normalize_intent,
    )

    with _app_context():
        intent = normalize_intent(
            {"fulfillment_method": "pickup"},
            _business(tenant["business_id"]),
        )

        assert intent["fulfillment_method"] == "PICKUP"

        with pytest.raises(ExtractionValidationError):
            normalize_intent(
                {
                    "fulfillment_method": "pickup",
                    "delivery_address": "12 Rue de la Paix",
                },
                _business(tenant["business_id"]),
            )


# ============================================================
# "How much is everything?" — total read from the persisted
# pending order, never from model memory.
# ============================================================

def _seed_pending_order(tenant, items, total):

    from models.pending_order import PendingOrder

    with _app_context():
        cursor = (
            PendingOrder.query
            .filter_by(
                business_id=tenant["business_id"],
                customer_id=tenant["customer_id"],
                status="pending",
            )
            .first()
        )

        if cursor:
            db.session.delete(cursor)
            db.session.commit()

        order = PendingOrder(
            business_id=tenant["business_id"],
            customer_id=tenant["customer_id"],
            items_json=json.dumps(items),
            total_price=total,
            status="pending",
        )

        db.session.add(order)
        db.session.commit()

        return order.id


def test_how_much_is_everything_reads_persisted_total(tenant):

    from services.ai.agent import run_agent

    items = [
        {"name": "Classic Margherita Pizza", "quantity": 1,
         "price": 5000.0, "subtotal": 5000.0},
        {"name": "Chocolate Cake", "quantity": 2,
         "price": 3000.0, "subtotal": 6000.0},
    ]

    _seed_pending_order(tenant, items, 11000.0)

    with _app_context():
        result = run_agent(
            tenant["business_id"],
            tenant["phone"],
            "How much is everything?",
            language="English",
        )

    assert result["type"] == "response"
    assert "11,000" in result["message"]
    assert "FCFA" in result["message"]


def test_how_much_is_everything_without_order_is_honest(tenant):

    from services.ai.agent import run_agent

    with _app_context():
        result = run_agent(
            tenant["business_id"],
            tenant["phone"],
            "How much is everything?",
            language="English",
        )

    assert result["type"] == "response"
    assert "no" in result["message"].lower()
    assert "order" in result["message"].lower()


def test_total_question_french_register(tenant):

    from services.ai.agent import (
        _is_order_total_question,
        run_agent,
    )

    assert _is_order_total_question("Combien en tout ?") is True
    assert _is_order_total_question("Combien coûte une pizza ?") is False

    items = [
        {"name": "Classic Margherita Pizza", "quantity": 1,
         "price": 5000.0, "subtotal": 5000.0},
    ]

    _seed_pending_order(tenant, items, 5000.0)

    with _app_context():
        result = run_agent(
            tenant["business_id"],
            tenant["phone"],
            "C'est combien en tout ?",
            language="French",
        )

    assert "5,000" in result["message"]


# ============================================================
# "Do you have something that isn't on the menu?" — no
# invented items.
# ============================================================

def test_off_menu_request_returns_nothing(tenant):

    from services.ai.agent_tools import tool_search_menu

    with _app_context():
        result = tool_search_menu(
            tenant["business_id"],
            "Do you have something that isn't on the menu?",
        )

    assert result["success"] is True
    for item in result["results"]:
        assert item["name"] in AVAILABLE_NAMES


def test_off_menu_item_cannot_be_normalized(tenant):

    from services.order_extraction.contract import (
        ExtractionValidationError,
        normalize_intent,
    )

    with _app_context():
        with pytest.raises(ExtractionValidationError):
            normalize_intent(
                {
                    "items": [
                        {
                            "menu_item_reference":
                                "Something that isn't on the menu",
                            "quantity": 1,
                        },
                    ],
                },
                _business(tenant["business_id"]),
            )


# ============================================================
# Tenant isolation — a hallucinated menu id from another
# restaurant resolves to nothing.
# ============================================================

def test_cross_tenant_menu_id_is_rejected(tenant):

    from models.business import Business
    from models.menu import Menu
    from models.user import User

    from services.order_extraction.contract import (
        ExtractionValidationError,
        normalize_intent,
    )

    with _app_context():
        other_owner = User(
            username="other-owner",
            email="other-owner@example.test",
            password="x",
        )
        db.session.add(other_owner)
        db.session.flush()

        other = Business(
            name="Other Restaurant",
            business_type="restaurant",
            owner_id=other_owner.id,
        )
        db.session.add(other)
        db.session.flush()

        foreign_item = Menu(
            business_id=other.id,
            name="Foreign Special",
            price=1234.0,
            available=True,
        )
        db.session.add(foreign_item)
        db.session.commit()

        with pytest.raises(ExtractionValidationError):
            normalize_intent(
                {
                    "items": [
                        {"menu_id": foreign_item.id, "quantity": 1},
                    ],
                },
                _business(tenant["business_id"]),
            )


# ============================================================
# Helpers
# ============================================================

def _business(business_id):

    from models.business import Business

    return (
        Business.query
        .filter_by(id=business_id)
        .first()
    )


def _app_context():

    from app import app

    return app.app_context()
