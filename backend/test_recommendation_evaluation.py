from __future__ import annotations

from uuid import uuid4

from app import app
from database.db import db
from models.business import Business
from models.customer import Customer
from models.customer_preference import CustomerPreference
from models.ingredient import Ingredient
from models.menu import Menu
from models.menu_ingredient import MenuIngredient
from models.user import User
from services.ai.menu_intelligence import recommend_menu


def test_recommendation_system():
    """Exercise customer ranking and live stock filtering with isolated data."""
    suffix = uuid4().hex

    with app.app_context():
        owner = User(
            username=f"recommend-eval-{suffix}",
            email=f"recommend-eval-{suffix}@example.invalid",
            password="test-only-hash-placeholder",
        )
        db.session.add(owner)
        db.session.flush()

        business = Business(
            name=f"Recommendation Test Restaurant {suffix}",
            business_type="restaurant",
            owner_id=owner.id,
        )
        db.session.add(business)
        db.session.flush()

        lemonade = Menu(
            name="Lemonade",
            description="Fresh lemon drink",
            price=1500,
            category="Drinks",
            available=True,
            business_id=business.id,
        )
        shawarma = Menu(
            name="Signature Lebanese Shawarma",
            description="Grilled shawarma wrap",
            price=4500,
            category="Mains",
            available=True,
            business_id=business.id,
        )
        ingredient = Ingredient(
            name="Test Shawarma Ingredient",
            unit="portion",
            business_id=business.id,
            active=True,
            stock_quantity=10,
            low_stock_threshold=1,
        )
        customer = Customer(
            business_id=business.id,
            phone=f"TEST-RECOMMENDATION-{suffix}",
            name="Automated Recommendation Evaluation",
        )
        db.session.add_all([lemonade, shawarma, ingredient, customer])
        db.session.flush()

        recipe = MenuIngredient(
            menu_id=shawarma.id,
            ingredient_id=ingredient.id,
            quantity_required=1,
        )
        db.session.add(recipe)
        db.session.commit()

        business_id = business.id
        customer_id = customer.id
        ingredient_id = ingredient.id
        menu_ids = [lemonade.id, shawarma.id]
        owner_id = owner.id

        try:
            cold = recommend_menu(
                business_id=business_id,
                customer_id=customer_id,
                limit=5,
            )
            assert {item["name"] for item in cold} == {
                "Lemonade",
                "Signature Lebanese Shawarma",
            }

            db.session.add(
                CustomerPreference(
                    customer_id=customer_id,
                    business_id=business_id,
                    preference_type="explicit_like",
                    preference_value="Lemonade",
                    strength=3,
                    source="automated_test",
                )
            )
            db.session.commit()

            positive = recommend_menu(
                business_id=business_id,
                customer_id=customer_id,
                limit=5,
            )
            assert positive
            assert positive[0]["name"] == "Lemonade"

            db.session.add(
                CustomerPreference(
                    customer_id=customer_id,
                    business_id=business_id,
                    preference_type="explicit_dislike",
                    preference_value="Lemonade",
                    strength=5,
                    source="automated_test",
                )
            )
            db.session.commit()

            disliked = recommend_menu(
                business_id=business_id,
                customer_id=customer_id,
                limit=5,
            )
            assert all(item["name"] != "Lemonade" for item in disliked)

            ingredient = db.session.get(Ingredient, ingredient_id)
            ingredient.stock_quantity = 0
            db.session.commit()

            inventory_result = recommend_menu(
                business_id=business_id,
                customer_id=customer_id,
                limit=20,
            )
            assert all(
                item["name"] != "Signature Lebanese Shawarma"
                for item in inventory_result
            )
        finally:
            CustomerPreference.query.filter_by(
                customer_id=customer_id,
                business_id=business_id,
            ).delete(synchronize_session=False)
            MenuIngredient.query.filter(
                MenuIngredient.menu_id.in_(menu_ids)
            ).delete(synchronize_session=False)
            Customer.query.filter_by(id=customer_id).delete(synchronize_session=False)
            Menu.query.filter(Menu.id.in_(menu_ids)).delete(
                synchronize_session=False
            )
            Ingredient.query.filter_by(id=ingredient_id).delete(
                synchronize_session=False
            )
            Business.query.filter_by(id=business_id).delete(
                synchronize_session=False
            )
            User.query.filter_by(id=owner_id).delete(synchronize_session=False)
            db.session.commit()
