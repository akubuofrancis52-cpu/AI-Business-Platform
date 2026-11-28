import pytest

import app as app_module


class FakeMediaResponse:
    def __init__(self, *, payload=None, chunks=None, headers=None):
        self.ok = True
        self.status_code = 200
        self.headers = headers or {}
        self._payload = payload or {}
        self._chunks = chunks or []
        self.closed = False

    def json(self):
        return self._payload

    def iter_content(self, chunk_size):
        yield from self._chunks

    def close(self):
        self.closed = True


def test_whatsapp_audio_temp_file_is_removed_after_transcription(monkeypatch, tmp_path):
    audio_path = tmp_path / "voice.ogg"
    audio_path.write_bytes(b"audio-data")
    monkeypatch.setattr(
        app_module,
        "download_whatsapp_audio",
        lambda media_id: str(audio_path),
    )
    monkeypatch.setattr(
        app_module,
        "transcribe_audio",
        lambda path: "Bonjour",
    )

    assert app_module.process_whatsapp_audio("media-id") == "Bonjour"
    assert not audio_path.exists()


def test_whatsapp_media_download_accepts_trusted_meta_media_url(monkeypatch):
    metadata = FakeMediaResponse(
        payload={
            "url": "https://lookaside.fbsbx.com/media/123",
            "mime_type": "image/jpeg",
        }
    )
    media = FakeMediaResponse(chunks=[b"image", b"-bytes"])
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return metadata if len(calls) == 1 else media

    monkeypatch.setattr(app_module, "WHATSAPP_TOKEN", "test-token")
    monkeypatch.setattr(app_module.requests, "get", fake_get)

    content, mime_type = app_module._download_whatsapp_media(
        "media-id",
        "image/",
        100,
    )

    assert content == b"image-bytes"
    assert mime_type == "image/jpeg"
    assert calls[1][1]["stream"] is True
    assert calls[1][1]["allow_redirects"] is False
    assert media.closed is True


def test_whatsapp_media_download_rejects_untrusted_download_host(monkeypatch):
    metadata = FakeMediaResponse(
        payload={
            "url": "https://attacker.example/media/123",
            "mime_type": "image/jpeg",
        }
    )
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return metadata

    monkeypatch.setattr(app_module, "WHATSAPP_TOKEN", "test-token")
    monkeypatch.setattr(app_module.requests, "get", fake_get)

    with pytest.raises(RuntimeError, match="untrusted media"):
        app_module._download_whatsapp_media(
            "media-id",
            "image/",
            100,
        )

    assert len(calls) == 1


def test_whatsapp_media_download_enforces_streamed_size_limit(monkeypatch):
    metadata = FakeMediaResponse(
        payload={
            "url": "https://lookaside.fbsbx.com/media/123",
            "mime_type": "audio/ogg",
        }
    )
    media = FakeMediaResponse(chunks=[b"1234"])
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return metadata if len(calls) == 1 else media

    monkeypatch.setattr(app_module, "WHATSAPP_TOKEN", "test-token")
    monkeypatch.setattr(app_module.requests, "get", fake_get)

    with pytest.raises(RuntimeError, match="exceeds the allowed size"):
        app_module._download_whatsapp_media(
            "media-id",
            "audio/",
            3,
        )

    assert media.closed is True
