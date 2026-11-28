import hashlib
import json

from app import app
from services.payments import paydunya


def test_paydunya_callback_hash_is_sha512_of_master_key(monkeypatch):
    master_key = "unit-test-master-key"
    monkeypatch.setattr(paydunya, "PAYDUNYA_MASTER_KEY", master_key)
    valid_hash = hashlib.sha512(master_key.encode("utf-8")).hexdigest()

    assert paydunya.verify_callback_hash(valid_hash) is True
    assert paydunya.verify_callback_hash("wrong-hash") is False
    assert paydunya.verify_callback_hash("") is False
    assert paydunya.verify_callback_hash(None) is False


def test_paydunya_ipn_rejects_invalid_hash_before_payment_lookup(monkeypatch):
    monkeypatch.setattr(paydunya, "verify_callback_hash", lambda value: False)
    called = {"value": False}

    def should_not_run(token):
        called["value"] = True
        raise AssertionError("Provider confirmation must not run for an invalid IPN hash.")

    monkeypatch.setattr("app.process_paydunya_payment", should_not_run)
    client = app.test_client()
    response = client.post(
        "/payment/paydunya/ipn",
        json={"data": {"token": "invoice-token", "hash": "invalid"}},
    )

    assert response.status_code == 401
    assert response.get_json()["error"] == "Invalid callback signature."
    assert called["value"] is False


def test_paydunya_ipn_parses_form_encoded_nested_data_and_verifies_hash(monkeypatch):
    monkeypatch.setattr(
        paydunya,
        "verify_callback_hash",
        lambda value: value == "valid-test-hash",
    )
    captured = {}

    def provider_confirmation(token):
        captured["token"] = token
        # This only exercises callback parsing; it does not simulate a paid order.
        return {
            "success": True,
            "paid": False,
            "status": "pending",
            "order_id": 71,
        }

    monkeypatch.setattr("app.process_paydunya_payment", provider_confirmation)
    client = app.test_client()
    response = client.post(
        "/payment/paydunya/ipn",
        data={
            "data[token]": "invoice-token-71",
            "data[hash]": "valid-test-hash",
        },
        content_type="application/x-www-form-urlencoded",
    )

    assert response.status_code == 200
    assert response.get_json()["paid"] is False
    assert captured["token"] == "invoice-token-71"


def test_paydunya_ipn_parses_json_string_data(monkeypatch):
    monkeypatch.setattr(
        paydunya,
        "verify_callback_hash",
        lambda value: value == "valid-test-hash",
    )
    captured = {}

    def provider_confirmation(token):
        captured["token"] = token
        return {"success": True, "paid": False, "status": "pending", "order_id": 72}

    monkeypatch.setattr("app.process_paydunya_payment", provider_confirmation)
    client = app.test_client()
    response = client.post(
        "/payment/paydunya/callback",
        json={
            "data": json.dumps({
                "token": "invoice-token-72",
                "hash": "valid-test-hash",
            })
        },
    )

    assert response.status_code == 200
    assert captured["token"] == "invoice-token-72"


def test_provider_confirmation_response_hash_is_verified(monkeypatch):
    master_key = "provider-confirmation-test-key"
    valid_hash = hashlib.sha512(master_key.encode("utf-8")).hexdigest()
    monkeypatch.setattr(paydunya, "PAYDUNYA_MASTER_KEY", master_key)
    monkeypatch.setattr("app.paydunya_configured", lambda: True)

    class FakeResponse:
        ok = True

        def json(self):
            return {
                "response_code": "00",
                "hash": valid_hash,
                "invoice": {
                    "token": "provider-token-123",
                    "total_amount": "2500",
                },
                "status": "completed",
                "custom_data": {"order_id": "7", "business_id": "3"},
            }

    monkeypatch.setattr("requests.get", lambda *args, **kwargs: FakeResponse())
    result = __import__("app").confirm_paydunya_payment("provider-token-123")
    assert result["success"] is True
    assert result["invoice_token"] == "provider-token-123"
    assert result["custom_data"] == {"order_id": "7", "business_id": "3"}


def test_provider_confirmation_rejects_invalid_response_hash(monkeypatch):
    monkeypatch.setattr(paydunya, "PAYDUNYA_MASTER_KEY", "provider-confirmation-test-key")
    monkeypatch.setattr("app.paydunya_configured", lambda: True)

    class FakeResponse:
        ok = True

        def json(self):
            return {
                "response_code": "00",
                "hash": "not-a-valid-provider-hash",
                "invoice": {"token": "provider-token-123", "total_amount": "2500"},
                "status": "completed",
            }

    monkeypatch.setattr("requests.get", lambda *args, **kwargs: FakeResponse())
    result = __import__("app").confirm_paydunya_payment("provider-token-123")
    assert result["success"] is False
    assert "authenticated" in result["error"].lower()
