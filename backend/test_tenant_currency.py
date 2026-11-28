from uuid import uuid4

from app import app
from database.db import db
from models.business import Business
from models.business_settings import BusinessSettings
from models.menu import Menu
from models.user import User
from services.ai.prompt_builder import build_restaurant_prompt
from services.business_config import get_business_currency_symbol


def _create_tenant(name, currency_code, currency_symbol, menu_name, price):
    suffix = uuid4().hex
    owner = User(
        username=f"currency-owner-{suffix}",
        email=f"currency-owner-{suffix}@example.test",
        password="test-only-hash",
    )
    db.session.add(owner)
    db.session.flush()

    business = Business(
        name=name,
        business_type="restaurant",
        owner_id=owner.id,
    )
    db.session.add(business)
    db.session.flush()

    settings = BusinessSettings(
        business_id=business.id,
        currency_code=currency_code,
        currency_symbol=currency_symbol,
    )
    db.session.add(settings)
    db.session.add(
        Menu(
            name=menu_name,
            price=price,
            available=True,
            business_id=business.id,
        )
    )
    db.session.flush()
    return business.id


def test_currency_and_menu_context_are_isolated_per_tenant():
    with app.app_context():
        tenant_a_id = _create_tenant(
            "Restaurant A", "NGN", "₦", "A Special Jollof", 12000
        )
        tenant_b_id = _create_tenant(
            "Restaurant B", "EUR", "€", "B Special Pasta", 18
        )
        db.session.commit()

        assert get_business_currency_symbol(tenant_a_id) == "₦"
        assert get_business_currency_symbol(tenant_b_id) == "€"

        prompt_a = build_restaurant_prompt(
            business_id=tenant_a_id,
            customer_message="What is the price of A Special Jollof?",
        )
        prompt_b = build_restaurant_prompt(
            business_id=tenant_b_id,
            customer_message="What is the price of B Special Pasta?",
        )

        assert "12,000 ₦" in prompt_a
        assert "A Special Jollof" in prompt_a
        assert "B Special Pasta" not in prompt_a
        assert "FCFA" not in prompt_a

        assert "18 €" in prompt_b
        assert "B Special Pasta" in prompt_b
        assert "A Special Jollof" not in prompt_b
        assert "FCFA" not in prompt_b


def test_legacy_business_without_settings_keeps_xof_default():
    with app.app_context():
        suffix = uuid4().hex
        owner = User(
            username=f"legacy-currency-owner-{suffix}",
            email=f"legacy-currency-owner-{suffix}@example.test",
            password="test-only-hash",
        )
        db.session.add(owner)
        db.session.flush()
        business = Business(
            name="Legacy Restaurant",
            business_type="restaurant",
            owner_id=owner.id,
        )
        db.session.add(business)
        db.session.commit()

        assert get_business_currency_symbol(business.id) == "FCFA"
