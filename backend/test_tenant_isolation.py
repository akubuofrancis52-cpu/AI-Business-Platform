from uuid import uuid4

from app import app
from database.db import db
from models.business import Business
from models.customer import Customer
from models.customer_preference import CustomerPreference
from models.order import Order
from models.user import User
from services.ai.agent import (
    get_recent_relevant_order,
    save_customer_interaction,
)
from services.ai.agent import build_customer_memory_context
from services.customer_memory import learn_explicit_customer_preference


def _tenant(name):
    suffix = uuid4().hex
    owner = User(
        username=f"tenant-owner-{suffix}",
        email=f"tenant-owner-{suffix}@example.test",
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
    return business


def test_customer_memory_is_scoped_to_customer_and_business():
    with app.app_context():
        business_a = _tenant("Memory Tenant A")
        business_b = _tenant("Memory Tenant B")

        customer_a = Customer(
            name="Same Phone A",
            phone="+22960000111",
            business_id=business_a.id,
        )
        customer_b = Customer(
            name="Same Phone B",
            phone="+22960000111",
            business_id=business_b.id,
        )
        db.session.add_all([customer_a, customer_b])
        db.session.flush()

        db.session.add_all([
            CustomerPreference(
                customer_id=customer_a.id,
                business_id=business_a.id,
                preference_type="explicit_like",
                preference_value="Tenant A dish",
                strength=1,
                source="test",
            ),
            CustomerPreference(
                customer_id=customer_b.id,
                business_id=business_b.id,
                preference_type="explicit_like",
                preference_value="Tenant B dish",
                strength=1,
                source="test",
            ),
        ])
        db.session.commit()

        memory_a = build_customer_memory_context(
            customer_a.id,
            business_a.id,
        )
        wrong_tenant_memory = build_customer_memory_context(
            customer_a.id,
            business_b.id,
        )

        assert "Tenant A dish" in memory_a
        assert "Tenant B dish" not in memory_a
        assert "Tenant A dish" not in wrong_tenant_memory
        assert "Tenant B dish" not in wrong_tenant_memory


def test_preference_write_rejects_customer_from_another_tenant():
    with app.app_context():
        business_a = _tenant("Preference Tenant A")
        business_b = _tenant("Preference Tenant B")
        customer_a = Customer(
            name="Tenant A Customer",
            phone="+22960000112",
            business_id=business_a.id,
        )
        db.session.add(customer_a)
        db.session.commit()

        result = learn_explicit_customer_preference(
            customer=customer_a,
            business_id=business_b.id,
            message="I like grilled fish",
        )

        assert result is None
        assert CustomerPreference.query.filter_by(
            customer_id=customer_a.id,
            business_id=business_b.id,
        ).count() == 0


def test_customer_interaction_write_rejects_cross_tenant_customer():
    with app.app_context():
        business_a = _tenant("Interaction Tenant A")
        business_b = _tenant("Interaction Tenant B")
        customer_a = Customer(
            name="Tenant A Customer",
            phone="+22960000113",
            business_id=business_a.id,
        )
        db.session.add(customer_a)
        db.session.commit()

        result = save_customer_interaction(
            customer=customer_a,
            business_id=business_b.id,
            message="This must not be stored for tenant B",
            interaction_type="feedback",
            sentiment="positive",
        )

        assert result is None


def test_recent_order_lookup_rejects_wrong_business_id():
    with app.app_context():
        business_a = _tenant("Order Tenant A")
        business_b = _tenant("Order Tenant B")
        customer_a = Customer(
            name="Tenant A Customer",
            phone="+22960000114",
            business_id=business_a.id,
        )
        db.session.add(customer_a)
        db.session.flush()
        order = Order(
            customer_name=customer_a.name,
            customer_phone=customer_a.phone,
            total_price=1000,
            status="Completed",
            payment_status="Paid",
            business_id=business_a.id,
            customer_id=customer_a.id,
        )
        db.session.add(order)
        db.session.commit()

        assert get_recent_relevant_order(
            customer_id=customer_a.id,
            business_id=business_a.id,
        ).id == order.id
        assert get_recent_relevant_order(
            customer_id=customer_a.id,
            business_id=business_b.id,
        ) is None


def test_get_or_create_customer_is_unique_within_tenant_but_not_across_tenants():
    from services.customer_service import get_or_create_customer

    with app.app_context():
        business_a = _tenant("Identity Tenant A")
        business_b = _tenant("Identity Tenant B")

        customer_a, created_a = get_or_create_customer(
            business_a.id,
            "+22960000115",
            name="Customer A",
        )
        same_customer, created_again = get_or_create_customer(
            business_a.id,
            "+22960000115",
            name="Customer A Updated",
        )
        customer_b, created_b = get_or_create_customer(
            business_b.id,
            "+22960000115",
            name="Customer B",
        )
        db.session.commit()

        assert created_a is True
        assert created_again is False
        assert same_customer.id == customer_a.id
        assert created_b is True
        assert customer_b.id != customer_a.id
        assert customer_a.business_id == business_a.id
        assert customer_b.business_id == business_b.id


def test_customer_database_unique_index_rejects_duplicate_same_tenant_phone():
    from sqlalchemy.exc import IntegrityError

    with app.app_context():
        business = _tenant("Unique Customer Tenant")
        customer = Customer(
            name="Existing Customer",
            phone="+22960000116",
            business_id=business.id,
        )
        db.session.add(customer)
        db.session.commit()

        duplicate = Customer(
            name="Duplicate Customer",
            phone="+22960000116",
            business_id=business.id,
        )
        db.session.add(duplicate)
        try:
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
        else:
            db.session.rollback()
            raise AssertionError("Duplicate customer identity was accepted.")

        assert Customer.query.filter_by(
            business_id=business.id,
            phone="+22960000116",
        ).count() == 1


def test_customer_identity_migration_is_idempotent_and_refuses_duplicates():
    from sqlalchemy import create_engine, text
    from migrations.add_customer_business_phone_unique import upgrade

    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text(
            'CREATE TABLE "customer" '
            '(id INTEGER PRIMARY KEY, business_id INTEGER NOT NULL, phone VARCHAR(50) NOT NULL)'
        ))

    assert upgrade(engine) == "uq_customer_business_phone"
    assert upgrade(engine) == "uq_customer_business_phone"

    with engine.begin() as connection:
        connection.execute(text(
            'INSERT INTO "customer" (business_id, phone) VALUES (1, \'same\')'
        ))
        # Drop the index to model an older installation with legacy duplicates.
        connection.execute(text('DROP INDEX "uq_customer_business_phone"'))
        connection.execute(text(
            'INSERT INTO "customer" (business_id, phone) VALUES (1, \'same\')'
        ))

    try:
        upgrade(engine)
    except RuntimeError as exc:
        assert "duplicate" in str(exc).lower()
    else:
        raise AssertionError("Migration did not stop on duplicate identities.")

    engine.dispose()
