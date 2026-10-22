"""
Canonical deterministic full-menu intent.

A customer asking to see the menu is asking for the whole currently
available menu of that business. Before this module existed the same
decision was made in several places from several slightly different
phrase lists:

    * classify_message_fast()         -> FAST_MENU_PHRASES (English only)
    * tool_search_menu()             -> full_menu_phrases (multilingual)
    * resolve_contextual_menu_query() -> an unrelated trigger list

So one sentence could return a single item and another the whole menu,
depending on which list matched first. "Show me the menu" contains the
contextual trigger "show me", so it was answered with one fuzzy match
before the full-menu branch was ever reached, while "Bonjour, je
voudrais voir le menu." reached that branch. Voice made it worse: a
transcript is short, lowercase and unpunctuated.

There is now exactly one implementation, is_full_menu_request(), used
by every deterministic menu-routing path. It is deliberately
deterministic: no model, no network, no conversation history and no
customer preference memory. The answer depends on the customer's words
and on nothing else.
"""

import logging
import re
import unicodedata


logger = logging.getLogger(__name__)


def strip_accents(value):
    """
    Fold accented characters onto their ASCII base letters.

    The same word reaches this code as "menu", "menú", "menù" and
    "menyu" depending on which language produced it, and customers type
    all of them. Folding removes the need to keep an accented duplicate
    of every phrase.
    """

    decomposed = unicodedata.normalize(
        "NFKD",
        str(value or ""),
    )

    return "".join(
        character
        for character in decomposed
        if not unicodedata.combining(character)
    )


def normalize_menu_text(value):
    """
    Normalize conversational text for full-menu intent matching.

    Lowercase, accent-insensitive, punctuation-insensitive and
    whitespace-normalized. Apostrophes, hyphens and elisions are
    separated rather than deleted, so "qu'est-ce" becomes
    "qu est ce" and still matches the written phrase.
    """

    text = strip_accents(value).lower()

    text = re.sub(
        r"[^\w\s]",
        " ",
        text,
    )

    text = re.sub(
        r"\s+",
        " ",
        text,
    )

    return text.strip()


def text_for_log(message):
    """Collapse a customer message into one safe log line."""

    return " ".join(
        str(message or "").split()
    )[:160]


# ============================================================
# CANONICAL FULL-MENU TABLES
# ============================================================
#
# The production multilingual phrase table, moved here unchanged and
# folded once at import time. Folding collapses the accented
# duplicates ("muéstrame el menú" and "muestrame el menu") into one
# canonical spelling instead of maintaining both.


def _folded(values):
    """Normalize, deduplicate and freeze a phrase table."""

    return tuple(
        dict.fromkeys(
            normalized
            for normalized in (
                normalize_menu_text(value)
                for value in values
            )
            if normalized
        )
    )


_RAW_FULL_MENU_PHRASES = (
        # English
        "menu",
        "show menu",
        "show me the menu",
        "show me your menu",
        "send me the menu",
        "send me your menu",
        "give me the menu",
        "give me your menu",
        "view menu",
        "see menu",
        "see the menu",
        "what is on the menu",
        "what's on the menu",
        "whats on the menu",
        "what do you have",
        "what do you guys have",
        "what food do you have",
        "what foods do you have",
        "what food do you guys have",
        "what foods do you guys have",
        "what do you serve",
        "what you got",
        "what've you got",
        "what have you got",
        "what yall got",
        "what y'all got",
        "what you guys got",
        "what yall got for food",
        "what y'all got for food",
        "what you got for food",
        "what you guys got for food",
        "whatcha got",
        "what are you guys serving",
        "what's good",
        "whats good",
        "what's good here",
        "whats good here",
        "list menu",
        "list the menu",
        "available menu",
        "full menu",

        # French
        "voir le menu",
        "voir votre menu",
        "voir ton menu",
        "je peux voir le menu",
        "je peux voir votre menu",
        "je peux voir ton menu",
        "puis je voir le menu",
        "puis-je voir le menu",
        "montrez moi le menu",
        "montrez-moi le menu",
        "montre moi le menu",
        "montre-moi le menu",
        "montrez votre menu",
        "montre votre menu",
        "donnez moi le menu",
        "donnez-moi le menu",
        "donnez votre menu",
        "quel est le menu",
        "qu est ce qu il y a au menu",
        "qu'est ce qu'il y a au menu",
        "qu'est-ce qu'il y a au menu",
        "que proposez vous",
        "que proposez-vous",
        "qu est ce que vous avez",
        "qu'est-ce que vous avez",
        "que servez vous",
        "que servez-vous",
        "je voudrais voir le menu",
        "je veux voir le menu",

        # Casual French / mixed
        "t as quoi",
        "t'as quoi",
        "tu as quoi",
        "t as quoi comme",
        "t'as quoi comme",
        "tu as quoi comme",
        "vous avez quoi",
        "vous avez quoi comme",
        "qu est ce que t as",
        "qu'est-ce que t'as",
        "qu est ce que tu as",
        "qu'est-ce que tu as",
        "c quoi comme",
        "c'est quoi comme",
        "c quoi comme food",
        "c'est quoi comme food",
        "quoi comme food",
        "quoi comme bouffe",
        "wesh t as quoi",
        "wesh t'as quoi",
        "wesh tu as quoi",
        "wesh vous avez quoi",
        "wech t as quoi",
        "wech t'as quoi",
        "wesh t as quoi comme food",
        "wesh t'as quoi comme food",
        "wesh t as quoi comme bouffe",
        "wesh t'as quoi comme bouffe",
        "t as quoi comme food",
        "t'as quoi comme food",
        "t as quoi comme bouffe",
        "t'as quoi comme bouffe",
        "vous avez quoi comme food",
        "vous avez quoi comme bouffe",
        "tu proposes quoi",
        "tu proposes quoi comme food",
        "vous proposez quoi",
        "vous proposez quoi comme food",

        # Spanish
        "ver el menu",
        "ver su menu",
        "puedo ver el menu",
        "puedo ver su menu",
        "muestreme el menu",
        "muéstrame el menú",
        "dame el menu",
        "dame el menú",
        "cual es el menu",
        "cuál es el menú",
        "que tienen",
        "qué tienen",

        # Portuguese
        "ver o menu",
        "ver seu menu",
        "posso ver o menu",
        "posso ver seu menu",
        "mostre o menu",
        "mostre-me o menu",
        "me mostre o menu",
        "me dê o menu",
        "me de o menu",
        "qual é o menu",
        "o que vocês têm",
        "o que voces tem",

        # German
        "zeig mir das menü",
        "zeige mir das menü",
        "kann ich das menü sehen",
        "kann ich eure speisekarte sehen",
        "was habt ihr",
        "was gibt es auf der speisekarte",

        # Italian
        "mostrami il menu",
        "fammi vedere il menu",
        "posso vedere il menu",
        "qual è il menu",
        "cosa avete",
        "cosa avete nel menu",

        # Swahili
        "onyesha menyu",
        "nionyeshe menyu",
        "naweza kuona menyu",
        "naweza kuona menu",
        "nipe menyu",
        "mna nini",

    # ------------------------------------------------------------
    # Additional French phrasings. The table above already had
    # "je veux voir le menu" and "je voudrais voir le menu"; these
    # say the same thing with a possessive pronoun, an imperative,
    # or without the leading verb.
    # ------------------------------------------------------------
    "je voudrais voir votre menu",
    "je voudrais voir ton menu",
    "je veux voir votre menu",
    "je veux voir ton menu",
    "je voudrais le menu",
    "je veux le menu",
    "je voudrais avoir le menu",
    "je peux avoir le menu",
    "afficher le menu",
    "affichez le menu",
    "afficher votre menu",
    "affichez votre menu",
    "afficher moi le menu",
    "affichez moi le menu",
    "lister le menu",
    "listez le menu",
    "donne moi le menu",
    "donne le menu",
    "donne moi votre menu",
    "donnez moi votre menu",
    "montre moi votre menu",
    "montrez moi votre menu",
    "montre le menu",
    "qu est ce qu il y a sur le menu",
    "qu est ce qu il y a sur votre menu",
    "il y a quoi au menu",
    "il y a quoi dans le menu",
    "il y a quoi sur le menu",
    "qu est ce que vous proposez",
    "qu est ce que vous proposez comme",
    "vous proposez quoi",
    "la carte",
    "la carte des plats",
    "la carte des menus",
    "la carte du restaurant",
    "menu complet",
    "le menu complet",
    "la carte complete",
    "tous les plats",
    "la liste des plats",
    "liste des plats",

    # ------------------------------------------------------------
    # Additional English phrasings.
    # ------------------------------------------------------------
    "can i get the menu",
    "can i have the menu",
    "could i see the menu",
    "could you send me the menu",
    "i want the menu",
    "i would like the menu",
    "i want to see the menu",
    "i would like to see the menu",
    "id like to see the menu",
    "let me see the menu",
    "please show me the menu",
    "please send the menu",
    "show the full menu",
    "show me everything you have",
    "what are your specials",
)

FULL_MENU_PHRASES = _folded(
    _RAW_FULL_MENU_PHRASES
)

MENU_WORDS = _folded((
    "menu",
    "menú",
    "menü",
    "menyu",
    "speisekarte",
))

BROAD_MENU_PATTERNS = tuple(
    pattern
    for pattern in (
        r"\bwhat\s+(?:do\s+you|you)\s+(?:guys\s+)?(?:have|got)\b",
        r"\bwhat\s+(?:food|foods)\s+(?:do\s+you|you)\s+(?:guys\s+)?(?:have|got)\b",
        r"\bwhat\s+(?:are\s+you\s+)?serv(?:e|ing)\b",
        r"\bwhatcha\s+got\b",
        r"\bwhat(?:'s|s)\s+good(?:\s+here)?\b",
        r"\bwesh\s+(?:bro\s+|fr[eé]rot\s+)?t[' ]?as\s+quoi\b",
        r"\bwech\s+(?:bro\s+|fr[eé]rot\s+)?t[' ]?as\s+quoi\b",
        r"\bt[' ]?as\s+quoi\s+comme\s+(?:food|bouffe)\b",
        r"\btu\s+as\s+quoi\s+comme\s+(?:food|bouffe)\b",
        r"\bvous\s+avez\s+quoi\s+comme\s+(?:food|bouffe)\b",
        r"\bc[' ]?est\s+quoi\s+comme\s+(?:food|bouffe)\b",
        r"\bc\s+quoi\s+comme\s+(?:food|bouffe)\b",

        # French broad wording that carries no menu noun at all.
        r"\bqu\s+est\s+ce\s+(?:que\s+)?vous\s+avez\b",
        r"\bqu\s+est\s+ce\s+(?:que\s+)?vous\s+proposez\b",
        r"\bvous\s+avez\s+quoi\b",
        r"\bil\s+y\s+a\s+quoi\b",
        r"\bqu\s+y\s+a\s+t\s+il\b",
        r"\bque\s+proposez\s+vous\b",

        # English.
        r"\bwhat\s+(?:can|may)\s+i\s+see\b",
        r"\bwhat\s+(?:can|may)\s+we\s+see\b",
        r"\bwhat\s+(?:items|dishes)\s+do\s+you\s+have\b",
        r"\btell\s+me\s+about\s+your\s+(?:menu|dishes|food)\b",
    )
    if pattern
)

# Verbs that mean "present the whole list". Only ever used together
# with a menu word, so they cannot swallow a specific-item request.
FULL_MENU_MARKERS = _folded((
    "show",
    "see",
    "view",
    "send",
    "give",
    "list",
    "afficher",
    "affichez",
    "lister",
    "listez",
    "voir",
    "montre",
    "montrez",
    "donne",
    "donnez",
    "propose",
    "proposez",
    "what",
    "quoi",
    "zeig",
    "zeige",
    "mostrami",
    "mostre",
    "onyesha",
    "nionyeshe",
    "nipe",
))

# A request for exactly one category must never be answered with the
# whole menu, even when the sentence also contains a broad phrase.
SPECIFIC_CATEGORY_PATTERNS = tuple(
    pattern
    for pattern in (
        r"\b(?:t[' ]?as|tu\s+as|vous\s+avez)\s+quoi\s+comme\s+"
        r"(?!food\b|bouffe\b|plats?\b)(.+)$",
        r"\b(?:show|list|see)\s+(?:me\s+)?(?:the\s+|your\s+)?"
        r"(?:all\s+)?(?:your\s+)?\w+\s+"
        r"(?:pizzas?|burgers?|drinks?|desserts?|salads?|starters?|"
        r"mains?|boissons?|salades?)\b",
        r"\bquelles?\s+(?:pizzas?|boissons?|desserts?|salades?)\b",
        r"\bwhat\s+(?:pizzas?|burgers?|drinks?|desserts?|salads?)\b",
    )
    if pattern
)


def is_specific_menu_request(text):
    """
    True when the customer asked for one category, not the menu.

    Kept separate so callers can log the distinction and so precedence
    is explicit at the one place that applies it.
    """

    return any(
        re.search(
            pattern,
            text,
            re.IGNORECASE,
        )
        for pattern in SPECIFIC_CATEGORY_PATTERNS
    )


def full_menu_intent_detail(message):
    """
    Decide full-menu intent and report why.

    Returns (is_full_menu, reason). The reason is a short log-safe
    token, so a routing decision can be audited without logging
    anything beyond the customer's own message.
    """

    text = normalize_menu_text(message)

    if not text:
        return False, "empty"

    if is_specific_menu_request(text):
        return False, "specific_category"

    if any(
        phrase in text
        for phrase in FULL_MENU_PHRASES
    ):
        return True, "phrase"

    for pattern in BROAD_MENU_PATTERNS:

        if re.search(pattern, text):
            return True, "broad_pattern"

    if (
        any(
            word in text
            for word in MENU_WORDS
        )
        and any(
            marker in text
            for marker in FULL_MENU_MARKERS
        )
    ):
        return True, "menu_word_and_marker"

    return False, "no_match"


def is_full_menu_request(message):
    """
    The one canonical deterministic full-menu intent check.

    True means the customer asked to see or list the menu, so the
    complete currently available menu for that business is the correct
    answer. False is not a rejection: it only means the normal
    specific-item or category path should handle the message.
    """

    is_full_menu, reason = full_menu_intent_detail(message)

    logger.info(
        "[MENU ROUTER] transcript=%s intent=%s reason=%s",
        text_for_log(message),
        "full_menu" if is_full_menu else "specific",
        reason,
    )

    return is_full_menu
