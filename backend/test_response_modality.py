"""
The voice/text modality rule, tested as a contract.

The rule under test:

    inbound text                              -> text
    inbound audio, response <= 150 characters -> audio
    inbound audio, response >  150 characters -> text

The failures these tests exist to prevent are real ones that already
happened:

  * a full restaurant menu spoken as one voice note, because audio was
    chosen by inbound modality alone and never by content length;
  * a typed customer switched to voice;
  * a long reply clipped to fit the audio budget, which silently hides
    menu items from the customer;
  * a boundary that is off by one, so 150-character and 151-character
    replies take different paths depending on an inclusive/exclusive
    comparison somewhere else in the stack.
"""

import pytest

from services.response_modality import (
    AUDIO,
    INBOUND_AUDIO,
    INBOUND_TEXT,
    REASON_EMPTY_RESPONSE,
    REASON_INBOUND_TEXT,
    REASON_OVER_THRESHOLD,
    REASON_WITHIN_THRESHOLD,
    TEXT,
    VOICE_RESPONSE_MAX_CHARACTERS,
    count_response_characters,
    select_response_modality,
)


THRESHOLD = 150


def _select(inbound_was_audio, text):
    return select_response_modality(
        inbound_was_audio=inbound_was_audio,
        response_text=text,
    )


# ---------------------------------------------------------
# THE THRESHOLD ITSELF
# ---------------------------------------------------------


def test_the_threshold_is_150():
    """
    The documented boundary, pinned. Changing this value is a product
    decision, not a refactor, so it gets its own assertion.
    """

    assert VOICE_RESPONSE_MAX_CHARACTERS == THRESHOLD


@pytest.mark.parametrize("length", [1, 2, 50, 149, 150])
def test_a_short_voice_reply_is_audio(length):
    """
    A voice turn answered with a short reply stays a voice note. The
    user is talking, so they are answered in kind.
    """

    decision = _select(True, "a" * length)

    assert decision.selected == AUDIO
    assert decision.use_audio is True
    assert decision.reason == REASON_WITHIN_THRESHOLD
    assert decision.response_characters == length
    assert decision.inbound == INBOUND_AUDIO


@pytest.mark.parametrize("length", [151, 152, 500, 5000])
def test_a_long_voice_reply_is_text(length):
    """
    A voice turn answered with a long reply becomes text. This is the
    rule that stops a full menu being read aloud as a wall of speech.
    """

    decision = _select(True, "a" * length)

    assert decision.selected == TEXT
    assert decision.use_audio is False
    assert decision.reason == REASON_OVER_THRESHOLD
    assert decision.response_characters == length


def test_exactly_150_characters_is_audio_and_151_is_text():
    """
    The boundary itself, both sides, in one test.

    An off-by-one here is invisible in every other test in this file:
    every other length is comfortably inside or outside the rule.
    """

    at_boundary = _select(True, "a" * 150)
    past_boundary = _select(True, "a" * 151)

    assert at_boundary.response_characters == 150
    assert at_boundary.selected == AUDIO
    assert past_boundary.response_characters == 151
    assert past_boundary.selected == TEXT


# ---------------------------------------------------------
# TEXT INBOUND IS ALWAYS TEXT
# ---------------------------------------------------------


@pytest.mark.parametrize("length", [1, 150, 151, 4000])
def test_a_typed_customer_is_never_answered_with_voice(length):
    """
    Voice is a response to being spoken to, not a default. A typed
    customer receives text no matter how short or long the reply is.
    """

    decision = _select(False, "a" * length)

    assert decision.selected == TEXT
    assert decision.reason == REASON_INBOUND_TEXT
    assert decision.inbound == INBOUND_TEXT


# ---------------------------------------------------------
# NOTHING IS EDITED TO FIT
# ---------------------------------------------------------


def test_a_long_reply_is_never_shortened_to_fit_the_threshold():
    """
    The threshold chooses a channel. It must never touch content.

    A long reply that was truncated to 150 characters to make it
    "speakable" would hide menu items from a customer who asked for the
    menu. So the decision reports the original length, and the caller's
    text still has to be the original text.
    """

    menu = (
        "Notre menu du jour : Pizza Margherita 5,00 EUR, "
        "Pizza Regina 7,50 EUR, Pizza Quattro Formaggi 8,00 EUR, "
        "Tiramisu maison 4,00 EUR, Bruschetta tomate 3,50 EUR, "
        "Salade César 6,00 EUR."
    )
    original = menu

    decision = _select(True, menu)

    assert len(menu) > THRESHOLD
    assert decision.selected == TEXT
    assert decision.response_characters == len(original)
    assert original == menu, "the input string was mutated"


def test_a_long_reply_is_not_edited_in_place_either():
    """
    Strings are immutable, so truncation can only hide if it produces a
    new value the caller then sends. The selector returns a decision, not
    text, which is precisely why it cannot truncate by accident.
    """

    long_reply = "b" * 400

    decision = _select(True, long_reply)

    assert not hasattr(decision, "text")
    assert long_reply == "b" * 400


def test_character_counting_is_exact_not_estimated():
    """
    The count is the number of characters in the final response, with no
    word or token approximation, because the customer's information is
    what has to be preserved.
    """

    assert count_response_characters("") == 0
    assert count_response_characters("abc") == 3
    assert count_response_characters("a" * 150) == 150
    assert count_response_characters(None) == 0

    mixed = "5,00 EUR - 4 items (3 + 1)"
    assert count_response_characters(mixed) == len(mixed)


# ---------------------------------------------------------
# DEFENSIVE CASES
# ---------------------------------------------------------


@pytest.mark.parametrize("blank", ["", "   ", "\n", "\t  \n"])
def test_an_empty_reply_is_never_sent_as_audio(blank):
    """
    There is nothing to speak. A voice note would be a silent message
    that looks like a broken bot.
    """

    decision = _select(True, blank)

    assert decision.selected == TEXT
    assert decision.reason == REASON_EMPTY_RESPONSE


def test_the_decision_is_immutable():
    """
    The decision is a fact about one turn and nothing may revise it
    downstream.
    """

    decision = _select(True, "a" * 200)

    with pytest.raises(Exception):
        decision.selected = AUDIO


def test_describe_reports_the_decision_without_the_content():
    """
    The log line must make the decision auditable, and must not
    reproduce the customer's message inside it.
    """

    decision = _select(True, "a" * 400)
    line = decision.describe()

    assert "selected=text" in line
    assert "response_chars=400" in line
    assert "threshold=150" in line
    assert "reason=over_150_chars" in line
    assert "aaaa" not in line

    audio_line = _select(True, "Bonjour").describe()

    assert "selected=audio" in audio_line
    assert "inbound=audio" in audio_line

    text_line = _select(False, "Bonjour").describe()

    assert "selected=text" in text_line
    assert "inbound=text" in text_line
    assert "reason=inbound_text" in text_line


# ---------------------------------------------------------
# WHY 150 IS SAFE FOR SPEECH
# ---------------------------------------------------------


def test_the_speech_clamp_can_never_trigger_on_an_audio_reply():
    """
    `prepare_for_speech()` clips very long replies for listening. If that
    clamp were reachable on the audio path, a long reply could be spoken
    partially.

    It is unreachable by construction: audio is only selected at 150
    characters or fewer, and the speech clamp sits far above that. This
    test pins the relationship so nobody lowers the clamp without
    noticing that voice replies can now be clipped.
    """

    from services.voice_style import MAX_SPEECH_CHARS

    assert MAX_SPEECH_CHARS > VOICE_RESPONSE_MAX_CHARACTERS

    longest_audio_reply = "a" * VOICE_RESPONSE_MAX_CHARACTERS

    from services.voice_style import prepare_for_speech

    speech_text, truncated = prepare_for_speech(
        longest_audio_reply,
    )

    assert truncated is False
    assert speech_text == longest_audio_reply


def test_the_rule_holds_for_a_menu_of_every_real_length():
    """
    Sanity check across the range a real menu occupies. Whichever side
    of 150 a menu lands on, the item count is never affected.
    """

    for item_count in range(1, 40):
        menu = " | ".join(f"Item {index}" for index in range(item_count))

        decision = _select(True, menu)

        if len(menu) <= THRESHOLD:
            assert decision.selected == AUDIO
        else:
            assert decision.selected == TEXT

        assert decision.response_characters == len(menu)
