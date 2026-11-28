from uuid import uuid4

from app import app
from database.db import db
from models.business import Business
from models.customer import Customer
from models.pending_order import PendingOrder
from models.user import User
from services.ai.agent import handle_pending_order_fulfillment


def _seed_delivery_preview():
    suffix = uuid4().hex
    owner = User(
        username=f"fulfillment-owner-{suffix}",
        email=f"fulfillment-owner-{suffix}@example.test",
        password="test-only-hash",
    )
    db.session.add(owner)
    db.session.flush()
    business = Business(
        name="Fulfillment Restaurant",
        business_type="restaurant",
        owner_id=owner.id,
    )
    db.session.add(business)
    db.session.flush()
    customer = Customer(
        name="Fulfillment Customer",
        phone=f"+229{suffix[:8]}",
        business_id=business.id,
    )
    db.session.add(customer)
    db.session.flush()
    preview = PendingOrder(
        business_id=business.id,
        customer_id=customer.id,
        items_json='[{"name":"Grilled chicken","quantity":1,"price":2500}]',
        total_price=2500,
        status="pending",
        fulfillment_type="delivery",
        delivery_address=None,
        delivery_instructions=None,
    )
    db.session.add(preview)
    db.session.commit()
    return business.id, customer.phone, preview.id


def test_unrelated_question_is_not_saved_as_delivery_address_or_instructions():
    with app.app_context():
        business_id, phone, preview_id = _seed_delivery_preview()

        unrelated_address_question = handle_pending_order_fulfillment(
            business_id,
            phone,
            "What are your opening hours?",
            language="English",
        )
        assert unrelated_address_question is None
        preview = db.session.get(PendingOrder, preview_id)
        assert preview.delivery_address is None

        address_result = handle_pending_order_fulfillment(
            business_id,
            phone,
            "12 Rue des Palmiers, Cotonou",
            language="English",
        )
        assert address_result is not None
        preview = db.session.get(PendingOrder, preview_id)
        assert preview.delivery_address == "12 Rue des Palmiers, Cotonou"
        assert preview.delivery_instructions is None

        unrelated_instruction_question = handle_pending_order_fulfillment(
            business_id,
            phone,
            "How much is delivery",
            language="English",
        )
        assert unrelated_instruction_question is None
        preview = db.session.get(PendingOrder, preview_id)
        assert preview.delivery_instructions is None

        instructions_result = handle_pending_order_fulfillment(
            business_id,
            phone,
            "Ring the bell when you arrive",
            language="English",
        )
        assert instructions_result is not None
        preview = db.session.get(PendingOrder, preview_id)
        assert preview.delivery_instructions == "Ring the bell when you arrive"


def test_french_question_is_not_saved_as_delivery_address():
    with app.app_context():
        business_id, phone, preview_id = _seed_delivery_preview()

        result = handle_pending_order_fulfillment(
            business_id,
            phone,
            "Combien coûte la livraison",
            language="French",
        )

        assert result is None
        preview = db.session.get(PendingOrder, preview_id)
        assert preview.delivery_address is None
