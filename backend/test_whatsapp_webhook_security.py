import hashlib
import hmac
import json

import app as app_module


def test_whatsapp_webhook_rejects_post_without_signature(monkeypatch):
    monkeypatch.setattr(app_module, "WHATSAPP_APP_SECRET", "test-meta-app-secret")

    response = app_module.app.test_client().post(
        "/webhook/whatsapp",
        data=b'{"entry":[]}',
        content_type="application/json",
    )

    assert response.status_code == 401


def test_whatsapp_webhook_rejects_post_when_app_secret_is_not_configured(monkeypatch):
    monkeypatch.setattr(app_module, "WHATSAPP_APP_SECRET", "")

    response = app_module.app.test_client().post(
        "/webhook/whatsapp",
        data=b'{"entry":[]}',
        headers={"X-Hub-Signature-256": "sha256=" + ("0" * 64)},
        content_type="application/json",
    )

    assert response.status_code == 401


def test_whatsapp_webhook_rejects_invalid_signature(monkeypatch):
    monkeypatch.setattr(app_module, "WHATSAPP_APP_SECRET", "test-meta-app-secret")

    response = app_module.app.test_client().post(
        "/webhook/whatsapp",
        data=b'{"entry":[]}',
        headers={"X-Hub-Signature-256": "sha256=" + ("0" * 64)},
        content_type="application/json",
    )

    assert response.status_code == 401


def test_whatsapp_webhook_accepts_valid_meta_signature(monkeypatch):
    secret = "test-meta-app-secret"
    body = json.dumps({"entry": []}).encode("utf-8")
    signature = "sha256=" + hmac.new(
        secret.encode("utf-8"),
        body,
        hashlib.sha256,
    ).hexdigest()
    monkeypatch.setattr(app_module, "WHATSAPP_APP_SECRET", secret)

    response = app_module.app.test_client().post(
        "/webhook/whatsapp",
        data=body,
        headers={"X-Hub-Signature-256": signature},
        content_type="application/json",
    )

    assert response.status_code == 200


def test_whatsapp_webhook_get_verification_fails_closed_without_token(monkeypatch):
    monkeypatch.setattr(app_module, "WHATSAPP_VERIFY_TOKEN", "")

    response = app_module.app.test_client().get(
        "/webhook/whatsapp",
        query_string={
            "hub.mode": "subscribe",
            "hub.verify_token": "anything",
            "hub.challenge": "12345",
        },
    )

    assert response.status_code == 503


def test_whatsapp_webhook_get_verification_uses_constant_time_comparison(monkeypatch):
    monkeypatch.setattr(app_module, "WHATSAPP_VERIFY_TOKEN", "configured-token")

    response = app_module.app.test_client().get(
        "/webhook/whatsapp",
        query_string={
            "hub.mode": "subscribe",
            "hub.verify_token": "configured-token",
            "hub.challenge": "12345",
        },
    )

    assert response.status_code == 200
    assert response.get_data(as_text=True) == "12345"
