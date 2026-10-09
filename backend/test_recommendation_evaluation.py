from app import app
from database.db import db
from models.user import User
from models.business import Business
from models.menu import Menu
from models.ingredient import Ingredient
from models.menu_ingredient import MenuIngredient
from models.customer import Customer
from models.customer_preference import CustomerPreference
from models.ingredient import Ingredient
from models.pending_order import PendingOrder
from services.ai.menu_intelligence import recommend_menu


def _forget_customer(customer):
    """
    Remove a seeded customer and everything that points at it.

    The pending-order rows have to go first. `pending_order` holds a
    foreign key into `customer`, and both ends of this fixture deleted
    the customer without them:

        psycopg.errors.ForeignKeyViolation: update or delete on table
        "customer" violates foreign key constraint
        "pending_order_customer_id_fkey" on table "pending_order"

    A customer that had once started an order kept that draft, so the
    delete failed on any database that enforces foreign keys and
    succeeded on SQLite, which does not unless asked to. The row it
    left behind then outlived the test and was visible to every suite
    that ran afterwards.

    The deletion is scoped to this customer, so nothing another module
    created is touched.
    """

    PendingOrder.query.filter_by(
        customer_id=customer.id,
    ).delete(synchronize_session=False)

    CustomerPreference.query.filter_by(
        customer_id=customer.id,
    ).delete(synchronize_session=False)

    db.session.delete(customer)
    db.session.commit()


BUSINESS_NAME = "Pytest Restaurant"

# Populated by seed_recommendation_database() with the id the database
# actually generated. This used to be the hard-coded constant 2, which was
# also written as an explicit primary key. That bypassed the sequence, so on
# PostgreSQL `business_id_seq` never advanced past 2 and a later fixture that
# inserted a Business without an explicit id collided with it
# (`duplicate key value violates unique constraint "business_pkey"`).
# SQLite's implicit `max(rowid)+1` rowid allocation masked the same bug.
BUSINESS_ID = None
PHONE = "DEMO-AUTOMATED-RECOMMENDATION-EVAL"


def seed_recommendation_database():
    """Create the minimum deterministic dataset required by this test."""

    global BUSINESS_ID

    owner = User.query.first()

    if owner is None:
        owner = User(
            username="pytest_recommendation_owner",
            email="pytest-recommendation@example.test",
            password="pytest-password",
        )
        db.session.add(owner)
        db.session.flush()

    business = Business.query.filter_by(name=BUSINESS_NAME).first()

    if business is None:
        business = Business(
            name=BUSINESS_NAME,
            business_type="Restaurant",
            owner_id=owner.id,
        )
        db.session.add(business)
        db.session.flush()

    # Every remaining reference in this module resolves through this
    # binding, so they now use the generated id rather than a constant.
    BUSINESS_ID = business.id

    lemonade = Menu.query.filter_by(
        business_id=BUSINESS_ID,
        name="Lemonade",
    ).first()

    if lemonade is None:
        lemonade = Menu(
            name="Lemonade",
            description="Fresh lemonade",
            price=1000,
            category="Drinks",
            available=True,
            business_id=BUSINESS_ID,
        )
        db.session.add(lemonade)

    shawarma = Menu.query.filter_by(
        business_id=BUSINESS_ID,
        name="Signature Lebanese Shawarma",
    ).first()

    if shawarma is None:
        shawarma = Menu(
            name="Signature Lebanese Shawarma",
            description="Signature shawarma",
            price=3500,
            category="Main",
            available=True,
            business_id=BUSINESS_ID,
        )
        db.session.add(shawarma)

    db.session.flush()

    ingredient = Ingredient.query.filter_by(
        business_id=BUSINESS_ID,
        name="Test Shawarma Ingredient",
    ).first()

    if ingredient is None:
        ingredient = Ingredient(
            name="Test Shawarma Ingredient",
            unit="unit",
            business_id=BUSINESS_ID,
            active=True,
            stock_quantity=10,
            low_stock_threshold=1,
        )
        db.session.add(ingredient)
        db.session.flush()

    relationship = MenuIngredient.query.filter_by(
        menu_id=shawarma.id,
        ingredient_id=ingredient.id,
    ).first()

    if relationship is None:
        relationship = MenuIngredient(
            menu_id=shawarma.id,
            ingredient_id=ingredient.id,
            quantity_required=1,
        )
        db.session.add(relationship)

    db.session.commit()




def test_recommendation_system():
    with app.app_context():
        seed_recommendation_database()

        customer = Customer.query.filter_by(
            business_id=BUSINESS_ID,
            phone=PHONE,
        ).first()

        if customer:
            _forget_customer(customer)

        customer = Customer(
            business_id=BUSINESS_ID,
            phone=PHONE,
            name="Automated Recommendation Evaluation",
        )

        db.session.add(customer)
        db.session.commit()

        cold = recommend_menu(
            business_id=BUSINESS_ID,
            customer_id=customer.id,
            limit=5,
        )

        assert cold
        assert all(
            isinstance(item, dict)
            for item in cold
        )

        db.session.add(
            CustomerPreference(
                customer_id=customer.id,
                business_id=BUSINESS_ID,
                preference_type="explicit_like",
                preference_value="Lemonade",
                strength=3,
                source="automated_test",
            )
        )

        db.session.commit()

        positive = recommend_menu(
            business_id=BUSINESS_ID,
            customer_id=customer.id,
            limit=5,
        )

        assert positive
        assert positive[0]["name"] == "Lemonade"

        db.session.add(
            CustomerPreference(
                customer_id=customer.id,
                business_id=BUSINESS_ID,
                preference_type="explicit_dislike",
                preference_value="Lemonade",
                strength=5,
                source="automated_test",
            )
        )

        db.session.commit()

        disliked = recommend_menu(
            business_id=BUSINESS_ID,
            customer_id=customer.id,
            limit=5,
        )

        assert all(
            item["name"] != "Lemonade"
            for item in disliked
        )

        ingredient = Ingredient.query.filter_by(
            business_id=BUSINESS_ID,
            name="Test Shawarma Ingredient",
        ).first()

        original_stock = None

        if ingredient:
            original_stock = ingredient.stock_quantity
            ingredient.stock_quantity = 0
            db.session.commit()

            inventory_result = recommend_menu(
                business_id=BUSINESS_ID,
                customer_id=customer.id,
                limit=20,
            )

            assert all(
                item["name"] != "Signature Lebanese Shawarma"
                for item in inventory_result
            )

            ingredient.stock_quantity = original_stock
            db.session.commit()

        _forget_customer(customer)
