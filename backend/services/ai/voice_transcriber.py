import os
import time
import logging

from openai import OpenAI


logger = logging.getLogger(__name__)


GROQ_MODEL = os.getenv(
    "WHATSAPP_STT_GROQ_MODEL",
    "whisper-large-v3-turbo",
)

OPENAI_MODEL = os.getenv(
    "WHATSAPP_STT_OPENAI_MODEL",
    "whisper-1",
)

MAX_ATTEMPTS = 2
RETRY_DELAY_SECONDS = 1.5


def _clean_transcript(value):
    """Return a normalized non-empty transcript or an empty string."""
    if value is None:
        return ""

    text = str(value).strip()

    # Avoid treating obvious provider placeholders as customer speech.
    if text.lower() in {
        "null",
        "none",
        "undefined",
    }:
        return ""

    return text


def _build_stt_prompt(menu_items=None, language=None, code_switch=False):
    """
    Build a small, bounded Whisper context prompt.

    The prompt is vocabulary context only. It must remain safely below
    Groq's prompt limit regardless of how large a restaurant's menu is.

    The full menu is NOT sent to STT. Menu truth is resolved later by
    the normal agent/search tools against the restaurant database.

    `code_switch` is soft guidance only. Whisper's `language` request
    field constrains decoding to one language, so it must be omitted
    for a turn that may switch between French and English. The prompt
    is the correct place to express that expectation, because a prompt
    biases the decoder without forbidding the other language.
    """

    # Groq currently rejects prompts above 896 characters.
    # Keep a conservative margin for safety.
    MAX_PROMPT_CHARS = 760

    parts = []

    if code_switch:
        parts.append(
            "The customer may switch between French and English "
            "in one message. Transcribe both languages exactly as "
            "spoken."
        )
    elif language:
        language = str(language).strip().lower()

        if language.startswith("fr"):
            parts.append("Customer language is likely French.")
        elif language.startswith("en"):
            parts.append("Customer language is likely English.")

    # Menu vocabulary is useful for Whisper, but the entire menu must
    # never be injected into the prompt. Prefer item names, then
    # categories, and stop once the safe character budget is reached.
    vocabulary = []

    if menu_items:
        for item in menu_items:
            if isinstance(item, dict):
                name = item.get("name")
                category = item.get("category")
            else:
                name = getattr(item, "name", None)
                category = getattr(item, "category", None)

            if name:
                vocabulary.append(str(name).strip())

            if category:
                vocabulary.append(str(category).strip())

    # Deduplicate while preserving order.
    seen = set()
    cleaned = []

    for value in vocabulary:
        value = " ".join(value.split())

        if not value:
            continue

        key = value.casefold()

        if key in seen:
            continue

        seen.add(key)
        cleaned.append(value)

    if cleaned:
        base = "Restaurant vocabulary: "
        remaining = MAX_PROMPT_CHARS - len(base)

        selected = []

        for value in cleaned:
            candidate = value if not selected else ", " + value

            if len(candidate) > remaining:
                break

            selected.append(value)
            remaining -= len(candidate)

        if selected:
            parts.append(base + ", ".join(selected))

    prompt = " ".join(parts).strip()

    # Final hard guard. This should never be reached, but guarantees
    # the provider request cannot exceed the configured safety limit.
    if len(prompt) > MAX_PROMPT_CHARS:
        prompt = prompt[:MAX_PROMPT_CHARS].rstrip(" ,.;:")

    return prompt

def _transcribe_with_groq(
    audio_file_path,
    language=None,
    menu_items=None,
    code_switch=False,
):
    """Transcribe using Groq Whisper with restaurant context."""

    api_key = os.getenv("GROQ_API_KEY")

    if not api_key:
        raise RuntimeError(
            "GROQ_API_KEY is not configured."
        )

    from groq import Groq

    client = Groq(
        api_key=api_key,
        timeout=60.0,
    )

    request = {
        "file": None,
        "model": GROQ_MODEL,
        "response_format": "json",
    }

    if language:
        request["language"] = language

    prompt = _build_stt_prompt(
        menu_items=menu_items,
        language=language,
        code_switch=code_switch,
    )

    if prompt:
        request["prompt"] = prompt

    with open(audio_file_path, "rb") as audio_file:
        request["file"] = audio_file

        response = client.audio.transcriptions.create(
            **request
        )

    text = _clean_transcript(
        getattr(response, "text", "")
    )

    if not text:
        raise RuntimeError(
            "Groq returned an empty transcription."
        )

    return text


def _transcribe_with_openai(
    audio_file_path,
    language=None,
    menu_items=None,
    code_switch=False,
):
    """Transcribe using OpenAI Whisper with restaurant context."""

    api_key = os.getenv("OPENAI_API_KEY")

    if not api_key:
        raise RuntimeError(
            "OPENAI_API_KEY is not configured."
        )

    client = OpenAI(
        api_key=api_key,
        timeout=60.0,
    )

    request = {
        "model": OPENAI_MODEL,
    }

    if language:
        request["language"] = language

    prompt = _build_stt_prompt(
        menu_items=menu_items,
        language=language,
        code_switch=code_switch,
    )

    if prompt:
        request["prompt"] = prompt

    with open(audio_file_path, "rb") as audio_file:
        request["file"] = audio_file

    response = client.audio.transcriptions.create(
        **request
    )

    text = _clean_transcript(
        getattr(response, "text", "")
    )

    if not text:
        raise RuntimeError(
            "OpenAI returned an empty transcription."
        )

    return text




def _normalize_for_quality(text):
    """Normalize transcript text for conservative quality checks."""
    import re
    import unicodedata

    value = unicodedata.normalize(
        "NFKC",
        str(text or ""),
    ).strip().lower()

    value = re.sub(r"\s+", " ", value)

    return value

def _transcript_quality_score(text):
    """
    Lightweight deterministic quality score for STT candidates.

    This is intentionally provider-agnostic. It scores whether the
    transcript looks usable without deciding whether the customer
    actually said a particular menu item.
    """
    if not text:
        return 0

    text = str(text).strip()

    if not text:
        return 0

    score = 100

    # Very short output is often a weak/noisy transcription.
    if len(text) <= 1:
        score -= 45
    elif len(text) <= 2:
        score -= 25
    elif len(text) <= 4:
        score -= 10

    # Penalize obvious repeated-character noise.
    if len(text) >= 4:
        compact = text.replace(" ", "")
        if compact and len(set(compact.lower())) == 1:
            score -= 45

    # Penalize excessive punctuation/noise relative to actual words.
    alnum = sum(ch.isalnum() for ch in text)
    punctuation = sum(
        not ch.isalnum() and not ch.isspace()
        for ch in text
    )

    if alnum == 0:
        return 0

    if punctuation > alnum:
        score -= 25

    # Penalize transcripts dominated by replacement/noise markers.
    lowered = text.lower()
    noise_markers = (
        "[inaudible]",
        "[unintelligible]",
        "inaudible",
        "unintelligible",
    )

    for marker in noise_markers:
        if marker in lowered:
            score -= 35

    return max(0, min(100, score))

def _menu_context_score(text, menu_items=None):
    """
    Measure whether a transcript contains vocabulary that exists
    in this restaurant's actual menu.

    This is contextual evidence, not permission to invent a menu item.
    """

    if not text or not menu_items:
        return 0.0

    normalized = _normalize_for_quality(text)

    if not normalized:
        return 0.0

    score = 0.0

    for item in menu_items:
        if isinstance(item, dict):
            name = item.get("name")
            description = item.get("description")
            category = item.get("category")
        else:
            name = getattr(item, "name", None)
            description = getattr(item, "description", None)
            category = getattr(item, "category", None)

        candidates = (
            name,
            description,
            category,
        )

        for candidate in candidates:
            candidate = _normalize_for_quality(candidate)

            if not candidate or len(candidate) < 3:
                continue

            if candidate in normalized:
                if candidate == _normalize_for_quality(name):
                    score += 1.0
                else:
                    score += 0.25

                break

    return min(score, 3.0)


def _candidate_score(
    text,
    menu_items=None,
    language=None,
):
    """
    Rank a transcription candidate conservatively.

    Menu matches are useful evidence, but a transcript never becomes
    an order merely because it contains a menu word.
    """

    quality = _transcript_quality_score(text)

    menu_score = _menu_context_score(
        text,
        menu_items=menu_items,
    )

    score = float(quality)

    # A direct menu-name match is meaningful evidence.
    score += min(menu_score, 2.0) * 12.0

    # Preserve short but valid utterances.
    if len((text or "").split()) == 1 and menu_score > 0:
        score += 8.0

    return score


def _deduplicate_candidates(candidates):
    seen = set()
    result = []

    for candidate in candidates:
        candidate = _clean_transcript(candidate)

        if not candidate:
            continue

        key = _normalize_for_quality(candidate)

        if key in seen:
            continue

        seen.add(key)
        result.append(candidate)

    return result



def transcribe_audio(
    audio_file_path,
    language=None,
    menu_items=None,
    code_switch=False,
):
    """
    Production restaurant speech-to-text pipeline.

    Provider strategy:
        1. Primary provider attempt
        2. Retry
        3. Alternate provider
        4. Context-aware candidate ranking

    Restaurant menu context is supplied to the speech model as
    vocabulary context and used for conservative candidate ranking.

    The returned text is still passed to the normal deterministic
    restaurant agent, which remains authoritative.
    """

    if not audio_file_path:
        raise RuntimeError(
            "Audio file path is missing."
        )

    if not os.path.isfile(audio_file_path):
        raise RuntimeError(
            "Downloaded audio file does not exist."
        )

    file_size = os.path.getsize(
        audio_file_path
    )

    if file_size < 100:
        raise RuntimeError(
            "Downloaded audio file is empty or invalid."
        )

    providers = []

    if os.getenv("GROQ_API_KEY"):
        providers.append(
            ("groq", _transcribe_with_groq)
        )

    if os.getenv("OPENAI_API_KEY"):
        providers.append(
            ("openai", _transcribe_with_openai)
        )

    if not providers:
        raise RuntimeError(
            "No speech-to-text provider is configured."
        )

    candidates = []
    failures = []

    # --------------------------------------------------------
    # First pass: collect a candidate from each provider.
    # We don't immediately trust the first transcript.
    # --------------------------------------------------------
    for provider_name, provider in providers:

        for attempt in range(1, MAX_ATTEMPTS + 1):

            started = time.monotonic()

            try:
                logger.info(
                    "[VOICE] STT provider=%s attempt=%s",
                    provider_name,
                    attempt,
                )

                text = provider(
                    audio_file_path,
                    language=language,
                    menu_items=menu_items,
                    code_switch=code_switch,
                )

                elapsed = time.monotonic() - started

                quality = _transcript_quality_score(
                    text
                )

                contextual = _menu_context_score(
                    text,
                    menu_items=menu_items,
                )

                score = _candidate_score(
                    text,
                    menu_items=menu_items,
                    language=language,
                )

                logger.info(
                    "[VOICE] STT candidate provider=%s "
                    "attempt=%s quality=%s menu_score=%.2f "
                    "candidate_score=%.2f elapsed=%.3fs",
                    provider_name,
                    attempt,
                    quality,
                    contextual,
                    score,
                    elapsed,
                )

                if text:
                    candidates.append({
                        "text": text,
                        "provider": provider_name,
                        "attempt": attempt,
                        "score": score,
                    })

                # A strong menu-aware candidate is good enough
                # to avoid wasting another provider call.
                if (
                    contextual >= 1.0
                    and quality >= 70
                ):
                    break

                # Otherwise try this provider once more.
                if attempt < MAX_ATTEMPTS:
                    time.sleep(
                        RETRY_DELAY_SECONDS
                    )

            except Exception as exc:

                elapsed = time.monotonic() - started

                failures.append(
                    f"{provider_name} attempt {attempt}: "
                    f"{type(exc).__name__}: {exc}"
                )

                logger.warning(
                    "[VOICE] STT failed provider=%s "
                    "attempt=%s elapsed=%.3fs",
                    provider_name,
                    attempt,
                    elapsed,
                )

                if attempt < MAX_ATTEMPTS:
                    time.sleep(
                        RETRY_DELAY_SECONDS
                    )

    # --------------------------------------------------------
    # If we have candidates, choose the strongest one.
    # --------------------------------------------------------
    if candidates:

        candidates = sorted(
            candidates,
            key=lambda item: item["score"],
            reverse=True,
        )

        best = candidates[0]

        logger.info(
            "[VOICE] STT selected provider=%s score=%.2f "
            "candidates=%s",
            best["provider"],
            best["score"],
            len(candidates),
        )

        return best["text"]

    raise RuntimeError(
        "All configured speech-to-text providers failed: "
        + " | ".join(failures)
    )
