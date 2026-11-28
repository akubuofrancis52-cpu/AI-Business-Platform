import hashlib
import hmac
import json
from types import SimpleNamespace

import app as app_module
from database.db import db
from models.whatsapp_message import WhatsAppMessage


class CapturingExecutor:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def submit(self, function, *args):
        if self.fail:
            raise RuntimeError("executor unavailable")
        self.calls.append((function, args))
        return SimpleNamespace()


def _signed_post(monkeypatch, payload):
    secret = "test-meta-app-secret"
    body = json.dumps(payload).encode("utf-8")
    signature = "sha256=" + hmac.new(
        secret.encode("utf-8"),
        body,
        hashlib.sha256,
    ).hexdigest()
    monkeypatch.setattr(app_module, "WHATSAPP_APP_SECRET", secret)
    return app_module.app.test_client().post(
        "/webhook/whatsapp",
        data=body,
        headers={"X-Hub-Signature-256": signature},
        content_type="application/json",
    )


def test_contact_name_is_resolved_per_message_and_is_optional(monkeypatch):
    with app_module.app.app_context():
        executor = CapturingExecutor()
        monkeypatch.setattr(app_module, "WHATSAPP_EXECUTOR", executor)
        monkeypatch.setattr(
            app_module,
            "find_whatsapp_business",
            lambda value: SimpleNamespace(id=1),
        )
        monkeypatch.setenv("N8N_WEBHOOK_URL", "")

        payload = {
            "entry": [{
                "changes": [{
                    "value": {
                        "contacts": [{
                            "wa_id": "22960000001",
                            "profile": {"name": "Alice"},
                        }],
                        "messages": [
                            {
                                "id": "contact-name-one",
                                "from": "22960000001",
                                "type": "text",
                                "text": {"body": "Hello"},
                            },
                            {
                                "id": "contact-name-two",
                                "from": "22960000002",
                                "type": "text",
                                "text": {"body": "Bonjour"},
                            },
                        ],
                    },
                }],
            }],
        }

        response = _signed_post(monkeypatch, payload)

        assert response.status_code == 200
        assert len(executor.calls) == 2
        assert executor.calls[0][1][5] == "Alice"
        assert executor.calls[1][1][5] == "New Customer"

        # Simulate a second webhook delivery after the in-memory fast path
        # has been cleared. The durable DB claim must still block duplicates.
        app_module.WHATSAPP_IN_FLIGHT.discard("contact-name-one")
        app_module.WHATSAPP_IN_FLIGHT.discard("contact-name-two")
        duplicate_response = _signed_post(monkeypatch, payload)
        assert duplicate_response.status_code == 200
        assert len(executor.calls) == 2

        for message_id in ("contact-name-one", "contact-name-two"):
            WHATSAPPMessage = WhatsAppMessage.query.filter_by(
                message_id=message_id
            ).one()
            db.session.delete(WHATSAPPMessage)
            app_module.WHATSAPP_IN_FLIGHT.discard(message_id)
        db.session.commit()


def test_claim_database_failure_returns_retryable_http_status(monkeypatch):
    executor = CapturingExecutor()
    monkeypatch.setattr(app_module, "WHATSAPP_EXECUTOR", executor)
    monkeypatch.setattr(
        app_module,
        "find_whatsapp_business",
        lambda value: SimpleNamespace(id=1),
    )
    monkeypatch.setattr(
        app_module,
        "claim_whatsapp_message",
        lambda *args: None,
    )
    payload = {
        "entry": [{
            "changes": [{
                "value": {
                    "contacts": [],
                    "messages": [{
                        "id": "claim-db-failure-http",
                        "from": "22960000004",
                        "type": "text",
                        "text": {"body": "Hello"},
                    }],
                },
            }],
        }],
    }

    response = _signed_post(monkeypatch, payload)

    assert response.status_code == 503
    assert executor.calls == []
    app_module.WHATSAPP_IN_FLIGHT.discard("claim-db-failure-http")


def test_executor_submission_failure_returns_retryable_http_status(monkeypatch):
    with app_module.app.app_context():
        executor = CapturingExecutor(fail=True)
        monkeypatch.setattr(app_module, "WHATSAPP_EXECUTOR", executor)
        monkeypatch.setattr(
            app_module,
            "find_whatsapp_business",
            lambda value: SimpleNamespace(id=1),
        )
        monkeypatch.setenv("N8N_WEBHOOK_URL", "")

        payload = {
            "entry": [{
                "changes": [{
                    "value": {
                        "contacts": [],
                        "messages": [{
                            "id": "queue-failure-http",
                            "from": "22960000003",
                            "type": "text",
                            "text": {"body": "Hello"},
                        }],
                    },
                }],
            }],
        }

        response = _signed_post(monkeypatch, payload)

        assert response.status_code == 503
        record = WhatsAppMessage.query.filter_by(
            message_id="queue-failure-http"
        ).one()
        assert record.status == "failed"
        assert (record.last_error or "").startswith("Retryable:")
        app_module.WHATSAPP_IN_FLIGHT.discard("queue-failure-http")

        retry_executor = CapturingExecutor()
        monkeypatch.setattr(
            app_module,
            "WHATSAPP_EXECUTOR",
            retry_executor,
        )
        retry_response = _signed_post(monkeypatch, payload)

        db.session.expire_all()
        retried_record = WhatsAppMessage.query.filter_by(
            message_id="queue-failure-http"
        ).one()
        assert retry_response.status_code == 200
        assert len(retry_executor.calls) == 1
        assert retried_record.status == "processing"
        assert retried_record.attempts == 2
        app_module.WHATSAPP_IN_FLIGHT.discard("queue-failure-http")
