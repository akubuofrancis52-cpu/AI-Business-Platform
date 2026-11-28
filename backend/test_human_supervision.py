from datetime import datetime, timezone
from uuid import uuid4

import app as app_module
from app import app
from database.db import db
from models.business import Business
from models.conversation import Conversation
from models.customer import Customer
from models.user import User
from models.whatsapp_message import WhatsAppMessage


def _seed_human_customer(*, takeover=True):
    suffix = uuid4().hex
    owner = User(
        username=f"human-owner-{suffix}",
        email=f"human-owner-{suffix}@example.test",
        password="test-only-hash",
    )
    other_owner = User(
        username=f"human-other-{suffix}",
        email=f"human-other-{suffix}@example.test",
        password="test-only-hash",
    )
    db.session.add_all([owner, other_owner])
    db.session.flush()
    business = Business(name="Human Desk", business_type="restaurant", owner_id=owner.id)
    other_business = Business(name="Other Human Desk", business_type="restaurant", owner_id=other_owner.id)
    db.session.add_all([business, other_business])
    db.session.flush()
    customer = Customer(
        name="Human Test Customer",
        phone=f"+229{suffix[:8]}",
        business_id=business.id,
        human_takeover=takeover,
    )
    db.session.add(customer)
    db.session.flush()
    message_id = f"wamid.human.{suffix}"
    record = WhatsAppMessage(
        message_id=message_id,
        business_id=business.id,
        from_phone=customer.phone,
        status="processing",
        attempts=1,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    db.session.add(record)
    db.session.commit()
    return owner.id, business.id, other_business.id, customer.id, customer.phone, message_id


def test_text_inbound_is_queued_without_running_fast_or_ai_agent(monkeypatch):
    with app.app_context():
        owner_id, business_id, _, customer_id, phone, message_id = _seed_human_customer()

    def forbidden(*args, **kwargs):
        raise AssertionError("AI must not process messages during human takeover")

    monkeypatch.setattr(app_module, "fast_whatsapp_response", forbidden)
    monkeypatch.setattr(app_module, "run_customer_agent", forbidden)

    result = app_module.run_whatsapp_idempotent_worker(
        app_module.process_whatsapp_message_async,
        message_id,
        business_id,
        phone,
        "Can I speak to someone?",
        "Human Test Customer",
        message_id,
    )
    assert result == "human_pending"

    with app.app_context():
        record = WhatsAppMessage.query.filter_by(message_id=message_id).one()
        conversation = Conversation.query.filter_by(whatsapp_message_id=message_id).one()
        assert record.status == "human_pending"
        assert record.response_text is None
        assert conversation.customer_id == customer_id
        assert conversation.message == "Can I speak to someone?"
        assert conversation.response_source == "human_pending"
        assert conversation.response == ""
        assert app_module.claim_whatsapp_message(message_id, business_id, phone) is False


def test_voice_and_image_handoff_skip_transcription_and_vision(monkeypatch):
    with app.app_context():
        _, business_id, _, _, phone, audio_id = _seed_human_customer()
        audio_record = WhatsAppMessage.query.filter_by(message_id=audio_id).one()
        audio_record.message_id = audio_id
        image_id = audio_id + ".image"
        db.session.add(WhatsAppMessage(
            message_id=image_id,
            business_id=business_id,
            from_phone=phone,
            status="processing",
            attempts=1,
        ))
        db.session.commit()

    monkeypatch.setattr(app_module, "process_whatsapp_audio", lambda *_: (_ for _ in ()).throw(AssertionError("must not transcribe")))
    monkeypatch.setattr(app_module, "download_whatsapp_image", lambda *_: (_ for _ in ()).throw(AssertionError("must not download/analyze image")))

    audio_result = app_module.run_whatsapp_idempotent_worker(
        app_module.process_whatsapp_audio_async,
        audio_id,
        business_id,
        phone,
        "media-audio-id",
        "Human Test Customer",
        audio_id,
    )
    image_result = app_module.run_whatsapp_idempotent_worker(
        app_module.process_whatsapp_image_async,
        image_id,
        business_id,
        phone,
        "media-image-id",
        "A photo",
        "Human Test Customer",
        image_id,
    )
    assert audio_result == "human_pending"
    assert image_result == "human_pending"

    with app.app_context():
        messages = Conversation.query.filter(
            Conversation.whatsapp_message_id.in_([audio_id, image_id])
        ).all()
        assert {row.response_source for row in messages} == {"human_pending"}
        assert any(row.message == "[Voice note received]" for row in messages)
        assert any(row.message.startswith("[Photo received]") for row in messages)


def test_owner_can_toggle_takeover_but_other_tenant_cannot():
    with app.app_context():
        owner_id, business_id, other_business_id, customer_id, _, _ = _seed_human_customer(takeover=False)

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id

    enabled = client.post(
        f"/business/{business_id}/customer/{customer_id}/human-takeover",
        data={"enabled": "true"},
    )
    assert enabled.status_code == 302
    with app.app_context():
        assert db.session.get(Customer, customer_id).human_takeover is True

    denied = client.post(
        f"/business/{other_business_id}/customer/{customer_id}/human-takeover",
        data={"enabled": "false"},
    )
    assert denied.status_code == 404


def test_staff_reply_uses_durable_outbox_and_marks_team_reply(monkeypatch):
    with app.app_context():
        owner_id, business_id, _, customer_id, phone, message_id = _seed_human_customer()
        record = WhatsAppMessage.query.filter_by(message_id=message_id).one()
        record.status = "human_pending"
        conversation = Conversation(
            customer_id=customer_id,
            message="Please help me with my order.",
            response="",
            response_source="human_pending",
            whatsapp_message_id=message_id,
        )
        db.session.add(conversation)
        db.session.commit()
        conversation_id = conversation.id

    # This test exercises the real outbox path without calling Meta.
    monkeypatch.setattr(app_module, "send_whatsapp_message", lambda *args: True)

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id

    response = client.post(
        f"/business/{business_id}/customer/{customer_id}/conversation/{conversation_id}/reply",
        data={"reply": "Of course. I am checking this for you."},
    )
    assert response.status_code == 302

    with app.app_context():
        conversation = db.session.get(Conversation, conversation_id)
        record = WhatsAppMessage.query.filter_by(message_id=message_id).one()
        assert conversation.response == "Of course. I am checking this for you."
        assert conversation.response_source == "human"
        assert record.response_text == conversation.response
        assert record.status == "completed"


def test_customer_profile_renders_takeover_and_pending_reply_controls():
    with app.app_context():
        owner_id, business_id, _, customer_id, _, message_id = _seed_human_customer()
        db.session.add(Conversation(
            customer_id=customer_id,
            message="I need help please.",
            response="",
            response_source="human_pending",
            whatsapp_message_id=message_id,
        ))
        db.session.commit()

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id

    response = client.get(f"/business/{business_id}/customer/{customer_id}")
    assert response.status_code == 200
    assert b"Conversation control" in response.data
    assert b"Return new messages to AI" in response.data
    assert b"Send WhatsApp reply" in response.data
