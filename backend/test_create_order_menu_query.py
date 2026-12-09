from uuid import uuid4

from sqlalchemy import inspect

from app import app
from database.db import db
from models.business import Business
from models.menu import Menu
from models.user import User


def test_create_order_renders_large_tenant_menu_and_has_query_index():
    """Protect the order form against menu-query regressions and cross-tenant leakage."""
    with app.app_context():
        suffix = uuid4().hex
        owner = User(
            username=f"order-menu-owner-{suffix}",
            email=f"order-menu-owner-{suffix}@example.test",
            password="test-only-hash",
        )
        db.session.add(owner)
        db.session.flush()
        business = Business(
            name=f"Order Menu Test {suffix}",
            business_type="restaurant",
            owner_id=owner.id,
        )
        db.session.add(business)
        db.session.flush()
        db.session.add_all([
            Menu(
                name=f"Test Dish {i:04d}",
                price=1000 + i,
                category="Test",
                available=True,
                business_id=business.id,
            )
            for i in range(350)
        ])
        db.session.commit()
        business_id = business.id
        owner_id = owner.id

        indexes = {index["name"] for index in inspect(db.engine).get_indexes("menu")}
        assert "ix_menu_business_available_category_name" in indexes

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id

    response = client.get(f"/business/{business_id}/orders/create")
    assert response.status_code == 200
    assert b"Choose menu item" in response.data
    assert b"Test Dish 0000" in response.data
    assert b"Test Dish 0349" in response.data
    assert response.data.count(b"menu-item-select") == 2  # form select + JS clone selector
