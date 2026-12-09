from uuid import uuid4

import app as app_module
from app import app
from database.db import db
from models.business import Business
from models.conversation import Conversation
from models.customer import Customer
from models.user import User
from models.whatsapp_message import WhatsAppMessage
from services.ai.human_escalation import detect_human_escalation


def test_explicit_human_requests_escalate_in_english_and_french():
    assert detect_human_escalation("I want to speak to a human") == "explicit_human_request"
    assert detect_human_escalation("Je veux parler à un responsable") == "explicit_human_request"
    assert detect_human_escalation("Can I speak to someone?") == "explicit_human_request"
    assert detect_human_escalation("Je veux parler à quelqu'un") == "explicit_human_request"


def test_allergy_payment_dispute_and_complaint_escalate():
    assert detect_human_escalation("My child has a peanut allergy") == "allergy_or_intolerance"
    assert detect_human_escalation("Je demande un remboursement") == "payment_dispute_or_refund"
    assert detect_human_escalation("I want to make a complaint") == "customer_complaint"


def test_normal_ordering_message_does_not_escalate():
    assert detect_human_escalation("Bonjour, je voudrais deux poulets braisés") is None
    assert detect_human_escalation("") is None
    assert detect_human_escalation(None) is None


def test_automatic_escalation_queues_message_before_ai_or_order_mutation(monkeypatch):
    suffix = uuid4().hex
    with app.app_context():
        owner = User(
            username=f"escalation-owner-{suffix}",
            email=f"escalation-owner-{suffix}@example.test",
            password="test-only-hash",
        )
        db.session.add(owner)
        db.session.flush()
        business = Business(
            name="Escalation Restaurant",
            business_type="restaurant",
            owner_id=owner.id,
        )
        db.session.add(business)
        db.session.flush()
        customer = Customer(
            name="Escalation Customer",
            phone=f"+229{suffix[:8]}",
            business_id=business.id,
            human_takeover=False,
        )
        db.session.add(customer)
        db.session.flush()
        message_id = f"wamid.escalation.{suffix}"
        db.session.add(WhatsAppMessage(
            message_id=message_id,
            business_id=business.id,
            from_phone=customer.phone,
            status="processing",
            attempts=1,
        ))
        db.session.commit()
        business_id = business.id
        phone = customer.phone
        customer_id = customer.id

    def forbidden(*args, **kwargs):
        raise AssertionError("Escalated messages must not reach the AI or order tools")

    monkeypatch.setattr(app_module, "fast_whatsapp_response", forbidden)
    monkeypatch.setattr(app_module, "run_customer_agent", forbidden)

    result = app_module.run_whatsapp_idempotent_worker(
        app_module.process_whatsapp_message_async,
        message_id,
        business_id,
        phone,
        "My child has a peanut allergy. Can someone help?",
        "Escalation Customer",
        message_id,
    )
    assert result == "human_pending"

    with app.app_context():
        customer = db.session.get(Customer, customer_id)
        record = WhatsAppMessage.query.filter_by(message_id=message_id).one()
        conversation = Conversation.query.filter_by(whatsapp_message_id=message_id).one()
        assert customer.human_takeover is True
        assert record.status == "human_pending"
        assert conversation.response_source == "human_pending"
        assert conversation.message.startswith("My child has a peanut allergy")


def test_personal_data_erasure_requests_escalate_to_human():
    assert detect_human_escalation("Please delete all my data") == "privacy_or_data_request"
    assert detect_human_escalation("Forget everything you know about me") == "privacy_or_data_request"
    assert detect_human_escalation("Supprime mes données personnelles") == "privacy_or_data_request"
    assert detect_human_escalation("Oublie tout ce que tu sais sur moi") == "privacy_or_data_request"
    # Clearing ordinary food preferences is handled by the memory service, not staff escalation.
    assert detect_human_escalation("Forget my food preferences") is None
