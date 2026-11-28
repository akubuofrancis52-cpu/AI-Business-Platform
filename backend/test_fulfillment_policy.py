from uuid import uuid4

import pytest

from app import app
from database.db import db
from models.business import Business
from models.business_settings import BusinessSettings
from models.user import User
from services.fulfillment_config import (
    parse_delivery_zones,
    resolve_delivery_zone,
    validate_fulfillment,
)


def _tenant(**settings_kwargs):
    suffix = uuid4().hex
    owner = User(
        username=f"fulfillment-owner-{suffix}",
        email=f"fulfillment-owner-{suffix}@example.test",
        password="test-only-hash",
    )
    db.session.add(owner)
    db.session.flush()
    business = Business(
        name=f"Fulfillment {suffix[:8]}",
        business_type="restaurant",
        owner_id=owner.id,
    )
    db.session.add(business)
    db.session.flush()
    settings = BusinessSettings(business_id=business.id, **settings_kwargs)
    db.session.add(settings)
    db.session.commit()
    return business, settings


def test_delivery_zones_parse_and_normalize_accents():
    zones = parse_delivery_zones("Cadjehoun|1000\nFidjrossè|1500")
    assert len(zones) == 2
    assert zones[1]["normalized"] == "fidjrosse"
    with pytest.raises(ValueError, match="duplicated"):
        parse_delivery_zones("Cadjehoun|1000\nCADJEHOUN|1500")
    with pytest.raises(ValueError, match="must use"):
        parse_delivery_zones("Cadjehoun 1000")
    with pytest.raises(ValueError, match="non-negative"):
        parse_delivery_zones("Cadjehoun|-1")


def test_delivery_zone_and_fee_are_tenant_scoped():
    with app.app_context():
        business_a, _ = _tenant(
            delivery_zones_text="Cadjehoun|1000\nFidjrossè|1500",
            base_delivery_fee=500,
        )
        business_b, _ = _tenant(
            delivery_zones_text="Akpakpa|2000",
            base_delivery_fee=700,
        )
        result_a = resolve_delivery_zone(business_a.id, "Rue 12, Cadjehoun, Cotonou")
        result_b = resolve_delivery_zone(business_b.id, "Rue 12, Cadjehoun, Cotonou")
        assert result_a["success"] is True
        assert result_a["fee"] == 1000
        assert result_a["zone"] == "Cadjehoun"
        assert result_b["success"] is False
        assert result_b["reason"] == "outside_delivery_zones"


def test_minimum_order_and_fulfillment_methods_are_enforced():
    with app.app_context():
        business, _ = _tenant(
            delivery_enabled=False,
            pickup_enabled=True,
            minimum_order_amount=5000,
            estimated_prep_time_minutes=45,
        )
        too_small = validate_fulfillment(
            business.id, "pickup", items_subtotal=4000
        )
        unavailable = validate_fulfillment(
            business.id, "delivery", address="Cadjehoun", items_subtotal=6000
        )
        pickup = validate_fulfillment(
            business.id, "pickup", items_subtotal=6000
        )
        assert too_small["reason"] == "minimum_order_not_met"
        assert unavailable["reason"] == "delivery_unavailable"
        assert pickup["success"] is True
        assert pickup["fee"] == 0
        assert pickup["estimated_prep_time_minutes"] == 45


def test_opening_schedule_supports_open_closed_and_overnight_hours():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from services.fulfillment_config import (
        parse_opening_schedule,
        validate_customer_order_window,
    )

    schedule = parse_opening_schedule(
        "Mon|09:00|18:00\nTue|22:00|02:00\nWed|closed\nThu|09:00|18:00\nFri|09:00|18:00\nSat|09:00|18:00\nSun|closed",
        require_all_days=True,
    )
    assert schedule[0] is not None
    assert schedule[2] is None
    with pytest.raises(ValueError, match="all seven"):
        parse_opening_schedule("Mon|09:00|18:00", require_all_days=True)

    with app.app_context():
        business, settings = _tenant(
            accepting_orders=True,
            enforce_business_hours=True,
            timezone="Africa/Porto-Novo",
            opening_schedule_text=(
                "Mon|09:00|18:00\nTue|22:00|02:00\nWed|closed\n"
                "Thu|09:00|18:00\nFri|09:00|18:00\nSat|09:00|18:00\nSun|closed"
            ),
        )
        monday_open = validate_customer_order_window(
            business.id,
            now=datetime(2026, 11, 23, 10, 0, tzinfo=ZoneInfo("Africa/Porto-Novo")),
        )
        monday_closed = validate_customer_order_window(
            business.id,
            now=datetime(2026, 11, 23, 20, 0, tzinfo=ZoneInfo("Africa/Porto-Novo")),
        )
        tuesday_overnight = validate_customer_order_window(
            business.id,
            now=datetime(2026, 11, 25, 1, 0, tzinfo=ZoneInfo("Africa/Porto-Novo")),
        )
        assert monday_open["success"] is True
        assert monday_closed["reason"] == "outside_business_hours"
        assert tuesday_overnight["success"] is True


def test_paused_customer_orders_are_rejected():
    with app.app_context():
        business, _ = _tenant(accepting_orders=False)
        result = validate_fulfillment(
            business.id, "pickup", items_subtotal=1000
        )
        # Fulfilment selection and order intake are separate gates.
        from services.fulfillment_config import validate_customer_order_window
        window = validate_customer_order_window(business.id)
        assert result["success"] is True
        assert window["reason"] == "orders_paused"


def test_zero_decimal_currency_rejects_fractional_fulfilment_fees():
    with app.app_context():
        business, _ = _tenant(
            currency_code="XOF",
            minimum_order_amount="1000.50",
            delivery_enabled=True,
        )
        with pytest.raises(ValueError, match="whole numbers"):
            from services.fulfillment_config import get_fulfillment_config
            get_fulfillment_config(business.id)


def test_whatsapp_fulfillment_collects_zone_fee_and_updates_preview(monkeypatch):
    import json
    from models.customer import Customer
    from models.pending_order import PendingOrder
    from services.ai import agent

    with app.app_context():
        business, _ = _tenant(
            delivery_enabled=True,
            pickup_enabled=True,
            minimum_order_amount=1000,
            delivery_zones_text="Cadjehoun|500",
            estimated_prep_time_minutes=35,
        )
        suffix = uuid4().hex
        customer = Customer(
            name="Fulfilment Customer",
            phone=f"+229{suffix[:8]}",
            business_id=business.id,
        )
        db.session.add(customer)
        db.session.flush()
        preview = PendingOrder(
            business_id=business.id,
            customer_id=customer.id,
            items_json=json.dumps([{"name": "Meal", "quantity": 1}]),
            total_price=3000,
            items_subtotal=3000,
            currency_code="XOF",
            currency_symbol="FCFA",
            status="pending",
        )
        db.session.add(preview)
        db.session.commit()
        business_id, phone, preview_id = business.id, customer.phone, preview.id

        monkeypatch.setattr(agent, "order_mutations_enabled", lambda: True)
        selected = agent.handle_pending_order_fulfillment(
            business_id, phone, "delivery", "English"
        )
        assert selected and selected["type"] == "response"
        address_result = agent.handle_pending_order_fulfillment(
            business_id, phone, "Rue 12, Cadjehoun, Cotonou", "English"
        )
        assert address_result and address_result["type"] == "response"
        stored = db.session.get(PendingOrder, preview_id)
        assert stored.delivery_address == "Rue 12, Cadjehoun, Cotonou"
        assert stored.delivery_zone == "Cadjehoun"
        assert stored.delivery_fee == 500
        assert stored.total_price == 3500
        assert stored.estimated_prep_time_minutes == 35

        final_preview = agent.handle_pending_order_fulfillment(
            business_id, phone, "none", "English"
        )
        assert "Delivery fee: 500 FCFA" in final_preview["message"]


def test_whatsapp_fulfillment_rejects_out_of_zone_address_without_saving(monkeypatch):
    import json
    from models.customer import Customer
    from models.pending_order import PendingOrder
    from services.ai import agent

    with app.app_context():
        business, _ = _tenant(
            delivery_enabled=True,
            pickup_enabled=True,
            delivery_zones_text="Cadjehoun|500",
        )
        suffix = uuid4().hex
        customer = Customer(
            name="Out of Zone Customer",
            phone=f"+229{suffix[:8]}",
            business_id=business.id,
        )
        db.session.add(customer)
        db.session.flush()
        preview = PendingOrder(
            business_id=business.id,
            customer_id=customer.id,
            items_json=json.dumps([{"name": "Meal", "quantity": 1}]),
            total_price=3000,
            items_subtotal=3000,
            status="pending",
        )
        db.session.add(preview)
        db.session.commit()
        business_id, phone, preview_id = business.id, customer.phone, preview.id
        monkeypatch.setattr(agent, "order_mutations_enabled", lambda: True)

        agent.handle_pending_order_fulfillment(business_id, phone, "delivery", "English")
        response = agent.handle_pending_order_fulfillment(
            business_id, phone, "Akpakpa, Cotonou", "English"
        )
        assert "outside our delivery area" in response["message"].lower()
        assert db.session.get(PendingOrder, preview_id).delivery_address is None


def test_customer_can_switch_from_delivery_to_pickup_and_clear_delivery_fee(monkeypatch):
    import json
    from models.customer import Customer
    from models.pending_order import PendingOrder
    from services.ai import agent

    with app.app_context():
        business, _ = _tenant(
            delivery_enabled=True, pickup_enabled=True,
            delivery_zones_text="Cadjehoun|500",
        )
        suffix = uuid4().hex
        customer = Customer(
            name="Switch Customer", phone=f"+229{suffix[:8]}",
            business_id=business.id,
        )
        db.session.add(customer)
        db.session.flush()
        preview = PendingOrder(
            business_id=business.id, customer_id=customer.id,
            items_json=json.dumps([{"name": "Meal", "quantity": 1}]),
            items_subtotal=3000, total_price=3500, status="pending",
            fulfillment_type="delivery", delivery_address="Cadjehoun",
            delivery_zone="Cadjehoun", delivery_fee=500,
            estimated_prep_time_minutes=30,
        )
        db.session.add(preview)
        db.session.commit()
        monkeypatch.setattr(agent, "order_mutations_enabled", lambda: True)
        response = agent.handle_pending_order_fulfillment(
            business.id, customer.phone, "pickup", "English"
        )
        stored = db.session.get(PendingOrder, preview.id)
        assert response and "pickup instructions" in response["message"].lower()
        assert stored.fulfillment_type == "pickup"
        assert stored.delivery_address is None
        assert stored.delivery_zone is None
        assert stored.delivery_fee == 0
        assert stored.total_price == 3000


def test_restaurant_prompt_includes_configured_delivery_and_opening_policy():
    from services.ai.prompt_builder import build_restaurant_prompt

    with app.app_context():
        business, _ = _tenant(
            delivery_enabled=True, pickup_enabled=False,
            accepting_orders=False, minimum_order_amount=2500,
            delivery_zones_text="Cadjehoun|1000\nFidjrossè|1500",
            estimated_prep_time_minutes=40,
            enforce_business_hours=True,
            opening_schedule_text=(
                "Mon|09:00|18:00\nTue|09:00|18:00\nWed|09:00|18:00\n"
                "Thu|09:00|18:00\nFri|09:00|18:00\nSat|09:00|18:00\nSun|closed"
            ),
        )
        prompt = build_restaurant_prompt(
            business.id, "Do you deliver to Cadjehoun?", language="English"
        )
        assert "Accepting new orders: no" in prompt
        assert "Delivery enabled: yes" in prompt
        assert "Pickup enabled: no" in prompt
        assert "Cadjehoun: 1000 FCFA" in prompt
        assert "Minimum order subtotal: 2500.00 FCFA" in prompt
        assert "Estimated preparation time: 40 minutes" in prompt
        assert "Mon|09:00|18:00" in prompt


def test_opening_schedule_accepts_french_weekday_names():
    from services.fulfillment_config import parse_opening_schedule
    schedule = parse_opening_schedule(
        "Lundi|09:00|18:00\nMardi|09:00|18:00\nMercredi|09:00|18:00\n"
        "Jeudi|09:00|18:00\nVendredi|09:00|18:00\nSamedi|09:00|18:00\nDimanche|closed",
        require_all_days=True,
    )
    assert set(schedule) == set(range(7))


def test_delivery_address_requires_complete_text():
    with app.app_context():
        business, _ = _tenant(delivery_enabled=True)
        result = resolve_delivery_zone(business.id, "abc")
        assert result["success"] is False
        assert result["reason"] == "invalid_address"


def test_pending_preview_separates_tax_included_and_delivery_fee_tax():
    from types import SimpleNamespace
    from services.ai.agent import _append_tax_breakdown
    lines = []
    preview = SimpleNamespace(
        tax_enabled=True, tax_amount=110, tax_rate=10, tax_inclusive=True,
        delivery_fee_tax_amount=10, currency_code="XOF",
    )
    _append_tax_breakdown(lines, preview, "FCFA", "English")
    assert lines == [
        "Tax included (10%): 100 FCFA",
        "Tax on delivery fee (10%): 10 FCFA",
    ]


def test_paused_restaurant_rejects_new_whatsapp_order_preview(monkeypatch):
    from services.ai import agent_tools

    with app.app_context():
        business, _ = _tenant(accepting_orders=False)
        monkeypatch.setattr(agent_tools, "order_mutations_enabled", lambda: True)
        monkeypatch.setattr(
            agent_tools,
            "extract_order",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("Menu extraction must not run when orders are paused.")
            ),
        )
        result = agent_tools.create_order_preview(
            business.id, "+22900000000", "one burger"
        )
        assert result["success"] is False
        assert "not accepting" in result["message"].lower()


def test_restaurant_paused_after_preview_cannot_confirm_new_customer_order(monkeypatch):
    import json
    from models.business import Business
    from models.business_settings import BusinessSettings
    from models.customer import Customer
    from models.menu import Menu
    from models.order import Order
    from models.pending_order import PendingOrder
    from models.user import User
    from services.ai import agent_tools

    with app.app_context():
        suffix = uuid4().hex
        owner = User(
            username=f"paused-confirm-owner-{suffix}",
            email=f"paused-confirm-owner-{suffix}@example.test",
            password="test-only-hash",
        )
        db.session.add(owner)
        db.session.flush()
        business = Business(
            name="Paused Confirm Restaurant", business_type="restaurant",
            owner_id=owner.id,
        )
        db.session.add(business)
        db.session.flush()
        db.session.add(BusinessSettings(
            business_id=business.id, accepting_orders=False,
        ))
        customer = Customer(
            name="Paused Customer", phone=f"+229{suffix[:8]}",
            business_id=business.id,
        )
        menu = Menu(
            name="Burger", price=3000, available=True, business_id=business.id,
        )
        db.session.add_all([customer, menu])
        db.session.flush()
        preview = PendingOrder(
            business_id=business.id, customer_id=customer.id,
            items_json=json.dumps([{"name": "Burger", "quantity": 1}]),
            total_price=3000, items_subtotal=3000,
            fulfillment_type="pickup", status="pending",
        )
        db.session.add(preview)
        db.session.commit()
        business_id, phone = business.id, customer.phone

        monkeypatch.setattr(agent_tools, "order_mutations_enabled", lambda: True)
        monkeypatch.setattr(
            agent_tools, "create_checkout_invoice",
            lambda **kwargs: (_ for _ in ()).throw(
                AssertionError("Checkout must not be created while orders are paused.")
            ),
        )
        result = agent_tools.confirm_pending_order(business_id, phone)
        assert result["success"] is False
        assert "not accepting" in result["message"].lower()
        assert Order.query.filter_by(business_id=business_id).count() == 0
