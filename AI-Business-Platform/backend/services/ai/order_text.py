"""
Deterministic text, quantity and phrase grammar used by the canonical
order interpretation layer.

This module is deliberately menu-agnostic:

- It contains NO restaurant-specific product names, categories,
  aliases or prices.
- It only knows about language: how a customer writes a quantity
  (digits or English/French number words) and how they phrase an
  order, an addition, a removal or a quantity assignment.
- Every decision it makes is derived from the message itself, so the
  same grammar is valid for every business on the platform.

The menu itself is business data. It is supplied by the caller and
resolved deterministically against the database (see
services.ai.menu_intelligence.resolve_menu_candidate).
"""

import re
import unicodedata


# ============================================================
# NORMALIZATION
# ============================================================

# A minus sign that opens a number. "give me -2 lemonades" keeps its
# sign, because dropping it would silently turn a request the customer
# never made into a real order line.
#
# The sign is parked on an underscore for the duration of the
# punctuation strip, because an underscore is a word character and
# therefore survives it, and every other hyphen is removed as ordinary
# punctuation. Any underscore the customer typed is parked the same
# way, so "snack_bar" still compares equal to "snack-bar".
_NEGATIVE_QUANTITY_PATTERN = re.compile(
    r"(^|\s)-(\d)"
)

# A minus sign a customer typed with a space after it, as in
# "- 2 lemonades". Only the opening of the phrase is treated this
# way, because a sign in the middle of a phrase is just as likely to be
# a range ("2 - 3 tacos") as a negative, and reading a range backwards
# would be worse than reading it as an unparsed phrase.
SPACED_NEGATIVE_QUANTITY_PATTERN = re.compile(
    r"^\s*-\s*(\d)"
)

_UNDERSCORE_PATTERN = re.compile(
    r"(^|\s)_",
)


def strip_accents(value):
    """
    Fold accented characters onto their base letters.

    "Crème Brûlée" -> "Creme Brulee"
    "Crêpes"       -> "Crepes"

    This is a lossless-enough transformation for matching and it is
    what makes French menu rows match customer messages that omit or
    mangle the accents ("frappe", "crepe", "gateau").
    """

    if not value:
        return ""

    decomposed = unicodedata.normalize(
        "NFD",
        str(value),
    )

    without_marks = "".join(
        character
        for character in decomposed
        if not unicodedata.combining(character)
    )

    return unicodedata.normalize(
        "NFC",
        without_marks,
    )


def normalize_text(value):
    """
    Canonical comparison form for a phrase.

    Lowercase, accent-free, punctuation replaced by a single space,
    whitespace collapsed. Accents matter to a human but never to a
    match, and neither do case or punctuation.

    A minus sign that opens a number is the one exception: "-2
    lemonades" keeps its sign, because dropping it would turn a
    request the customer never made into a real order. A hyphen
    between two words is still just punctuation, so "chicken-and-
    chips" compares as "chicken and chips".
    """

    if value is None:
        return ""

    text = strip_accents(
        str(value)
    ).lower()

    # A minus sign that opens a number is the one exception to
    # punctuation removal: it is kept attached to its digits, so
    # "-2 lemonades" can never be read as "2 lemonades". A hyphen
    # between two words is still punctuation, so "chicken-and-chips"
    # compares as "chicken and chips".
    # An underscore a customer typed is a word separator, not a
    # quantity sign, so it is normalized away first.
    text = _UNDERSCORE_PATTERN.sub(
        r"\1 ",
        text,
    )

    text = _NEGATIVE_QUANTITY_PATTERN.sub(
        lambda match: (
            match.group(1)
            + "_"
            + match.group(2)
        ),
        text,
    )

    text = SPACED_NEGATIVE_QUANTITY_PATTERN.sub(
        lambda match: "_" + match.group(1),
        text,
    )

    text = re.sub(
        r"[^\w\s]",
        " ",
        text,
        flags=re.UNICODE,
    )

    text = re.sub(
        r"\s+",
        " ",
        text,
    )

    return text.replace(
        "_",
        "-",
    ).strip()


def tokenize(value):
    """
    Split a phrase into comparison tokens.
    """

    normalized = normalize_text(value)

    if not normalized:
        return []

    return normalized.split()


# English contractions, re-expanded after punctuation removal turned
# "I'd" into the two tokens "i" and "d". Only grammar, never a menu word.
CONTRACTION_EXPANSIONS = {
    ("i", "d"): ("i", "would"),
    ("i", "ll"): ("i", "will"),
    ("i", "m"): ("i", "am"),
    ("i", "ve"): ("i", "have"),
    ("we", "re"): ("we", "are"),
    ("we", "ll"): ("we", "will"),
    ("let", "s"): ("let", "us"),
    ("it", "s"): ("it", "is"),
    ("that", "s"): ("that", "is"),
    ("do", "n", "t"): ("do", "not"),
    ("does", "n", "t"): ("does", "not"),
    ("can", "t"): ("can", "not"),
    ("don", "t"): ("do", "not"),
}


def merge_contractions(tokens):
    """
    Re-join an English contraction that punctuation removal split.

    "i'd like a burger" -> ["i", "d", "like", ...] ->
    ["i", "would", "like", ...]

    The expansion is applied until the token list is stable so a
    phrase such as "i'll" followed by a further contraction is handled
    in one pass.
    """

    result = list(tokens)
    index = 0

    while index < len(result):

        replaced = False

        for length in (3, 2, 1):
            window = tuple(
                result[index:index + length]
            )

            expansion = CONTRACTION_EXPANSIONS.get(
                window
            )

            if not expansion:
                continue

            result[index:index + length] = list(
                expansion
            )
            replaced = True
            break

        if not replaced:
            index += 1

    return result


# ============================================================
# GENERIC SINGULAR / PLURAL MORPHOLOGY
# ============================================================
#
# No product vocabulary: these are morphological rules that work for
# any English or French noun. Each token is expanded into the set of
# forms it may legitimately stand for, and two tokens match when
# their form sets intersect. That is what makes "lemonades" match
# "Lemonade" and "sandwiches" match "Club Sandwich" without a single
# hardcoded alias.

def token_forms(token):
    """
    Return every surface form a token may legitimately match.

    "fries"      -> {"fries", "frie"}
    "limonades"  -> {"limonades", "limonade", "limonad"}
    "sandwiches" -> {"sandwiches", "sandwiche", "sandwich"}
    "pizzas"     -> {"pizzas", "pizza"}
    "salad"      -> {"salad"}
    """

    if not token:
        return frozenset()

    forms = {token}

    if len(token) > 4 and token.endswith("ies"):
        forms.add(token[:-3] + "y")

    if len(token) > 3 and token.endswith("s"):
        forms.add(token[:-1])

    if len(token) > 4 and token.endswith("es"):
        forms.add(token[:-2])

    if len(token) > 4 and token.endswith("x"):
        forms.add(token[:-1] + "ses")

    return frozenset(forms)


def token_form_set(tokens):
    """
    Union of the forms of every token in a sequence.
    """

    forms = set()

    for token in tokens:
        forms |= token_forms(token)

    return forms


def token_sequence(text):
    """
    Ordered list of form-sets, one per token.
    """

    return [
        token_forms(token)
        for token in tokenize(text)
    ]


# ============================================================
# QUANTITIES
# ============================================================

MIN_QUANTITY = 1
MAX_QUANTITY = 99

NUMBER_WORDS = {
    # English
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "a": 1,
    "an": 1,

    # French
    "un": 1,
    "une": 1,
    "deux": 2,
    "trois": 3,
    "quatre": 4,
    "cinq": 5,
    "six": 6,
    "sept": 7,
    "huit": 8,
    "neuf": 9,
    "dix": 10,
    "onze": 11,
    "douze": 12,
}

# French partitive/indefinite plurals used as an implicit quantity.
IMPLICIT_ONE_WORDS = frozenset(
    {
        "des",
        "de la",
        "du",
        "d",
    }
)

# Tokens that are a quantity only when they introduce a noun phrase.
# "un" and "une" are both the French word for "one" and the article
# "a"/"an", so both readings collapse to exactly one unit.
ARTICLES = frozenset(
    {
        "a",
        "an",
        "the",
        "le",
        "la",
        "les",
        "un",
        "une",
    }
)

# Determiners removed from a candidate before menu resolution.
# "the"/"le"/"la" never change the identity of a product, so
# "the fries" and "fries" must resolve to the same Menu row.
DROPPABLE_DETERMINERS = frozenset(
    {
        "the",
        "le",
        "la",
        "les",
        "l",
    }
)


def is_quantity_token(token):
    """
    Whether a single token can express a quantity.
    """

    if not token:
        return False

    return normalize_text(token) in NUMBER_WORDS


def parse_quantity(value):
    """
    Convert a digit string or an English/French number word into an
    integer, or return None when the value is not a quantity.

    "3"      -> 3
    "two"    -> 2
    "deux"   -> 2
    "a"      -> 1
    "-2"     -> None
    "many"   -> None
    """

    if value is None:
        return None

    if isinstance(value, bool):
        return None

    if isinstance(value, int):
        return value

    if isinstance(value, float):
        if value != int(value):
            return None
        return int(value)

    text = normalize_text(value)

    if not text:
        return None

    # A written number is always a single token. "two three" is not
    # a quantity, it is a mistake, and guessing is not allowed.
    if " " in text:
        return None

    if text.lstrip("-").isdigit():
        return int(text)

    return NUMBER_WORDS.get(text)


def validate_quantity(value):
    """
    Enforce the business rule that an order quantity is a positive,
    plausible integer.

    Zero, negative values, non-numbers and implausible values are
    rejected. A rejected quantity must never be silently replaced by
    1, because that turns "zero burgers" into a real order.
    """

    quantity = parse_quantity(value)

    if quantity is None:
        return None

    if quantity < MIN_QUANTITY:
        return None

    if quantity > MAX_QUANTITY:
        return None

    return quantity


# ============================================================
# POLITENESS AND CONVERSATIONAL FILLER
# ============================================================

POLITE_TOKENS = frozenset(
    {
        "please",
        "pls",
        "stp",
        "svp",
        "plait",
        "merci",
        "merci beaucoup",
        "merci bcp",
        "merci bp",
        "merci d avance",
        "thanks",
        "thank",
        "thank you",
        "voila",
        "welcone",
        "ok",
        "okay",
        "yep",
        "yes",
    }
)

CONVERSATIONAL_PREFIXES = (
    # English / Cameroonian-English WhatsApp lead-ins
    "actually",
    "wait a second",
    "wait a sec",
    "wait",
    "hold on",
    "hey",
    "yo",
    "bro",
    "brother",
    "fam",
    "gang",
    "twin",
    "and also",
    "also",

    # French lead-ins
    "frere",
    "frerot",
    "salut",
    "slt",
    "wesh",
    "wech",
    "coucou",
    "bonjour",
    "bonsoir",

    # Mid-conversation corrections. "Wait, remove the fries." and
    # "Attends, mets-en trois" are corrections to the order already
    # being built, so the interjection is style, not operation.
    "wait",
    "hold on",
    "actually",
    "attends",
    "attendez",
    "attend",
    "oups",
)

CONVERSATIONAL_PREFIX_SEQUENCES = tuple(
    tuple(prefix.split())
    for prefix in CONVERSATIONAL_PREFIXES
)


def strip_conversational_prefixes(tokens):
    """
    Remove leading filler words ("frere ajoute une lemonade" ->
    "ajoute une lemonade").
    """

    result = list(tokens)
    changed = True

    while changed and result:
        changed = False

        for prefix in CONVERSATIONAL_PREFIX_SEQUENCES:

            if tuple(result[:len(prefix)]) == prefix:
                result = result[len(prefix):]
                changed = True
                break

    return result


def strip_politeness(tokens):
    """
    Remove politeness words from both ends of a phrase.

    Only the edges are touched so a product whose name legitimately
    contains one of these words is not silently rewritten.
    """

    result = list(tokens)

    while result and (
        " ".join(result[0].split()[-1:])
        and _is_polite_token(result[0])
    ):
        result = result[1:]

    while result and _is_polite_token(result[-1]):
        result = result[:-1]

    return result


def _is_polite_token(token):
    if not token:
        return False

    if token in POLITE_TOKENS:
        return True

    return token in (
        "s",
        "il",
        "vous",
    ) and token not in DROPPABLE_DETERMINERS


# ============================================================
# OPERATION GRAMMAR
# ============================================================
#
# One grammar, both languages. These are the words that mean "add",
# "remove" or "set the quantity of", not the words that mean "food".

ADD_PREFIXES = (
    # English
    "i would like to add",
    "i want to add",
    "id like to add",
    "i would love to add",
    "add to my order",
    "also add",
    "another one",
    "one more",
    "and another",
    "another",
    "add",
    "also get",
    "get me",
    "give me",
    "put on my order",
    "throw in",
    "i also want",
    "i also need",
    "plus",

    # French
    "je voudrais ajouter",
    "je veux ajouter",
    "je souhaite ajouter",
    "je veux aussi",
    "jajoute",
    "ajouter aussi",
    "ajouter",
    "ajoute",
    "rajoute",
    "rajouter",
    "en plus de",
    "ajoute moi",
    "ajouter moi",
    "et ajoute",
    "et encore",
    "encore un",
    "encore une",
    "je veux encore",
)

REMOVE_PREFIXES = (
    # English
    "actually remove",
    "please remove",
    "remove from my order",
    "i want to remove",
    "i would like to remove",
    "take off my order",
    "remove",
    "take off",
    "take it off",
    "take out",
    "delete",
    "drop",
    # A refusal is a removal. "Actually, I don't want the burger" is
    # the customer taking the line back out, not a new order.
    "i do not want",
    "i dont want",
    "i no longer want",
    "i no longer need",
    "i dont need",

    # French
    "enleve en",
    "enlève en",
    "retire de ma commande",
    "supprime de ma commande",
    "enleve de ma commande",
    "enlève de ma commande",
    "j-enleve",
    "j enlève",
    "enlève",
    "enleve",
    "enlever",
    "retire",
    "retirer",
    "supprime",
    "supprimer",
    "je ne veux plus",
    "je veux plus",
    "je ne veux pas",
    "je ne veux plus de",
    "finalement",
)

# A leading negation that introduces a correction of the turn itself,
# never a refusal of an item. Only honoured when an operation verb
# follows it.
SELF_CORRECTION_LEAD_INS = ("no", "non")

SET_QUANTITY_PREFIXES = (
    # English
    "change the quantity of",
    "change the quantity on",
    "change the quantity to",
    "change it to",
    "change that to",
    "change this to",
    "change the",
    "change it",
    "change",
    "make it",
    "make that",
    "make this",
    "make the",
    "set it to",
    "set that to",
    "set this to",
    "set the quantity to",
    "set the quantity of",
    "set it",
    "set that",
    "set this",
    "set",
    "put it at",
    "i want it to be",
    "make",

    # French
    "change la quantite de",
    "change la quantite a",
    "change la quantite",
    "mets la quantite a",
    "mets la quantite de",
    "mets-en",
    "mets en",
    "mets le a",
    "mets la a",
    "mets le",
    "mets la",
    "mets-lui",
    "mets",
    "met",
    "mettre",
    "mets a",
    "passe a",
    "passe le a",
)

ORDER_VERB_PREFIXES = (
    # English
    "i would like",
    "i would love",
    "i would take",
    "id like",
    "i want",
    "i need",
    "i will have",
    "i will take",
    "i'll have",
    "i'll take",
    "ill have",
    "ill take",
    "i have",
    "i'll have",
    "can i get",
    "can i have",
    "could i get",
    "could i have",
    "let me have",
    "lets have",
    "lets get",
    "give me",
    "get me",
    "bring me",
    "gimme",
    "lemme get",
    "order up",
    "ordering",
    "order",
    "i am ordering",
    "i ordered",

    # French
    "je voudrais",
    "je veux",
    "je souhaite",
    "je prendrai",
    "je prends",
    "je retiens",
    "je vais prendre",
    "je peux avoir",
    "je peux prendre",
    "je commande",
    "jai envie de",
    "jai envie d",
    "jai envie",
    "jai faim de",
    "jai faim d",
    "j ai envie de",
    "j ai envie d",
    "j ai envie",
    "j ai faim de",
    "j ai faim d",
    "envie de",
    "envie d",
    "il me faut",
    "il me faudrait",
    "on prend",
    "on veut",
    "on va prendre",
    "nous prenons",
    "nous voulons",
    "j voudrais",
    "j voudrais",
    "jveux",
    "jveux",
    "jveux",
    "jsouhaite",
    "jprendrai",
    "jprends",
    "donne moi",
    "donnez moi",
)

# Words that may sit between an ordering verb and the actual verb,
# for example "i want to add a coke" or "i would like to remove it".
VERB_BRIDGE_WORDS = frozenset(
    {
        "to",
        "a",
        "the",
        "just",
        "also",
        "y",
        "stp",
        "svp",
    }
)

TRAILING_QUANTITY_BRIDGES = frozenset(
    {
        "to",
        "a",
        "au",
        "pour",
        "quantity",
        "quantite",
        "is",
        "est",
    }
)


def _prefix_sequences(prefixes):
    sequences = [
        tuple(prefix.split())
        for prefix in prefixes
    ]

    # Longest first so "i would like to add" wins over "add".
    sequences.sort(key=len, reverse=True)

    return sequences


ADD_PREFIX_SEQUENCES = _prefix_sequences(ADD_PREFIXES)
REMOVE_PREFIX_SEQUENCES = _prefix_sequences(REMOVE_PREFIXES)
SET_QUANTITY_PREFIX_SEQUENCES = _prefix_sequences(
    SET_QUANTITY_PREFIXES
)
ORDER_VERB_PREFIX_SEQUENCES = _prefix_sequences(
    ORDER_VERB_PREFIXES
)


def _starts_with(tokens, sequences):
    for sequence in sequences:
        if tuple(tokens[:len(sequence)]) == sequence:
            return len(sequence)

    return 0


def _starts_with_anywhere_after_verb(
    tokens,
    sequences,
):
    """
    Find an operation verb that follows an ordering verb.

    "i want to add a coke" -> the operation starts at "add".
    """

    for index in range(1, len(tokens)):

        bridge = tokens[index - 1]

        if bridge not in VERB_BRIDGE_WORDS:
            continue

        if _starts_with(tokens[index:], sequences):
            return index

    return 0


def detect_operation(tokens):
    """
    Classify a normalized token sequence into one of the canonical
    order operations.

    Returns (operation, remainder_tokens, leading_token_count).

    operation is one of:
        "order", "add", "remove", "set", None

    "set" means an absolute quantity assignment
    ("set burgers to 4", "mets la quantite a quatre").
    """

    tokens = list(tokens)

    if not tokens:
        return None, [], 0

    # A self-correction lead-in. "No, make that two." corrects the turn
    # the customer just started, so the negation belongs to the
    # conversation, not to the item. It is only dropped when an actual
    # operation verb follows, because a bare "no fries" must stay a
    # refusal and never become an order for fries.
    if tokens[0] in SELF_CORRECTION_LEAD_INS:

        inner, remainder, length = detect_operation(tokens[1:])

        if inner is not None:
            return inner, remainder, length + 1

    verb_length = _starts_with(
        tokens,
        ORDER_VERB_PREFIX_SEQUENCES,
    )

    for sequences, operation in (
        (REMOVE_PREFIX_SEQUENCES, "remove"),
        (SET_QUANTITY_PREFIX_SEQUENCES, "set"),
        (ADD_PREFIX_SEQUENCES, "add"),
    ):

        length = _starts_with(tokens, sequences)

        if length:
            return operation, tokens[length:], length

    if verb_length:
        for sequences, operation in (
            (REMOVE_PREFIX_SEQUENCES, "remove"),
            (SET_QUANTITY_PREFIX_SEQUENCES, "set"),
            (ADD_PREFIX_SEQUENCES, "add"),
        ):

            index = _starts_with_anywhere_after_verb(
                tokens[verb_length:],
                sequences,
            )

            if index:
                start = verb_length + index
                return operation, tokens[start + _starts_with(
                    tokens[start:],
                    sequences,
                ):], start

        return (
            "order",
            tokens[verb_length:],
            verb_length,
        )

    return None, tokens, 0


def has_ordering_verb(tokens):
    """
    Whether the message carries explicit ordering intent.
    """

    return bool(
        _starts_with(
            tokens,
            ORDER_VERB_PREFIX_SEQUENCES,
        )
    )


# ============================================================
# CANDIDATE SEGMENTATION
# ============================================================

SEGMENT_SEPARATORS = re.compile(
    r"\s*(?:"
    r",|;|\+|&"
    r"|\band\s+also\b"
    r"|\band\s+then\b"
    r"|\band\b"
    r"|\bet\s+puis\b"
    r"|\bet\s+aussi\b"
    r"|\bet\b"
    r"|\bpuis\b"
    r"|\bensuite\b"
    r")\s*",
    flags=re.IGNORECASE | re.UNICODE,
)

# Longest number word first, so "une" is never cut down to "un" and
# "sept" never wins over "septante"-style prefixes by accident. The
# alphabetical tie-break keeps the compiled pattern identical from one
# process to the next, whatever the hash seed does to set order.
NUMBER_WORD_PATTERN = "|".join(
    sorted(
        (
            word
            for word in NUMBER_WORDS
            if word not in ("a", "an")
        ),
        key=lambda word: (-len(word), word),
    )
)

# The trailing \b is what stops "unlimited" from being read as a
# quantity of "limited", and "2x" from being read as a quantity of 2
# followed by a product.
MULTIPLIER_PATTERN = re.compile(
    r"^\s*(-?\d+)\s*(?:x|times|par)\s+"
    r"(-?\d+)?\s*",
    flags=re.IGNORECASE | re.UNICODE,
)

TRAILING_MULTIPLIER_PATTERN = re.compile(
    r"\s+(?:x|times|par)\s+"
    r"(-?\d+|zero|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|un|une|deux|trois|quatre|cinq|sept|huit|neuf|dix)"
    r"\s*(?:please|stp|svp)?\s*$",
    flags=re.IGNORECASE | re.UNICODE,
)

TRAILING_QUANTITY_PATTERN = re.compile(
    r"\s+(?:to|a|au|pour)\s+"
    r"(-?\d+|" + NUMBER_WORD_PATTERN + r")\b"
    r"\s*(?:please|stp|svp)?\s*$",
    flags=re.IGNORECASE | re.UNICODE,
)

LEADING_QUANTITY_PATTERN = re.compile(
    r"^\s*"
    r"(-?\d+|" + NUMBER_WORD_PATTERN + r")\b"
    r"\s*",
    flags=re.IGNORECASE | re.UNICODE,
)

BARE_TRAILING_QUANTITY_PATTERN = re.compile(
    r"\s+"
    r"(-?\d+|" + NUMBER_WORD_PATTERN + r")\b"
    r"\s*(?:please|stp|svp)?\s*$",
    flags=re.IGNORECASE | re.UNICODE,
)

LEADING_INDEFINITE_PATTERN = re.compile(
    r"^\s*"
    r"(?:a|an|the|le|la|les|un|une|des|de\s+la|du)"
    r"\s+",
    flags=re.IGNORECASE | re.UNICODE,
)

# French "en" is the clitic form of "un"/"une" before a noun:
# "en deux" means "two of them".
LEADING_CLITIC_ONE_PATTERN = re.compile(
    r"^\s*en\s+",
    flags=re.IGNORECASE | re.UNICODE,
)


def split_segments(text):
    """
    Split a customer phrase into individual item segments.

    "deux burgers et une limonade" ->
        ["deux burgers", "une limonade"]

    Segmentation is purely lexical: a segment boundary is an explicit
    conjunction or punctuation mark. Product names that contain no
    such mark stay in one segment, so a business-specific name such as
    "Chicken and Chips" is never torn apart by guessing.

    One boundary is derived rather than written. Punctuation is
    normalized away before this function sees the phrase, so
    "2 burgers, 1 cola and 3 fries" arrives here as
    "2 burgers 1 cola and 3 fries" and the comma - the only boundary
    between the first two items - is already gone. A quantity that
    starts a new item after an earlier quantity has been read is a
    boundary, so "burgers 1 cola" splits back into "burgers" and
    "1 cola". Without this, one item swallowed the next and the whole
    message was reported as unmatched.
    """

    if not text:
        return []

    segments = SEGMENT_SEPARATORS.split(
        str(text).strip()
    )

    return _split_on_bare_quantity(
        [
            segment.strip()
            for segment in segments
            if segment and segment.strip()
        ]
    )


def _split_on_bare_quantity(segments):
    """
    Re-split segments that carry a second quantity with no separator.

    A number only opens a new segment when the segment it appears in
    has already produced a quantity of its own; "2 x 3 chicken
    burgers" and "burger 2500" are therefore left intact.
    """

    result = []

    for segment in segments:

        tokens = segment.split()

        if not tokens:
            continue

        pieces = [[tokens[0]]]
        seen_quantity = (
            _leading_quantity(tokens[0]) is not None
        )

        for token in tokens[1:]:

            opens_quantity = (
                _leading_quantity(token) is not None
            )

            if (
                seen_quantity
                and opens_quantity
                and not _is_multiplier_step(tokens)
            ):
                pieces.append([token])
                seen_quantity = True
                continue

            pieces[-1].append(token)

            if opens_quantity:
                seen_quantity = True

        for piece in pieces:
            result.append(" ".join(piece))

    return result


def _leading_quantity(token):
    """
    Return the integer this token starts a quantity with, else None.
    """

    match = re.match(r"^(\d+)", str(token or ""))

    if not match:
        return None

    return int(match.group(1))


def _is_multiplier_step(tokens):
    """
    True when the token sequence is an explicit "2 x 3" multiplier
    rather than two separate item quantities.
    """

    text = [str(token) for token in tokens]

    return any(
        token in ("x", "*")
        for token in text
    )


def extract_leading_quantity(segment):
    """
    Pull a leading quantity off a segment.

    Returns (remaining_text, quantity_or_None, explicit).

    "3 lemonade"    -> ("lemonade", 3, True)
    "deux burgers"  -> ("burgers", 2, True)
    "un shawarma"   -> ("shawarma", 1, True)
    "a coke"        -> ("coke", 1, False)
    "lemonade"      -> ("lemonade", None, False)
    "0 lemonade"    -> ("lemonade", 0, True)   -> rejected downstream
    """

    text = str(segment or "").strip()

    if not text:
        return "", None, False

    quantity = None
    explicit = False

    # "2 x chicken burgers" / "2x3 chicken burgers" / "2 x 3 chicken
    # burgers": an explicit multiplier. Only digits are accepted here,
    # because "2 x shawarma" has no reliable reading.
    multiplier = MULTIPLIER_PATTERN.match(text)

    if multiplier:

        first = parse_quantity(multiplier.group(1))
        second = parse_quantity(
            multiplier.group(2) or 1
        )

        quantity = (first or 0) * (second or 0)
        explicit = True

        text = text[multiplier.end():].strip()

    leading = None

    if quantity is None:
        leading = LEADING_QUANTITY_PATTERN.match(text)

    if leading:
        quantity = parse_quantity(
            leading.group(1)
        )
        explicit = True
        text = text[
            leading.end():].strip()

    if quantity is None:
        clitic = LEADING_CLITIC_ONE_PATTERN.match(text)

        if clitic:
            text = text[clitic.end():].strip()

            # "en deux" is two, not an unspecified amount: the clitic
            # only hides the quantity that follows it.
            leading = LEADING_QUANTITY_PATTERN.match(
                text
            )

            if leading:
                quantity = parse_quantity(
                    leading.group(1)
                )
                explicit = True
                text = text[
                    leading.end():].strip()

    if quantity is None:
        indefinite = LEADING_INDEFINITE_PATTERN.match(text)

        if indefinite:
            quantity = 1
            text = text[
                indefinite.end():].strip()

    return text, quantity, explicit


def extract_trailing_quantity(segment):
    """
    Pull a trailing quantity off a segment.

    "burgers to 4"   -> ("burgers", 4, True)
    "burger a trois" -> ("burger", 3, True)
    "burgers x 4"    -> ("burgers", 4, True)
    "burgers"        -> ("burgers", None, False)

    Only used for absolute assignments, where the customer's item
    reference comes first ("set burgers to 4").
    """

    text = str(segment or "").strip()

    if not text:
        return "", None, False

    trailing = TRAILING_MULTIPLIER_PATTERN.search(text)

    if trailing:
        return (
            text[:trailing.start()].strip(),
            parse_quantity(trailing.group(1)),
            True,
        )

    trailing = TRAILING_QUANTITY_PATTERN.search(text)

    if not trailing:
        return text, None, False

    quantity = parse_quantity(
        trailing.group(1)
    )

    if quantity is None:
        return text, None, False

    return (
        text[:trailing.start()].strip(),
        quantity,
        True,
    )


def extract_trailing_multiplier(segment):
    """
    Pull a trailing "x N" / "times N" quantity off a segment.

    Only the multiplier form is read here, never the "to N" bridge,
    because that bridge means an absolute assignment and belongs to
    the set-quantity path.

    "lemonades x 0"   -> ("lemonades", 0, True)
    "burgers times 3" -> ("burgers", 3, True)
    "burgers"         -> ("burgers", None, False)
    """

    text = str(segment or "").strip()

    if not text:
        return "", None, False

    trailing = TRAILING_MULTIPLIER_PATTERN.search(text)

    if not trailing:
        return text, None, False

    quantity = parse_quantity(
        trailing.group(1)
    )

    if quantity is None:
        return text, None, False

    return (
        text[:trailing.start()].strip(),
        quantity,
        True,
    )


def extract_bare_trailing_quantity(segment):
    """
    Pull a trailing quantity off a segment with no linking word.

    Only used for absolute assignments, where "make it 3" is a
    complete request: the quantity stands on its own at the end of
    the phrase, with no "to"/"a" bridge before it.

    "it 3"        -> ("it", 3, True)
    "make it 3"   -> ("it", 3, True)
    "burgers"     -> ("burgers", None, False)
    """

    text = str(segment or "").strip()

    if not text:
        return "", None, False

    trailing = BARE_TRAILING_QUANTITY_PATTERN.search(text)

    if not trailing:
        return text, None, False

    quantity = parse_quantity(
        trailing.group(1)
    )

    if quantity is None:
        return text, None, False

    return (
        text[:trailing.start()].strip(),
        quantity,
        True,
    )


# Filler that carries no product identity. "some fries" and "fries"
# are the same request, and "2 more" carries a quantity with no item
# of its own, which is what makes it a reference.
FILLER_PHRASES = (
    "a glass of",
    "a cup of",
    "a bowl of",
    "a glass",
    "a cup",
    "a bowl",
    "a plate of",
    "a portion of",
    "a portion",
    "a piece of",
    "a piece",
    "a little",
    "a bit of",
    "a bit",
    "piece of",
    "portion of",
    "plate of",
    "glass of",
    "cup of",
    "bowl of",
    "kind of",
    "sort of",
    "some",
    "much",
    "more",
    "just",
    "really",
    "very",
    "please",
    "stp",
    "svp",
    "s il vous plait",
)

FILLER_PHRASE_SEQUENCES = _prefix_sequences(
    FILLER_PHRASES
)

FILLER_TOKENS = frozenset(
    {
        "some",
        "more",
        "much",
        "just",
        "really",
        "very",
        "please",
        "stp",
        "svp",
    }
)


def strip_filler_words(segment):
    """
    Remove wording that never identifies a product.

    Runs after the quantity has been read, so "a cup of two lemonades"
    keeps its quantity of two while "a cup of tea" keeps its product.
    """

    tokens = list(tokenize(segment))

    if not tokens:
        return ""

    changed = True

    while changed and tokens:
        changed = False

        for phrase in FILLER_PHRASE_SEQUENCES:
            if tuple(tokens[:len(phrase)]) == phrase:
                tokens = tokens[len(phrase):]
                changed = True
                break

        if changed:
            continue

        for phrase in FILLER_PHRASE_SEQUENCES:
            if tuple(
                tokens[-len(phrase):]
            ) == phrase:
                tokens = tokens[:-len(phrase)]
                changed = True
                break

        if changed:
            continue

        if tokens and tokens[-1] in FILLER_TOKENS:
            tokens = tokens[:-1]
            changed = True

    tokens = [
        token
        for token in tokens
        if token not in FILLER_TOKENS
    ]

    return " ".join(tokens)


def clean_candidate_text(segment):
    """
    Normalize one candidate phrase into the text handed to the menu
    resolver.
    """

    tokens = strip_politeness(tokenize(segment))

    text = " ".join(tokens)

    return strip_filler_words(text)


def drop_determiners(segment):
    """
    Remove determiners that cannot change a product's identity.
    """

    tokens = [
        token
        for token in tokenize(segment)
        if token not in DROPPABLE_DETERMINERS
    ]

    return " ".join(tokens)


# ============================================================
# QUESTIONS
# ============================================================

QUESTION_PREFIXES = _prefix_sequences(
    (
        "do you have",
        "do you serve",
        "do you offer",
        "do you do",
        "do you know",
        "does the menu",
        "does this restaurant",
        "is there",
        "is it possible to have",
        "are there",
        "what do you have",
        "what do you serve",
        "what do you offer",
        "what is on",
        "what's on",
        "whats on",
        "what is available",
        "what is served",
        "what can i get",
        "what can i have",
        "what do you recommend",
        "what do you suggest",
        "how much",
        "how many",
        "which",
        "est ce que",
        "est ce",
        "est ce que vous avez",
        "vous avez",
        "vous servez",
        "vous faites",
        "il y a",
        "y a",
        "t as quoi",
        "tas quoi",
        "vous avez quoi",
        "c quoi",
        "c'est quoi",
        "c est quoi",
        "quoi comme",
        "quel est",
        "quelle est",
        "quels sont",
        "quelles sont",
        "combien",
        "ouais",
    )
)


def looks_like_question(message):
    """
    Whether a message is an availability/price question rather than
    an order.

    A question must never produce an order line, so this is checked
    before any extraction runs.
    """

    raw = str(message or "").strip()

    tokens = merge_contractions(
        strip_conversational_prefixes(
            tokenize(raw)
        )
    )

    if not tokens:
        return False

    if _starts_with(tokens, QUESTION_PREFIXES):
        return True

    if has_ordering_verb(tokens):
        # "i want 2 burgers, ok?" is still an order.
        return False

    return raw.endswith("?")


# ============================================================
# REFERENCES
# ============================================================
#
# A message such as "make it 3" or "enleve en un" carries no item of
# its own. It only carries a quantity, so the item has to come from
# the conversation state.

REFERENCE_ONLY_TOKENS = frozenset(
    {
        "it",
        "this",
        "that",
        "them",
        "those",
        "these",
        "on",
        "en",
        "le",
        "la",
        "les",
        "celui",
        "celle",
        "cela",
        "ca",
        "y",
        "one",
        "ones",
        "item",
        "items",
        "other",
        "others",
        "another",
        "autre",
        "autres",
    }
)


def is_reference_only(segment):
    """
    Whether a segment only refers to something already in context.
    """

    tokens = tokenize(segment)

    if not tokens:
        return True

    return all(
        token in REFERENCE_ONLY_TOKENS
        or token in ARTICLES
        for token in tokens
    )
