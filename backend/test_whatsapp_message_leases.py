from datetime import datetime, timedelta, timezone

import pytest

import app as app_module
from database.db import db
from models.whatsapp_message import WhatsAppMessage
from services.whatsapp_lease import heartbeat_lease, hold_message_lease


def _message(message_id, status="processing", response_text=None):
    now = datetime.now(timezone.utc)
    row = WhatsAppMessage(
        message_id=message_id,
        business_id=1,
        from_phone="22960000000",
        status=status,
        attempts=1,
        response_text=response_text,
        created_at=now,
        updated_at=now,
    )
    db.session.add(row)
    db.session.commit()
    return row


def test_new_claim_stores_owner_and_expiring_lease():
    with app_module.app.app_context():
        assert app_module.claim_whatsapp_message("lease-new", 1, "22960000000") is True
        row = WhatsAppMessage.query.filter_by(message_id="lease-new").one()
        assert row.owner_token
        assert row.lease_expires_at is not None
        assert row.attempts == 1


def test_live_lease_rejects_duplicate_without_spending_attempt():
    with app_module.app.app_context():
        assert app_module.claim_whatsapp_message("lease-live", 1) is True
        row = WhatsAppMessage.query.filter_by(message_id="lease-live").one()
        owner = row.owner_token
        assert app_module.claim_whatsapp_message("lease-live", 1) is False
        db.session.expire_all()
        row = WhatsAppMessage.query.filter_by(message_id="lease-live").one()
        assert row.owner_token == owner
        assert row.attempts == 1


def test_expired_lease_can_be_reclaimed_with_new_owner():
    with app_module.app.app_context():
        assert app_module.claim_whatsapp_message("lease-expired", 1) is True
        row = WhatsAppMessage.query.filter_by(message_id="lease-expired").one()
        old_owner = row.owner_token
        row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.session.commit()

        assert app_module.claim_whatsapp_message("lease-expired", 1) is True
        db.session.expire_all()
        row = WhatsAppMessage.query.filter_by(message_id="lease-expired").one()
        assert row.owner_token != old_owner
        assert row.attempts == 2


def test_heartbeat_only_refreshes_current_owner():
    with app_module.app.app_context():
        assert app_module.claim_whatsapp_message("lease-heartbeat", 1) is True
        row = WhatsAppMessage.query.filter_by(message_id="lease-heartbeat").one()
        owner = row.owner_token
        before = row.lease_expires_at

        assert heartbeat_lease("lease-heartbeat", "not-the-owner") is False
        assert heartbeat_lease("lease-heartbeat", owner) is True
        db.session.expire_all()
        row = WhatsAppMessage.query.filter_by(message_id="lease-heartbeat").one()
        after = row.lease_expires_at
        if before.tzinfo is None:
            before = before.replace(tzinfo=timezone.utc)
        if after.tzinfo is None:
            after = after.replace(tzinfo=timezone.utc)
        assert after > before


def test_late_old_worker_cannot_persist_reply_or_complete_new_owner_turn():
    with app_module.app.app_context():
        assert app_module.claim_whatsapp_message("lease-fencing", 1) is True
        row = WhatsAppMessage.query.filter_by(message_id="lease-fencing").one()
        old_owner = row.owner_token
        row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.session.commit()

        assert app_module.claim_whatsapp_message("lease-fencing", 1) is True
        db.session.expire_all()
        row = WhatsAppMessage.query.filter_by(message_id="lease-fencing").one()
        new_owner = row.owner_token
        assert new_owner != old_owner

        with hold_message_lease(
            "lease-fencing", old_owner, app_module.app.app_context, interval_seconds=30
        ):
            with pytest.raises(RuntimeError, match="lease was lost"):
                app_module.store_whatsapp_response("lease-fencing", "stale response")
            assert app_module.complete_whatsapp_message("lease-fencing") is False

        db.session.expire_all()
        row = WhatsAppMessage.query.filter_by(message_id="lease-fencing").one()
        assert row.status == "processing"
        assert row.owner_token == new_owner
        assert row.response_text is None


def test_legacy_processing_row_without_lease_is_not_automatically_replayed(monkeypatch):
    with app_module.app.app_context():
        row = _message("lease-legacy")
        row.updated_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
        db.session.commit()
        monkeypatch.setattr(app_module, "WHATSAPP_MESSAGE_STALE_SECONDS", 1)

        assert app_module.claim_whatsapp_message("lease-legacy", 1) is False
        db.session.expire_all()
        row = WhatsAppMessage.query.filter_by(message_id="lease-legacy").one()
        assert row.status == "needs_review"
        assert row.owner_token is None


def test_worker_persists_and_delivers_reply_under_lease(monkeypatch):
    with app_module.app.app_context():
        assert app_module.claim_whatsapp_message("lease-worker-success", 1, "22960000000") is True

    monkeypatch.setattr(app_module, "send_whatsapp_message", lambda *args: True)

    def worker():
        app_module.store_whatsapp_response("lease-worker-success", "Saved reply")
        return app_module.deliver_whatsapp_response("lease-worker-success")

    assert app_module.run_whatsapp_idempotent_worker(
        worker,
        "lease-worker-success",
    ) is True

    with app_module.app.app_context():
        row = WhatsAppMessage.query.filter_by(message_id="lease-worker-success").one()
        assert row.status == "completed"
        assert row.response_text == "Saved reply"
        assert row.owner_token is None
        assert row.lease_expires_at is None


def test_lease_owned_message_cannot_be_finalized_without_owner_context():
    with app_module.app.app_context():
        assert app_module.claim_whatsapp_message("lease-no-context-finalize", 1) is True
        row = WhatsAppMessage.query.filter_by(message_id="lease-no-context-finalize").one()
        owner = row.owner_token

        assert app_module.complete_whatsapp_message("lease-no-context-finalize") is False
        assert app_module.fail_whatsapp_message(
            "lease-no-context-finalize", RuntimeError("stale worker")
        ) is False

        db.session.expire_all()
        row = WhatsAppMessage.query.filter_by(message_id="lease-no-context-finalize").one()
        assert row.owner_token == owner
        assert row.status == "processing"


def test_lease_owned_message_cannot_persist_response_without_owner_context():
    with app_module.app.app_context():
        assert app_module.claim_whatsapp_message("lease-no-context-response", 1) is True
        row = WhatsAppMessage.query.filter_by(message_id="lease-no-context-response").one()
        owner = row.owner_token

        with pytest.raises(RuntimeError, match="lease was lost"):
            app_module.store_whatsapp_response(
                "lease-no-context-response", "This must not be persisted"
            )

        db.session.expire_all()
        row = WhatsAppMessage.query.filter_by(message_id="lease-no-context-response").one()
        assert row.owner_token == owner
        assert row.status == "processing"
        assert row.response_text is None


def test_synchronous_webhook_failure_uses_the_claimed_owner_token():
    with app_module.app.app_context():
        assert app_module.claim_whatsapp_message("lease-webhook-reject", 1) is True
        row = WhatsAppMessage.query.filter_by(message_id="lease-webhook-reject").one()
        owner = row.owner_token

        assert app_module.fail_claimed_whatsapp_message(
            "lease-webhook-reject", ValueError("missing sender")
        ) is True
        db.session.expire_all()
        row = WhatsAppMessage.query.filter_by(message_id="lease-webhook-reject").one()
        assert row.status == "needs_review"
        assert row.owner_token is None
        assert row.lease_expires_at is None
        assert row.owner_token != owner


def test_worker_does_not_run_when_initial_lease_validation_fails(monkeypatch):
    from services import whatsapp_lease

    with app_module.app.app_context():
        assert app_module.claim_whatsapp_message("lease-start-validation", 1) is True

    worker_calls = []
    monkeypatch.setattr(whatsapp_lease, "heartbeat_lease", lambda *args: False)

    result = app_module.run_whatsapp_idempotent_worker(
        lambda: worker_calls.append("ran") or True,
        "lease-start-validation",
    )

    assert result is None
    assert worker_calls == []
    with app_module.app.app_context():
        row = WhatsAppMessage.query.filter_by(
            message_id="lease-start-validation"
        ).one()
        # The old owner was not allowed to process or overwrite the claimed row.
        assert row.status == "processing"
        assert row.owner_token


def test_provider_receipt_prevents_duplicate_outbox_send_after_worker_crash():
    with app_module.app.app_context():
        row = _message(
            "lease-provider-accepted-before-crash",
            status="delivery_pending",
            response_text="Persisted customer reply",
        )
        row.provider_message_id = "wamid.accepted-before-crash"
        row.delivery_status = "delivered"
        db.session.commit()

        # The retry claimant finalizes the already-accepted response instead
        # of acquiring a new delivery lease and sending it a second time.
        assert app_module.claim_whatsapp_message(
            row.message_id, business_id=1, from_phone=row.from_phone
        ) is False
        db.session.expire_all()
        saved = WhatsAppMessage.query.filter_by(message_id=row.message_id).one()
        assert saved.status == "completed"
        assert saved.delivery_status == "delivered"
        assert saved.owner_token is None
