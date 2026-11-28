from uuid import uuid4

from app import app
from database.db import db
from models.business import Business
from models.conversation import Conversation
from models.customer import Customer
from models.user import User


def _pending_message(owner_suffix, message):
    owner = User(
        username=f"inbox-owner-{owner_suffix}",
        email=f"inbox-owner-{owner_suffix}@example.test",
        password="test-only-hash",
    )
    db.session.add(owner)
    db.session.flush()
    business = Business(
        name=f"Inbox Business {owner_suffix}",
        business_type="restaurant",
        owner_id=owner.id,
    )
    db.session.add(business)
    db.session.flush()
    customer = Customer(
        name=f"Customer {owner_suffix}",
        phone=f"+229{owner_suffix[:8]}",
        business_id=business.id,
    )
    db.session.add(customer)
    db.session.flush()
    conversation = Conversation(
        customer_id=customer.id,
        message=message,
        response="",
        response_source="human_pending",
        whatsapp_message_id=f"wamid.inbox.{owner_suffix}",
    )
    db.session.add(conversation)
    db.session.commit()
    return owner.id, business.id, customer.id, conversation.id


def test_human_inbox_requires_authentication():
    with app.app_context():
        suffix = uuid4().hex
        _, business_id, _, _ = _pending_message(suffix, "Need a person")

    response = app.test_client().get(f"/business/{business_id}/inbox")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/login")


def test_human_inbox_is_owner_scoped_and_shows_only_pending_messages():
    with app.app_context():
        own_suffix = uuid4().hex
        other_suffix = uuid4().hex
        owner_id, business_id, customer_id, conversation_id = _pending_message(
            own_suffix, "Please help with my delivery"
        )
        _other_owner_id, _other_business_id, _, _ = _pending_message(
            other_suffix, "This belongs to another restaurant"
        )
        # A resolved conversation must not appear in the waiting queue.
        db.session.add(Conversation(
            customer_id=customer_id,
            message="An older resolved message",
            response="Already handled",
            response_source="human",
            whatsapp_message_id=f"wamid.resolved.{own_suffix}",
        ))
        db.session.commit()

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id

    response = client.get(f"/business/{business_id}/inbox")
    assert response.status_code == 200
    assert b"Please help with my delivery" in response.data
    assert b"This belongs to another restaurant" not in response.data
    assert b"An older resolved message" not in response.data
    assert f"/business/{business_id}/customer/{customer_id}#conversation-{conversation_id}".encode() in response.data


def test_human_inbox_rejects_another_tenant_owner():
    with app.app_context():
        suffix = uuid4().hex
        _owner_id, business_id, _, _ = _pending_message(suffix, "Private message")
        other_suffix = uuid4().hex
        other_owner_id, _other_business_id, _, _ = _pending_message(
            other_suffix, "Other owner"
        )

    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = other_owner_id

    response = client.get(f"/business/{business_id}/inbox")
    assert response.status_code == 404
