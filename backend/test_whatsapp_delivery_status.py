import hashlib
import hmac
import json
from types import SimpleNamespace
from uuid import uuid4

import requests
from sqlalchemy import Column, Integer, MetaData, String, create_engine, inspect, text

import app as app_module
from database.db import db
from migrations.add_whatsapp_delivery_status import upgrade
from models.business import Business
from models.user import User
from models.whatsapp_message import WhatsAppMessage


def _signed_status_post(monkeypatch, payload, business_id):
    secret = "status-webhook-test-secret"
    body = json.dumps(payload).encode("utf-8")
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    monkeypatch.setattr(app_module, "WHATSAPP_APP_SECRET", secret)
    monkeypatch.setattr(
        app_module,
        "find_whatsapp_business",
        lambda _value: SimpleNamespace(id=business_id),
    )
    return app_module.app.test_client().post(
        "/webhook/whatsapp",
        data=body,
        headers={"X-Hub-Signature-256": signature},
        content_type="application/json",
    )


def test_delivery_status_callbacks_correlate_and_never_downgrade(monkeypatch):
    with app_module.app.app_context():
        suffix = uuid4().hex
        owner = User(
            username=f"delivery-status-owner-{suffix}",
            email=f"delivery-status-owner-{suffix}@example.test",
            password="test-only-hash",
        )
        db.session.add(owner)
        db.session.flush()
        business = Business(
            name=f"Delivery Status Restaurant {suffix[:6]}",
            business_type="restaurant",
            owner_id=owner.id,
        )
        db.session.add(business)
        db.session.flush()
        inbound_id = f"wamid.inbound-status-{suffix}"
        provider_id = f"wamid.outbound-status-{suffix}"
        row = WhatsAppMessage(
            message_id=inbound_id,
            business_id=business.id,
            from_phone="22960000000",
            status="completed",
            response_text="Your order is ready.",
            provider_message_id=provider_id,
            delivery_status="sent",
        )
        db.session.add(row)
        db.session.commit()
        business_id = business.id

    payload = {
        "entry": [{
            "changes": [{
                "value": {
                    "metadata": {"phone_number_id": "test-phone-id"},
                    "statuses": [{
                        "id": provider_id,
                        "status": "delivered",
                        "timestamp": "1795860000",
                        "biz_opaque_callback_data": inbound_id,
                    }],
                },
                "field": "messages",
            }],
        }],
    }
    response = _signed_status_post(monkeypatch, payload, business_id)
    assert response.status_code == 200

    with app_module.app.app_context():
        saved = WhatsAppMessage.query.filter_by(message_id=inbound_id).one()
        assert saved.delivery_status == "delivered"

    # Out-of-order sent and failed callbacks cannot downgrade delivered/read.
    for status in ("read", "sent", "failed"):
        event = {
            "id": provider_id,
            "status": status,
            "timestamp": "1795860001",
            "biz_opaque_callback_data": inbound_id,
            "errors": [{"code": 131000, "title": "Example failure"}],
        }
        with app_module.app.app_context():
            result = app_module.apply_whatsapp_delivery_status(event, business_id)
            assert result is (status == "read")
        if status == "read":
            continue

    with app_module.app.app_context():
        saved = WhatsAppMessage.query.filter_by(message_id=inbound_id).one()
        assert saved.delivery_status == "read"
        assert saved.delivery_error_code is None


def test_failed_delivery_status_is_recorded_with_provider_error():
    with app_module.app.app_context():
        suffix = uuid4().hex
        owner = User(
            username=f"delivery-failed-owner-{suffix}",
            email=f"delivery-failed-owner-{suffix}@example.test",
            password="test-only-hash",
        )
        db.session.add(owner)
        db.session.flush()
        business = Business(
            name=f"Failed Delivery Restaurant {suffix[:6]}",
            business_type="restaurant",
            owner_id=owner.id,
        )
        db.session.add(business)
        db.session.flush()
        row = WhatsAppMessage(
            message_id=f"wamid.inbound-failed-{suffix}",
            business_id=business.id,
            from_phone="22960000000",
            status="completed",
            response_text="Your order is ready.",
        )
        db.session.add(row)
        db.session.commit()

        assert app_module.apply_whatsapp_delivery_status({
            "id": f"wamid.outbound-failed-{suffix}",
            "status": "failed",
            "timestamp": "1795860000",
            "biz_opaque_callback_data": row.message_id,
            "errors": [{"code": 131047, "title": "Re-engagement message"}],
        }, business.id) is True
        db.session.refresh(row)
        assert row.delivery_status == "failed"
        assert row.delivery_error_code == "131047"
        assert row.delivery_error_title == "Re-engagement message"
        assert row.provider_message_id == f"wamid.outbound-failed-{suffix}"


def test_send_whatsapp_message_returns_provider_id_and_callback_reference(monkeypatch):
    with app_module.app.app_context():
        suffix = uuid4().hex
        owner = User(
            username=f"delivery-send-owner-{suffix}",
            email=f"delivery-send-owner-{suffix}@example.test",
            password="test-only-hash",
        )
        db.session.add(owner)
        db.session.flush()
        business = Business(
            name=f"Send Delivery Restaurant {suffix[:6]}",
            business_type="restaurant",
            owner_id=owner.id,
            whatsapp_phone_number_id="test-phone-number-id",
        )
        db.session.add(business)
        db.session.commit()
        business_id = business.id

    monkeypatch.setattr(app_module, "WHATSAPP_TOKEN", "test-meta-token")
    captured = {}

    class FakeResponse:
        ok = True
        status_code = 200

        def json(self):
            return {"messages": [{"id": "wamid.outbound-send-test"}]}

    def fake_post(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return FakeResponse()

    monkeypatch.setattr(requests, "post", fake_post)
    result = app_module.send_whatsapp_message(
        business_id, "22960000000", "Order update", "wamid.inbound-send-test"
    )
    assert result == {
        "success": True,
        "provider_message_id": "wamid.outbound-send-test",
    }
    assert captured["json"]["biz_opaque_callback_data"] == "wamid.inbound-send-test"


def test_delivery_status_migration_is_idempotent():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE whatsapp_message (id INTEGER PRIMARY KEY, message_id VARCHAR(255) NOT NULL)"))
    added = upgrade(engine)
    assert set(added) == {
        "provider_message_id", "delivery_status", "delivery_status_at",
        "delivery_error_code", "delivery_error_title",
    }
    assert upgrade(engine) == []
    columns = {column["name"] for column in inspect(engine).get_columns("whatsapp_message")}
    assert "provider_message_id" in columns
    indexes = {item["name"] for item in inspect(engine).get_indexes("whatsapp_message")}
    assert "ix_whatsapp_message_provider_message_id" in indexes
    engine.dispose()


def test_outbox_delivery_persists_meta_wamid_returned_by_send(monkeypatch):
    with app_module.app.app_context():
        suffix = uuid4().hex
        inbound_id = f"wamid.inbound-outbox-{suffix}"
        assert app_module.claim_whatsapp_message(inbound_id, 1, "22960000000") is True

    monkeypatch.setattr(
        app_module,
        "send_whatsapp_message",
        lambda *args: {"success": True, "provider_message_id": "wamid.provider-outbox-test"},
    )

    def worker():
        app_module.store_whatsapp_response(inbound_id, "Your order is ready.")
        return app_module.deliver_whatsapp_response(inbound_id)

    assert app_module.run_whatsapp_idempotent_worker(worker, inbound_id) is True
    with app_module.app.app_context():
        saved = WhatsAppMessage.query.filter_by(message_id=inbound_id).one()
        assert saved.status == "completed"
        assert saved.provider_message_id == "wamid.provider-outbox-test"
        assert saved.delivery_status == "sent"
