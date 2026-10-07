import pytest

from app import app
from database.db import db
from models.user import User
from models.business import Business
from models.menu import Menu
from services.ai.order_extractor import extract_order


BUSINESS_NAME = "Test Restaurant"


def seed_order_pipeline_database():
    """
    Create the minimum deterministic menu needed by this test.

    Returns the id of the seeded business.

    The business is looked up by name and its primary key is left to the
    database. Assigning a hard-coded id here (this fixture used to force
    id=2) bypasses the sequence, so on PostgreSQL `business_id_seq` never
    advances past the forced value and a later fixture that inserts a
    Business without an explicit id is handed the same id, producing
    `duplicate key value violates unique constraint "business_pkey"`.
    SQLite's implicit `max(rowid)+1` rowid allocation hides this, because
    it re-derives the next id from the table contents on every insert.
    """

    user = User.query.first()

    if not user:
        user = User(
            username="order_pipeline_test_user",
            email="order-pipeline-test@example.com",
        )
        user.set_password("test-password")
        db.session.add(user)
        db.session.flush()

    business = Business.query.filter_by(name=BUSINESS_NAME).first()

    if not business:
        business = Business(
            name=BUSINESS_NAME,
            business_type="Restaurant",
            owner_id=user.id,
        )
        db.session.add(business)
        db.session.flush()

    menu_items = {
        "Signature Lebanese Shawarma": 2500,
        "Classic Margherita Pizza": 3000,
        "Fries": 1000,
        "Lemonade": 900,
        "Chocolate Overload Scoop": 1500,
        "Burger": 2000,
    }

    for name, price in menu_items.items():
        existing = (
            Menu.query
            .filter_by(business_id=business.id, name=name)
            .first()
        )

        if not existing:
            db.session.add(
                Menu(
                    name=name,
                    description=f"Test menu item: {name}",
                    price=price,
                    category="Test",
                    available=True,
                    business_id=business.id,
                )
            )

    db.session.commit()

    return business.id


@pytest.fixture(autouse=True)
def setup_order_pipeline_database():
    """
    Seed the fixture and hand the generated business id to the tests,
    which need it in place of the old hard-coded constant.
    """
    with app.app_context():
        business_id = seed_order_pipeline_database()

    yield business_id


@pytest.mark.parametrize(
    "message",
    [
        "I want 2 Signature Lebanese Shawarma",
        "I'd like a Classic Margherita Pizza and some fries",
        "Give me 3 Lemonades",
        "I want a Chocolate Overload Scoop",
        "I want a burger",
        "I want a Classic Margherita Pizza and a burger",
    ],
)
def test_order_extraction_pipeline(
    message,
    setup_order_pipeline_database,
):
    business_id = setup_order_pipeline_database

    with app.app_context():
        result = extract_order(
            business_id=business_id,
            customer_message=message,
        )

        print("\n" + "=" * 70)
        print("MESSAGE:", message)
        print("RESULT:", result)

        assert result is not None

def test_contextual_modify_reaches_real_agent_path(
    setup_order_pipeline_database,
):
    """
    End-to-end routing test for contextual order modification.

    Verifies:
        customer message
        -> modify_order classification
        -> contextual reference resolution
        -> pending-order modifier

    This test deliberately mocks only the final DB mutation function,
    allowing the real run_agent routing and contextual resolver to execute.
    """

    from unittest.mock import patch

    from services.ai.agent import run_agent

    business_id = setup_order_pipeline_database

    with app.app_context():

        history = [
            {
                "message": (
                    "I'll take 3 Lemonades and "
                    "one Signature Lebanese Shawarma."
                ),
                "response": "Your order preview is ready.",
            }
        ]

        captured = {}

        def fake_modify_pending_order(
            business_id,
            phone,
            message,
            language,
            turn_message_id=None,
        ):
            captured["business_id"] = business_id
            captured["phone"] = phone
            captured["message"] = message
            captured["language"] = language
            captured["turn_message_id"] = turn_message_id

            return {
                "type": "response",
                "message": (
                    "Your order has been updated.\n\n"
                    "Total: 3,300 FCFA"
                ),
            }

        with patch(
            "services.ai.agent.modify_pending_order",
            side_effect=fake_modify_pending_order,
        ):

            result = run_agent(
                business_id=business_id,
                phone="22962616258",
                message="make it two",
                language="English",
                history=history,
            )

        print("\n" + "=" * 70)
        print("END-TO-END CONTEXTUAL MODIFY")
        print("=" * 70)
        print("Captured:", captured)
        print("Result:", result)

        assert captured["business_id"] == business_id
        assert captured["phone"] == "22962616258"

        # This is the non-WhatsApp path, so there is no Meta message
        # id to forward.
        assert captured["turn_message_id"] is None

        # The critical assertion:
        # run_agent must transform the vague customer message into
        # an explicit deterministic modification before the modifier.
        assert captured["message"] == (
            "change the quantity of "
            "2 Signature Lebanese Shawarma"
        )

        assert result is not None
        assert result["type"] == "response"
        assert "order has been updated" in result["message"].lower()

