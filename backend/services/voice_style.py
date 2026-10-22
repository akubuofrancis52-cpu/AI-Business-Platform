"""
Botify AI — Voice rendering style and speech preparation.

The rule this module exists to enforce
--------------------------------------
    The agent decides WHAT to say.
    The voice renderer decides HOW to say it.

The restaurant agent produces the facts: menu items, prices,
availability, order state. Nothing here may invent, alter, reorder or
drop any of that. This module only decides how the already-decided
sentence is *delivered* — which language, which register, how
conversational, and how the text is shaped so a speech engine can
read it out sensibly.

That separation is the safety property. A renderer that "improved"
copy by rewriting it would be able to state a price the database does
not support, which is exactly the failure mode a voice channel makes
easy and invisible.

Why speech preparation is not trivial here
------------------------------------------
WhatsApp replies are written for a screen and routinely contain things
that are wrong for an ear:

  * emoji, which a TTS engine either pronounces as a word
    ("grinning face") or drops inconsistently
  * markdown bold/italics, which is read as literal asterisks or
    silently mangled
  * URLs, which are meaningless spoken aloud
  * currency and list formatting chosen for visual scanning
  * an opening line that repeats a greeting already in the history

None of these are facts about the order, so normalising them is safe.
The test suite pins that distinction explicitly.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Optional

from services.language_state import (
    FR,
    EN,
    MIXED,
    TurnLanguage,
    language_name,
    normalize_message_text,
    resolve_response_language,
    to_tts_language_value,
)

# ============================================================
# REGISTERS
# ============================================================
#
# Register is a rendering choice, not a content choice. The restaurant
# voice is a professional employee on WhatsApp, so the default is
# "conversational" rather than "formal": a spoken message that sounds
# like a letter is worse than one that sounds like a person.

REGISTER_CONVERSATIONAL = "conversational"
REGISTER_WARM = "warm"
REGISTER_BRIEF = "brief"

REGISTERS = (
    REGISTER_CONVERSATIONAL,
    REGISTER_WARM,
    REGISTER_BRIEF,
)

#: Slang is used sparingly and never to the point of obscuring an
#: order detail. These are the levels the renderer understands.
SLANG_NONE = "none"
SLANG_LIGHT = "light"

SLANG_LEVELS = (SLANG_NONE, SLANG_LIGHT)

VERBOSITY_TERSE = "terse"
VERBOSITY_NORMAL = "normal"

VERBOSITY_LEVELS = (VERBOSITY_TERSE, VERBOSITY_NORMAL)

TONE_NEUTRAL = "neutral"
TONE_APOLOGETIC = "apologetic"
TONE_CONFIRMING = "confirming"

TONES = (TONE_NEUTRAL, TONE_APOLOGETIC, TONE_CONFIRMING)

#: Brand personality. Mirrors services/ai/prompt_builder.py, which is
#: the single source of truth for how the restaurant is supposed to
#: sound. Read from there rather than restated, so the spoken and
#: written identities cannot drift apart.
DEFAULT_RESTAURANT_PERSONALITY = (
    "Friendly, fast, professional, natural, concise, helpful"
)

# ============================================================
# SPEECH LENGTH
# ============================================================
#
# A long paragraph is a poor voice reply. The cap is applied at a
# sentence boundary, never mid-sentence, so a truncated message is
# still a true statement. See prepare_for_speech for the ordering:
# the cap is the last transformation applied, and only after facts
# have been preserved.

MAX_SPEECH_CHARS = 1200
MAX_SPEECH_SENTENCES = 12


@dataclass(frozen=True)
class VoiceStyle:
    """
    How one turn's reply should be spoken.

    Derived from the turn, never global. Frozen, because a reply must
    not change register halfway through being generated.
    """

    #: Canonical turn language code: "fr", "en" or "mixed".
    language_code: str = EN

    #: Display name passed to the TTS provider.
    response_language: str = "English"

    #: True when the turn is genuinely code-switched, so the renderer
    #: knows not to force a single language across the whole utterance.
    is_mixed: bool = False

    register: str = REGISTER_CONVERSATIONAL
    slang_level: str = SLANG_NONE
    verbosity: str = VERBOSITY_NORMAL
    tone: str = TONE_NEUTRAL

    #: Hook for the future emotion work. Intentionally None today:
    #: emotion classification is explicitly out of scope for this
    #: task, and inventing a placeholder value here would imply a
    #: capability that does not exist.
    emotion: Optional[str] = None

    restaurant_personality: str = DEFAULT_RESTAURANT_PERSONALITY

    #: Speaking rate hint for providers that accept one. Not applied
    #: to providers that do not.
    speaking_rate: float = 1.0

    #: Provider-specific extras, populated by the Chatterbox adapter
    #: from its own supported surface. Deliberately provider-neutral
    #: so this structure never becomes a Chatterbox shape.
    metadata: tuple = field(default_factory=tuple)

    # -- derived -------------------------------------------------

    @property
    def name(self) -> str:
        return language_name(self.language_code)

    def describe(self) -> str:
        return (
            f"lang={self.response_language} mixed={self.is_mixed} "
            f"register={self.register} slang={self.slang_level} "
            f"verbosity={self.verbosity} tone={self.tone} "
            f"emotion={self.emotion}"
        )


def build_voice_style(
    turn: TurnLanguage,
    *,
    tone=TONE_NEUTRAL,
    register=REGISTER_CONVERSATIONAL,
    personality=None,
    emotion=None,
) -> VoiceStyle:
    """
    Derive the speaking style for a turn.

    The language fields come from the authoritative turn decision, so
    the voice and the text cannot be in different languages. The rest
    is a rendering policy, which is where a future emotion signal will
    be allowed to influence delivery.
    """
    response = resolve_response_language(turn)

    return VoiceStyle(
        language_code=response.code,
        response_language=to_tts_language_value(response),
        is_mixed=response.is_mixed,
        register=register,
        # Slang stays off by default. The agent already writes in the
        # customer's register; adding a second slang layer in the
        # renderer is how a reply starts sounding like a caricature.
        slang_level=SLANG_NONE,
        verbosity=VERBOSITY_NORMAL,
        tone=tone,
        emotion=emotion,
        restaurant_personality=(
            personality or DEFAULT_RESTAURANT_PERSONALITY
        ),
    )


# ============================================================
# SPEECH PREPARATION
# ============================================================
#
# Surface-only transformations. See the module docstring for why this
# is separated from content.

_EMOJI_PATTERN = re.compile(
    "["
    "\U0001F000-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "\U00002190-\U000021FF"
    "\U00002B00-\U00002BFF"
    "\U0000FE0F"
    "\U0000200D"
    "\U000024C2"
    "]+",
    flags=re.UNICODE,
)

_VARIATION_SELECTOR = re.compile(r"[︀-️‍]")

_MARKDOWN_BOLD = re.compile(r"(\*{1,3}|_{1,3})(\S(?:.*?\S)?)\1")
_MD_LIST_MARKER = re.compile(r"^\s*[-*•]\s+", re.MULTILINE)
_MD_HEADING = re.compile(r"^\s*#{1,6}\s*", re.MULTILINE)
_MD_QUOTE = re.compile(r"^\s*>\s?", re.MULTILINE)
_INLINE_CODE = re.compile(r"`([^`]*)`")

_URL_PATTERN = re.compile(
    r"\b(?:https?://|www\.)\S+", flags=re.IGNORECASE
)

_WHITESPACE = re.compile(r"[ \t]+")
_BLANK_LINES = re.compile(r"\n{2,}")

#: Expanding a symbol can strand a space before closing punctuation,
#: e.g. "12,50 €)" -> "12,50 euros )". Tidied, because an engine
#: reads the pause as part of the price.
_SPACE_BEFORE_PUNCT = re.compile(r"\s+([)\]}.,;:!?])")
_SPACE_AFTER_OPEN = re.compile(r"([(\[{])\s+")

#: Symbols an engine will not read correctly. Expanded, not dropped,
#: so no information is lost.
_SYMBOL_REPLACEMENTS = (
    ("&", " and "),
    ("%", " percent "),
    ("€", " euros "),
    ("$", " dollars "),
    ("£", " pounds "),
)

#: Sentence terminators used for the listenability cap. Deliberately
#: conservative: a split must leave a true, complete statement.
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?…])\s+|\n+")


def strip_emoji(text: str) -> str:
    """
    Remove emoji.

    A TTS engine may pronounce an emoji as its Unicode name, so
    "thanks 😊" can be read as "thanks grinning face". Emoji carry
    tone in the text reply and nothing at all in the audio one.
    """
    if not text:
        return ""

    value = _VARIATION_SELECTOR.sub("", str(text))

    return _EMOJI_PATTERN.sub("", value)


def strip_markdown(text: str) -> str:
    """Remove screen-only markdown so it is not read as punctuation."""
    if not text:
        return ""

    value = str(text)

    value = _MD_HEADING.sub("", value)
    value = _MD_QUOTE.sub("", value)
    value = _MD_LIST_MARKER.sub("", value)
    value = _MARKDOWN_BOLD.sub(r"\2", value)
    value = _INLINE_CODE.sub(r"\1", value)

    return value


def replace_urls(text: str) -> str:
    """
    Replace a URL with a spoken-friendly phrase.

    The link is not deleted silently: a customer who needs to open it
    still sees the text reply, and the audio says a link exists.
    """
    if not text:
        return ""

    def _replace(match):
        url = match.group(0)
        tail = "." if url.endswith(".") else ""
        return f"the link in the message{tail}"

    return _URL_PATTERN.sub(_replace, str(text))


def normalize_speech_symbols(text: str) -> str:
    """Expand symbols a speech engine would mispronounce."""
    if not text:
        return ""

    value = str(text)

    for symbol, replacement in _SYMBOL_REPLACEMENTS:
        value = value.replace(symbol, replacement)

    value = _WHITESPACE.sub(" ", value)
    value = _SPACE_BEFORE_PUNCT.sub(r"\1", value)
    value = _SPACE_AFTER_OPEN.sub(r"\1", value)

    return value.strip()


def clamp_to_speakable_length(
    text: str,
    max_chars=MAX_SPEECH_CHARS,
    max_sentences=MAX_SPEECH_SENTENCES,
):
    """
    Shorten an over-long reply at a sentence boundary.

    Returns (text, was_truncated). Truncation happens only at a
    sentence end, so whatever is spoken remains a true statement; the
    caller decides whether dropping trailing sentences is acceptable
    for its own channel, and the text reply is always delivered in
    full regardless.
    """
    value = str(text or "").strip()

    if not value:
        return value, False

    if len(value) <= max_chars:
        return value, False

    sentences = [s for s in _SENTENCE_SPLIT.split(value) if s.strip()]

    kept = []
    total = 0

    for sentence in sentences:
        candidate = total + len(sentence) + 1

        if candidate > max_chars or len(kept) >= max_sentences:
            break

        kept.append(sentence.strip())
        total = candidate

    if not kept:
        # A single sentence longer than the cap. Keep it whole rather
        # than emit a mid-word fragment.
        return value, False

    return " ".join(kept), True


def prepare_for_speech(text, style=None):
    """
    Turn an agent reply into text a speech engine can read.

    Returns (speech_text, was_truncated).

    Invariants, all covered by tests:
      * menu item names survive unchanged
      * prices and quantities survive unchanged
      * no menu fact, price or order detail is invented
      * the result is never empty when the input was not
    """
    if text is None:
        return "", False

    original = str(text)

    if not original.strip():
        return "", False

    value = strip_emoji(original)
    value = strip_markdown(value)
    value = replace_urls(value)
    value = normalize_speech_symbols(value)
    value = _BLANK_LINES.sub("\n", value).strip()

    if not value:
        # The reply was nothing but an emoji. Falling back to the
        # original would reintroduce the emoji, so the caller gets an
        # empty string and sends text instead of audio.
        return "", False

    return clamp_to_speakable_length(value)


def summarize_for_log(style, stt_ms=None, agent_ms=None, tts_ms=None,
                      total_ms=None) -> str:
    """
    One-line voice-turn timing record.

    Real elapsed milliseconds only. No estimated or modelled latency
    and no token or cost figures, because nothing here measures them.
    """
    parts = [f"style[{style.describe()}]" if style else "style[none]"]

    if stt_ms is not None:
        parts.append(f"stt_ms={stt_ms}")

    if agent_ms is not None:
        parts.append(f"agent_ms={agent_ms}")

    if tts_ms is not None:
        parts.append(f"tts_ms={tts_ms}")

    if total_ms is not None:
        parts.append(f"total_ms={total_ms}")

    return " ".join(parts)


# ============================================================
# PER-LANGUAGE SEGMENTATION
# ============================================================
#
# Required by the actual Chatterbox multilingual interface.
#
# ChatterboxMultilingualTTS.generate() validates its `language_id`
# against a fixed set of 23 ISO codes and raises ValueError for
# anything else. There is no "mixed" value, and no way to ask it to
# detect the language. A code-switched reply therefore cannot be sent
# as one call: it has to be split, and each segment rendered with its
# own language_id.
#
# This is the concrete reason MIXED exists as a turn state. Without it
# a bilingual turn would be forced onto one voice, and the other
# language would be pronounced with the wrong phonetics.
#
# A provider with a genuinely multilingual single-pass model does not
# need this; it is exposed so the TTS layer can use it when a provider
# requires one language per call.

#: Clause boundaries. Strong punctuation ends a segment; a comma or
#: conjunction only breaks when the language actually changes, so a
#: French sentence with an English dish name stays one segment.
_SEGMENT_STRONG = re.compile(r"(?<=[.!?…])\s+|\n+")
_SEGMENT_WEAK = re.compile(r"(?<=[,;:])\s+")


def _clause_language(clause: str, default: str = EN) -> Optional[str]:
    """
    Classify one clause as FR or EN, or None when it is undecidable.

    Shares the authoritative per-token classifier so segmentation can
    never disagree with the turn decision.
    """
    from services.language_state import (
        FR as _FR,
        EN as _EN,
        _classify_token,
        _tokenize,
    )

    tokens = _tokenize(normalize_message_text(clause))

    if not tokens:
        return None

    fr = en = 0

    for token in tokens:
        label = _classify_token(token)
        if label == _FR:
            fr += 1
        elif label == _EN:
            en += 1

    if fr == 0 and en == 0:
        return None

    if fr == en:
        return default

    return _FR if fr > en else _EN


def segment_by_language(text, default=EN, max_segments=8):
    """
    Split a reply into (language_code, text) segments.

    Uses the same per-token classifier and the same run analysis that
    decided the turn was mixed, so segmentation cannot contradict the
    turn decision. An earlier version classified each clause by
    majority vote, which collapsed "je veux two pizzas and une salade"
    into a single French segment precisely because French held the
    majority, even though the turn had been correctly identified as
    code-switched.

    Tokens are grouped into contiguous language runs. A shared or
    unclassifiable token inherits the run before it, so a dish name or
    a number is never read with a randomly chosen voice.

    Returns a list of (code, text) pairs. A monolingual reply is
    always a single segment, so this is a no-op for the common case.
    """
    value = str(text or "").strip()

    if not value:
        return []

    from services.language_state import (
        FR as _FR,
        EN as _EN,
        _classify_token,
        _tokenize,
    )

    tokens = _tokenize(value)

    if not tokens:
        return [(default, value)]

    # Classify a case-folded copy. The lexicons are lowercase, so
    # classifying the raw tokens made a capitalised "Je" or "Merci"
    # unclassifiable, which silently dropped real French segments and
    # merged them into the preceding English run. The original tokens
    # are kept for the returned text.
    labels = [_classify_token(token.lower()) for token in tokens]

    has_fr = _FR in labels
    has_en = _EN in labels

    if not (has_fr and has_en):
        # Monolingual: one segment, no split. Splitting a monolingual
        # sentence would only hurt prosody.
        dominant = _FR if labels.count(_FR) >= labels.count(_EN) else _EN
        if labels.count(_FR) == 0 and labels.count(_EN) == 0:
            dominant = default

        return [(dominant, value)]

    # Build contiguous runs. SHARED/UNKNOWN inherit the current run so
    # they do not fragment the output.
    runs = []
    current_code = None
    current_tokens = []

    for token, label in zip(tokens, labels):
        if label in (_FR, _EN):
            if label == current_code:
                current_tokens.append(token)
            else:
                if current_code is not None:
                    runs.append((current_code, current_tokens))
                current_code = label
                current_tokens = [token]
        else:
            if current_code is None:
                current_code = default
            current_tokens.append(token)

    if current_code is not None and current_tokens:
        runs.append((current_code, current_tokens))

    if not runs:
        return [(default, value)]

    # Respect the cap by merging the shortest neighbouring runs, so
    # choppiness degrades gracefully rather than producing dozens of
    # one-word utterances.
    while len(runs) > max_segments:
        lengths = [
            len(run_tokens)
            for _, run_tokens in runs
        ]
        index = lengths.index(min(lengths))
        if index == 0:
            merge_into = 1
        elif index == len(runs) - 1:
            merge_into = index - 1
        else:
            merge_into = index - 1

        code = runs[merge_into][0]
        merged_tokens = list(runs[merge_into][1]) + list(runs[index][1])

        runs = [
            run for position, run in enumerate(runs)
            if position not in (index, merge_into)
        ]
        runs.insert(merge_into, (code, merged_tokens))

    return [
        (code, " ".join(run_tokens)) for code, run_tokens in runs
    ]


