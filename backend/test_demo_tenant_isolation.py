from uuid import uuid4

from app import app, get_demo_business
from database.db import db
from models.business import Business
from models.user import User


def _business(*, is_demo):
    suffix = uuid4().hex
    owner = User(
        username=f"demo-owner-{suffix}",
        email=f"demo-owner-{suffix}@example.test",
        password="test-only-hash",
    )
    db.session.add(owner)
    db.session.flush()
    business = Business(
        name=f"Demo isolation {suffix}",
        business_type="restaurant",
        owner_id=owner.id,
        is_demo=is_demo,
    )
    db.session.add(business)
    db.session.commit()
    return business.id


def test_demo_resolution_requires_explicit_id_and_demo_flag(monkeypatch):
    with app.app_context():
        demo_id = _business(is_demo=True)
        ordinary_id = _business(is_demo=False)

        monkeypatch.delenv("DEMO_BUSINESS_ID", raising=False)
        assert get_demo_business() is None

        monkeypatch.setenv("DEMO_BUSINESS_ID", str(ordinary_id))
        assert get_demo_business() is None

        monkeypatch.setenv("DEMO_BUSINESS_ID", "not-an-id")
        assert get_demo_business() is None

        monkeypatch.setenv("DEMO_BUSINESS_ID", str(demo_id))
        resolved = get_demo_business()
        assert resolved is not None
        assert resolved.id == demo_id
        assert resolved.is_demo is True


def test_public_demo_is_unavailable_when_no_demo_tenant_is_configured(monkeypatch):
    monkeypatch.delenv("DEMO_BUSINESS_ID", raising=False)
    client = app.test_client()
    response = client.get("/demo")
    assert response.status_code == 404
    assert b"Demo restaurant not found" in response.data
