import pytest

from services.ai.conversation_state import is_ambiguous_followup


@pytest.mark.parametrize("message", [
    "Two, please.", "That one.", "Same as last time.", "Make it bigger.",
    "Yes, do that.", "The usual.", "One more.", "Change it.",
    "I will take that.", "Can you do it like before?",
    "Deux, s’il vous plaît.", "Celui-là.", "Comme la dernière fois.",
    "Faites-le plus grand.", "Oui, faites ça.", "Comme d’habitude.",
    "Encore un.", "Changez-le.", "Je vais prendre ça.",
    "Vous pouvez faire comme avant ?",
])
def test_ambiguous_followups_are_marked_context_dependent(message):
    assert is_ambiguous_followup(message) is True


@pytest.mark.parametrize("message", [
    "I want two chicken shawarmas.",
    "Please add a mango juice.",
    "Show me the menu.",
    "Je voudrais deux shawarmas au poulet.",
    "Ajoutez un jus de mangue.",
])
def test_explicit_requests_are_not_marked_ambiguous(message):
    assert is_ambiguous_followup(message) is False

from types import SimpleNamespace

from services.ai.conversation_state import (
    parse_quantity_only_reply,
    resolve_quantity_reply_from_history,
)


@pytest.mark.parametrize("message, expected", [
    ("Two, please.", 2), ("3", 3), ("five", 5),
    ("Deux, s’il vous plaît.", 2), ("quatre", 4),
])
def test_quantity_only_reply_parser(message, expected):
    assert parse_quantity_only_reply(message) == expected


@pytest.mark.parametrize("message", [
    "two shawarmas", "make it two", "that one", "same as last time",
    "six", "zero", "change it",
])
def test_quantity_only_reply_parser_rejects_non_bare_or_unsafe_values(message):
    assert parse_quantity_only_reply(message) is None


def test_quantity_reply_resolves_only_after_explicit_quantity_question():
    menu = [SimpleNamespace(id=1, name="Signature Lebanese Shawarma")]
    history = [
        {"message": "I want a Signature Lebanese Shawarma", "response": "How many Signature Lebanese Shawarmas would you like?"}
    ]
    resolved = resolve_quantity_reply_from_history("Two, please", history, menu)
    assert resolved == {"id": 1, "name": "Signature Lebanese Shawarma", "quantity": 2}


def test_quantity_reply_does_not_guess_when_multiple_menu_items_in_context():
    menu = [
        SimpleNamespace(id=1, name="Signature Lebanese Shawarma"),
        SimpleNamespace(id=2, name="Mango Juice"),
    ]
    history = [
        {"message": "I want a Signature Lebanese Shawarma and Mango Juice", "response": "How many would you like?"}
    ]
    assert resolve_quantity_reply_from_history("Two, please", history, menu) is None


def test_quantity_reply_requires_assistant_quantity_prompt():
    menu = [SimpleNamespace(id=1, name="Signature Lebanese Shawarma")]
    history = [
        {"message": "I want a Signature Lebanese Shawarma", "response": "Would you like to add fries?"}
    ]
    assert resolve_quantity_reply_from_history("Two, please", history, menu) is None


from services.ai.conversation_state import is_contextual_acceptance


@pytest.mark.parametrize("message", [
    "I will take that.", "That one.", "Yes, do that.",
    "Celui-là.", "Oui, faites ça.", "Je vais prendre ça.",
])
def test_contextual_acceptance_variants_are_eligible_for_single_offer_resolution(message):
    assert is_contextual_acceptance(message) is True
