from types import SimpleNamespace

from services.order_pricing import calculate_totals


def test_tax_exclusive_pricing_adds_tax_to_subtotal():
    result = calculate_totals(
        1000,
        {
            "tax_enabled": True,
            "tax_rate": 18,
            "tax_inclusive": False,
            "currency_code": "XOF",
            "currency_symbol": "FCFA",
        },
    )

    assert result["items_subtotal"] == 1000
    assert result["tax_amount"] == 180
    assert result["total_price"] == 1180
    assert result["tax_enabled"] is True
    assert result["tax_inclusive"] is False


def test_tax_inclusive_pricing_extracts_tax_without_adding_it_twice():
    result = calculate_totals(
        1180,
        {
            "tax_enabled": True,
            "tax_rate": 18,
            "tax_inclusive": True,
            "currency_code": "XOF",
            "currency_symbol": "FCFA",
        },
    )

    assert result["items_subtotal"] == 1180
    assert result["tax_amount"] == 180
    assert result["total_price"] == 1180
    assert result["tax_inclusive"] is True


def test_two_decimal_currency_rounds_tax_half_up():
    result = calculate_totals(
        100.50,
        {
            "tax_enabled": True,
            "tax_rate": 7.5,
            "tax_inclusive": False,
            "currency_code": "NGN",
            "currency_symbol": "₦",
        },
    )

    assert result["tax_amount"] == 7.54
    assert result["total_price"] == 108.04
    assert result["currency_symbol"] == "₦"


def test_disabled_tax_does_not_change_total_even_if_rate_is_present():
    result = calculate_totals(
        2500,
        {
            "tax_enabled": False,
            "tax_rate": 18,
            "tax_inclusive": False,
            "currency_code": "XOF",
            "currency_symbol": "FCFA",
        },
    )

    assert result["tax_amount"] == 0
    assert result["tax_rate"] == 0
    assert result["total_price"] == 2500


def test_pricing_snapshot_can_be_reused_after_business_settings_change():
    from services.order_pricing import apply_pricing_snapshot

    order = SimpleNamespace(business_id=1)
    original_snapshot = {
        "tax_enabled": True,
        "tax_rate": 10,
        "tax_inclusive": False,
        "currency_code": "NGN",
        "currency_symbol": "₦",
    }

    original = apply_pricing_snapshot(order, 1000, original_snapshot)
    assert original["total_price"] == 1100

    # Recalculation uses the original snapshot rather than reloading a
    # restaurant's subsequently changed settings.
    from services.order_pricing import recalculate_record_totals

    updated = recalculate_record_totals(order, 2000)
    assert updated["tax_rate"] == 10
    assert updated["currency_symbol"] == "₦"
    assert updated["total_price"] == 2200


def test_order_pricing_migration_is_idempotent():
    from sqlalchemy import create_engine, inspect, text
    from migrations.add_order_pricing_snapshot import upgrade

    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE "order" (id INTEGER PRIMARY KEY)'))
        connection.execute(
            text('CREATE TABLE "pending_order" (id INTEGER PRIMARY KEY)')
        )

    first = upgrade(engine)
    second = upgrade(engine)

    assert len(first["order"]) == 7
    assert len(first["pending_order"]) == 7
    assert second == {"order": [], "pending_order": []}

    inspector = inspect(engine)
    for table in ("order", "pending_order"):
        columns = {column["name"] for column in inspector.get_columns(table)}
        assert {
            "items_subtotal",
            "tax_amount",
            "tax_rate",
            "tax_enabled",
            "tax_inclusive",
            "currency_code",
            "currency_symbol",
        }.issubset(columns)

    engine.dispose()


def test_order_preview_uses_tenant_tax_and_currency_snapshot(monkeypatch):
    from uuid import uuid4

    from app import app
    from database.db import db
    from models.business import Business
    from models.business_settings import BusinessSettings
    from models.pending_order import PendingOrder
    from models.user import User
    from services.ai import agent_tools

    with app.app_context():
        suffix = uuid4().hex
        owner = User(
            username=f"pricing-owner-{suffix}",
            email=f"pricing-owner-{suffix}@example.test",
            password="test-only-hash",
        )
        db.session.add(owner)
        db.session.flush()

        business = Business(
            name="Taxed Restaurant",
            business_type="restaurant",
            owner_id=owner.id,
        )
        db.session.add(business)
        db.session.flush()
        db.session.add(
            BusinessSettings(
                business_id=business.id,
                currency_code="NGN",
                currency_symbol="₦",
                tax_enabled=True,
                tax_rate=7.5,
                tax_inclusive=False,
            )
        )
        db.session.commit()

        monkeypatch.setattr(agent_tools, "order_mutations_enabled", lambda: True)
        monkeypatch.setattr(
            agent_tools,
            "extract_order",
            lambda business_id, message: {
                "items": [
                    {
                        "name": "Jollof Rice",
                        "quantity": 1,
                        "price": 100.50,
                        "subtotal": 100.50,
                    }
                ],
                "unmatched": [],
                "total": 100.50,
            },
        )

        result = agent_tools.create_order_preview(
            business.id,
            f"+234{suffix[:8]}",
            "one jollof rice",
        )

        assert result["success"] is True
        assert result["preview"]["items_subtotal"] == 100.50
        assert result["preview"]["tax_amount"] == 7.54
        assert result["preview"]["total"] == 108.04
        assert result["preview"]["currency"] == "₦"

        preview = db.session.get(
            PendingOrder,
            result["preview"]["id"],
        )
        assert preview.tax_rate == 7.5
        assert preview.currency_code == "NGN"
        assert preview.tax_inclusive is False


def test_template_currency_context_uses_route_tenant():
    from uuid import uuid4

    from app import app, inject_globals
    from database.db import db
    from flask import request
    from models.business import Business
    from models.business_settings import BusinessSettings
    from models.user import User

    with app.app_context():
        suffix = uuid4().hex
        owner = User(
            username=f"template-currency-owner-{suffix}",
            email=f"template-currency-owner-{suffix}@example.test",
            password="test-only-hash",
        )
        db.session.add(owner)
        db.session.flush()
        business = Business(
            name="Template Currency Restaurant",
            business_type="restaurant",
            owner_id=owner.id,
        )
        db.session.add(business)
        db.session.flush()
        db.session.add(
            BusinessSettings(
                business_id=business.id,
                currency_code="EUR",
                currency_symbol="€",
            )
        )
        db.session.commit()
        business_id = business.id

    with app.test_request_context(f"/business/{business_id}/settings"):
        request.view_args = {"business_id": business_id}
        assert inject_globals()["currency"] == "€"


def test_currency_change_allowed_before_history_and_blocked_after_orders():
    from uuid import uuid4

    from app import app
    from database.db import db
    from models.business import Business
    from models.business_settings import BusinessSettings
    from models.order import Order
    from models.user import User
    from services.business_config import can_change_business_currency

    with app.app_context():
        suffix = uuid4().hex
        owner = User(
            username=f"currency-lock-owner-{suffix}",
            email=f"currency-lock-owner-{suffix}@example.test",
            password="test-only-hash",
        )
        db.session.add(owner)
        db.session.flush()
        business = Business(
            name="Currency Lock Test",
            business_type="restaurant",
            owner_id=owner.id,
        )
        db.session.add(business)
        db.session.flush()
        db.session.add(BusinessSettings(
            business_id=business.id,
            currency_code="XOF",
            currency_symbol="FCFA",
        ))
        db.session.commit()

        allowed, error = can_change_business_currency(business.id, "NGN")
        assert allowed is True
        assert error is None

        order = Order(
            customer_name="Currency Customer",
            customer_phone=f"+229{suffix[:8]}",
            total_price=1000,
            status="Pending",
            payment_status="Unpaid",
            business_id=business.id,
        )
        db.session.add(order)
        db.session.commit()

        allowed, error = can_change_business_currency(business.id, "NGN")
        assert allowed is False
        assert "Historical amounts" in error


def test_repricing_preserves_immutable_delivery_fee_snapshot():
    from types import SimpleNamespace
    from services.order_pricing import apply_pricing_snapshot, recalculate_record_totals

    record = SimpleNamespace(
        business_id=1, delivery_fee=500, total_price=0,
        items_subtotal=None, tax_amount=None, tax_rate=None,
        tax_enabled=None, tax_inclusive=None, currency_code=None,
        currency_symbol=None,
    )
    snapshot = {
        "tax_enabled": False, "tax_rate": 0, "tax_inclusive": False,
        "currency_code": "XOF", "currency_symbol": "FCFA",
    }
    first = apply_pricing_snapshot(record, 3000, snapshot=snapshot)
    assert first["total_price"] == 3500
    second = recalculate_record_totals(record, 4000)
    assert second["total_price"] == 4500
    assert record.delivery_fee == 500


def test_delivery_fee_taxability_is_tenant_snapshot_and_inclusive_safe():
    from services.order_pricing import calculate_totals

    exclusive = calculate_totals(
        1000,
        {
            "tax_enabled": True, "tax_rate": 10, "tax_inclusive": False,
            "currency_code": "XOF", "currency_symbol": "FCFA",
            "delivery_fee_taxable": True,
        },
        delivery_fee=100,
    )
    assert exclusive["items_subtotal"] == 1000
    assert exclusive["delivery_fee_tax_amount"] == 10
    assert exclusive["tax_amount"] == 110
    assert exclusive["total_price"] == 1210

    inclusive = calculate_totals(
        1100,
        {
            "tax_enabled": True, "tax_rate": 10, "tax_inclusive": True,
            "currency_code": "XOF", "currency_symbol": "FCFA",
            "delivery_fee_taxable": True,
        },
        delivery_fee=100,
    )
    assert inclusive["tax_amount"] == 110
    assert inclusive["delivery_fee_tax_amount"] == 10
    assert inclusive["total_price"] == 1210
