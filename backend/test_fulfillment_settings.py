import re
from uuid import uuid4

from app import app
from database.db import db
from models.business import Business
from models.business_settings import BusinessSettings
from models.user import User


def _owner_business():
    suffix = uuid4().hex
    owner = User(
        username=f"fulfillment-settings-owner-{suffix}",
        email=f"fulfillment-settings-owner-{suffix}@example.test",
        password="test-only-hash",
    )
    db.session.add(owner)
    db.session.flush()
    business = Business(
        name=f"Settings Restaurant {suffix[:8]}",
        business_type="restaurant",
        owner_id=owner.id,
    )
    db.session.add(business)
    db.session.commit()
    return owner.id, business.id


def _csrf(client, path):
    response = client.get(path)
    assert response.status_code == 200
    match = re.search(rb'name="csrf_token" value="([^"]+)"', response.data)
    assert match
    return match.group(1).decode()


def _settings_payload(token, **overrides):
    payload = {
        "csrf_token": token,
        "name": "Configured Restaurant",
        "business_type": "restaurant",
        "address": "Cotonou",
        "phone": "+22900000000",
        "opening_hours": "Mon-Sun",
        "delivery_policy": "Configured zones only",
        "currency_code": "XOF",
        "currency_symbol": "FCFA",
        "locale": "fr",
        "tax_rate": "18",
        "brand_primary_color": "#2563EB",
        "tax_enabled": "on",
        "tax_inclusive": "",
        "delivery_enabled": "on",
        "pickup_enabled": "on",
        "minimum_order_amount": "2500",
        "base_delivery_fee": "500",
        "delivery_fee_taxable": "on",
        "delivery_zones_text": "Cadjehoun|1000\nFidjrossè|1500",
        "estimated_prep_time_minutes": "35",
        "accepting_orders": "on",
        "enforce_business_hours": "on",
        "opening_schedule_text": (
            "Mon|09:00|18:00\nTue|09:00|18:00\nWed|09:00|18:00\n"
            "Thu|09:00|18:00\nFri|09:00|18:00\nSat|09:00|18:00\nSun|closed"
        ),
        "timezone": "Africa/Porto-Novo",
    }
    payload.update(overrides)
    return payload


def test_owner_can_save_tenant_fulfillment_policy():
    owner_id, business_id = _owner_business()
    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess["user_id"] = owner_id
        token = _csrf(client, f"/business/{business_id}/settings")
        response = client.post(
            f"/business/{business_id}/settings",
            data=_settings_payload(token),
        )
        assert response.status_code == 302

    with app.app_context():
        settings = BusinessSettings.query.filter_by(business_id=business_id).one()
        assert settings.delivery_enabled is True
        assert settings.pickup_enabled is True
        assert str(settings.minimum_order_amount) == "2500.00"
        assert str(settings.base_delivery_fee) == "500.00"
        assert settings.delivery_fee_taxable is True
        assert settings.delivery_zones_text == "Cadjehoun|1000\nFidjrossè|1500"
        assert settings.estimated_prep_time_minutes == 35
        assert settings.accepting_orders is True
        assert settings.enforce_business_hours is True
        assert settings.timezone == "Africa/Porto-Novo"


def test_settings_reject_duplicate_delivery_zones_and_incomplete_hours():
    owner_id, business_id = _owner_business()
    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess["user_id"] = owner_id
        token = _csrf(client, f"/business/{business_id}/settings")
        duplicate = client.post(
            f"/business/{business_id}/settings",
            data=_settings_payload(token, delivery_zones_text="Cadjehoun|1000\nCADJEHOUN|1500"),
        )
        assert duplicate.status_code == 400
        incomplete = client.post(
            f"/business/{business_id}/settings",
            data=_settings_payload(token, opening_schedule_text="Mon|09:00|18:00"),
        )
        assert incomplete.status_code == 400
