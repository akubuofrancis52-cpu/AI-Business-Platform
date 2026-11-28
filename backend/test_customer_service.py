from uuid import uuid4

from app import app
from database.db import db
from models.business import Business
from models.customer import Customer
from models.user import User
from services.customer_service import get_or_create_customer


def test_get_or_create_customer_is_idempotent_within_tenant_and_isolated_between_tenants():
    suffix = uuid4().hex
    with app.app_context():
        owners = [
            User(
                username=f"customer-owner-{suffix}-{index}",
                email=f"customer-owner-{suffix}-{index}@example.test",
                password="test-only-hash",
            )
            for index in (1, 2)
        ]
        db.session.add_all(owners)
        db.session.flush()
        businesses = [
            Business(
                name=f"Customer tenant {suffix} {index}",
                business_type="restaurant",
                owner_id=owner.id,
            )
            for index, owner in enumerate(owners, start=1)
        ]
        db.session.add_all(businesses)
        db.session.flush()
        phone = f"+229{suffix[:8]}"
        try:
            first, created_first = get_or_create_customer(
                businesses[0].id, phone, name="First Contact", language="French"
            )
            duplicate, created_duplicate = get_or_create_customer(
                businesses[0].id, phone, name="Updated Contact", language="English"
            )
            other_tenant, created_other_tenant = get_or_create_customer(
                businesses[1].id, phone, name="Other Tenant", language="English"
            )
            db.session.commit()

            assert created_first is True
            assert created_duplicate is False
            assert duplicate.id == first.id
            assert created_other_tenant is True
            assert other_tenant.id != first.id
            assert Customer.query.filter_by(
                business_id=businesses[0].id, phone=phone
            ).count() == 1
            assert Customer.query.filter_by(
                business_id=businesses[1].id, phone=phone
            ).count() == 1
        finally:
            Customer.query.filter(Customer.business_id.in_([b.id for b in businesses])).delete(
                synchronize_session=False
            )
            Business.query.filter(Business.id.in_([b.id for b in businesses])).delete(
                synchronize_session=False
            )
            User.query.filter(User.id.in_([owner.id for owner in owners])).delete(
                synchronize_session=False
            )
            db.session.commit()
