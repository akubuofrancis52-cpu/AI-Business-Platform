import services.whatsapp as legacy_whatsapp


class FakeSendResponse:
    ok = True


def test_legacy_whatsapp_sender_requires_environment_credentials(monkeypatch):
    monkeypatch.delenv("WHATSAPP_TOKEN", raising=False)
    monkeypatch.delenv("WHATSAPP_PHONE_NUMBER_ID", raising=False)

    assert legacy_whatsapp.send_whatsapp_message(
        "22960000000",
        "Hello",
    ) is False


def test_legacy_whatsapp_sender_uses_environment_credentials(monkeypatch):
    calls = []

    def fake_post(url, **kwargs):
        calls.append((url, kwargs))
        return FakeSendResponse()

    monkeypatch.setenv("WHATSAPP_TOKEN", "test-token-only")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "123456789")
    monkeypatch.setattr(legacy_whatsapp.requests, "post", fake_post)

    assert legacy_whatsapp.send_whatsapp_message(
        "22960000000",
        "Hello",
    ) is True

    assert calls[0][0].endswith("/123456789/messages")
    assert calls[0][1]["headers"]["Authorization"] == "Bearer test-token-only"
    assert calls[0][1]["timeout"] == 10
