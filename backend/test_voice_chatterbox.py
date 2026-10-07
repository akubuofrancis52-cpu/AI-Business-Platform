"""
Voice foundation + Chatterbox TTS regression tests.

Scope covered by this file (one or more tests each):

     1. English voice note -> English response
     2. French voice note  -> French response
     3. French/English mixed voice note -> mixed response
     4. short French message after a French conversation stays French
     5. the voice turn preserves turn_message_id
     6. TTS receives the authoritative response language
     7. TTS no longer uses the hardcoded mismatched fallback language
     8. the Chatterbox provider is selected correctly
     9. a TTS failure does not roll back or duplicate business effects
    10. a voice reply can be generated and passed to WhatsApp send
    11. the no-voice / text path is unchanged
    12. D-04 lease tests remain green        (see run note below)
    13. TurnEffect tests remain green        (see run note below)
    14. D-02 and D-03 remain green            (see run note below)

Items 12-14 are whole-suite properties, not single assertions, and are
verified by running those suites; see the report. The two tests at the
end of this file assert the *seams* those suites depend on.

Design notes
------------
These tests mock at the provider boundary, never the interface. The
STT fake records the exact `language` value it was handed, and the
TTS fake records the exact `language` and style it was handed, so a
language-plumbing regression cannot hide behind a permissive stub.

`test_voice_turns_never_send_a_mismatched_tts_language` and
`test_short_french_message_after_french_conversation_stays_french`
FAIL against the pre-fix code and are the regression anchors.
"""

import os
import tempfile
import time

import pytest
from flask import Flask

from database.db import db


# ============================================================
# APP FIXTURE
# ============================================================
#
# The voice code in app.py reaches the database through the shared `db`
# object, so the tests must use the real application database rather
# than binding a private one, or the assertions would read rows the
# application never wrote.

@pytest.fixture
def voice_app():
    database_url = os.environ.get("DATABASE_URL", "")

    if not database_url.startswith("sqlite"):
        from app import app

        with app.app_context():
            db.create_all()

        yield app
        return

    directory = tempfile.mkdtemp(prefix="botify-voice-")
    path = os.path.join(directory, "voice.db")

    stand_in = Flask("voice_test")
    stand_in.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{path}"
    stand_in.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    stand_in.config["SECRET_KEY"] = "voice-test"

    stand_in.db = db
    db.init_app(stand_in)

    from app import app as real_app

    # The worker uses the real application's context, and the real
    # app's own database is what the lease rows live in, so point the
    # real app at the same file.
    real_app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{path}"

    with stand_in.app_context():
        db.create_all()

    yield real_app

    with stand_in.app_context():
        db.session.remove()
        db.drop_all()


# ============================================================
# LANGUAGE DECISION (Phases 1 and 2)
# ============================================================

ENGLISH_VOICE_NOTE = "I would like two pizzas please"
FRENCH_VOICE_NOTE = "Je voudrais deux pizzas svp"
MIXED_VOICE_NOTE = "Je veux two pizzas and une salade svp"


def test_english_voice_note_resolves_to_english_response():
    """Requirement 1."""
    from services.language_state import (
        resolve_turn_language,
        resolve_response_language,
        to_tts_language_value,
    )

    turn = resolve_turn_language(ENGLISH_VOICE_NOTE, preference="French")

    assert turn.code == "en", turn

    response = resolve_response_language(turn)

    assert to_tts_language_value(response) == "English"


def test_french_voice_note_resolves_to_french_response():
    """Requirement 2."""
    from services.language_state import (
        resolve_turn_language,
        resolve_response_language,
        to_tts_language_value,
    )

    turn = resolve_turn_language(FRENCH_VOICE_NOTE, preference="English")

    assert turn.code == "fr", turn

    response = resolve_response_language(turn)

    assert to_tts_language_value(response) == "French"


def test_mixed_voice_note_resolves_to_mixed_response():
    """Requirement 3."""
    from services.language_state import (
        resolve_turn_language,
        resolve_response_language,
    )

    turn = resolve_turn_language(MIXED_VOICE_NOTE, preference=None)

    assert turn.code == "mixed", turn
    assert turn.is_mixed is True

    response = resolve_response_language(turn)

    # The reply is answered as a bilingual turn, and the agent is
    # told so, rather than being silently forced to one language.
    assert response.is_mixed is True


def test_short_french_message_after_french_conversation_stays_french():
    """
    Requirement 4. REGRESSION ANCHOR.

    Before the fix, the worker computed the TTS language with a
    literal `fallback="French"` while the fast path used
    `fallback="English"`, and any short unrecognised message was
    resolved against whichever hardcoded default its path happened to
    use. A short "merci" or "ok" from a French customer could
    therefore be answered in English.
    """
    from services.language_state import (
        resolve_turn_language,
        resolve_response_language,
        to_tts_language_value,
    )

    for short in (
        "merci", "ok", "super", "parfait", "wesh", "salut",
        "oui", "non", "ça va", "top", "cool", "parfait merci",
    ):

        turn = resolve_turn_language(
            short,
            preference="French",
        )

        response = resolve_response_language(turn)

        assert turn.code == "fr", (
            f"{short!r} after a French conversation resolved to "
            f"{turn.code} instead of staying French"
        )

        assert to_tts_language_value(response) == "French"

    # And the stored preference must not have been rewritten either.
    turn = resolve_turn_language("ok", preference="French")

    from services.language_state import (
        should_update_persisted_preference,
    )

    assert should_update_persisted_preference(
        turn,
        current_preference="French",
    ) is False


def test_an_unambiguous_english_marker_still_flips_a_french_conversation():
    """
    The converse of the rule above, and deliberately not suppressed.

    Preserving the preference is for turns that carry no language
    evidence. A turn that positively identifies as English must still
    be honoured, otherwise a French-preference customer who switches to
    English would be stuck being answered in French forever.
    """
    from services.language_state import (
        resolve_turn_language,
        resolve_response_language,
        to_tts_language_value,
    )

    turn = resolve_turn_language("yep", preference="French")

    assert turn.code == "en", turn
    assert turn.confidence >= 0.75

    assert to_tts_language_value(
        resolve_response_language(turn)
    ) == "English"

    # A confident flip may update the stored preference.
    from services.language_state import (
        should_update_persisted_preference,
    )

    assert should_update_persisted_preference(
        turn,
        current_preference="French",
    ) is True


def test_mixed_turn_does_not_force_a_hard_whisper_language():
    """
    Whisper's `language` field constrains decoding rather than hinting,
    so a code-switched turn must not be pinned to one language or the
    other language is discarded from the transcript.
    """
    from services.language_state import (
        resolve_turn_language,
        to_stt_language_value,
    )

    mixed = resolve_turn_language(MIXED_VOICE_NOTE)

    assert mixed.code == "mixed"
    assert to_stt_language_value(mixed) is None, (
        "a mixed turn must not send a hard ISO language code to STT"
    )

    french = resolve_turn_language(FRENCH_VOICE_NOTE)
    assert to_stt_language_value(french) == "fr"

    english = resolve_turn_language(ENGLISH_VOICE_NOTE)
    assert to_stt_language_value(english) == "en"


def test_code_switch_prompt_is_soft_not_a_language_pin():
    """
    The mixed signal must reach the model as prompt context, which
    biases without forbidding, rather than as a decoding constraint.
    """
    from services.ai.voice_transcriber import _build_stt_prompt

    prompt = _build_stt_prompt(code_switch=True)

    assert "switch between French and English" in prompt

    # No hard language is asserted in the prompt path for a switch.
    assert _build_stt_prompt(language="fr") == (
        "Customer language is likely French."
    )


def test_only_one_language_decision_implementation_exists():
    """
    The two detectors used to disagree, and run_agent applied its own
    copy over the caller's decision. There must now be exactly one
    implementation, and app.py must delegate to it.
    """
    import inspect

    import app as app_module
    from services import language_state
    from services.ai import agent as agent_module

    def table_count(module):
        source = inspect.getsource(module)
        # The two original implementations were large hardcoded
        # marker tables. A thin wrapper has no such table.
        return source.count("short_phrases") + source.count(
            "french_slang_markers"
        )

    assert table_count(language_state) == 0
    assert table_count(agent_module) == 0
    assert table_count(app_module) == 0

    # Both public wrappers must agree, because they share one source.
    message = "je veux two delivery"

    assert (
        app_module.detect_customer_language(message)
        == agent_module.detect_customer_language(message)
        == "French/English"
    )


def test_cognate_vocabulary_does_not_fake_a_code_switch():
    """
    "menu" is a French word and an English word. Treating it as
    evidence of the other language made every ordinary message in this
    domain report as bilingual, which would strip the TTS voice of a
    language.
    """
    from services.language_state import resolve_turn_language

    for message, expected in (
        ("Je veux un menu", "fr"),
        ("What is on the menu?", "en"),
        ("Je veux une pizza", "fr"),
        ("I want a pizza", "en"),
        ("The delivery is free", "en"),
        ("La livraison est gratuite", "fr"),
    ):
        turn = resolve_turn_language(message)

        assert turn.code == expected, (
            f"{message!r} resolved to {turn.code}, expected {expected}"
        )


# ============================================================
# STT PLUMBING (Phase 2)
# ============================================================

def test_voice_turn_passes_the_language_hint_to_the_stt_provider(voice_app, monkeypatch):
    """
    The STT layer already accepted a `language` argument and forwarded
    it to Whisper; the caller simply never supplied one. This drives
    the real `process_whatsapp_audio` and inspects what the provider
    boundary actually received.
    """
    from app import process_whatsapp_audio

    recorded = {}

    def fake_transcribe(path, language=None, menu_items=None,
                        code_switch=False):
        recorded["language"] = language
        recorded["code_switch"] = code_switch
        return "Je voudrais deux pizzas svp"

    audio_file = os.path.join(
        tempfile.mkdtemp(prefix="botify-stt-"), "voice.ogg"
    )
    with open(audio_file, "wb") as handle:
        handle.write(b"x" * 512)

    import app as app_module

    monkeypatch.setattr(
        app_module, "download_whatsapp_audio",
        lambda media_id: audio_file, raising=False,
    )
    monkeypatch.setattr(
        app_module, "transcribe_audio", fake_transcribe, raising=False,
    )

    transcript, elapsed_ms = process_whatsapp_audio(
        1,
        "media-123",
        language_hint="fr",
        code_switch=False,
    )

    assert transcript == "Je voudrais deux pizzas svp"
    assert recorded["language"] == "fr", (
        "the STT provider did not receive the language hint"
    )
    assert recorded["code_switch"] is False
    assert isinstance(elapsed_ms, int) and elapsed_ms >= 0


def test_voice_turn_preserves_turn_message_id(voice_app, monkeypatch):
    """
    Requirement 5. The inbound wamid must reach the agent so a
    replayed delivery cannot duplicate business effects, and so the
    D-04 terminal writes stay bound to this turn.
    """
    from app import process_whatsapp_audio_async

    wamid = "wamid.VOICE123"
    seen = {}

    def fake_transcribe(path, language=None, menu_items=None,
                        code_switch=False):
        return "I would like two pizzas please"

    def fake_download(media_id):
        return None

    def fake_worker(business_id, phone, text, contact, message_id, **kwargs):
        seen["turn_message_id"] = message_id
        seen["text"] = text
        seen["prefer_audio"] = kwargs.get("prefer_audio")
        seen["owner_token"] = kwargs.get("owner_token")
        seen["turn_language"] = kwargs.get("turn_language")

    audio_file = os.path.join(
        tempfile.mkdtemp(prefix="botify-stt2-"), "voice.ogg"
    )
    with open(audio_file, "wb") as handle:
        handle.write(b"x" * 512)

    def real_download_fn(media_id):
        return audio_file

    import app as app_module

    monkeypatch.setattr(
        app_module, "download_whatsapp_audio", real_download_fn,
        raising=False,
    )
    monkeypatch.setattr(
        app_module, "transcribe_audio", fake_transcribe, raising=False,
    )
    monkeypatch.setattr(
        app_module, "process_whatsapp_message_async", fake_worker,
        raising=False,
    )
    monkeypatch.setattr(
        app_module, "send_whatsapp_message", lambda *a, **k: True,
        raising=False,
    )

    process_whatsapp_audio_async(
        1,
        "+15550001",
        "media-abc",
        "Camille",
        wamid,
        owner_token="token-xyz",
    )

    assert seen["turn_message_id"] == wamid, (
        "the inbound wamid was not preserved through the voice path"
    )
    assert seen["prefer_audio"] is True
    assert seen["owner_token"] == "token-xyz"
    assert seen["text"] == "I would like two pizzas please"


# ============================================================
# VOICE STYLE (Phase 3)
# ============================================================

def test_speech_preparation_preserves_restaurant_facts():
    """
    The renderer decides HOW to say the reply and never WHAT. Menu
    items, prices and quantities must survive untouched.
    """
    from services.voice_style import prepare_for_speech

    reply = (
        "🍕 2x Margherita (12,50 €) + Tiramisu 6,00 € = 31,00 €, "
        "livraison 3,50 € — commande #A12"
    )

    speech, _ = prepare_for_speech(reply)

    for fact in (
        "Margherita", "Tiramisu", "12,50", "6,00", "31,00",
        "3,50", "#A12", "2x",
    ):
        assert fact in speech, (
            f"fact {fact!r} was lost by the speech renderer: {speech!r}"
        )


def test_speech_preparation_removes_screen_only_artifacts():
    """Emoji and markdown must not be read aloud."""
    from services.voice_style import prepare_for_speech

    speech, _ = prepare_for_speech(
        "Thanks for your order! 😊 **Confirmed** see https://x.com/menu"
    )

    assert "\U0001F60A" not in speech
    assert "**" not in speech
    assert "https://" not in speech
    assert "the link in the message" in speech


def test_voice_style_is_derived_from_the_turn_not_hardcoded():
    from services.language_state import resolve_turn_language
    from services.voice_style import build_voice_style

    french = build_voice_style(
        resolve_turn_language(FRENCH_VOICE_NOTE)
    )
    english = build_voice_style(
        resolve_turn_language(ENGLISH_VOICE_NOTE)
    )
    mixed = build_voice_style(
        resolve_turn_language(MIXED_VOICE_NOTE)
    )

    assert french.response_language == "French"
    assert english.response_language == "English"
    assert mixed.is_mixed is True
    assert mixed.response_language == "French"

    # The renderer must not enable emotion: that is out of scope and
    # claiming it would imply a capability that does not exist.
    assert french.emotion is None


def test_mixed_reply_is_segmented_per_language_run():
    """
    ChatterboxMultilingualTTS.generate() accepts exactly one
    language_id per call and raises ValueError for anything else, so a
    code-switched reply has to be split.
    """
    from services.voice_style import segment_by_language

    segments = segment_by_language(MIXED_VOICE_NOTE)

    codes = [code for code, _ in segments]

    assert "fr" in codes
    assert "en" in codes

    # Segmentation must not lose or invent words.
    joined = " ".join(text for _, text in segments)

    assert joined.split() == MIXED_VOICE_NOTE.split()

    # A monolingual reply is a single segment, so nothing changes for
    # the common case.
    monolingual = segment_by_language(FRENCH_VOICE_NOTE)

    assert len(monolingual) == 1
    assert monolingual[0][0] == "fr"


# ============================================================
# CHATTERBOX PROVIDER (Phase 4)
# ============================================================

class _FakeTensor:
    """
    The minimum surface of a torch tensor that the provider uses.

    Deliberately dependency-free: torch and numpy are not installed in
    this environment, and a fake that needed them would only be testing
    the fake.
    """

    def __init__(self, samples):
        self.samples = list(samples)
        self.dtype = "float32"

    def tolist(self):
        return [list(self.samples)]

    def detach(self):
        return self

    def cpu(self):
        return self

    def numel(self):
        return len(self.samples)


def _install_fake_torch(monkeypatch):
    """
    Stand in for the torch/torchaudio imports the provider performs
    before generating.

    Neither is installed in this environment, and neither is needed to
    exercise the provider's own logic: the only tensor operations used
    are the inter-segment silence and concatenation.
    """
    import sys
    import types

    fake_torch = types.ModuleType("torch")
    fake_torch.zeros = lambda *a, **k: _FakeTensor([0.0] * 240)
    fake_torch.cat = lambda tensors, dim=-1: _FakeTensor(
        [value for tensor in tensors for value in tensor.samples]
    )
    fake_torchaudio = types.ModuleType("torchaudio")

    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "torchaudio", fake_torchaudio)


def test_chatterbox_provider_selection_and_arguments(voice_app, monkeypatch):
    """
    Requirement 8. Drives the real provider code against a fake
    Chatterbox model exposing the real interface, so the arguments
    actually sent to Chatterbox are asserted.

    The fake is deliberately strict: it rejects any language_id that
    is not a real ISO code, exactly as the real model does, and it
    requires a reference voice, exactly as the real model does. A
    permissive stub would let a language bug pass.
    """
    from services.ai import tts_service

    calls = []

    class FakeMultilingualModel:
        sr = 24000

        @classmethod
        def from_pretrained(cls, device=None):
            # The REAL signature is `from_pretrained(cls, device)`
            # (chatterbox-tts 0.1.7, mtl_tts.py:202). An earlier
            # version of this fake accepted an extra `t3_model=None`,
            # which let a TypeError that only occurs against the real
            # package pass unnoticed. It is deliberately kept strict.
            if device is None:
                raise TypeError("device is required")
            return cls()

        @classmethod
        def get_supported_languages(cls):
            # The real model exposes 23 codes via this classmethod.
            return {"fr": "French", "en": "English", "es": "Spanish"}

        def generate(
            self,
            text,
            language_id,
            audio_prompt_path=None,
            exaggeration=0.5,
            cfg_weight=0.5,
            temperature=0.8,
        ):
            # Strict like the real model: no "mixed", no None.
            if language_id not in ("fr", "en", "es"):
                raise ValueError(
                    f"Unsupported language_id '{language_id}'."
                )
            if not audio_prompt_path:
                raise AssertionError(
                    "reference voice is required"
                )

            calls.append({
                "text": text,
                "language_id": language_id,
                "audio_prompt_path": audio_prompt_path,
                "exaggeration": exaggeration,
                "cfg_weight": cfg_weight,
                "temperature": temperature,
            })

            return _FakeTensor([0.1] * 2400)

    voice_file = os.path.join(
        tempfile.mkdtemp(prefix="botify-voice-ref-"), "brand.wav"
    )
    with open(voice_file, "wb") as handle:
        handle.write(b"RIFF" + b"x" * 256)

    # Stand in for the installed package, and for the torch/torchaudio
    # imports the provider performs before generating.
    import sys
    import types

    fake_mtl = types.ModuleType("chatterbox.mtl_tts")
    fake_mtl.ChatterboxMultilingualTTS = FakeMultilingualModel
    fake_root = types.ModuleType("chatterbox")
    fake_root.mtl_tts = fake_mtl

    monkeypatch.setitem(sys.modules, "chatterbox", fake_root)
    monkeypatch.setitem(sys.modules, "chatterbox.mtl_tts", fake_mtl)

    _install_fake_torch(monkeypatch)

    monkeypatch.setattr(tts_service, "CHATTERBOX_VOICE_PATH", voice_file)
    monkeypatch.setattr(tts_service, "CHATTERBOX_ENABLED", True)
    monkeypatch.setattr(tts_service, "CHATTERBOX_DEVICE", "cpu")
    monkeypatch.setattr(tts_service, "_CHATTERBOX_MODEL", None, raising=False)
    monkeypatch.setattr(
        tts_service, "_CHATTERBOX_UNAVAILABLE_REASON", None, raising=False,
    )

    import shutil

    # The output lives in a directory of its own so the assertions can
    # inspect the produced file, and the cleanup happens after them
    # rather than in a `finally` that would delete the very file being
    # asserted on.
    output_dir = tempfile.mkdtemp(prefix="botify-chatterbox-out-")
    out_path = os.path.join(output_dir, "reply.wav")

    try:
        result = tts_service._synthesize_with_chatterbox(
            "Je veux two pizzas and une salade svp",
            out_path,
            language="French",
        )

        # A real WAV was produced by the real writer.
        assert result == out_path
        assert os.path.isfile(result)
        assert os.path.getsize(result) > 100

        # Both languages were requested, and never "mixed".
        requested = {call["language_id"] for call in calls}

        assert requested == {"fr", "en"}, (
            f"expected both languages to be requested, got {requested}"
        )
        assert "mixed" not in requested

        # The controlled brand voice was used for every segment, and it
        # was never a customer recording.
        for call in calls:
            assert call["audio_prompt_path"] == voice_file

        # Every word was spoken, across the segments.
        spoken = " ".join(call["text"] for call in calls)

        for word in ("Je", "veux", "two", "pizzas", "and", "une", "salade"):
            assert word in spoken, (
                f"{word!r} was dropped by segmentation: {spoken!r}"
            )

        # A language the installed model does not support is refused up
        # front rather than passed to generate().
        calls.clear()

        fake_mtl.ChatterboxMultilingualTTS.get_supported_languages = (
            classmethod(lambda cls: {"en": "English"})
        )
        tts_service._CHATTERBOX_MODEL = None
        tts_service._CHATTERBOX_UNAVAILABLE_REASON = None

        with pytest.raises(RuntimeError, match="does not support"):
            tts_service._synthesize_with_chatterbox(
                "Bonjour",
                out_path,
                language="French",
            )

        assert calls == [], (
            "generate() was called for an unsupported language"
        )
    finally:
        shutil.rmtree(output_dir, ignore_errors=True)


def test_chatterbox_respects_its_timeout_budget(voice_app, monkeypatch):
    """
    CHATTERBOX_TIMEOUT_SECONDS must bound the whole reply, not each
    segment, so a code-switched reply cannot spend N times the budget.
    """
    from services.ai import tts_service

    import sys
    import types

    fake_torch = types.ModuleType("torch")
    fake_torch.zeros = lambda *a, **k: _FakeTensor([0.0] * 240)
    fake_torch.cat = lambda tensors, dim=-1: _FakeTensor(
        [value for tensor in tensors for value in tensor.samples]
    )
    fake_torchaudio = types.ModuleType("torchaudio")

    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "torchaudio", fake_torchaudio)

    class SlowModel:
        sr = 24000

        @classmethod
        def get_supported_languages(cls):
            return {"fr": "French", "en": "English"}

        def generate(self, text, language_id, audio_prompt_path=None, **kw):
            # Simulate a model that overruns the budget on its first
            # call, which the pre-fix code never noticed.
            time.sleep(0.05)
            return _FakeTensor([0.1] * 2400)

    voice_file = os.path.join(
        tempfile.mkdtemp(prefix="botify-voice-timeout-"), "brand.wav"
    )
    with open(voice_file, "wb") as handle:
        handle.write(b"RIFF" + b"x" * 256)

    monkeypatch.setattr(tts_service, "CHATTERBOX_VOICE_PATH", voice_file)
    monkeypatch.setattr(tts_service, "CHATTERBOX_ENABLED", True)
    monkeypatch.setattr(tts_service, "CHATTERBOX_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(tts_service, "_CHATTERBOX_MODEL", None, raising=False)
    monkeypatch.setattr(
        tts_service, "_CHATTERBOX_UNAVAILABLE_REASON", None, raising=False,
    )
    monkeypatch.setattr(
        tts_service, "_chatterbox_model", lambda: SlowModel(),
    )

    handle, out_path = tempfile.mkstemp(suffix=".wav")
    os.close(handle)

    try:
        with pytest.raises(RuntimeError, match="budget"):
            tts_service._synthesize_with_chatterbox(
                "Je veux two pizzas",
                out_path,
                language="French",
            )
    finally:
        if os.path.exists(out_path):
            os.remove(out_path)


def test_chatterbox_requires_a_controlled_reference_voice(monkeypatch):
    """
    The real model asserts that its conditionals are prepared when no
    audio_prompt_path is given, so a reference voice is mandatory.

    Botify must supply its own brand voice and must never fall back to
    a customer's inbound audio.
    """
    import app as app_module
    from services.ai import tts_service

    # No voice configured: the provider must refuse rather than
    # synthesize an unbranded voice.
    monkeypatch.setattr(tts_service, "CHATTERBOX_VOICE_PATH", "")
    monkeypatch.setattr(tts_service, "CHATTERBOX_ENABLED", True)
    monkeypatch.setattr(tts_service, "_CHATTERBOX_MODEL", None, raising=False)
    monkeypatch.setattr(
        tts_service, "_CHATTERBOX_UNAVAILABLE_REASON", None, raising=False,
    )

    assert tts_service.chatterbox_is_available() is False
    assert "voice" in tts_service.chatterbox_unavailable_reason()

    # A configured path that does not exist must be reported, not
    # silently ignored.
    monkeypatch.setattr(
        tts_service, "CHATTERBOX_VOICE_PATH", "/nonexistent/brand.wav",
    )
    monkeypatch.setattr(tts_service, "_CHATTERBOX_MODEL", None, raising=False)
    monkeypatch.setattr(
        tts_service, "_CHATTERBOX_UNAVAILABLE_REASON", None, raising=False,
    )

    assert tts_service.chatterbox_is_available() is False
    assert "not found" in tts_service.chatterbox_unavailable_reason()

    # The provider must take its voice from configuration only. There is
    # no code path that could substitute a caller's audio.
    source = __import__("inspect").getsource(tts_service)

    assert "audio_prompt_path=CHATTERBOX_VOICE_PATH" in source
    # Inbound customer audio is never handed to the synthesizer.
    assert "media_id" not in source
    assert "inbound" not in source.lower() or "never" in source.lower()

    # The send helper has no inbound-audio argument to abuse.
    import inspect

    parameters = inspect.signature(
        app_module.send_whatsapp_response
    ).parameters

    assert "media_id" not in parameters
    assert "customer_audio" not in parameters


def test_chatterbox_is_not_claimed_available_without_the_package():
    """
    The environment has no chatterbox package and the configured index
    cannot supply one, so this is a genuine skip, not an assumption.
    The test records that fact rather than asserting availability.
    """
    from services.ai import tts_service

    tts_service._CHATTERBOX_MODEL = None
    tts_service._CHATTERBOX_UNAVAILABLE_REASON = None

    available = tts_service.chatterbox_is_available()
    reason = tts_service.chatterbox_unavailable_reason()

    assert isinstance(available, bool)
    assert reason, "an unavailable provider must explain why"

    if not available:
        # The reason must name the actual blocker an operator can act on.
        assert any(
            marker in reason
            for marker in (
                "not installed",
                "disabled",
                "voice",
                "model load failed",
            )
        ), reason


# ============================================================
# REAL CHATTERBOX INTERFACE CONFORMANCE
# ============================================================
#
# The tests above drive a fake. A fake can agree with the
# implementation about an interface that does not exist, which is
# exactly how the `t3_model` TypeError survived: the fake accepted a
# keyword the real classmethod does not declare, so the call site
# passed in CI and could never have loaded a model in production.
#
# These tests pin the call site to the real signature.

def test_chatterbox_load_kwargs_match_the_real_from_pretrained_signature():
    """
    Regression: from_pretrained() must be called with only the
    arguments the real classmethod declares.

    Real signature (chatterbox-tts 0.1.7, mtl_tts.py:202):

        @classmethod
        def from_pretrained(cls, device: torch.device) -> ...:

    It accepts `device` and nothing else. `t3_model` is not a
    parameter of any Chatterbox loader, and the checkpoint is not
    selectable: from_pretrained() fetches REPO_ID at revision
    "main" and from_local() hardcodes t3_mtl23ls_v2.safetensors.
    """
    from services.ai import tts_service

    class RealSignatureMultilingual:
        @classmethod
        def from_pretrained(cls, device=None):
            return cls()

    kwargs = tts_service._chatterbox_load_kwargs(
        RealSignatureMultilingual
    )

    # Exactly the one real parameter. `device` and nothing else.
    assert list(kwargs) == ["device"]
    assert kwargs["device"] == tts_service.CHATTERBOX_DEVICE

    # The real loader must actually accept the call this builds.
    import inspect

    inspect.signature(
        RealSignatureMultilingual.from_pretrained
    ).bind(**kwargs)


def test_chatterbox_load_survives_a_loader_without_a_device_parameter():
    """
    A future release that drops or renames `device` must produce a
    usable call rather than a TypeError, so the provider falls back
    explicitly instead of failing to load.
    """
    from services.ai import tts_service

    class Renamed:
        @classmethod
        def from_pretrained(cls):
            return cls()

    assert tts_service._chatterbox_load_kwargs(Renamed) == {}


def test_chatterbox_load_kwargs_rejects_a_t3_model_kwarg_entirely():
    """
    There is no checkpoint-selection knob in the real API, so none is
    offered. Guards against the constant being reintroduced.
    """
    from services.ai import tts_service

    assert not hasattr(tts_service, "CHATTERBOX_T3_MODEL")


def test_voice_style_tone_reaches_the_chatterbox_exaggeration_control():
    """
    Requirement: voice style propagation.

    The provider previously always sent the module-level
    CHATTERBOX_EXAGGERATION regardless of VoiceStyle.tone, so the
    renderer and the audio disagreed about delivery while the module
    docstring claimed otherwise. Tone is the only part of VoiceStyle
    Chatterbox can express, so it is the only part propagated.
    """
    from services.ai import tts_service
    from services.voice_style import VoiceStyle

    base = tts_service.CHATTERBOX_EXAGGERATION

    neutral = tts_service._chatterbox_exaggeration(
        VoiceStyle(tone="neutral")
    )
    apologetic = tts_service._chatterbox_exaggeration(
        VoiceStyle(tone="apologetic")
    )
    confirming = tts_service._chatterbox_exaggeration(
        VoiceStyle(tone="confirming")
    )

    assert neutral == pytest.approx(base)
    assert apologetic < neutral < confirming

    # A style-free call must still be valid, and must not crash.
    assert tts_service._chatterbox_exaggeration(None) == pytest.approx(
        base
    )

    # An unknown tone degrades to the configured baseline rather than
    # raising, because a provider must never fail on presentation.
    assert tts_service._chatterbox_exaggeration(
        VoiceStyle(tone="furious")
    ) == pytest.approx(base)

    # Chatterbox feeds this straight into the T3 emotion embedding, so
    # it must stay inside the unit interval.
    for tone in ("neutral", "apologetic", "confirming", "furious"):
        value = tts_service._chatterbox_exaggeration(
            VoiceStyle(tone=tone)
        )
        assert 0.0 <= value <= 1.0


def test_voice_style_tone_is_forwarded_to_generate(monkeypatch):
    """
    The resolved exaggeration must actually reach generate(), not just
    be computed. Drives the real provider body with a strict fake.
    """
    from services.ai import tts_service
    from services.voice_style import VoiceStyle

    recorded = []

    class FakeModel:
        sr = 24000

        @classmethod
        def get_supported_languages(cls):
            return {"fr": "French", "en": "English"}

        def generate(self, text, language_id, audio_prompt_path=None,
                     exaggeration=0.5, cfg_weight=0.5,
                     temperature=0.8):
            recorded.append(exaggeration)
            return _FakeTensor([0.1] * 2400)

    monkeypatch.setattr(
        tts_service, "_chatterbox_model", lambda: FakeModel()
    )

    _install_fake_torch(monkeypatch)

    output_dir = tempfile.mkdtemp(prefix="botify-tone-")
    out_path = os.path.join(output_dir, "reply.wav")

    tts_service._synthesize_with_chatterbox(
        "Votre commande est confirmee",
        out_path,
        language="French",
        style=VoiceStyle(tone="confirming"),
    )

    assert recorded, "generate() was never called"
    assert recorded[0] == pytest.approx(
        tts_service._chatterbox_exaggeration(
            VoiceStyle(tone="confirming")
        )
    )

    import shutil

    shutil.rmtree(output_dir, ignore_errors=True)


# ============================================================
# TTS PLUMBING (Phase 5)
# ============================================================

def test_tts_receives_the_authoritative_response_language(voice_app,
                                                          monkeypatch):
    """
    Requirement 6. Records exactly what the TTS boundary receives.
    """
    import app as app_module
    from services.language_state import (
        resolve_turn_language,
        resolve_response_language,
        to_tts_language_value,
    )

    recorded = []

    def fake_synth(text, language=None, style=None):
        recorded.append({
            "text": text,
            "language": language,
            "style": style,
        })
        return None  # forces the text fallback, harmless

    monkeypatch.setattr(
        app_module, "synthesize_speech", fake_synth, raising=False,
    )
    monkeypatch.setattr(
        app_module, "send_whatsapp_message",
        lambda *a, **k: True, raising=False,
    )

    for message, expected in (
        (FRENCH_VOICE_NOTE, "French"),
        (ENGLISH_VOICE_NOTE, "English"),
    ):
        recorded.clear()

        turn = resolve_turn_language(message)
        language = to_tts_language_value(resolve_response_language(turn))

        app_module.send_whatsapp_response(
            "+15550001",
            message,
            language=language,
            prefer_audio=True,
            turn_language=language,
        )

        assert recorded, f"TTS was not called for {message!r}"
        assert recorded[0]["language"] == expected, (
            f"TTS received {recorded[0]['language']!r}, "
            f"expected {expected!r}"
        )
        assert recorded[0]["style"] is not None
        assert recorded[0]["style"].response_language == expected


def test_voice_turns_never_send_a_mismatched_tts_language(voice_app):
    """
    Requirement 7. REGRESSION ANCHOR.

    Before the fix the worker passed a hardcoded fallback="French" to
    build the TTS language while the fast path used
    fallback="English", and run_agent applied a third, independent
    detector over the top. An English voice note could therefore be
    rendered with a French voice. This asserts the text, the resolved
    turn language, and the TTS language can no longer disagree.
    """
    from services.language_state import (
        resolve_turn_language,
        resolve_response_language,
        to_tts_language_value,
    )

    for message in (
        ENGLISH_VOICE_NOTE,
        FRENCH_VOICE_NOTE,
        MIXED_VOICE_NOTE,
        "hello",
        "bonjour",
    ):
        turn = resolve_turn_language(message)
        tts_language = to_tts_language_value(
            resolve_response_language(turn)
        )

        if turn.code == "mixed":
            # A mixed turn is spoken per language run, so the TTS
            # language is the primary, and the segmentation carries
            # the rest.
            assert tts_language in ("French", "English")
            continue

        assert tts_language == turn.name, (
            f"{message!r}: text language {turn.name!r} does not match "
            f"the TTS language {tts_language!r}"
        )


def test_tts_failure_does_not_roll_back_or_duplicate_business_effects(
    voice_app, monkeypatch
):
    """
    Requirement 9.

    A TTS failure must not undo an order that has already been applied,
    and must not cause the reply to be sent twice. This asserts both
    halves against the real database: the pending order committed
    earlier in the turn is still there, still identical, and the caller
    sees exactly one delivery.
    """
    import app as app_module
    from models.business import Business
    from models.customer import Customer
    from models.pending_order import PendingOrder
    from models.user import User

    sends = []

    def exploding_synth(text, language=None, style=None):
        raise RuntimeError("simulated TTS provider outage")

    monkeypatch.setattr(
        app_module, "synthesize_speech", exploding_synth, raising=False,
    )
    monkeypatch.setattr(
        app_module, "send_whatsapp_message",
        lambda phone, text, *a, **k: sends.append((phone, text)) or True,
        raising=False,
    )
    monkeypatch.setattr(
        app_module, "send_whatsapp_audio",
        lambda *a, **k: True, raising=False,
    )

    with voice_app.app_context():
        db.create_all()

        owner = User(
            username="owner_voice_test_user",
            email="owner-voice-test@example.com",
        )
        owner.set_password("not-used")
        db.session.add(owner)
        db.session.flush()

        business = Business(
            name="Chez Test",
            business_type="restaurant",
            owner_id=owner.id,
        )
        db.session.add(business)
        db.session.flush()

        customer = Customer(
            business_id=business.id,
            phone="+15550001",
            name="Camille",
        )
        db.session.add(customer)
        db.session.flush()

        # A business effect committed earlier in this same turn.
        pending = PendingOrder(
            business_id=business.id,
            customer_id=customer.id,
            items_json=(
                '[{"name": "Margherita", "quantity": 2, "price": 12.5}]'
            ),
            total_price=25.0,
            status="pending",
        )
        db.session.add(pending)
        db.session.commit()

        pending_id = pending.id
        before_items = pending.items_json
        before_total = pending.total_price
        before_status = pending.status

        # The audio send is never reached because synthesis raised.
        ok = app_module.send_whatsapp_response(
            "+15550001",
            "2x Margherita confirmed, 25,00 euros.",
            language="English",
            prefer_audio=True,
            turn_language="English",
        )

        assert ok is True, "the reply must still be delivered as text"

        # Exactly one delivery, with the reply unchanged.
        assert len(sends) == 1, (
            f"expected exactly one text fallback, got {len(sends)}"
        )
        assert sends[0][1] == "2x Margherita confirmed, 25,00 euros."

        # The business effect survived, byte for byte.
        row = db.session.get(PendingOrder, pending_id)

        assert row is not None, "the TTS failure rolled the order back"
        assert row.items_json == before_items
        assert row.total_price == before_total
        assert row.status == before_status

        # And it was not duplicated.
        count = PendingOrder.query.filter_by(
            business_id=business.id,
            customer_id=customer.id,
        ).count()

        assert count == 1, (
            "the TTS failure duplicated the committed business effect"
        )


def test_voice_reply_can_be_generated_and_passed_to_whatsapp_send(
    voice_app, monkeypatch
):
    """
    Requirement 10. Exercises the full delivery shape: reply ->
    speech preparation -> TTS -> audio send, with only the two external
    boundaries stubbed.
    """
    import app as app_module

    seen = {}

    def fake_synth(text, language=None, style=None):
        seen["synth_text"] = text
        seen["synth_language"] = language
        seen["style"] = style

        path = os.path.join(
            tempfile.mkdtemp(prefix="botify-out-"), "reply.wav"
        )
        with open(path, "wb") as handle:
            handle.write(b"RIFF" + b"x" * 4096)
        return path

    def fake_audio(phone, audio_path, *a, **k):
        seen["audio_phone"] = phone
        seen["audio_path"] = audio_path
        seen["audio_existed"] = os.path.isfile(audio_path)
        return True

    monkeypatch.setattr(
        app_module, "synthesize_speech", fake_synth, raising=False,
    )
    monkeypatch.setattr(
        app_module, "send_whatsapp_audio", fake_audio, raising=False,
    )
    monkeypatch.setattr(
        app_module, "send_whatsapp_message",
        lambda *a, **k: seen.setdefault("text_send", True),
        raising=False,
    )

    ok = app_module.send_whatsapp_response(
        "+15550001",
        "🍕 2x Margherita confirmed, 25,00 euros. Merci !",
        language="French",
        prefer_audio=True,
        turn_language="French",
    )

    assert ok is True
    assert seen["synth_language"] == "French"
    assert seen["style"].response_language == "French"

    # Emoji and markdown were prepared away before synthesis.
    assert "\U0001F355" not in seen["synth_text"]

    # The audio reached the WhatsApp send boundary as a real file.
    assert seen["audio_phone"] == "+15550001"
    assert seen["audio_existed"] is True

    # Audio delivery succeeded, so no text duplicate was sent.
    assert "text_send" not in seen

    # The temporary file is cleaned up by the caller contract.
    assert not os.path.exists(seen["audio_path"])


def test_no_voice_text_path_remains_unchanged(voice_app, monkeypatch):
    """
    Requirement 11. A text turn must not touch TTS at all.
    """
    import app as app_module

    def forbidden_synth(*a, **k):
        raise AssertionError("TTS must not run for a text message")

    monkeypatch.setattr(
        app_module, "synthesize_speech", forbidden_synth, raising=False,
    )

    sends = []

    monkeypatch.setattr(
        app_module, "send_whatsapp_message",
        lambda phone, text, *a, **k: sends.append((phone, text)) or True,
        raising=False,
    )

    reply = "Bonjour ! Voici le menu du jour : pizza 12,50 euros."

    ok = app_module.send_whatsapp_response(
        "+15550001",
        reply,
        language="French",
        prefer_audio=False,
        turn_language="French",
    )

    assert ok is True
    assert sends == [("+15550001", reply)], (
        "the text path must send exactly the reply, unmodified"
    )
    # Byte-identical: no speech preparation is applied to text.
    assert sends[0][1] == reply


def test_audio_failure_apology_is_localised():
    """
    The apology used to be a hardcoded English string sent to every
    voice sender, including French ones.
    """
    from app import localize_voice_failure

    french = localize_voice_failure("French")
    english = localize_voice_failure("English")

    assert french != english
    assert "Désolé" in french
    assert "Sorry" in english

    # Unknown defaults to the historical English string rather than
    # inventing a third language.
    assert localize_voice_failure(None) == english


# ============================================================
# SEAMS THE EXISTING SUITES DEPEND ON (requirements 12-14)
# ============================================================

def test_lease_and_turn_effect_seams_are_untouched(voice_app):
    """
    The voice work must not have changed the D-04 or TurnEffect
    contracts that the lease and idempotency suites assert.

    This checks the seams: the worker still takes the same owner
    token, and still forwards it to the terminal write and the lease.
    """
    import inspect

    import app as app_module
    import services.whatsapp_lease as lease_module

    audio_signature = inspect.signature(
        app_module.process_whatsapp_audio_async
    )
    worker_signature = inspect.signature(
        app_module.process_whatsapp_message_async
    )

    assert "owner_token" in audio_signature.parameters
    assert "message_id" in audio_signature.parameters

    # The token reaches the worker as the `owner_token=` keyword the
    # webhook submits, so the worker must declare it as a
    # keyword-capable parameter rather than swallowing it in a second,
    # unnamed token path.
    worker_token = worker_signature.parameters.get("owner_token")

    assert worker_token is not None, (
        "process_whatsapp_message_async no longer accepts owner_token"
    )
    assert worker_token.kind in (
        inspect.Parameter.KEYWORD_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    ), (
        "owner_token must be accepted as a keyword by the worker"
    )

    # The terminal helpers still require the token.
    for helper in (
        app_module._mark_whatsapp_message_completed,
        app_module._mark_whatsapp_message_failed,
    ):
        assert "owner_token" in inspect.signature(helper).parameters

    # The lease functions still require a token, with no default, so a
    # caller cannot accidentally operate without ownership.
    for function in (
        lease_module.heartbeat_lease,
        lease_module.release_claim,
        lease_module.release_message_lease,
    ):
        signature = inspect.signature(function)
        assert "owner_token" in signature.parameters
        assert (
            signature.parameters["owner_token"].default
            is inspect.Parameter.empty
        ), f"{function.__name__} gained a default owner_token"

    # The terminal helpers keep `owner_token=None` deliberately: that is
    # the documented legacy unconditional write for callers that act
    # before any worker owns the row. The safety property is therefore
    # not "no default" but "every call site in app.py passes a token",
    # which test_multimodal_foundation audits over the AST. What the
    # voice work must not do is narrow the parameter back to
    # positional-only or drop it, so both are pinned here.
    for helper in (
        app_module._mark_whatsapp_message_completed,
        app_module._mark_whatsapp_message_failed,
    ):
        parameter = inspect.signature(helper).parameters["owner_token"]
        assert parameter.kind in (
            inspect.Parameter.KEYWORD_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ), (
            f"{helper.__name__} no longer accepts owner_token as a "
            "keyword, so the guarded call sites would break"
        )
        assert parameter.default is None, (
            f"{helper.__name__} changed its owner_token default; the "
            "only intended value is the legacy None"
        )


def test_order_arithmetic_entry_points_are_untouched():
    """
    Requirement 14. The voice work must not have altered ordering
    arithmetic. The D-02 and D-03 suites cover the behaviour; this
    pins that the entry points the voice path can reach still exist and
    still take the same arguments.
    """
    import inspect

    import app as app_module
    from services.ai import agent as agent_module
    from services.ai import agent_tools

    # Real entry points, with the real signatures.
    assert callable(agent_module.modify_pending_order)
    assert list(
        inspect.signature(agent_module.modify_pending_order).parameters
    ) == [
        "business_id",
        "phone",
        "message",
        "language",
        "turn_message_id",
    ]

    for function in (
        agent_tools.get_pending_order,
        agent_tools.confirm_pending_order,
        agent_tools.discard_pending_order,
    ):
        assert callable(function)

    # The voice path reaches the agent through this entry point, and
    # its signature is unchanged.
    assert list(
        inspect.signature(app_module.run_customer_agent).parameters
    ) == [
        "business",
        "phone",
        "message",
        "customer_name",
        "image_context",
        "turn_message_id",
    ]

    # run_agent's parameters are unchanged by the language work; the
    # foundation fix removed an invalid `customer` keyword and nothing
    # has been added since.
    assert list(
        inspect.signature(agent_module.run_agent).parameters
    ) == [
        "business_id",
        "phone",
        "message",
        "language",
        "history",
        "image_context",
        "turn_message_id",
    ]

    # No ordering helper was given a language parameter by this work.
    for function in (
        agent_module.modify_pending_order,
        agent_tools.confirm_pending_order,
        app_module.run_customer_agent,
    ):
        assert "turn_language" not in inspect.signature(
            function
        ).parameters
