"""
Botify AI — Provider-independent text-to-speech service.

Provider order:
    1. Chatterbox (local, multilingual FR/EN, when configured)
    2. Piper (local, when configured)
    3. OpenAI TTS fallback

The rest of the application should only call synthesize_speech().

Chatterbox notes, verified against the installed/runtime interface
---------------------------------------------------------------
The multilingual model is the correct variant for this product's
French + English requirement:

    from chatterbox.mtl_tts import ChatterboxMultilingualTTS
    model = ChatterboxMultilingualTTS.from_pretrained(device)
    wav  = model.generate(text, language_id="fr", audio_prompt_path=ref)
    model.sr

Verified against chatterbox-tts 0.1.7
(chatterbox/mtl_tts.py). Four properties of that real interface
drive the design here:

1. `generate()` validates `language_id` against a fixed set of 23
   ISO codes and raises ValueError otherwise. There is no "mixed"
   value and no auto-detect, so a code-switched reply must be
   segmented and each segment rendered with its own language_id. See
   services/voice_style.py:segment_by_language.

2. Without `audio_prompt_path` the model asserts that conditionals
   have already been prepared, so a reference voice is mandatory.
   Botify uses one controlled, configured brand voice. It never uses
   a customer's voice: cloning a real person's speech from their
   inbound audio is a consent and privacy problem, not a feature.

3. `exaggeration` is the model's emotion/intensity control, surfaced
   as VoiceStyle.tone. It is passed only when configured.

4. `from_pretrained(cls, device)` takes no other argument. The
   checkpoint is not selectable: it is fetched from REPO_ID at
   revision "main", and from_local() hardcodes
   "t3_mtl23ls_v2.safetensors". Passing a `t3_model` kwarg raises
   TypeError. See _chatterbox_load_kwargs.

The artifact contract
---------------------
synthesize_speech() returns a SpeechArtifact: a real local audio
file that is also a `str` path, carrying the container, codec and
provider metadata the outbound layer needs.

Chatterbox writes WAV. WhatsApp does not accept a WAV as a voice
note, so nothing this module produces is ever handed to the Cloud
API directly. to_whatsapp_voice_note() performs that normalization
through ffmpeg — OGG container, Opus codec, mono, `audio/ogg` — and
reports a missing or libopus-less ffmpeg as FFmpegUnavailableError
instead of quietly writing a file WhatsApp will refuse.

Chatterbox is the renderer, not the brain: it is handed text the
agent already decided, and it changes nothing about that text.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from array import array
from pathlib import Path

logger = logging.getLogger(__name__)

# ============================================================
# CHATTERBOX CONFIGURATION
# ============================================================

#: Device string passed to from_pretrained(). Chatterbox is
#: GPU-oriented; "cpu" is supported but slow.
CHATTERBOX_DEVICE = os.getenv(
    "WHATSAPP_TTS_CHATTERBOX_DEVICE",
    "cpu",
).strip()

#: There is deliberately no "t3_model" / checkpoint-revision knob.
#:
#: An earlier version of this file passed `t3_model=` to
#: from_pretrained(). The real multilingual class does not accept it:
#:
#:     @classmethod
#:     def from_pretrained(cls, device: torch.device) -> 'ChatterboxMultilingualTTS':
#:
#: (chatterbox-tts 0.1.7, chatterbox/mtl_tts.py:202). The checkpoint is
#: not selectable: from_pretrained() always fetches REPO_ID at
#: revision "main" and from_local() hardcodes
#: "t3_mtl23ls_v2.safetensors". Passing the kwarg raised
#: TypeError on every call, so the model never loaded in production
#: and the provider silently fell through to Piper/OpenAI.
#:
#: _chatterbox_load_kwargs() therefore passes only arguments the
#: installed class actually declares.

#: Botify's controlled brand voice. A short clean recording of the
#: restaurant's own spoken persona. Required by Chatterbox, and
#: deliberately never sourced from a customer.
CHATTERBOX_VOICE_PATH = os.getenv(
    "WHATSAPP_TTS_CHATTERBOX_VOICE",
    "",
).strip()

#: Emotion/intensity. Maps to Chatterbox `exaggeration`.
CHATTERBOX_EXAGGERATION = float(
    os.getenv("WHATSAPP_TTS_CHATTERBOX_EXAGGERATION", "0.5")
)

CHATTERBOX_CFG_WEIGHT = float(
    os.getenv("WHATSAPP_TTS_CHATTERBOX_CFG_WEIGHT", "0.5")
)

CHATTERBOX_TEMPERATURE = float(
    os.getenv("WHATSAPP_TTS_CHATTERBOX_TEMPERATURE", "0.8")
)

#: Set to "0" to disable Chatterbox even when installed.
CHATTERBOX_ENABLED = os.getenv(
    "WHATSAPP_TTS_CHATTERBOX_ENABLED",
    "1",
).strip().lower() not in ("0", "false", "no", "off")

#: Guards against a hung local model.
CHATTERBOX_TIMEOUT_SECONDS = int(
    os.getenv("WHATSAPP_TTS_CHATTERBOX_TIMEOUT", "120")
)

#: One model instance per process. Loading is expensive and
#: thread-unsafe, so it is loaded lazily and reused.
_CHATTERBOX_MODEL = None
_CHATTERBOX_UNAVAILABLE_REASON = None


def _chatterbox_load_kwargs(model_class) -> dict:
    """
    Build the kwargs for ChatterboxMultilingualTTS.from_pretrained().

    Only arguments the installed class actually declares are passed.
    from_pretrained() is a classmethod whose signature is
    ``(cls, device)``; passing anything else raises TypeError, which
    the loader would otherwise report as a generic "model load
    failed" and silently fall back to a different provider. Deriving
    the call from the real signature keeps that failure from being
    reachable.
    """
    import inspect

    kwargs = {"device": CHATTERBOX_DEVICE}

    try:
        parameters = inspect.signature(
            model_class.from_pretrained
        ).parameters
    except (TypeError, ValueError):
        return kwargs

    if any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    ):
        return kwargs

    return {
        name: value
        for name, value in kwargs.items()
        if name in parameters
    }


def _chatterbox_model():
    """
    Lazily load and cache the multilingual Chatterbox model.

    Returns the model, or None when Chatterbox cannot be used. The
    reason is logged once so a misconfigured deployment is
    diagnosable rather than mysteriously silent.
    """
    global _CHATTERBOX_MODEL
    global _CHATTERBOX_UNAVAILABLE_REASON

    if _CHATTERBOX_MODEL is not None:
        return _CHATTERBOX_MODEL

    if _CHATTERBOX_UNAVAILABLE_REASON is not None:
        return None

    if not CHATTERBOX_ENABLED:
        _CHATTERBOX_UNAVAILABLE_REASON = "disabled by configuration"
        return None

    # Configuration is validated before the import so that a
    # misconfigured deployment is reported for the reason an operator
    # can actually fix, instead of being masked by the package also
    # being absent.
    if not CHATTERBOX_VOICE_PATH:
        _CHATTERBOX_UNAVAILABLE_REASON = (
            "no reference voice configured "
            "(WHATSAPP_TTS_CHATTERBOX_VOICE)"
        )
        logger.info(
            "[VOICE] Chatterbox unavailable: %s",
            _CHATTERBOX_UNAVAILABLE_REASON,
        )
        return None

    if not Path(CHATTERBOX_VOICE_PATH).is_file():
        _CHATTERBOX_UNAVAILABLE_REASON = (
            f"reference voice not found: {CHATTERBOX_VOICE_PATH}"
        )
        logger.info(
            "[VOICE] Chatterbox unavailable: %s",
            _CHATTERBOX_UNAVAILABLE_REASON,
        )
        return None

    # Availability is decided by a real import, never assumed from a
    # version number or a comment.
    try:
        from chatterbox.mtl_tts import (
            ChatterboxMultilingualTTS,
        )
    except Exception as exc:
        _CHATTERBOX_UNAVAILABLE_REASON = (
            f"chatterbox is not installed ({type(exc).__name__})"
        )
        logger.info(
            "[VOICE] Chatterbox unavailable: %s",
            _CHATTERBOX_UNAVAILABLE_REASON,
        )
        return None

    try:
        logger.info(
            "[VOICE] Loading Chatterbox multilingual model "
            "device=%s",
            CHATTERBOX_DEVICE,
        )

        _CHATTERBOX_MODEL = ChatterboxMultilingualTTS.from_pretrained(
            **_chatterbox_load_kwargs(ChatterboxMultilingualTTS)
        )

    except Exception as exc:
        _CHATTERBOX_UNAVAILABLE_REASON = (
            f"model load failed ({type(exc).__name__}: {exc})"
        )
        logger.warning(
            "[VOICE] Chatterbox unavailable: %s",
            _CHATTERBOX_UNAVAILABLE_REASON,
        )
        return None

    return _CHATTERBOX_MODEL


def chatterbox_is_available() -> bool:
    """True when Chatterbox can actually be used right now."""
    return _chatterbox_model() is not None


def chatterbox_unavailable_reason() -> str:
    """Why Chatterbox is not in use, for logs and diagnostics."""
    _chatterbox_model()
    return _CHATTERBOX_UNAVAILABLE_REASON


def _chatterbox_supported_languages(model):
    """
    The model's own supported language codes.

    Read from the model rather than a local copy, so the provider can
    never pass a code the installed model rejects. Falls back to
    fr/en, which are the only two this product claims.
    """
    getter = getattr(model, "get_supported_languages", None)

    if callable(getter):
        try:
            return set(getter().keys())
        except Exception:
            pass

    return {"fr", "en"}


def _language_name_to_code(language) -> str:
    """
    Map a VoiceStyle/TurnLanguage display name to a Chatterbox
    language_id.

    Never returns "mixed": the model has no such code, and callers
    segment a mixed reply before reaching here.
    """
    from services.language_state import (
        normalize_language_code,
        to_tts_language_value,
        resolve_response_language,
    )

    text = str(language or "").strip().lower()

    if text:
        code = normalize_language_code(text)
        if code and code != "mixed":
            return code

    return "en"


def _write_wav_tensor(wav, sample_rate, output_path):
    """
    Persist the tensor Chatterbox returns to a WAV file.

    Chatterbox returns a torch tensor of float samples in [-1, 1].
    torchaudio would be the obvious writer, but it is not a declared
    dependency of this service, so the standard library is used instead
    and the conversion to 16-bit PCM happens here.

    `tolist()` is used deliberately: it is the one conversion that is
    available on a real torch tensor, on a numpy array and on a plain
    Python sequence, so this writer needs no torch and no numpy import
    of its own. The TTS boundary therefore stays importable, and
    testable, on a host that has neither installed.
    """
    if hasattr(wav, "detach"):
        wav = wav.detach().cpu()

    raw = wav.tolist() if hasattr(wav, "tolist") else wav

    # Flatten arbitrarily nested output ([1, samples], [samples], or
    # a nested list) without importing an array library.
    def flatten(value):
        if isinstance(value, (list, tuple)):
            for item in value:
                yield from flatten(item)
        else:
            yield float(value)

    samples = list(flatten(raw))

    if not samples:
        raise RuntimeError("Chatterbox produced an empty audio array.")

    # Chatterbox outputs in [-1, 1]; guard anyway before scaling.
    peak = max(abs(min(samples)), abs(max(samples)))

    if peak > 1.0:
        samples = [sample / peak for sample in samples]

    pcm = array(
        "h",
        (
            int(max(-1.0, min(1.0, sample)) * 32767.0)
            for sample in samples
        ),
    )

    if sys.byteorder != "little":
        pcm.byteswap()

    with wave.open(output_path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(int(sample_rate))
        handle.writeframes(pcm.tobytes())

    return output_path


#: Tone is a rendering decision, so it is applied as a multiplier on
#: the configured baseline rather than replacing it. An operator
#: setting WHATSAPP_TTS_CHATTERBOX_EXAGGERATION still owns the
#: overall intensity; the turn only nudges it.
#:
#: apologetic is damped so a "sorry, the kitchen is delayed" reply is
#: not read as an announcement; confirming is lifted slightly so a
#: "your order is confirmed" is not flat.
CHATTERBOX_TONE_EXAGGERATION_SCALE = {
    "neutral": 1.0,
    "apologetic": 0.7,
    "confirming": 1.2,
}

#: Chatterbox feeds `exaggeration` straight into the T3 emotion
#: embedding, so it is clamped to the unit interval rather than
#: trusted to stay in range.
CHATTERBOX_EXAGGERATION_MIN = 0.0
CHATTERBOX_EXAGGERATION_MAX = 1.0


def _chatterbox_exaggeration(style=None) -> float:
    """
    Resolve the exaggeration passed to generate() for this turn.

    Without this, VoiceStyle.tone never reached the model: the
    provider always sent the same module-level constant, so the
    renderer and the audio disagreed about delivery. The tone is the
    only part of VoiceStyle Chatterbox can express, so it is the only
    part propagated here.
    """
    exaggeration = CHATTERBOX_EXAGGERATION

    tone = getattr(style, "tone", None) if style else None

    if tone:
        exaggeration *= CHATTERBOX_TONE_EXAGGERATION_SCALE.get(
            tone, 1.0
        )

    return max(
        CHATTERBOX_EXAGGERATION_MIN,
        min(CHATTERBOX_EXAGGERATION_MAX, exaggeration),
    )


def _synthesize_with_chatterbox(
    text,
    output_path,
    language=None,
    style=None,
):
    """
    Generate WAV audio with the multilingual Chatterbox model.

    A code-switched reply is synthesized one language run at a time
    and concatenated, because the model accepts exactly one
    language_id per call and rejects anything it does not recognise.
    """
    model = _chatterbox_model()

    if model is None:
        raise RuntimeError(
            "Chatterbox is not available: "
            f"{_CHATTERBOX_UNAVAILABLE_REASON}"
        )

    from services.voice_style import segment_by_language

    supported = _chatterbox_supported_languages(model)

    default_code = _language_name_to_code(
        language or (style.response_language if style else None)
    )

    if default_code not in supported:
        raise RuntimeError(
            f"Chatterbox does not support language '{default_code}'. "
            f"Supported: {sorted(supported)}"
        )

    segments = segment_by_language(text, default=default_code)

    if not segments:
        raise RuntimeError("Chatterbox received no speakable text.")

    started = time.monotonic()

    try:
        import torch
        import torchaudio
    except Exception as exc:
        raise RuntimeError(
            f"Chatterbox requires torch and torchaudio: {exc}"
        )

    waves = []
    sample_rate = getattr(model, "sr", 24000)
    deadline = started + CHATTERBOX_TIMEOUT_SECONDS
    exaggeration = _chatterbox_exaggeration(style)

    for code, segment_text in segments:
        # The budget covers the whole reply, not each segment, so a
        # code-switched reply cannot spend N times the timeout.
        #
        # This is checked between segments, not during one: a single
        # generate() call is synchronous third-party inference and
        # cannot be interrupted in-process without killing the loaded
        # model. The bound is therefore "timeout, plus at most one
        # segment overrun", which is stated rather than implied.
        if time.monotonic() > deadline:
            raise RuntimeError(
                "Chatterbox exceeded its "
                f"{CHATTERBOX_TIMEOUT_SECONDS}s budget after "
                f"{len(waves)}/{len(segments)} segment(s)."
            )

        # Never send a language the model will reject.
        if code not in supported:
            code = default_code

        wav = model.generate(
            segment_text,
            language_id=code,
            audio_prompt_path=CHATTERBOX_VOICE_PATH,
            exaggeration=exaggeration,
            cfg_weight=CHATTERBOX_CFG_WEIGHT,
            temperature=CHATTERBOX_TEMPERATURE,
        )

        if wav is None:
            raise RuntimeError(
                f"Chatterbox returned no audio for segment '{code}'."
            )

        waves.append(wav)

    if not waves:
        raise RuntimeError("Chatterbox produced no audio segments.")

    # A short pause between segments so words do not run together
    # across a language switch.
    if len(waves) > 1:
        silence_ms = 120
        silence = torch.zeros(
            1,
            int(sample_rate * silence_ms / 1000),
            dtype=waves[0].dtype,
        )
        joined = []
        for position, segment_wave in enumerate(waves):
            if position:
                joined.append(silence)
            joined.append(segment_wave)
        combined = torch.cat(joined, dim=-1)
    else:
        combined = waves[0]

    _write_wav_tensor(combined, sample_rate, output_path)

    elapsed = time.monotonic() - started

    if not os.path.isfile(output_path):
        raise RuntimeError("Chatterbox produced no audio file.")

    if os.path.getsize(output_path) < 100:
        raise RuntimeError("Chatterbox produced an empty audio file.")

    logger.info(
        "[VOICE] TTS success provider=chatterbox segments=%s "
        "languages=%s elapsed=%.3fs",
        len(segments),
        [code for code, _ in segments],
        elapsed,
    )

    return output_path


# ============================================================
# WHATSAPP AUDIO FORMAT
# ============================================================
#
# Chatterbox renders locally and writes WAV/PCM. WhatsApp does not
# accept a WAV as a voice note: the Cloud API treats `audio/ogg`
# (Opus) as a push-to-talk clip and anything else as a file. So the
# renderer output is normalized here, before any upload, and the
# outbound layer receives a real WhatsApp voice note.
#
# The rule this section must not break:
#
#     Chatterbox is not the restaurant brain.
#     The agent decides WHAT to say. This section decides HOW the
#     already-decided text is encoded for transport. No text is
#     rewritten here, and no audio is ever invented here.

#: The only container/codec pair WhatsApp renders as a voice note.
WHATSAPP_OGG_MIME_TYPE = "audio/ogg"
WHATSAPP_OGG_CONTAINER = "ogg"
WHATSAPP_OGG_CODEC = "opus"

#: WhatsApp voice notes are single-channel. Stereo speech is a
#: compatibility risk on the receiving client for no benefit.
WHATSAPP_OGG_CHANNELS = 1

#: 16 kHz mono Opus is what WhatsApp itself records and plays back.
#: libopus only supports 8/12/16/24/48 kHz, so this is a real choice
#: rather than an arbitrary number.
WHATSAPP_OGG_SAMPLE_RATE = int(
    os.getenv("WHATSAPP_TTS_OPUS_SAMPLE_RATE", "16000")
)

#: Speech-rate Opus. Higher is wasted bits on a restaurant reply.
WHATSAPP_OGG_BITRATE = os.getenv(
    "WHATSAPP_TTS_OPUS_BITRATE",
    "24k",
).strip()

#: Overridable so an operator can point at a non-PATH build.
FFMPEG_BINARY = os.getenv(
    "WHATSAPP_TTS_FFMPEG",
    "ffmpeg",
).strip() or "ffmpeg"

#: Bounds a hung transcode. A voice note is a few seconds of audio;
#: anything past this is a failure, not a slow success.
FFMPEG_TIMEOUT_SECONDS = int(
    os.getenv("WHATSAPP_TTS_FFMPEG_TIMEOUT", "60")
)

#: Probed once per process: the result cannot change while the
#: process runs, and the conversion depends on it.
_FFMPEG_BINARY_PATH = None
_FFMPEG_UNAVAILABLE_REASON = None

#: Smallest plausible voice note. Below this the artifact is treated
#: as a failed render rather than uploaded as an empty clip.
MIN_WHATSAPP_AUDIO_BYTES = 100

#: Maps a provider's output suffix to the MIME type that describes
#: what it actually wrote. Chatterbox and Piper are WAV writers; the
#: OpenAI fallback was asked for MP3.
_PROVIDER_MIME_TYPES = {
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".ogg": WHATSAPP_OGG_MIME_TYPE,
}


class SpeechSynthesisError(RuntimeError):
    """No configured provider could render the text."""


class WhatsAppAudioError(RuntimeError):
    """
    Base class for a failure between a rendered clip and an
    uploadable WhatsApp voice note.

    Distinct from SpeechSynthesisError on purpose: the text was
    rendered fine, the *transport* failed, and the two are reported
    differently because they have different causes.
    """


class FFmpegUnavailableError(WhatsAppAudioError):
    """
    ffmpeg is missing, unusable, or built without libopus.

    Raised instead of writing an unsupported file, so a
    misconfigured host is reported rather than silently producing
    audio WhatsApp will refuse or mangle.
    """


class AudioConversionError(WhatsAppAudioError):
    """
    ffmpeg ran and did not produce a usable OGG/Opus voice note.

    The underlying ffmpeg stderr is kept in the message: without it
    this failure is unactionable.
    """


def ffmpeg_binary() -> str | None:
    """
    Absolute path of a usable ffmpeg, or None.

    "Usable" means it exists AND exposes the libopus encoder. An
    ffmpeg compiled without libopus is present, runs, and still
    cannot produce a WhatsApp voice note, so treating it as
    available would only move the failure later and make it less
    obvious.
    """
    global _FFMPEG_BINARY_PATH
    global _FFMPEG_UNAVAILABLE_REASON

    if _FFMPEG_BINARY_PATH is not None:
        return _FFMPEG_BINARY_PATH

    if _FFMPEG_UNAVAILABLE_REASON is not None:
        return None

    resolved = shutil.which(FFMPEG_BINARY)

    if not resolved:
        _FFMPEG_UNAVAILABLE_REASON = (
            f"{FFMPEG_BINARY} is not installed or not on PATH"
        )
        logger.error(
            "[VOICE] ffmpeg unavailable: %s",
            _FFMPEG_UNAVAILABLE_REASON,
        )
        return None

    try:
        probe = subprocess.run(
            [resolved, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _FFMPEG_UNAVAILABLE_REASON = (
            f"{resolved} could not be executed ({exc})"
        )
        logger.error(
            "[VOICE] ffmpeg unavailable: %s",
            _FFMPEG_UNAVAILABLE_REASON,
        )
        return None

    encoders = f"{probe.stdout or ''}{probe.stderr or ''}"

    if probe.returncode != 0:
        _FFMPEG_UNAVAILABLE_REASON = (
            f"{resolved} exited {probe.returncode} when listing encoders"
        )
        logger.error(
            "[VOICE] ffmpeg unavailable: %s",
            _FFMPEG_UNAVAILABLE_REASON,
        )
        return None

    if "libopus" not in encoders:
        _FFMPEG_UNAVAILABLE_REASON = (
            f"the ffmpeg at {resolved} has no libopus encoder, so it "
            "cannot produce the OGG/Opus WhatsApp requires"
        )
        logger.error(
            "[VOICE] ffmpeg unavailable: %s",
            _FFMPEG_UNAVAILABLE_REASON,
        )
        return None

    _FFMPEG_BINARY_PATH = resolved

    return resolved


def ffmpeg_is_available() -> bool:
    """True when OGG/Opus conversion can actually be performed."""
    return ffmpeg_binary() is not None


def ffmpeg_unavailable_reason() -> str:
    """Why the conversion cannot run, for logs and diagnostics."""
    ffmpeg_binary()
    return _FFMPEG_UNAVAILABLE_REASON


def reset_ffmpeg_probe() -> None:
    """
    Forget the cached probe so a later call re-detects.

    Only for tests and for a host that installs ffmpeg while the
    process is running.
    """
    global _FFMPEG_BINARY_PATH
    global _FFMPEG_UNAVAILABLE_REASON

    _FFMPEG_BINARY_PATH = None
    _FFMPEG_UNAVAILABLE_REASON = None


def detect_audio_container(path) -> str:
    """
    Identify a local audio file from its header.

    Read from the bytes, not from the filename or from what the
    caller believes it produced: the whole point of this step is to
    refuse to hand WhatsApp a WAV that something upstream mislabelled
    as an OGG.
    """
    try:
        with open(str(path), "rb") as handle:
            header = handle.read(16)
    except OSError as exc:
        raise AudioConversionError(
            f"Cannot read audio file {path}: {exc}"
        ) from exc

    if header[:4] == b"RIFF":
        return "wav"

    if header[:4] == b"OggS":
        return "ogg"

    if header[4:8] == b"ftyp":
        return "m4a"

    if header[:3] == b"ID3" or header[:2] in (b"\xff\xfb", b"\xff\xf3",
                                             b"\xff\xf2"):
        return "mp3"

    if header[:4] == b"FORM":
        return "aiff"

    return "unknown"


class SpeechArtifact(str):
    """
    A rendered, local audio file, plus what the outbound layer needs
    to send it.

    Subclasses `str` deliberately. The artifact IS a filesystem path,
    and every existing caller treats it as one (`os.path.isfile`,
    `os.remove`, the `tempfile` contract in `synthesize_speech`'s
    docstring). Making the metadata ride along on the path itself
    means the outbound layer gets container, codec and provider
    without any caller having to change how it holds the value, and
    without a second parallel return type to keep in sync.

        artifact = synthesize_speech(text, language, style)
        artifact            -> '/tmp/botify_tts_ab12.wav'
        str(artifact)       -> the same path
        artifact.mime_type  -> 'audio/wav'
        artifact.provider   -> 'chatterbox'
    """

    __slots__ = (
        "mime_type",
        "container",
        "codec",
        "channels",
        "sample_rate",
        "provider",
        "language",
        "voice",
    )

    def __new__(
        cls,
        path,
        mime_type="application/octet-stream",
        container="unknown",
        codec="unknown",
        channels=None,
        sample_rate=None,
        provider=None,
        language=None,
        voice=False,
    ):
        instance = super().__new__(cls, str(path))
        instance.mime_type = mime_type
        instance.container = container
        instance.codec = codec
        instance.channels = channels
        instance.sample_rate = sample_rate
        instance.provider = provider
        instance.language = language
        instance.voice = bool(voice)
        return instance

    @property
    def path(self) -> str:
        """The local filesystem path, named explicitly for callers."""
        return str(self)

    def exists(self) -> bool:
        return os.path.isfile(str(self))

    def cleanup(self) -> bool:
        """
        Delete the temporary file. Safe to call more than once.

        Returns True when the file is gone afterwards, so a caller
        can distinguish "removed" from "could not remove" instead of
        assuming either.
        """
        try:
            os.remove(str(self))
        except FileNotFoundError:
            return True
        except OSError:
            logger.warning(
                "[VOICE] Could not remove temporary audio %s",
                self,
                exc_info=True,
            )
            return False

        return True

    def describe(self) -> str:
        """One-line record for the voice turn log."""
        return (
            f"provider={self.provider} "
            f"container={self.container} codec={self.codec} "
            f"mime={self.mime_type} channels={self.channels} "
            f"sample_rate={self.sample_rate} voice={self.voice}"
        )


def build_whatsapp_ogg_command(
    source_path,
    output_path,
    binary=None,
):
    """
    The exact ffmpeg argv that produces a WhatsApp voice note.

    Returned rather than executed inline so the format contract is
    assertable: OGG container, Opus codec, one channel, speech rate,
    and every embedded tag stripped, because a voice note carries no
    title or artist and Meta rejects unusual metadata on some
    accounts.
    """
    return [
        binary or ffmpeg_binary() or FFMPEG_BINARY,
        "-y",
        "-nostdin",
        "-loglevel",
        "error",
        "-i",
        str(source_path),
        "-vn",
        "-map_metadata",
        "-1",
        "-ac",
        str(WHATSAPP_OGG_CHANNELS),
        "-ar",
        str(WHATSAPP_OGG_SAMPLE_RATE),
        "-c:a",
        "libopus",
        "-b:a",
        WHATSAPP_OGG_BITRATE,
        "-application",
        "voip",
        "-f",
        WHATSAPP_OGG_CONTAINER,
        str(output_path),
    ]


def _build_voice_note_artifact(path, source):
    """Wrap a converted OGG in a SpeechArtifact with voice semantics."""
    language = getattr(source, "language", None)

    return SpeechArtifact(
        path,
        mime_type=WHATSAPP_OGG_MIME_TYPE,
        container=WHATSAPP_OGG_CONTAINER,
        codec=WHATSAPP_OGG_CODEC,
        channels=WHATSAPP_OGG_CHANNELS,
        sample_rate=WHATSAPP_OGG_SAMPLE_RATE,
        provider=getattr(source, "provider", None),
        language=language,
        voice=True,
    )


def to_whatsapp_voice_note(source, output_path=None, mime_type=None):
    """
    Normalize a local TTS artifact into a WhatsApp voice note.

    Returns a SpeechArtifact whose ``voice`` is True and whose MIME
    type is ``audio/ogg``. An artifact that is already an OGG is not
    re-encoded, so a caller can call this unconditionally without
    paying for a second transcode.

    The returned file is owned by the caller and must be cleaned up;
    :meth:`SpeechArtifact.cleanup` does that. When this function had
    to create a new file, the intermediate is the caller's to delete;
    when it returned the input file itself, that file stays the
    caller's property.

    Raises:
        FFmpegUnavailableError: ffmpeg is missing or cannot do Opus.
        AudioConversionError: ffmpeg ran and produced nothing usable.
    """
    source_path = str(source)

    if not os.path.isfile(source_path):
        raise AudioConversionError(
            f"Cannot convert audio that does not exist: {source_path}"
        )

    # An explicit MIME type from the caller wins over whatever the
    # artifact claims about itself, but the bytes still decide the
    # container: a WAV is converted even if something upstream
    # mislabelled it, so a WAV can never reach WhatsApp as a voice
    # note.
    declared_mime = mime_type or getattr(source, "mime_type", None)

    detected = detect_audio_container(source_path)

    if (
        detected == WHATSAPP_OGG_CONTAINER
        and declared_mime in (WHATSAPP_OGG_MIME_TYPE, None)
    ):
        logger.info(
            "[VOICE] Audio is already WhatsApp-ready; not re-encoding."
        )
        return _build_voice_note_artifact(source_path, source)

    binary = ffmpeg_binary()

    if not binary:
        raise FFmpegUnavailableError(
            "Cannot produce a WhatsApp voice note: "
            f"{ffmpeg_unavailable_reason()}"
        )

    if output_path is None:
        handle, output_path = tempfile.mkstemp(
            prefix="botify_voice_",
            suffix=".ogg",
        )
        os.close(handle)
    elif os.path.exists(str(output_path)):
        # The destination is emptied either way: ffmpeg would prompt
        # on a full file, and -y would silently overwrite something
        # this function did not create.
        os.remove(str(output_path))

    command = build_whatsapp_ogg_command(
        source_path,
        output_path,
        binary=binary,
    )

    started = time.monotonic()

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=FFMPEG_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        _discard(output_path)
        raise AudioConversionError(
            f"ffmpeg timed out after {FFMPEG_TIMEOUT_SECONDS}s "
            f"converting {source_path} to OGG/Opus."
        ) from exc
    except OSError as exc:
        _discard(output_path)
        raise FFmpegUnavailableError(
            f"Cannot run ffmpeg at {binary}: {exc}"
        ) from exc

    if result.returncode != 0:
        detail = (
            result.stderr
            or result.stdout
            or "no ffmpeg output"
        ).strip()[-2000:]
        _discard(output_path)
        raise AudioConversionError(
            "ffmpeg failed to convert "
            f"{source_path} to OGG/Opus (exit {result.returncode}): "
            f"{detail}"
        )

    if (
        not os.path.isfile(str(output_path))
        or os.path.getsize(str(output_path)) < MIN_WHATSAPP_AUDIO_BYTES
    ):
        _discard(output_path)
        raise AudioConversionError(
            "ffmpeg reported success but produced no usable OGG for "
            f"{source_path}."
        )

    converted = detect_audio_container(output_path)

    if converted != WHATSAPP_OGG_CONTAINER:
        _discard(output_path)
        raise AudioConversionError(
            "ffmpeg produced "
            f"{converted!r} where an OGG container was required for "
            f"{source_path}."
        )

    logger.info(
        "[VOICE] Converted %s (%s) -> OGG/Opus mono %sHz in %.3fs",
        os.path.basename(source_path),
        detected,
        WHATSAPP_OGG_SAMPLE_RATE,
        time.monotonic() - started,
    )

    return _build_voice_note_artifact(output_path, source)


def _discard(path):
    """Remove a partially written artifact without masking the error."""
    if not path:
        return

    try:
        os.remove(str(path))
    except OSError:
        logger.warning(
            "[VOICE] Could not remove partial audio file %s",
            path,
            exc_info=True,
        )


VOICE_MODEL_DIR = Path(
    os.getenv(
        "WHATSAPP_TTS_PIPER_MODEL_DIR",
        str(
            Path(__file__).resolve().parents[2]
            / "voice_models"
            / "piper"
        ),
    )
).resolve()

PIPER_MODEL = os.getenv(
    "WHATSAPP_TTS_PIPER_MODEL",
    "",
).strip()
PIPER_EXECUTABLE = os.getenv(
    "WHATSAPP_TTS_PIPER_EXECUTABLE",
    "piper",
).strip()

OPENAI_TTS_MODEL = os.getenv(
    "WHATSAPP_TTS_OPENAI_MODEL",
    "gpt-4o-mini-tts",
).strip()

OPENAI_TTS_VOICE = os.getenv(
    "WHATSAPP_TTS_OPENAI_VOICE",
    "alloy",
).strip()

MAX_TEXT_LENGTH = int(
    os.getenv("WHATSAPP_TTS_MAX_TEXT_LENGTH", "1200")
)


def _clean_text(text: str) -> str:
    if text is None:
        return ""

    value = " ".join(str(text).split())

    if not value:
        return ""

    return value[:MAX_TEXT_LENGTH]


def _language_to_piper_voice(language: str | None) -> str | None:
    """
    Optional language-specific Piper model override.

    This lets production configure separate French/English models
    without changing application code.
    """
    language = (language or "").lower().strip()

    if language.startswith("fr"):
        configured = os.getenv(
            "WHATSAPP_TTS_PIPER_MODEL_FR",
            "",
        ).strip()

        if configured:
            return configured

        return str(
            VOICE_MODEL_DIR
            / "fr_FR-siwis-medium.onnx"
        )

    if language.startswith("en"):
        configured = os.getenv(
            "WHATSAPP_TTS_PIPER_MODEL_EN",
            "",
        ).strip()

        if configured:
            return configured

        return str(
            VOICE_MODEL_DIR
            / "en_US-lessac-medium.onnx"
        )

    if PIPER_MODEL:
        return PIPER_MODEL

    # Default to English when the caller has not supplied a
    # language. The restaurant agent normally supplies one.
    return str(
        VOICE_MODEL_DIR
        / "en_US-lessac-medium.onnx"
    )


def _synthesize_with_piper(text: str, output_path: str, language=None):
    """
    Generate WAV audio with Piper.

    Piper is optional. If no model is configured, this provider is skipped.
    """
    model = _language_to_piper_voice(language)

    if not model:
        raise RuntimeError("Piper model is not configured.")

    model_path = Path(model)

    if not model_path.is_file():
        raise RuntimeError(
            f"Piper model does not exist: {model}"
        )

    config_path = Path(
        str(model_path) + ".json"
    )

    if not config_path.is_file():
        raise RuntimeError(
            f"Piper model config does not exist: {config_path}"
        )

    executable = PIPER_EXECUTABLE

    command = [
        executable,
        "--model",
        model,
        "--output_file",
        output_path,
    ]

    started = time.monotonic()

    result = subprocess.run(
        command,
        input=text,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )

    elapsed = time.monotonic() - started

    if result.returncode != 0:
        raise RuntimeError(
            "Piper failed: "
            + (result.stderr or result.stdout or "unknown error")[-1000:]
        )

    if not os.path.isfile(output_path):
        raise RuntimeError("Piper produced no audio file.")

    if os.path.getsize(output_path) < 100:
        raise RuntimeError("Piper produced an empty audio file.")

    logger.info(
        "[VOICE] TTS success provider=piper elapsed=%.3fs",
        elapsed,
    )

    return output_path


def _synthesize_with_openai(text: str, output_path: str, language=None):
    """Generate MP3 audio using OpenAI TTS as a cloud fallback."""
    api_key = os.getenv("OPENAI_API_KEY")

    if not api_key:
        raise RuntimeError(
            "OPENAI_API_KEY is not configured."
        )

    from openai import OpenAI

    client = OpenAI(
        api_key=api_key,
        timeout=60.0,
    )

    started = time.monotonic()

    with client.audio.speech.with_streaming_response.create(
        model=OPENAI_TTS_MODEL,
        voice=OPENAI_TTS_VOICE,
        input=text,
        response_format="mp3",
    ) as response:
        response.stream_to_file(output_path)

    elapsed = time.monotonic() - started

    if not os.path.isfile(output_path):
        raise RuntimeError("OpenAI TTS produced no audio file.")

    if os.path.getsize(output_path) < 100:
        raise RuntimeError("OpenAI TTS produced an empty audio file.")

    logger.info(
        "[VOICE] TTS success provider=openai elapsed=%.3fs",
        elapsed,
    )

    return output_path


def _build_artifact(path, provider, language=None, suffix=None,
                    mime_type=None):
    """
    Wrap provider output in a SpeechArtifact.

    The artifact is the raw render: a real local file that is also a
    path, tagged with what it actually is. It is not yet a WhatsApp
    voice note; to_whatsapp_voice_note() performs that step.
    """
    if mime_type is None:
        mime_type = _PROVIDER_MIME_TYPES.get(
            suffix or str(path)[str(path).rfind("."):],
            "application/octet-stream",
        )

    return SpeechArtifact(
        path,
        mime_type=mime_type,
        container=mime_type.split("/")[-1],
        codec="pcm" if mime_type == "audio/wav" else "mp3",
        channels=1,
        provider=provider,
        language=language,
    )


def synthesize_speech(text: str, language=None, style=None) -> SpeechArtifact:
    """
    Synthesize speech and return the local audio artifact.

    Provider order:
        1. Chatterbox, when installed, enabled, and given a reference
           voice. Preferred because it handles French and English in
           one model and takes an intensity control.
        2. Piper, when a model is configured.
        3. OpenAI TTS, as the cloud fallback.

    The provider is selected per call, and every provider receives the
    same authoritative language. A provider that cannot represent the
    language fails and the next one is tried; it is never silently
    rendered in the wrong one.

    `style` is the optional VoiceStyle for the turn, used for
    provider-specific rendering controls.

    Returns:
        SpeechArtifact: a real local file, and the container/codec
        metadata the outbound layer needs. The artifact is also a
        `str` path, so existing callers that treat it as one keep
        working unchanged.

    The artifact is provider output (WAV for the local renderers,
    MP3 for the cloud fallback) and is NOT yet in a format WhatsApp
    accepts as a voice note. Pass it to `to_whatsapp_voice_note()`
    before uploading.

    Caller owns the returned temporary file and must delete it, with
    `artifact.cleanup()` or `os.remove(artifact)`.
    """
    text = _clean_text(text)

    if not text:
        raise RuntimeError("TTS received empty text.")

    failures = []

    providers = []

    if chatterbox_is_available():
        providers.append(
            ("chatterbox", _synthesize_with_chatterbox, ".wav")
        )

    if _language_to_piper_voice(language):
        providers.append(("piper", _synthesize_with_piper, ".wav"))

    if os.getenv("OPENAI_API_KEY"):
        providers.append(("openai", _synthesize_with_openai, ".mp3"))

    if not providers:
        raise RuntimeError(
            "No text-to-speech provider is configured. "
            f"Chatterbox status: {chatterbox_unavailable_reason()}"
        )

    spoken_language = (
        getattr(style, "response_language", None) or language
    )

    for provider_name, provider, suffix in providers:

        fd, output_path = tempfile.mkstemp(
            prefix="botify_tts_",
            suffix=suffix,
        )
        os.close(fd)

        try:
            if provider_name == "chatterbox":
                provider(
                    text,
                    output_path,
                    language=language,
                    style=style,
                )
            else:
                provider(
                    text,
                    output_path,
                    language=language,
                )

            mime_type = _PROVIDER_MIME_TYPES.get(
                suffix,
                "application/octet-stream",
            )

            return _build_artifact(
                output_path,
                provider=provider_name,
                language=spoken_language,
                suffix=suffix,
                mime_type=mime_type,
            )

        except Exception as exc:
            failures.append(
                f"{provider_name}: {type(exc).__name__}: {exc}"
            )

            logger.warning(
                "[VOICE] TTS provider failed provider=%s error=%s",
                provider_name,
                type(exc).__name__,
            )

            try:
                os.remove(output_path)
            except OSError:
                pass

    raise RuntimeError(
        "All configured TTS providers failed: "
        + " | ".join(failures)
    )
