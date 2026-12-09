import re
import logging

logger = logging.getLogger(__name__)

def clean_text(value):
    if value is None:
        return ""
    return str(value).strip()

def normalize_text(value):
    text = clean_text(value).lower()
    text = re.sub(r"(?<=\w)['’](?=\w)", "", text)
    text = re.sub(r"[^\w\s]", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def normalize_language_name(language, fallback="English"):
    """Return one canonical display name for common language aliases.

    Customer language state and routing use stable names (for example,
    ``French`` rather than a mixture of ``fr``, ``fr-FR``, and ``French``).
    Unknown language names are preserved so additional locales remain usable.
    """
    value = clean_text(language) or clean_text(fallback) or "English"
    key = value.casefold().replace("_", "-")
    aliases = {
        "english": "English",
        "en": "English",
        "en-us": "English",
        "en-gb": "English",
        "anglais": "English",
        "french": "French",
        "fr": "French",
        "fr-fr": "French",
        "fr-ca": "French",
        "fr-be": "French",
        "français": "French",
        "francais": "French",
        "spanish": "Spanish",
        "es": "Spanish",
        "es-es": "Spanish",
        "es-mx": "Spanish",
        "español": "Spanish",
        "espanol": "Spanish",
        "portuguese": "Portuguese",
        "pt": "Portuguese",
        "pt-pt": "Portuguese",
        "pt-br": "Portuguese",
        "italian": "Italian",
        "it": "Italian",
        "it-it": "Italian",
        "german": "German",
        "de": "German",
        "de-de": "German",
    }
    if key in aliases:
        return aliases[key]

    # Canonicalize regional variants of supported language codes.
    primary_code = key.split("-", 1)[0]
    code_aliases = {
        "en": "English",
        "fr": "French",
        "es": "Spanish",
        "pt": "Portuguese",
        "it": "Italian",
        "de": "German",
    }
    return code_aliases.get(primary_code, value)


def detect_customer_language(message, fallback="English"):
    """
    Detect the customer's language without making another AI/API call.

    Strategy:
    - Preserve the existing language for empty or genuinely ambiguous
      short messages.
    - Use a very small set of unmistakable greetings for short messages
      where statistical detection is unreliable.
    - For meaningful text, use langdetect confidence rather than blindly
      trusting its first result.
    - This allows natural language switching between turns.
    """
    message = clean_text(message)

    fallback = normalize_language_name(fallback)

    if not message:
        return fallback

    normalized = normalize_text(message)

    # A few extremely distinctive one-word greetings are unreliable for
    # statistical language detection, so handle only these cases directly.
    greeting_languages = {
        "bonjour": "French",
        "bonsoir": "French",
        "hola": "Spanish",
        "olá": "Portuguese",
        "ciao": "Italian",
        "hallo": "German",
        "hello": "English",
    }

    if normalized in greeting_languages:
        return greeting_languages[normalized]

    # Very short text is often ambiguous ("yes", "ok", "hi", "fine", etc.).
    # Keep the established customer language unless the text contains enough
    # linguistic information to make a reliable switch.
    words = normalized.split()

    # Strong linguistic signals are useful for short but meaningful
    # sentences where statistical detection can be unstable.
    strong_language_patterns = {
        "French": {
            "je", "j", "vous", "tu", "nous", "avec", "pour", "dans",
            "une", "des", "les", "est", "suis", "sont", "vais", "veux",
            "voudrais", "peux", "pouvez", "comment", "allez", "bien",
            "merci", "commande", "commander", "menu", "prix",
        },
        "English": {
            "i", "you", "we", "with", "for", "the", "a", "an", "is",
            "am", "are", "was", "were", "can", "could", "would", "want",
            "would", "like", "what", "how", "where", "please", "thanks",
            "thank", "order", "menu", "price",
        },
        "Spanish": {
            "yo", "tú", "usted", "nosotros", "para", "con", "una", "los",
            "las", "quiero", "puedo", "puede", "cómo", "gracias",
            "pedido", "pedir", "menú", "precio",
        },
        "Portuguese": {
            "eu", "você", "vocês", "nós", "para", "com", "uma", "os",
            "as", "quero", "posso", "pode", "como", "obrigado", "obrigada",
            "pedido", "pedir", "menu", "preço",
        },
        "Italian": {
            "io", "tu", "lei", "noi", "con", "per", "una", "il", "la",
            "voglio", "posso", "può", "come", "grazie", "ordine", "ordinare",
            "menu", "prezzo",
        },
        "German": {
            "ich", "du", "sie", "wir", "mit", "für", "eine", "der", "die",
            "das", "möchte", "kann", "wie", "danke", "bestellung", "bestellen",
            "speisekarte", "preis",
        },
    }

    # Count distinctive words rather than relying on a single token.
    # This is deliberately conservative so common words such as "menu",
    # "order", or "yes" do not cause an accidental language switch.
    if len(words) >= 2:
        signal_scores = {
            language_name: sum(
                1 for word in words
                if word in signals
            )
            for language_name, signals in strong_language_patterns.items()
        }

        strongest_language = max(
            signal_scores,
            key=signal_scores.get,
            default=None,
        )

        strongest_score = (
            signal_scores.get(strongest_language, 0)
            if strongest_language
            else 0
        )

        if strongest_language and strongest_score >= 2:
            return strongest_language

    # ========================================================
    # CONVERSATIONAL FRENCH / ENGLISH OVERRIDES
    # ========================================================
    # langdetect is useful for normal prose but unreliable for
    # short WhatsApp messages, slang, mixed language, and menu
    # vocabulary. Handle those cases before statistical detection.

    french_chat_patterns = (
        "j'ai ",
        "j ai ",
        "jveux",
        "j'veux",
        "je veux",
        "jvoudrais",
        "j'voudrais",
        "je voudrais",
        "j'aimerais",
        "j aimerais",
        "je prends",
        "jprends",
        "j'prends",
        "je vais",
        "jvais",
        "j'vais",
        "tu ",
        "t'as ",
        "t as ",
        "t'es ",
        "t es ",
        "vous ",
        "nous ",
        "c quoi",
        "c'est quoi",
        "c est quoi",
        "quoi",
        "comme ",
        "avec ",
        "sans ",
        "pour ",
        "dans ",
        "une ",
        "un ",
        "des ",
        "les ",
        "du ",
        "de la ",
        "au ",
        "aux ",
        "frère",
        "frere",
        "frérot",
        "frerot",
        "wesh",
        "wech",
        "mdr",
        "ptdr",
        "stp",
        "svp",
        "merci",
        "dalle",
        "faim",
        "conseilles",
        "conseil",
        "donne moi",
        "donne-moi",
        "mets moi",
        "mets-moi",
        "ajoute",
        "rajoute",
        "enlève",
        "enleve",
        "retire",
        "supprime",
    )

    english_chat_patterns = (
        "i ",
        "i'm ",
        "im ",
        "i'd ",
        "id ",
        "i'll ",
        "ill ",
        "i want ",
        "i'd like ",
        "id like ",
        "i would ",
        "i need ",
        "what ",
        "what's ",
        "whats ",
        "where ",
        "when ",
        "how ",
        "can you ",
        "could you ",
        "do you ",
        "would you ",
        "please ",
        "give me ",
        "get me ",
        "add ",
        "remove ",
        "take off ",
        "show me ",
        "tell me ",
        "recommend ",
        "what do you recommend",
        "what's good",
        "whats good",
        "what y'all",
        "what you got",
        "what do you guys",
        "put me on",
        "bro ",
        "yo ",
        "yoo ",
        "fam ",
        "gang ",
        "twin ",
        "twan ",
        "ngl ",
        "idk ",
        "imo ",
        "tbh ",
        "rn ",
        "lol",
        "lmao",
        "lmfao",
    )

    french_chat_hits = sum(
        1
        for pattern in french_chat_patterns
        if pattern in normalized
    )

    english_chat_hits = sum(
        1
        for pattern in english_chat_patterns
        if pattern in normalized
    )

    # French grammatical structure gets priority over borrowed
    # English slang. This handles:
    #   "j'ai la dalle bro"
    #   "jveux some pizza bro"
    #   "j'ai la dalle put me on"
    #   "wesh frérot t'as quoi comme food?"
    if french_chat_hits >= 2:
        return "French"

    # "wesh what y'all got?" is structurally English despite
    # containing the French/Francophone greeting "wesh".
    if english_chat_hits >= 2 and english_chat_hits > french_chat_hits:
        return "English"

    # A standalone Francophone greeting/slang word can prefix an otherwise
    # clearly English sentence (for example, "wesh what y'all got?").
    # Do not let that single greeting override the sentence structure.
    if (
        french_chat_hits == 1
        and "wesh" in normalized
        and english_chat_hits >= 1
    ):
        return "English"

    # One unmistakable French structural marker is enough when
    # the competing signal is only a borrowed English address
    # word such as "bro".
    french_structural_patterns = (
        "j'ai ",
        "j ai ",
        "jveux",
        "j'veux",
        "je veux",
        "jvoudrais",
        "j'voudrais",
        "je voudrais",
        "j'aimerais",
        "j aimerais",
        "tu ",
        "t'as ",
        "t as ",
        "t'es ",
        "t es ",
        "vous ",
        "c quoi",
        "c'est quoi",
        "c est quoi",
        "frère",
        "frere",
        "frérot",
        "frerot",
        "wesh",
        "wech",
        "stp",
        "svp",
        "dalle",
        "faim",
    )

    if any(
        pattern in normalized
        for pattern in french_structural_patterns
    ):
        # Don't let a single Francophone greeting override a clearly
        # English sentence.
        if not (
            english_chat_hits >= 2
            and english_chat_hits > french_chat_hits
        ):
            return "French"

    # Isolated menu vocabulary is not language evidence.
    # Preserve the customer's established language instead of
    # allowing langdetect to turn "pizza" into Italian or
    # "lemonade" into Spanish.
    menu_only_words = {
        "pizza",
        "pizzas",
        "margherita",
        "margheritas",
        "lemonade",
        "lemonades",
        "limonade",
        "limonades",
        "burger",
        "burgers",
        "shawarma",
        "pasta",
        "rice",
        "fries",
        "frites",
        "chicken",
        "poulet",
        "glace",
        "glaces",
        "dessert",
        "desserts",
        "drink",
        "drinks",
        "food",
    }

    if all(
        word in menu_only_words
        for word in words
    ):
        return fallback

    try:
        from langdetect import detect_langs
    except Exception:
        return fallback

    try:
        candidates = detect_langs(message)

        if not candidates:
            return fallback

        best = candidates[0]
        detected_code = best.lang
        confidence = float(best.prob)

        language_map = {
            "en": "English",
            "fr": "French",
            "es": "Spanish",
            "pt": "Portuguese",
            "it": "Italian",
            "de": "German",
        }

        detected_language = language_map.get(detected_code)

        if not detected_language:
            return fallback

        # For a one- or two-word message, require very high confidence before
        # changing the established language.
        if len(words) <= 2:
            if confidence >= 0.95:
                return detected_language
            return fallback

        # Meaningful messages can switch language with a lower confidence
        # threshold because they contain more linguistic evidence.
        if confidence >= 0.80:
            return detected_language

    except Exception:
        logger.debug(
            "Language detection failed; preserving existing language.",
            exc_info=True,
        )

    return fallback
