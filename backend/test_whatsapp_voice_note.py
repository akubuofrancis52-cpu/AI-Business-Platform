"""
Production WhatsApp voice-note path.

The path under test, end to end:

    inbound WhatsApp voice
        -> STT
        -> agent (decides WHAT to say)
        -> TTS / Chatterbox (renders HOW it is said)
        -> WAV artifact
        -> OGG container / Opus codec / mono
        -> POST /{phone-number-id}/media
        -> type=audio, audio.id=<media id>, audio.voice=true
        -> voice note in the customer's conversation

Every test here stubs an *external* boundary (ffmpeg, the Graph API)
and drives the real application code. Nothing is mocked at the seam
that matters: the conversion command, the multipart upload, the send
payload and the wamid propagation are all asserted from what the
production code actually built.

Deliberately not tested here: the language decision, VoiceStyle and
segmentation. Those belong to test_voice_chatterbox.py, which owns
them; this file only asserts that the render reaches WhatsApp intact.
"""

import os
import shutil
import sys
import tempfile
import types

import pytest

from services.ai import tts_service


# ============================================================
# HELPERS
# ============================================================

#: The bytes ffmpeg would really write for an Opus-in-OGG file.
#: Only the container magic is load-bearing here; the payload just
#: has to be big enough to clear the minimum-size check.
OGG_MAGIC = b"OggS"


def _fake_probe_runner(path, *, has_libopus=True, returncode=0):
    """Return a subprocess.run stand-in for the ffmpeg probe."""
    encoders = " V....D libopus  Opus (codec)" if has_libopus else (
        " A....D aac        AAC"
    )

    def run(command, **kwargs):
        assert command[0] == path, command
        return types.SimpleNamespace(
            returncode=returncode,
            stdout=encoders,
            stderr="",
        )

    return run


class _Tensor:
    """The minimum surface of a torch tensor the renderer uses."""

    dtype = "float32"

    def __init__(self, samples):
        self.samples = list(samples)

    def tolist(self):
        return [list(self.samples)]

    def detach(self):
        return self

    def cpu(self):
        return self


def _install_fake_torch(monkeypatch):
    """
    Stand in for the torch/torchaudio imports the renderer performs.

    Neither is installed here, and neither is needed to exercise the
    renderer's own logic: the only tensor work is the inter-segment
    silence and concatenation.
    """
    fake_torch = types.ModuleType("torch")
    fake_torch.zeros = lambda *a, **k: _Tensor([0.0] * 240)
    fake_torch.cat = lambda tensors, dim=-1: _Tensor(
        [value for tensor in tensors for value in tensor.samples]
    )
    fake_torchaudio = types.ModuleType("torchaudio")

    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "torchaudio", fake_torchaudio)


def _install_fake_ffmpeg(monkeypatch, *, path="/usr/bin/ffmpeg",
                         has_libopus=True, probe_returncode=0,
                         convert=None):
    """
    Stand in for a host that has ffmpeg.

    `convert` receives the exact argv the production code built and
    decides what appears on disk. Returning None makes the fake copy
    the real OGG magic, so a test that does not care about the
    payload still exercises a realistic success path.
    """
    monkeypatch.setattr(tts_service, "FFMPEG_BINARY", path)
    monkeypatch.setattr(tts_service, "reset_ffmpeg_probe", lambda: None)
    monkeypatch.setattr(tts_service, "_FFMPEG_BINARY_PATH", None,
                        raising=False)
    monkeypatch.setattr(tts_service, "_FFMPEG_UNAVAILABLE_REASON", None,
                        raising=False)
    monkeypatch.setattr(
        shutil, "which", lambda _name: path, raising=False
    )

    def run(command, **kwargs):
        if "-encoders" in command:
            return _fake_probe_runner(
                path,
                has_libopus=has_libopus,
                returncode=probe_returncode,
            )(command, **kwargs)

        if convert is not None:
            return convert(command, **kwargs)

        output = command[-1]
        with open(output, "wb") as handle:
            handle.write(OGG_MAGIC + b"\x00" * 4096)

        return types.SimpleNamespace(
            returncode=0, stdout="", stderr=""
        )

    monkeypatch.setattr(
        tts_service.subprocess, "run", run
    )


def _install_missing_ffmpeg(monkeypatch):
    """A host with no ffmpeg at all."""
    monkeypatch.setattr(tts_service, "FFMPEG_BINARY", "ffmpeg")
    monkeypatch.setattr(tts_service, "_FFMPEG_BINARY_PATH", None,
                        raising=False)
    monkeypatch.setattr(tts_service, "_FFMPEG_UNAVAILABLE_REASON", None,
                        raising=False)
    monkeypatch.setattr(shutil, "which", lambda _name: None,
                        raising=False)


def _write_wav(path=None, size=8192):
    """A real RIFF/WAVE file on disk, as Chatterbox would write."""
    if path is None:
        handle, path = tempfile.mkstemp(prefix="botify-voice-", suffix=".wav")
        os.close(handle)

    with open(path, "wb") as audio:
        audio.write(b"RIFF" + b"\x00" * (size - 4))

    return path


def _write_ogg(path=None, size=4096):
    if path is None:
        handle, path = tempfile.mkstemp(prefix="botify-voice-", suffix=".ogg")
        os.close(handle)

    with open(path, "wb") as audio:
        audio.write(OGG_MAGIC + b"\x00" * (size - 4))

    return path


class _RecordingPost:
    """
    A requests.post stand-in that records exactly what was sent.

    Both call sites are recorded in order, so a test can assert the
    upload happened before the send, and that the send referenced the
    media ID the upload returned.
    """

    def __init__(self, *, upload_status=200, upload_body=None,
                 send_status=200):
        self.calls = []
        self.upload_status = upload_status
        self.upload_body = upload_body
        self.send_status = send_status
        self.upload_body_reads = []
        self._next_body = upload_body

    def __call__(self, url, headers=None, json=None, data=None,
                 files=None, timeout=None):
        self.calls.append({
            "url": url,
            "headers": headers or {},
            "json": json,
            "data": data,
            "files": files,
            "timeout": timeout,
        })

        if url.endswith("/media"):
            body = self._next_body
            if body is None:
                body = {"id": "media-voice-777"}

            return types.SimpleNamespace(
                status_code=self.upload_status,
                ok=200 <= self.upload_status < 300,
                text="upload rejected",
                json=lambda: body,
            )

        return types.SimpleNamespace(
            status_code=self.send_status,
            ok=200 <= self.send_status < 300,
            text="send rejected",
            json=lambda: {"messages": [{"id": "wamid.OUT"}]},
        )

    @property
    def uploads(self):
        return [c for c in self.calls if c["url"].endswith("/media")]

    @property
    def sends(self):
        return [c for c in self.calls if c["url"].endswith("/messages")]

    @property
    def upload(self):
        assert self.uploads, f"no media upload in {self.calls}"
        return self.uploads[0]

    @property
    def send(self):
        assert self.sends, f"no message send in {self.calls}"
        return self.sends[0]


def _install_graph_stub(monkeypatch, app_module, poster, *,
                        token="test-token", phone_id="1031303756736279"):
    """
    Point the application's single WhatsApp client at a recorder.

    The credentials stay in the module's configuration: the point of
    these tests is that no caller ever supplies its own.
    """
    monkeypatch.setattr(app_module, "WHATSAPP_TOKEN", token)
    monkeypatch.setattr(app_module, "WHATSAPP_PHONE_NUMBER_ID", phone_id)
    monkeypatch.setattr(
        app_module.requests, "post", poster, raising=False
    )


@pytest.fixture
def voice_app():
    """
    The real application object.

    app.py is imported for its module-level functions; the voice send
    path touches no database, so no fixture database is needed here.
    """
    from app import app as flask_app

    return flask_app


# ============================================================
# 1. THE LOCAL TTS ARTIFACT
# ============================================================

def test_chatterbox_render_produces_a_real_local_artifact(voice_app,
                                                          monkeypatch):
    """
    Chatterbox is the renderer. It writes a real local file and the
    TTS contract hands that file to the caller together with the
    metadata the outbound layer needs.
    """
    artifact_dir = tempfile.mkdtemp(prefix="botify-artifact-")
    out_path = os.path.join(artifact_dir, "reply.wav")

    recorded = []

    class FakeModel:
        sr = 24000

        @classmethod
        def get_supported_languages(cls):
            return {"fr": "French", "en": "English"}

        def generate(self, text, language_id, audio_prompt_path=None,
                     exaggeration=0.5, cfg_weight=0.5, temperature=0.8):
            recorded.append({
                "text": text,
                "language_id": language_id,
                "exaggeration": exaggeration,
            })
            return _Tensor([0.1] * 2400)

    monkeypatch.setattr(tts_service, "_chatterbox_model", lambda: FakeModel())
    monkeypatch.setattr(tts_service, "CHATTERBOX_VOICE_PATH", "/brand.wav")
    _install_fake_torch(monkeypatch)

    from services.voice_style import VoiceStyle

    try:
        rendered = tts_service._synthesize_with_chatterbox(
            "Votre commande est confirmee",
            out_path,
            language="French",
            style=VoiceStyle(tone="confirming"),
        )

        artifact = tts_service._build_artifact(
            rendered,
            provider="chatterbox",
            language="French",
        )

        # A real file, on this host, that the outbound layer can open.
        assert str(artifact) == out_path
        assert os.path.isfile(str(artifact))
        assert os.path.getsize(str(artifact)) > 100

        # It is still a path: every existing caller keeps working.
        assert artifact == out_path
        assert artifact.path == out_path

        # And it carries what the outbound layer needs.
        assert artifact.mime_type == "audio/wav"
        assert artifact.container == "wav"
        assert artifact.provider == "chatterbox"
        assert artifact.language == "French"
        assert artifact.voice is False, (
            "a provider render is not yet a WhatsApp voice note"
        )

        # The renderer was told the language and the tone, and it was
        # handed text the agent had already decided.
        assert recorded[0]["language_id"] == "fr"
        assert recorded[0]["text"] == "Votre commande est confirmee"
    finally:
        shutil.rmtree(artifact_dir, ignore_errors=True)


def test_render_artifact_cleanup_removes_the_file(voice_app):
    """The TTS contract: the caller owns the temporary file."""
    path = _write_wav()

    artifact = tts_service.SpeechArtifact(
        path, mime_type="audio/wav", provider="chatterbox"
    )

    assert artifact.cleanup() is True
    assert not os.path.exists(path)

    # Idempotent: a second cleanup is not an error.
    assert artifact.cleanup() is True


# ============================================================
# 2. WAV -> OGG/OPUS CONVERSION
# ============================================================

def test_conversion_command_produces_ogg_opus_mono(voice_app):
    """
    The format contract, asserted on the real argv.

    A WAV is never uploadable to WhatsApp as a voice note, so the
    codec, the container and the channel count are pinned here.
    """
    command = tts_service.build_whatsapp_ogg_command(
        "/tmp/reply.wav",
        "/tmp/reply.ogg",
        binary="/usr/bin/ffmpeg",
    )

    assert command[0] == "/usr/bin/ffmpeg"
    assert command[-1] == "/tmp/reply.ogg"

    assert "-i" in command and "/tmp/reply.wav" in command

    # OGG container, Opus codec, one channel.
    assert command[command.index("-c:a") + 1] == "libopus"
    assert command[command.index("-f") + 1] == "ogg"
    assert command[command.index("-ac") + 1] == "1"

    # Speech-rate Opus, and no video stream.
    assert command[command.index("-ar") + 1] == "16000"
    assert command[command.index("-b:a") + 1] == tts_service.WHATSAPP_OGG_BITRATE
    assert "-vn" in command

    # No interactive prompt, and no embedded tags on a voice note.
    assert "-y" in command
    assert command[command.index("-map_metadata") + 1] == "-1"


def test_wav_is_transcoded_to_an_ogg_voice_note(voice_app, monkeypatch):
    """The real conversion call: WAV in, OGG/Opus artifact out."""
    _install_fake_ffmpeg(monkeypatch)

    source = _write_wav()

    try:
        artifact = tts_service.to_whatsapp_voice_note(
            tts_service.SpeechArtifact(
                source, mime_type="audio/wav", provider="chatterbox",
                language="French",
            )
        )

        assert artifact.mime_type == "audio/ogg"
        assert artifact.container == "ogg"
        assert artifact.codec == "opus"
        assert artifact.channels == 1
        assert artifact.voice is True

        # The provider identity survives the conversion, so the log
        # still says which renderer produced the reply.
        assert artifact.provider == "chatterbox"
        assert artifact.language == "French"

        # It is a real, different, non-empty file.
        assert str(artifact) != source
        assert os.path.isfile(str(artifact))
        assert os.path.getsize(str(artifact)) > 100

        # The OGG container is genuinely what landed on disk.
        with open(str(artifact), "rb") as converted:
            assert converted.read(4) == b"OggS"
    finally:
        if os.path.exists(source):
            os.remove(source)


def test_already_ogg_artifact_is_not_re_encoded(voice_app, monkeypatch):
    """A ready voice note must not pay for a second transcode."""
    _install_fake_ffmpeg(
        monkeypatch,
        convert=lambda *_a, **_k: pytest.fail(
            "ffmpeg ran on an artifact that was already OGG"
        ),
    )

    source = _write_ogg()

    try:
        artifact = tts_service.to_whatsapp_voice_note(
            tts_service.SpeechArtifact(
                source, mime_type="audio/ogg", provider="chatterbox"
            )
        )

        assert str(artifact) == source
        assert artifact.voice is True
    finally:
        os.remove(source)


def test_a_mislabelled_wav_is_never_uploaded_as_a_voice_note(
    voice_app, monkeypatch
):
    """
    The bytes decide, not the label.

    If something upstream claims an audio/ogg file that is really a
    WAV on disk, it is transcoded anyway. Otherwise a WAV reaches
    WhatsApp and arrives as a file attachment, which is the exact
    bug this path exists to prevent.
    """
    _install_fake_ffmpeg(monkeypatch)

    source = _write_wav()

    try:
        artifact = tts_service.to_whatsapp_voice_note(
            tts_service.SpeechArtifact(
                source, mime_type="audio/ogg", provider="chatterbox"
            )
        )

        assert str(artifact) != source
        assert artifact.mime_type == "audio/ogg"
        with open(str(artifact), "rb") as converted:
            assert converted.read(4) == b"OggS"
    finally:
        os.remove(source)


def test_missing_ffmpeg_is_detected_and_reported(voice_app, monkeypatch):
    """
    A host without ffmpeg must be reported, not worked around.

    Silently shipping the WAV would produce a message the customer
    cannot play as a voice note, and the only symptom would be a
    complaint days later.
    """
    _install_missing_ffmpeg(monkeypatch)

    assert tts_service.ffmpeg_is_available() is False
    assert "not installed" in tts_service.ffmpeg_unavailable_reason()

    source = _write_wav()

    try:
        with pytest.raises(
            tts_service.FFmpegUnavailableError,
            match="not installed",
        ):
            tts_service.to_whatsapp_voice_note(source)
    finally:
        os.remove(source)


def test_ffmpeg_without_libopus_is_reported(voice_app, monkeypatch):
    """
    An ffmpeg that runs but cannot encode Opus is not usable.

    It is present, it executes, and it still cannot make a WhatsApp
    voice note, so treating it as available would only postpone the
    failure and hide its cause.
    """
    _install_fake_ffmpeg(monkeypatch, has_libopus=False)

    assert tts_service.ffmpeg_is_available() is False
    assert "libopus" in tts_service.ffmpeg_unavailable_reason()

    source = _write_wav()

    try:
        with pytest.raises(
            tts_service.FFmpegUnavailableError,
            match="libopus",
        ):
            tts_service.to_whatsapp_voice_note(source)
    finally:
        os.remove(source)


def test_a_failed_transcode_is_an_explicit_error(voice_app, monkeypatch):
    """
    ffmpeg ran and failed. That is not a delivery and not a silent
    empty file: it is an AudioConversionError carrying the stderr.
    """
    def failing_convert(command, **kwargs):
        return types.SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="Invalid data found when processing input",
        )

    _install_fake_ffmpeg(monkeypatch, convert=failing_convert)

    source = _write_wav()

    try:
        with pytest.raises(
            tts_service.AudioConversionError,
            match="Invalid data found",
        ):
            tts_service.to_whatsapp_voice_note(source)
    finally:
        os.remove(source)


def test_a_failed_transcode_leaves_no_partial_file(voice_app, monkeypatch):
    """
    An aborted conversion must not leave a zero-byte artifact for
    the uploader to pick up.
    """
    directory = tempfile.mkdtemp(prefix="botify-partial-")

    def failing_convert(command, **kwargs):
        with open(command[-1], "wb") as partial:
            partial.write(b"")
        return types.SimpleNamespace(
            returncode=1, stdout="", stderr="crashed"
        )

    _install_fake_ffmpeg(monkeypatch, convert=failing_convert)

    source = _write_wav()

    try:
        with pytest.raises(tts_service.AudioConversionError):
            tts_service.to_whatsapp_voice_note(
                source, output_path=os.path.join(directory, "out.ogg")
            )

        assert os.listdir(directory) == [], (
            "the partial conversion output was not removed"
        )
    finally:
        os.remove(source)
        shutil.rmtree(directory, ignore_errors=True)


# ============================================================
# 3. MEDIA UPLOAD
# ============================================================

def test_media_upload_uses_the_existing_whatsapp_client(voice_app,
                                                       monkeypatch):
    """
    POST /{phone-number-id}/media, multipart, on the same Graph
    version and with the same configured credentials as the text
    path. There is no second client and no hardcoded token.
    """
    import app as app_module

    poster = _RecordingPost()
    _install_graph_stub(monkeypatch, app_module, poster)

    media = _write_ogg()

    try:
        media_id = app_module.upload_whatsapp_media(media, "audio/ogg")

        assert media_id == "media-voice-777"

        upload = poster.upload

        assert upload["url"] == (
            f"https://graph.facebook.com/"
            f"{app_module.WHATSAPP_GRAPH_API_VERSION}/"
            f"1031303756736279/media"
        )
        assert upload["data"]["messaging_product"] == "whatsapp"
        assert upload["data"]["type"] == "audio/ogg"

        # multipart: the file part carries the ogg and its MIME type.
        filename, _handle, mime_type = upload["files"]["file"]

        assert filename.endswith(".ogg")
        assert mime_type == "audio/ogg"

        # The file handle was opened from a real local artifact.
        assert _handle.closed, "the upload did not close its file"

        # Same auth, same timeout policy as the rest of the client.
        assert upload["headers"]["Authorization"] == "Bearer test-token"
        assert upload["timeout"] == app_module.WHATSAPP_MEDIA_UPLOAD_TIMEOUT

        # Exactly one request: the upload.
        assert len(poster.calls) == 1
    finally:
        os.remove(media)


def test_media_upload_failure_is_explicit(voice_app, monkeypatch):
    """
    A rejected upload raises. It is never turned into a media ID, so
    nothing downstream can claim the audio was accepted.
    """
    import app as app_module

    poster = _RecordingPost(upload_status=400)
    _install_graph_stub(monkeypatch, app_module, poster)

    media = _write_ogg()

    try:
        with pytest.raises(app_module.WhatsAppMediaUploadError) as error:
            app_module.upload_whatsapp_media(media, "audio/ogg")

        assert "400" in str(error.value)
    finally:
        os.remove(media)


def test_media_upload_without_a_media_id_is_a_failure(voice_app,
                                                     monkeypatch):
    """A 200 with no ID is not an upload."""
    import app as app_module

    poster = _RecordingPost(upload_body={})
    _install_graph_stub(monkeypatch, app_module, poster)

    media = _write_ogg()

    try:
        with pytest.raises(
            app_module.WhatsAppMediaUploadError,
            match="no media ID",
        ):
            app_module.upload_whatsapp_media(media, "audio/ogg")
    finally:
        os.remove(media)


def test_media_upload_never_sends_a_local_path(voice_app, monkeypatch):
    """
    The filesystem path is local to this host. Meta receives bytes
    and a media ID; it must never receive /tmp/....
    """
    import app as app_module

    poster = _RecordingPost()
    _install_graph_stub(monkeypatch, app_module, poster)

    media = _write_ogg()

    try:
        app_module.upload_whatsapp_media(media, "audio/ogg")

        upload = poster.upload

        # The path appears only as a basename on the multipart part.
        assert os.path.dirname(media) not in repr(upload["data"])
        assert os.path.dirname(media) not in repr(upload["json"] or "")
        assert upload["data"] == {
            "messaging_product": "whatsapp",
            "type": "audio/ogg",
        }
    finally:
        os.remove(media)


# ============================================================
# 4. THE AUDIO SEND PAYLOAD
# ============================================================

def test_audio_send_payload_marks_it_as_a_voice_note(voice_app,
                                                     monkeypatch):
    """
    type=audio, audio.id=<media id>, audio.voice=true.

    The `voice` flag is the entire difference between a voice note
    and an audio file the customer has to open.
    """
    import app as app_module

    poster = _RecordingPost()
    _install_graph_stub(monkeypatch, app_module, poster)

    assert app_module.send_whatsapp_voice_note(
        "+15550001", "media-voice-777"
    ) is True

    send = poster.send

    assert send["url"].endswith("/messages")
    assert send["json"] == {
        "messaging_product": "whatsapp",
        "to": "+15550001",
        "type": "audio",
        "audio": {
            "id": "media-voice-777",
            "voice": True,
        },
    }

    # A local path, a URL and a localhost address are all absent.
    body = repr(send["json"])

    assert "/tmp" not in body
    assert "localhost" not in body
    assert "127.0.0.1" not in body
    assert "http" not in body


def test_send_failure_is_explicit(voice_app, monkeypatch):
    """A rejected send raises rather than returning a quiet False."""
    import app as app_module

    poster = _RecordingPost(send_status=500)
    _install_graph_stub(monkeypatch, app_module, poster)

    with pytest.raises(app_module.WhatsAppSendError) as error:
        app_module.send_whatsapp_voice_note("+15550001", "media-1")

    assert "500" in str(error.value)


# ============================================================
# 5. THE FULL OUTBOUND VOICE-NOTE SEND
# ============================================================

def test_send_whatsapp_audio_uploads_an_ogg_and_sends_a_voice_note(
    voice_app, monkeypatch
):
    """
    The whole outbound half, driven end to end:

        WAV -> OGG/Opus -> POST /media -> audio.voice=true
    """
    import app as app_module

    poster = _RecordingPost()
    _install_graph_stub(monkeypatch, app_module, poster)
    _install_fake_ffmpeg(monkeypatch)

    render = _write_wav()

    try:
        delivered = app_module.send_whatsapp_audio(
            "+15550001",
            tts_service.SpeechArtifact(
                render, mime_type="audio/wav", provider="chatterbox"
            ),
        )

        assert delivered is True

        # Order matters: the media is uploaded before it is sent.
        assert len(poster.calls) == 2
        assert poster.calls[0]["url"].endswith("/media")
        assert poster.calls[1]["url"].endswith("/messages")

        # The upload carried the converted OGG, not the WAV.
        upload = poster.upload
        filename, _handle, mime_type = upload["files"]["file"]

        assert filename.endswith(".ogg")
        assert mime_type == "audio/ogg"
        assert upload["data"]["type"] == "audio/ogg"

        # The send referenced the media ID the upload returned.
        assert poster.send["json"]["audio"] == {
            "id": "media-voice-777",
            "voice": True,
        }
    finally:
        os.remove(render)


def test_send_whatsapp_audio_refuses_to_send_a_wav_unchanged(
    voice_app, monkeypatch
):
    """
    A WAV is never what WhatsApp receives.

    This is the regression that matters: the previous outbound audio
    path produced an MP3 and omitted `voice`, so the customer got an
    audio file instead of a voice note.
    """
    import app as app_module

    poster = _RecordingPost()
    _install_graph_stub(monkeypatch, app_module, poster)
    _install_fake_ffmpeg(monkeypatch)

    render = _write_wav()

    try:
        assert app_module.send_whatsapp_audio("+15550001", render) is True

        _filename, handle, mime_type = poster.upload["files"]["file"]

        assert mime_type == "audio/ogg", (
            "a non-voice-note MIME type reached the upload"
        )
        assert not _filename.endswith(".wav")

        # The uploaded bytes were read from the converted file, and
        # that file is not the render.
        assert handle.closed

        assert poster.send["json"]["type"] == "audio"
        assert poster.send["json"]["audio"]["voice"] is True
    finally:
        os.remove(render)


def test_inbound_wamid_reaches_the_outbound_payload(voice_app,
                                                    monkeypatch):
    """
    The voice reply belongs to the conversation that produced it.

    The inbound wamid is sent as the message context, so the voice
    note renders as a reply rather than a separate message.
    """
    import app as app_module

    poster = _RecordingPost()
    _install_graph_stub(monkeypatch, app_module, poster)
    _install_fake_ffmpeg(monkeypatch)

    wamid = "wamid.VOICE-OUTBOUND-1"
    render = _write_wav()

    try:
        assert app_module.send_whatsapp_audio(
            "+15550001",
            render,
            reply_to_message_id=wamid,
        ) is True

        assert poster.send["json"]["context"] == {
            "message_id": wamid,
        }
    finally:
        os.remove(render)


def test_no_wamid_means_no_context_block(voice_app, monkeypatch):
    """
    Without an inbound wamid there is nothing to reply to, and Meta
    rejects a context block with a null message id.
    """
    import app as app_module

    poster = _RecordingPost()
    _install_graph_stub(monkeypatch, app_module, poster)
    _install_fake_ffmpeg(monkeypatch)

    render = _write_wav()

    try:
        app_module.send_whatsapp_audio("+15550001", render)

        assert "context" not in poster.send["json"]
    finally:
        os.remove(render)


def test_missing_ffmpeg_does_not_upload_anything(voice_app, monkeypatch):
    """
    A host without ffmpeg must not upload the WAV "to try".

    Nothing is sent, and the caller learns the delivery failed.
    """
    import app as app_module

    poster = _RecordingPost()
    _install_graph_stub(monkeypatch, app_module, poster)
    _install_missing_ffmpeg(monkeypatch)

    render = _write_wav()

    try:
        delivered = app_module.send_whatsapp_audio("+15550001", render)

        assert delivered is False, (
            "a voice note was reported as delivered without ffmpeg"
        )
        assert poster.calls == [], (
            "an audio file was uploaded with no way to convert it"
        )
    finally:
        os.remove(render)


def test_upload_failure_does_not_report_successful_delivery(
    voice_app, monkeypatch
):
    """
    The upload is the delivery. If it fails, nothing was delivered
    and no send is attempted.
    """
    import app as app_module

    poster = _RecordingPost(upload_status=503)
    _install_graph_stub(monkeypatch, app_module, poster)
    _install_fake_ffmpeg(monkeypatch)

    render = _write_wav()

    try:
        assert app_module.send_whatsapp_audio("+15550001", render) is False

        assert len(poster.calls) == 1, (
            "a message was sent after the upload failed"
        )
        assert poster.calls[0]["url"].endswith("/media")
    finally:
        os.remove(render)


def test_send_failure_does_not_report_successful_delivery(
    voice_app, monkeypatch
):
    """The upload succeeded, the send did not. That is a failure."""
    import app as app_module

    poster = _RecordingPost(send_status=400)
    _install_graph_stub(monkeypatch, app_module, poster)
    _install_fake_ffmpeg(monkeypatch)

    render = _write_wav()

    try:
        assert app_module.send_whatsapp_audio("+15550001", render) is False

        assert len(poster.calls) == 2
        assert poster.calls[1]["url"].endswith("/messages")
    finally:
        os.remove(render)


def test_unconfigured_credentials_do_not_send(voice_app, monkeypatch):
    """
    No token, no send. The failure is logged, not swallowed into a
    success.
    """
    import app as app_module

    poster = _RecordingPost()
    _install_graph_stub(monkeypatch, app_module, poster)
    _install_fake_ffmpeg(monkeypatch)
    monkeypatch.setattr(app_module, "WHATSAPP_TOKEN", "")

    render = _write_wav()

    try:
        assert app_module.send_whatsapp_audio("+15550001", render) is False
        assert poster.calls == []
    finally:
        os.remove(render)


# ============================================================
# 6. CLEANUP
# ============================================================

def test_the_temporary_ogg_is_removed_after_a_successful_send(
    voice_app, monkeypatch
):
    """
    No orphaned audio on the happy path.

    The caller's WAV survives (it is the caller's file); the
    intermediate OGG this function created does not.
    """
    import app as app_module

    poster = _RecordingPost()
    _install_graph_stub(monkeypatch, app_module, poster)
    _install_fake_ffmpeg(monkeypatch)

    render = _write_wav()
    created = []

    original_run = tts_service.subprocess.run

    def recording_run(command, **kwargs):
        if "-encoders" not in command:
            created.append(command[-1])
        return original_run(command, **kwargs)

    monkeypatch.setattr(tts_service.subprocess, "run", recording_run)

    try:
        assert app_module.send_whatsapp_audio("+15550001", render) is True

        assert created, "no OGG was produced"
        assert not os.path.exists(created[0]), (
            "the temporary OGG was left behind after a successful send"
        )

        # The caller's own artifact is left for the caller.
        assert os.path.isfile(render)
    finally:
        os.remove(render)


def test_the_temporary_ogg_is_removed_after_a_failed_send(
    voice_app, monkeypatch
):
    """No orphaned audio on the failure path either."""
    import app as app_module

    poster = _RecordingPost(send_status=500)
    _install_graph_stub(monkeypatch, app_module, poster)
    _install_fake_ffmpeg(monkeypatch)

    render = _write_wav()
    created = []

    original_run = tts_service.subprocess.run

    def recording_run(command, **kwargs):
        if "-encoders" not in command:
            created.append(command[-1])
        return original_run(command, **kwargs)

    monkeypatch.setattr(tts_service.subprocess, "run", recording_run)

    try:
        assert app_module.send_whatsapp_audio("+15550001", render) is False

        assert created, "no OGG was produced"
        assert not os.path.exists(created[0]), (
            "the temporary OGG was left behind after a failed send"
        )
    finally:
        os.remove(render)


def test_the_caller_render_is_cleaned_up_by_the_response_dispatch(
    voice_app, monkeypatch
):
    """
    The turn's temporary render never outlives the turn.

    send_whatsapp_response owns the artifact the TTS service produced
    and removes it whether the voice note was delivered or not.
    """
    import app as app_module

    poster = _RecordingPost()
    _install_graph_stub(monkeypatch, app_module, poster)
    _install_fake_ffmpeg(monkeypatch)

    renders = []

    def fake_synthesize(text, language=None, style=None):
        render = _write_wav()
        renders.append(render)
        return tts_service.SpeechArtifact(
            render, mime_type="audio/wav", provider="chatterbox"
        )

    monkeypatch.setattr(app_module, "synthesize_speech", fake_synthesize)

    assert app_module.send_whatsapp_response(
        "+15550001",
        "Votre commande est confirmee.",
        language="French",
        prefer_audio=True,
        turn_language="French",
    ) is True

    assert renders, "TTS was never called"
    assert not os.path.exists(renders[0]), (
        "the rendered audio outlived the turn"
    )


def test_the_render_is_cleaned_up_when_the_voice_note_fails(
    voice_app, monkeypatch
):
    """
    A failed voice note falls back to text, and the audio is still
    removed. One turn, one delivery, no orphan.
    """
    import app as app_module

    poster = _RecordingPost(upload_status=500)
    _install_graph_stub(monkeypatch, app_module, poster)
    _install_fake_ffmpeg(monkeypatch)

    renders = []
    texts = []

    def fake_synthesize(text, language=None, style=None):
        render = _write_wav()
        renders.append(render)
        return tts_service.SpeechArtifact(
            render, mime_type="audio/wav", provider="chatterbox"
        )

    def fake_text_send(phone, text, *args, **kwargs):
        texts.append((phone, text, kwargs.get("reply_to_message_id")))
        return True

    monkeypatch.setattr(app_module, "synthesize_speech", fake_synthesize)
    monkeypatch.setattr(app_module, "send_whatsapp_message", fake_text_send)

    delivered = app_module.send_whatsapp_response(
        "+15550001",
        "Votre commande est confirmee.",
        language="French",
        prefer_audio=True,
        turn_language="French",
        reply_to_message_id="wamid.VOICE-FAIL",
    )

    assert delivered is True
    assert len(texts) == 1, (
        "the customer received no reply at all after the audio failure"
    )
    assert not os.path.exists(renders[0]), (
        "the rendered audio was left behind after a failed voice note"
    )


# ============================================================
# 7. THE INBOUND VOICE TURN REACHES THIS PATH
# ============================================================

def test_inbound_voice_turn_anchors_the_voice_reply_to_the_wamid(
    voice_app, monkeypatch
):
    """
    The delivery half of the real voice turn, from the worker's own
    dispatch: the inbound wamid travels all the way into the outbound
    voice note.
    """
    import app as app_module

    from database.db import db
    from models.business import Business
    from models.user import User

    # This test used to hardcode `business_id=1` and rely on some
    # earlier module having left a business with that id behind. The
    # outbound path resolves the tenant's WhatsApp identity from the
    # business row and refuses to send when it cannot:
    #
    #   [OUTBOUND] business_id=1 does not resolve to a tenant;
    #   refusing to send rather than answering from the
    #   deployment-global number.
    #
    # So the assertion saw zero Graph calls and failed — but only when
    # no earlier module happened to create a business, which is why it
    # passed in a full run and failed whenever this module ran first or
    # on its own. The dependency was invisible in both directions: a
    # real failure here would have been equally masked by a leftover
    # row.
    #
    # The tenant is created here, so the test states what it needs.
    with voice_app.app_context():

        owner = User(
            username="voice_note_owner",
            email="voice_note_owner@example.test",
        )
        owner.set_password("x")

        db.session.add(owner)
        db.session.flush()

        business = Business(
            name="Voice Note Turn Restaurant",
            business_type="restaurant",
            owner_id=owner.id,
            whatsapp_phone_number_id="1031303756736279",
        )

        db.session.add(business)
        db.session.commit()

        business_id = business.id

        try:

            _assert_voice_turn_anchors_to_wamid(
                app_module, monkeypatch, business_id
            )

        finally:

            db.session.delete(business)
            db.session.delete(owner)
            db.session.commit()

            db.session.remove()


def _assert_voice_turn_anchors_to_wamid(
    app_module, monkeypatch, business_id
):
    poster = _RecordingPost()
    _install_graph_stub(monkeypatch, app_module, poster)
    _install_fake_ffmpeg(monkeypatch)

    wamid = "wamid.VOICE-TURN-1"
    renders = []

    def fake_synthesize(text, language=None, style=None):
        render = _write_wav()
        renders.append(render)
        return tts_service.SpeechArtifact(
            render, mime_type="audio/wav", provider="chatterbox"
        )

    monkeypatch.setattr(app_module, "synthesize_speech", fake_synthesize)

    # Stop at the send: the agent and the database are covered by
    # their own suites. This asserts the handoff from the worker's
    # dispatch into the voice-note sender.
    monkeypatch.setattr(
        app_module,
        "fast_whatsapp_response",
        lambda *a, **k: {
            "message": "2x Margherita confirmed, 25,00 euros.",
        },
    )
    monkeypatch.setattr(
        app_module, "save_fast_whatsapp_conversation",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        app_module.services.whatsapp_lease,
        "acquire_message_lease",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(
        app_module.services.whatsapp_lease,
        "release_message_lease",
        lambda *a, **k: None,
    )

    try:
        app_module.process_whatsapp_message_async(
            business_id,
            "+15550001",
            "I would like two pizzas please",
            "Camille",
            wamid,
            prefer_audio=True,
            turn_language="English",
        )
    except Exception:
        # A missing test row in the lease/Customer lookup is not what
        # this test is about; the outbound assertions below are.
        pass

    assert renders, (
        "the voice turn did not reach the TTS boundary"
    )
    assert len(poster.calls) == 2, (
        f"expected an upload and a send, got {len(poster.calls)} calls"
    )
    assert poster.send["json"]["audio"]["voice"] is True
    assert poster.send["json"]["context"] == {
        "message_id": wamid,
    }, (
        "the voice note was not anchored to the inbound wamid"
    )


def test_a_text_turn_is_never_turned_into_a_voice_note(voice_app,
                                                       monkeypatch):
    """
    The voice path is additive. A customer who types gets text, and
    TTS is never reached.
    """
    import app as app_module

    def forbidden(*args, **kwargs):
        raise AssertionError(
            "a text turn must not render audio"
        )

    monkeypatch.setattr(app_module, "synthesize_speech", forbidden)

    sent = []
    monkeypatch.setattr(
        app_module, "send_whatsapp_message",
        lambda phone, text, *a, **k: sent.append(text) or True,
    )

    assert app_module.send_whatsapp_response(
        "+15550001",
        "Voici le menu du jour.",
        language="French",
        prefer_audio=False,
    ) is True

    assert sent == ["Voici le menu du jour."]


def test_a_long_voice_turn_is_answered_with_complete_text(
    voice_app, monkeypatch
):
    """
    The defect this rule exists to prevent.

    A customer spoke, so the turn was a voice turn, and the agent
    answered with a full restaurant menu: hundreds of characters. Under
    the old behaviour that menu was rendered as one voice note, so the
    customer heard a long wall of spoken items instead of reading a
    menu. The reply must instead arrive as text, complete, with every
    item still in it and no TTS ever reached.
    """
    import app as app_module

    def forbidden(*args, **kwargs):
        raise AssertionError(
            "a reply over the threshold must not be rendered as audio"
        )

    monkeypatch.setattr(app_module, "synthesize_speech", forbidden)

    menu = (
        "Notre menu du jour : Pizza Margherita 5,00 EUR, "
        "Pizza Regina 7,50 EUR, Pizza Quattro Formaggi 8,00 EUR, "
        "Tiramisu maison 4,00 EUR, Bruschetta tomate 3,50 EUR, "
        "Salade César 6,00 EUR."
    )
    assert len(menu) > 150, "the fixture must exceed the threshold"

    sent = []
    monkeypatch.setattr(
        app_module, "send_whatsapp_message",
        lambda phone, text, *a, **k: sent.append(
            (text, k.get("reply_to_message_id"))
        ) or True,
    )

    assert app_module.send_whatsapp_response(
        "+15550001",
        menu,
        language="French",
        prefer_audio=True,
        turn_language="French",
        reply_to_message_id="wamid.LONG-MENU",
    ) is True

    assert len(sent) == 1, "the customer received no menu at all"

    delivered_text, anchored_to = sent[0]

    assert delivered_text == menu, (
        "the menu the customer received differs from the menu the agent "
        "generated: an item was lost on the way out"
    )

    assert anchored_to == "wamid.LONG-MENU", (
        "a voice turn answered as text left the conversation it answered"
    )


def test_the_voice_note_is_still_used_at_exactly_the_threshold(
    voice_app, monkeypatch
):
    """
    The boundary is inclusive, and the dispatch honours it.

    At exactly 150 characters the reply is still a voice note; at 151 it
    is text. If this comparison ever moves, a customer asking for a
    short menu gets a silent text file, or a long menu gets spoken.
    """
    import app as app_module

    poster = _RecordingPost()
    _install_graph_stub(monkeypatch, app_module, poster)
    _install_fake_ffmpeg(monkeypatch)

    rendered = []
    sent = []

    def fake_synthesize(text, language=None, style=None):
        rendered.append(text)
        return tts_service.SpeechArtifact(
            _write_wav(),
            mime_type="audio/wav",
            provider="chatterbox",
        )

    monkeypatch.setattr(app_module, "synthesize_speech", fake_synthesize)
    monkeypatch.setattr(
        app_module, "send_whatsapp_message",
        lambda phone, text, *a, **k: sent.append(text) or True,
    )

    at_threshold = "a" * 150

    assert app_module.send_whatsapp_response(
        "+15550001",
        at_threshold,
        language="French",
        prefer_audio=True,
        turn_language="French",
    ) is True

    assert len(rendered) == 1, (
        "150 characters must still be sent as a voice note"
    )
    assert sent == [], "150 characters must not also be sent as text"

    past_threshold = "a" * 151

    assert app_module.send_whatsapp_response(
        "+15550001",
        past_threshold,
        language="French",
        prefer_audio=True,
        turn_language="French",
    ) is True

    assert len(rendered) == 1, (
        "151 characters must not be rendered as audio"
    )
    assert sent == [past_threshold]


def test_every_reply_path_logs_why_it_chose_its_modality(
    voice_app, monkeypatch, caplog
):
    """
    A modality change is invisible to the customer, so the log is the
    only place the decision can be audited afterwards. Each branch has to
    state the length and the reason, or a wrong choice can only be found
    by listening to every message.
    """
    import app as app_module

    poster = _RecordingPost()
    _install_graph_stub(monkeypatch, app_module, poster)
    _install_fake_ffmpeg(monkeypatch)

    monkeypatch.setattr(
        app_module, "synthesize_speech",
        lambda text, language=None, style=None: (
            tts_service.SpeechArtifact(
                _write_wav(),
                mime_type="audio/wav",
                provider="chatterbox",
            )
        ),
    )

    sent = []
    monkeypatch.setattr(
        app_module, "send_whatsapp_message",
        lambda phone, text, *a, **k: sent.append(text) or True,
    )

    with caplog.at_level("WARNING", logger=app_module.app.logger.name):
        app_module.send_whatsapp_response(
            "+15550001", "Bonjour", language="French",
            prefer_audio=True, turn_language="French",
        )
        app_module.send_whatsapp_response(
            "+15550001", "b" * 400, language="French",
            prefer_audio=True, turn_language="French",
        )
        app_module.send_whatsapp_response(
            "+15550001", "Bonjour", language="French",
            prefer_audio=False,
        )

    lines = "\n".join(caplog.messages)

    assert "[VOICE MODALITY]" in lines
    assert "response_chars=7" in lines and "selected=audio" in lines
    assert "response_chars=400" in lines and "selected=text" in lines
    assert "reason=within_voice_threshold" in lines
    assert "reason=over_150_chars" in lines
    assert "reason=inbound_text" in lines


def test_a_tts_failure_names_the_stage_that_failed(
    voice_app, monkeypatch, caplog
):
    """
    "TTS failed" and "Meta rejected the audio" are different problems
    with different fixes, so they must not share one message. The log
    says which stage broke, and the customer still gets an answer.
    """
    import app as app_module

    poster = _RecordingPost(upload_status=500)
    _install_graph_stub(monkeypatch, app_module, poster)
    _install_fake_ffmpeg(monkeypatch)

    sent = []

    def exploding_tts(text, language=None, style=None):
        raise RuntimeError("chatterbox model unavailable")

    monkeypatch.setattr(app_module, "synthesize_speech", exploding_tts)
    monkeypatch.setattr(
        app_module, "send_whatsapp_message",
        lambda phone, text, *a, **k: sent.append(text) or True,
    )

    with caplog.at_level("WARNING", logger=app_module.app.logger.name):
        app_module.send_whatsapp_response(
            "+15550001", "Votre commande est confirmee.",
            language="French", prefer_audio=True,
            turn_language="French",
            reply_to_message_id="wamid.TTS-FAIL",
        )

    assert sent == ["Votre commande est confirmee."], (
        "a synthesis failure must still leave the customer an answer"
    )

    assert "stage=synthesis" in caplog.text, (
        "a local renderer failure must not be reported as a Meta failure"
    )


# ============================================================
# 8. ONE CLIENT
# ============================================================

def test_the_outbound_voice_path_uses_the_configured_credentials(
    voice_app, monkeypatch
):
    """
    No second WhatsApp client: no hardcoded token, no second Graph
    version, and every outbound URL is built from configuration.
    """
    import app as app_module
    import inspect

    source = inspect.getsource(app_module)

    # A long-lived Meta token is never embedded in the application.
    assert "EAAL" not in source

    # The outbound voice path builds no URL of its own and reads no
    # credential of its own: it uses the shared client.
    for function in (
        app_module.upload_whatsapp_media,
        app_module.send_whatsapp_voice_note,
    ):
        body = inspect.getsource(function)

        assert "graph.facebook.com" not in body, (
            f"{function.__name__} built its own URL instead of using "
            "the shared client"
        )
        assert "whatsapp_bearer_headers" in body, (
            f"{function.__name__} did not use the shared auth helper"
        )
        assert "whatsapp_graph_base_url" in body, (
            f"{function.__name__} did not use the shared base URL"
        )

    voice_send = inspect.getsource(app_module.send_whatsapp_audio)

    assert "graph.facebook.com" not in voice_send
    assert "whatsapp_graph_base_url" not in voice_send
    assert "upload_whatsapp_media" in voice_send
    assert "send_whatsapp_voice_note" in voice_send

    # One Graph API version, defined once, and now reached only
    # through the one function that assembles a Graph URL.
    assert source.count('"v23.0"') == 1, (
        "a Graph API version literal was reintroduced alongside the "
        "shared constant"
    )
    assert source.count("WHATSAPP_GRAPH_API_VERSION") == 2, (
        "the Graph API version must be defined once and read once, by "
        "whatsapp_graph_api_url(); any other use is a second client "
        "waiting to drift"
    )

    # The inbound media lookups use that same helper, so a change of
    # host or version cannot leave downloads pointing somewhere else.
    for function in (
        app_module.download_whatsapp_audio,
        app_module.download_whatsapp_image,
    ):
        body = inspect.getsource(function)

        assert "graph.facebook.com" not in body, (
            f"{function.__name__} built its own URL instead of using "
            "the shared client"
        )
        assert "whatsapp_graph_api_url" in body, (
            f"{function.__name__} did not use the shared URL helper"
        )
        assert "whatsapp_bearer_headers" in body, (
            f"{function.__name__} did not use the shared auth helper"
        )
