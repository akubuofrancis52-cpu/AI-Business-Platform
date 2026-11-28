import re
from uuid import uuid4

from app import app
from database.db import db
from models.business import Business
from models.business_settings import BusinessSettings
from models.ingredient import Ingredient
from models.inventory_reservation import InventoryReservation
from models.menu import Menu
from models.menu_ingredient import MenuIngredient
from models.order import Order
from models.order_item import OrderItem
from models.user import User


def test_manual_dashboard_order_creates_real_items_and_reserves_inventory():
    with app.app_context():
        suffix = uuid4().hex
        owner = User(
            username=f"manual-order-owner-{suffix}",
            email=f"manual-order-owner-{suffix}@example.test",
            password="test-only-hash",
        )
        db.session.add(owner)
        db.session.flush()
        business = Business(
            name=f"Manual Order Tenant {suffix[:8]}",
            business_type="restaurant",
            owner_id=owner.id,
        )
        db.session.add(business)
        db.session.flush()
        db.session.add(BusinessSettings(
            business_id=business.id,
            minimum_order_amount=1000,
            pickup_enabled=True,
            delivery_enabled=True,
            delivery_zones_text="Cadjehoun|500",
            tax_enabled=True,
            tax_rate=10,
            tax_inclusive=False,
            delivery_fee_taxable=True,
        ))
        ingredient = Ingredient(
            name=f"Manual flour {suffix[:6]}",
            unit="g",
            business_id=business.id,
            active=True,
            stock_quantity=100,
        )
        db.session.add(ingredient)
        db.session.flush()
        menu = Menu(
            name=f"Manual burger {suffix[:6]}",
            price=3000,
            available=True,
            business_id=business.id,
        )
        db.session.add(menu)
        db.session.flush()
        db.session.add(MenuIngredient(
            menu_id=menu.id,
            ingredient_id=ingredient.id,
            quantity_required=2,
        ))
        db.session.commit()
        business_id, owner_id, menu_id = business.id, owner.id, menu.id

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess["user_id"] = owner_id
        page = client.get(f"/business/{business_id}/orders/create")
        assert page.status_code == 200
        match = re.search(rb'name="csrf_token" value="([^"]+)"', page.data)
        assert match, "CSRF token missing from manual order form"
        response = client.post(
            f"/business/{business_id}/orders/create",
            data={
                "csrf_token": match.group(1).decode(),
                "customer_name": "Manual Customer",
                "customer_phone": f"+229{suffix[:8]}",
                "fulfillment_type": "delivery",
                "delivery_address": "Rue 12, Cadjehoun, Cotonou",
                "menu_item_id": [str(menu_id)],
                "quantity": ["2"],
            },
            follow_redirects=False,
        )
        assert response.status_code == 302

    with app.app_context():
        order = Order.query.filter_by(business_id=business_id).order_by(Order.id.desc()).first()
        assert order is not None
        assert order.payment_status == "Unpaid"
        assert order.fulfillment_type == "delivery"
        assert order.delivery_zone == "Cadjehoun"
        assert order.delivery_fee == 500
        assert order.delivery_fee_taxable is True
        assert order.delivery_fee_tax_amount == 50
        assert order.tax_amount == 650
        assert order.total_price == 7150
        items = OrderItem.query.filter_by(order_id=order.id).all()
        assert len(items) == 1
        assert items[0].quantity == 2
        assert items[0].price == 3000
        reservations = InventoryReservation.query.filter_by(order_id=order.id).all()
        assert len(reservations) == 1
        assert reservations[0].status == "reserved"
