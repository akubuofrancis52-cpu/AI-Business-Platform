from services.ai.agent import detect_customer_language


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
