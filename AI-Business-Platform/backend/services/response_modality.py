"""
One authoritative decision: is this reply a voice note or a text
message?

The rule, stated once, here:

    inbound was audio  and len(final response) <= 150  ->  audio
    inbound was audio  and len(final response) >  150  ->  text
    inbound was text                              ->  text

Why it is centralized
---------------------
This decision was previously implicit: a voice turn was answered with
a voice note, full stop, because the transport already knew the
inbound modality. That produced a real defect - a full restaurant
menu, which can be hundreds of characters, was rendered as a single
voice note, so a customer asking to see the menu heard a long spoken
wall of text (or a clipped version of it) instead of a readable menu.

Why it is measured on the final response
----------------------------------------
The only honest length is the length of the text the customer will
actually receive. Not the transcript, not the prompt, not the raw tool
payload, not a token estimate. So the caller passes the final
customer-facing response and this module counts its characters, exactly,
with no approximation, no word counting and no rounding.

Why nothing is truncated to fit
-------------------------------
The threshold selects a channel; it never edits content. Correctness of
the customer's information outranks output modality, so a complete menu
that is too long to speak is delivered complete, as text. This is why
`MAX_SPEECH_CHARS` (1200) in services/voice_style.py can no longer clip
anything: a reply is only ever sent as audio at 150 characters or fewer,
which is far below the speech clamp, so `clamp_to_speakable_length()`
cannot trigger on an audio reply.
"""

from dataclasses import dataclass


#: The exact boundary. A reply of exactly this many characters is a
#: voice note; one more character is a text message.
VOICE_RESPONSE_MAX_CHARACTERS = 150

AUDIO = "audio"
TEXT = "text"

INBOUND_AUDIO = "audio"
INBOUND_TEXT = "text"

REASON_INBOUND_TEXT = "inbound_text"
REASON_WITHIN_THRESHOLD = "within_voice_threshold"
REASON_OVER_THRESHOLD = "over_150_chars"
REASON_EMPTY_RESPONSE = "empty_response"


@dataclass(frozen=True)
class ModalityDecision:
    """Why a reply is being sent as audio or as text."""

    selected: str
    reason: str
    response_characters: int
    threshold: int
    inbound: str

    @property
    def use_audio(self) -> bool:
        return self.selected == AUDIO

    def describe(self) -> str:
        """
        One log-safe line.

        Contains no customer content: only the decision, the exact
        length that produced it and the reason.
        """

        return (
            f"inbound={self.inbound} "
            f"response_chars={self.response_characters} "
            f"threshold={self.threshold} "
            f"selected={self.selected} "
            f"reason={self.reason}"
        )


def count_response_characters(response_text) -> int:
    """
    The exact character count of the final customer-facing response.

    `str()` so a non-string reply cannot raise here; length is measured
    in characters, never in words, sentences or tokens.
    """

    return len(str(response_text or ""))


def select_response_modality(
    inbound_was_audio,
    response_text,
):
    """
    Decide audio vs text for one reply.

    `inbound_was_audio` is the modality the customer used, not the
    modality the system would like to use. Text in, text out, always:
    a typed customer is never switched to voice just because TTS
    happens to be available.
    """

    characters = count_response_characters(response_text)

    if not str(response_text or "").strip():

        return ModalityDecision(
            selected=TEXT,
            reason=REASON_EMPTY_RESPONSE,
            response_characters=characters,
            threshold=VOICE_RESPONSE_MAX_CHARACTERS,
            inbound=(
                INBOUND_AUDIO
                if inbound_was_audio
                else INBOUND_TEXT
            ),
        )

    if not inbound_was_audio:

        return ModalityDecision(
            selected=TEXT,
            reason=REASON_INBOUND_TEXT,
            response_characters=characters,
            threshold=VOICE_RESPONSE_MAX_CHARACTERS,
            inbound=INBOUND_TEXT,
        )

    if characters <= VOICE_RESPONSE_MAX_CHARACTERS:

        return ModalityDecision(
            selected=AUDIO,
            reason=REASON_WITHIN_THRESHOLD,
            response_characters=characters,
            threshold=VOICE_RESPONSE_MAX_CHARACTERS,
            inbound=INBOUND_AUDIO,
        )

    return ModalityDecision(
        selected=TEXT,
        reason=REASON_OVER_THRESHOLD,
        response_characters=characters,
        threshold=VOICE_RESPONSE_MAX_CHARACTERS,
        inbound=INBOUND_AUDIO,
    )
