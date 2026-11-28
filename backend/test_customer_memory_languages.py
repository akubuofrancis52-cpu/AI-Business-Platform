from uuid import uuid4

from database.db import db
from models.business import Business
from models.customer import Customer
from models.customer_preference import CustomerPreference
from models.order import Order
from models.order_item import OrderItem
from models.user import User
from services.customer_memory import (
    extract_explicit_preference,
    learn_customer_preferences_from_order,
    learn_explicit_customer_preference,
)
from app import app


def _business_and_customer(label):
    suffix = uuid4().hex
    owner = User(
        username=f"memory-{label}-{suffix}",
        email=f"memory-{label}-{suffix}@example.test",
        password="test-only-hash",
    )
    db.session.add(owner)
    db.session.flush()
    business = Business(
        name=f"Memory {label}",
        business_type="restaurant",
        owner_id=owner.id,
    )
    db.session.add(business)
    db.session.flush()
    customer = Customer(
        name="French-speaking customer",
        phone=f"+229{suffix[:8]}",
        business_id=business.id,
    )
    db.session.add(customer)
    db.session.flush()
    return business, customer


def test_explicit_french_food_preferences_are_extracted():
    assert extract_explicit_preference("Je préfère le poulet") == {
        "preference_type": "explicit_preference",
        "preference_value": "le poulet",
    }
    assert extract_explicit_preference("J'adore le poisson") == {
        "preference_type": "explicit_like",
        "preference_value": "le poisson",
    }
    assert extract_explicit_preference("Je n'aime pas les oignons") == {
        "preference_type": "explicit_dislike",
        "preference_value": "les oignons",
    }
    assert extract_explicit_preference("Je déteste le piment") == {
        "preference_type": "explicit_dislike",
        "preference_value": "le piment",
    }


def test_french_preference_can_override_previous_dislike():
    with app.app_context():
        business, customer = _business_and_customer("fr-conflict")
        learn_explicit_customer_preference(
            customer, business.id, "Je n'aime pas les oignons"
        )
        db.session.commit()
        learn_explicit_customer_preference(
            customer, business.id, "J'aime les oignons"
        )
        db.session.commit()

        assert CustomerPreference.query.filter_by(
            customer_id=customer.id,
            business_id=business.id,
            preference_type="explicit_dislike",
            preference_value="les oignons",
        ).count() == 0
        assert CustomerPreference.query.filter_by(
            customer_id=customer.id,
            business_id=business.id,
            preference_type="explicit_like",
            preference_value="les oignons",
        ).count() == 1


def test_order_memory_rejects_order_customer_tenant_mismatch():
    with app.app_context():
        business_a, customer_a = _business_and_customer("order-a")
        business_b, _customer_b = _business_and_customer("order-b")
        order = Order(
            customer_name=customer_a.name,
            customer_phone=customer_a.phone,
            total_price=1200,
            status="Completed",
            business_id=business_b.id,
            customer_id=customer_a.id,
        )
        order.items.append(OrderItem(
            name="Cross-tenant item",
            quantity=1,
            price=1200,
            subtotal=1200,
        ))
        db.session.add(order)
        db.session.commit()

        assert learn_customer_preferences_from_order(order) == []
        assert CustomerPreference.query.filter_by(
            customer_id=customer_a.id,
            business_id=business_b.id,
        ).count() == 0
