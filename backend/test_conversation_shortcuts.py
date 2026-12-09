from services.ai.conversation_shortcuts import (
    get_greeting_response,
    get_greeting_variant_response,
    get_local_conversational_response,
)


def test_greeting_shortcuts_preserve_supported_languages_and_english_fallback():
    assert get_greeting_response("hello", "English") == (
        "Hello! How can I help you today?"
    )
    assert get_greeting_response("bonjour", "French") == (
        "Bonjour ! Comment puis-je vous aider ?"
    )
    assert get_greeting_response("hola", "Spanish") == (
        "¡Hola! ¿Cómo puedo ayudarte?"
    )
    assert get_greeting_response("olá", "Portuguese") == (
        "Olá! Como posso ajudá-lo?"
    )
    assert get_greeting_response("ciao", "Italian") == (
        "Ciao! Come posso aiutarti?"
    )
    assert get_greeting_response("hallo", "German") == (
        "Hallo! Wie kann ich Ihnen helfen?"
    )
    assert get_greeting_response("hello", "Unknown") == (
        "Hello! How can I help you today?"
    )
    assert get_greeting_response("not a greeting", "English") is None


def test_long_greeting_variants_are_deterministic():
    assert get_greeting_variant_response("bonjour comment puis je vous aider") == (
        "Bonjour ! Comment puis-je vous aider aujourd’hui ?"
    )
    assert get_greeting_variant_response("hello how can i help you") == (
        "Hello! How can I help you today?"
    )
    assert get_greeting_variant_response("hola como puedo ayudarte") == (
        "¡Hola! ¿Cómo puedo ayudarte hoy?"
    )
    assert get_greeting_variant_response("unrecognized greeting") is None


def test_conversational_acknowledgements_keep_existing_english_and_french_copy():
    assert get_local_conversational_response("im fine") == (
        "I'm glad to hear that! How can I help you today?"
    )
    assert get_local_conversational_response("i'm doing fine thank you") == (
        "Glad to hear it! How can I help you today?"
    )
    assert get_local_conversational_response("je vais bien") == (
        "Ravi de l'entendre ! Comment puis-je vous aider aujourd'hui ?"
    )
    assert get_local_conversational_response("ça va") == (
        "Ça va bien, merci ! Comment puis-je vous aider aujourd'hui ?"
    )
    assert get_local_conversational_response("estoy bien") == (
        "¡Me alegra saberlo! ¿Cómo puedo ayudarte hoy?"
    )
    assert get_local_conversational_response("unknown utterance") is None
