from datetime import datetime, timedelta, timezone

import pytest

import app as app_module
from database.db import db
from models.whatsapp_message import WhatsAppMessage


def _create_message(message_id, status="processing", response_text=None):
    record = WhatsAppMessage(
        message_id=message_id,
        business_id=1,
        from_phone="22960000000",
        status=status,
        attempts=1,
        response_text=response_text,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    db.session.add(record)
    db.session.commit()
    return record


def test_whatsapp_reply_is_persisted_before_delivery(monkeypatch):
    with app_module.app.app_context():
        record = _create_message("outbox-persist-before-send")
        monkeypatch.setattr(
            app_module,
            "send_whatsapp_message",
            lambda *args: True,
        )

        app_module.store_whatsapp_response(
            record.message_id,
            "Your order is confirmed.",
        )

        saved = WhatsAppMessage.query.filter_by(
            message_id=record.message_id
        ).one()
        assert saved.response_text == "Your order is confirmed."
        assert saved.status == "delivery_pending"
        assert saved.completed_at is None


def test_failed_delivery_keeps_reply_pending_for_retry(monkeypatch):
    with app_module.app.app_context():
        record = _create_message(
            "outbox-retry",
            status="delivery_pending",
            response_text="Your checkout link is ready.",
        )
        monkeypatch.setattr(
            app_module,
            "send_whatsapp_message",
            lambda *args: False,
        )

        with pytest.raises(app_module.WhatsAppDeliveryError):
            app_module.deliver_whatsapp_response(
                record.message_id,
                max_attempts=1,
            )

        db.session.expire_all()
        saved = WhatsAppMessage.query.filter_by(
            message_id=record.message_id
        ).one()
        assert saved.status == "delivery_pending"
        assert saved.response_text == "Your checkout link is ready."
        assert saved.delivery_attempts == 1
        assert saved.last_error


def test_delivery_retry_does_not_run_ai_worker_again(monkeypatch):
    with app_module.app.app_context():
        record = _create_message(
            "outbox-delivery-only",
            status="delivery_pending",
            response_text="The restaurant is open.",
        )
        worker_calls = []

        def should_not_run_worker(*args):
            worker_calls.append(args)
            raise AssertionError("AI worker must not run during delivery retry.")

        monkeypatch.setattr(
            app_module,
            "send_whatsapp_message",
            lambda *args: True,
        )

        result = app_module.run_whatsapp_idempotent_worker(
            should_not_run_worker,
            record.message_id,
        )

        db.session.expire_all()
        saved = WhatsAppMessage.query.filter_by(
            message_id=record.message_id
        ).one()
        assert result is True
        assert worker_calls == []
        assert saved.status == "completed"
        assert saved.delivery_attempts == 1


def test_worker_failure_without_saved_reply_requires_review():
    with app_module.app.app_context():
        record = _create_message("worker-failure-needs-review")

        app_module.fail_whatsapp_message(
            record.message_id,
            RuntimeError("internal failure"),
        )

        db.session.expire_all()
        saved = WhatsAppMessage.query.filter_by(
            message_id=record.message_id
        ).one()
        assert saved.status == "needs_review"
        assert saved.response_text is None
        assert "RuntimeError" in saved.last_error


def test_queue_submission_failure_is_retryable():
    with app_module.app.app_context():
        record = _create_message("queue-failure-retryable")

        app_module.fail_whatsapp_message(
            record.message_id,
            RuntimeError("executor unavailable"),
            retryable=True,
        )

        db.session.expire_all()
        saved = WhatsAppMessage.query.filter_by(
            message_id=record.message_id
        ).one()
        assert saved.status == "failed"
        assert saved.last_error.startswith("Retryable:")

        assert app_module.claim_whatsapp_message(
            record.message_id,
            business_id=1,
            from_phone="22960000000",
        ) is True

        reclaimed = WhatsAppMessage.query.filter_by(
            message_id=record.message_id
        ).one()
        assert reclaimed.status == "processing"
        assert reclaimed.attempts == 2


def test_scheduled_delivery_retry_resends_saved_response_only(monkeypatch):
    with app_module.app.app_context():
        record = _create_message(
            "scheduled-delivery-retry",
            status="delivery_pending",
            response_text="Saved checkout URL",
        )
        sends = []
        monkeypatch.setattr(
            app_module,
            "send_whatsapp_message",
            lambda *args: sends.append(args) or True,
        )

        result = app_module.retry_pending_whatsapp_deliveries(limit=10)

        db.session.expire_all()
        saved = WhatsAppMessage.query.filter_by(
            message_id=record.message_id
        ).one()
        assert result["delivered"] >= 1
        assert result["failed"] == 0
        assert any(call[2] == "Saved checkout URL" for call in sends)
        assert saved.status == "completed"


def test_scheduled_delivery_retry_recovers_expired_delivery_lease(monkeypatch):
    with app_module.app.app_context():
        record = _create_message(
            "scheduled-stale-delivery",
            status="delivering",
            response_text="Persisted reply",
        )
        record.updated_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            seconds=3600
        )
        db.session.commit()
        monkeypatch.setattr(
            app_module,
            "WHATSAPP_MESSAGE_STALE_SECONDS",
            1,
        )
        monkeypatch.setattr(
            app_module,
            "send_whatsapp_message",
            lambda *args: True,
        )

        result = app_module.retry_pending_whatsapp_deliveries(limit=10)

        db.session.expire_all()
        saved = WhatsAppMessage.query.filter_by(
            message_id=record.message_id
        ).one()
        assert result["delivered"] == 1
        assert saved.status == "completed"


def test_delivery_pending_claim_creates_single_delivery_lease():
    with app_module.app.app_context():
        record = _create_message(
            "delivery-lease",
            status="delivery_pending",
            response_text="Saved response",
        )

        assert app_module.claim_whatsapp_message(
            record.message_id,
            business_id=1,
            from_phone="22960000000",
        ) is True

        db.session.expire_all()
        leased = WhatsAppMessage.query.filter_by(
            message_id=record.message_id
        ).one()
        assert leased.status == "delivering"

        # A second app instance cannot claim the active delivery lease.
        assert app_module.claim_whatsapp_message(
            record.message_id,
            business_id=1,
            from_phone="22960000000",
        ) is False


def test_claim_database_failure_returns_retryable_signal(monkeypatch):
    with app_module.app.app_context():
        def fail_commit():
            raise RuntimeError("database unavailable")

        monkeypatch.setattr(db.session, "commit", fail_commit)
        assert app_module.claim_whatsapp_message(
            "claim-db-outage",
            business_id=1,
            from_phone="22960000000",
        ) is None


def test_stale_naive_timestamp_is_recovered_without_timezone_error(monkeypatch):
    with app_module.app.app_context():
        record = _create_message("stale-naive-timestamp")
        record.updated_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            seconds=3600
        )
        db.session.commit()
        monkeypatch.setattr(
            app_module,
            "WHATSAPP_MESSAGE_STALE_SECONDS",
            1,
        )

        claimed = app_module.claim_whatsapp_message(
            record.message_id,
            business_id=1,
            from_phone="22960000000",
        )

        saved = WhatsAppMessage.query.filter_by(
            message_id=record.message_id
        ).one()
        assert claimed is False
        assert saved.status == "needs_review"
        assert "automatic replay was blocked" in saved.last_error
