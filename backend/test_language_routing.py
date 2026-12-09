from services.ai.agent import (
    detect_customer_language,
    translate_order_preview_for_customer,
)
from services.ai.language import normalize_language_name


def test_french_and_english_are_first_class_and_can_switch():
    assert detect_customer_language("Bonjour, je voudrais commander une pizza", "English") == "French"
    assert detect_customer_language("I would like to order a pizza please", "French") == "English"


def test_mixed_french_with_borrowed_english_words_stays_french():
    assert detect_customer_language("jveux some pizza bro", "English") == "French"


def test_french_greeting_switches_from_english():
    assert detect_customer_language("bonjour", "English") == "French"


def test_ambiguous_acknowledgement_preserves_existing_language():
    assert detect_customer_language("ok", "French") == "French"
    assert detect_customer_language("yes", "French") == "French"


def test_menu_only_words_do_not_force_language_switch():
    assert detect_customer_language("pizza burger lemonade", "French") == "French"


def test_english_sentence_with_french_greeting_word_stays_english():
    assert detect_customer_language("wesh what y'all got?", "French") == "English"


def test_language_aliases_resolve_to_canonical_display_names():
    assert normalize_language_name("fr") == "French"
    assert normalize_language_name("fr-FR") == "French"
    assert normalize_language_name("FR_ca") == "French"
    assert normalize_language_name("français") == "French"
    assert normalize_language_name("en-US") == "English"
    assert normalize_language_name("EN_gb") == "English"


def test_ambiguous_message_preserves_canonicalized_language_fallback():
    assert detect_customer_language("ok", "fr-FR") == "French"
    assert detect_customer_language("yes", "en-GB") == "English"


def test_french_contextual_order_sentence_is_detected_as_french():
    assert detect_customer_language("Je vais prendre ça", "English") == "French"


def test_order_preview_translator_normalizes_regional_language_aliases():
    assert translate_order_preview_for_customer(
        ["Your order:", "Total: 1,000 FCFA"],
        "fr-CA",
    ) == ["Votre commande :", "Total : 1,000 FCFA"]
