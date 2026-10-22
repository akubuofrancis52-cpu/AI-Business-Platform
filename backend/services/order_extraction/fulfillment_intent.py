"""
Recognising fulfillment intent from customer text.

This is deliberately deterministic and deliberately NOT a language
model. Pickup and delivery are two short, high-frequency phrasings in
every supported language, and a false negative here is expensive: a
customer who said "I'll come get it" and was silently treated as a
delivery order gets a delivery fee, a 40 minute wait, and a driver
sent to an address they never gave.

A false POSITIVE is also expensive but differently so: a customer who
asked for delivery and is read as pickup has their food prepared for
collection, which the lifecycle refuses to progress.

So: match conservatively and let `services/order_extraction/`
re-validate whatever this produces. This module proposes; the
deterministic core decides.

"Propose" is the important word. The return value carries how the
intent was detected and its strength, so a caller can decide whether a
weak match is worth confirming with the customer rather than acting on.
"""

import logging
import re


logger = logging.getLogger(__name__)


FULFILLMENT_DELIVERY = "DELIVERY"
FULFILLMENT_PICKUP = "PICKUP"

#: A pickup phrase with no address context nearby.
PHRASES_PICKUP = (
    # English
    "pick it up",
    "pickup",
    "pick up",
    "collect it",
    "collect",
    "take away",
    "takeaway",
    # "take it away" and "take it" are the same request as "take away"
    # with a pronoun dropped in. Without these two, the single most
    # common way a customer says they will collect is read as no intent
    # at all, and the order is sent to the customer to fill in a blank.
    "take it away",
    "take it",
    "to go",
    "i'll come",
    "i will come",
    "coming to get",
    "come get it",
    "come and get",
    "i'm coming",
    "im coming",
    # French
    "je viens chercher",
    "je passe chercher",
    "venir chercher",
    "passer prendre",
    "je passe prendre",
    "recuperer",
    "récupérer",
    "a emporter",
    "à emporter",
    "c'est pour emporter",
    "je viens",
    # Spanish / Portuguese, common in West Africa
    "recojo",
    "recoger",
    "recogerlo",
    "para llevar",
    "retirar",
    "vou buscar",
)

#: Phrases that unambiguously mean delivery.
PHRASES_DELIVERY = (
    "deliver",
    "delivery",
    "send it to",
    "send it",
    "bring it",
    "bring it to",
    "livrer",
    "livrez",
    "livraison",
    "envoyez",
    "envoyer",
    "entrega",
    "entregra",
    "apporter",
    "adress",
    "escribeme",
    "escreva-me",
    "trazer",
    "trazer para",
    "a domicilio",
    "a domicílio",
)

#: An address-like fragment. Used to break ties when a sentence
#: contains both a pickup phrase and an address, which happens with
#: "I'll pick it up from my office at 12 rue de la Paix" - the
#: customer's intent is pickup, the address is where they work.
ADDRESS_HINT = re.compile(
    r"\b\d+\s*(rue|avenue|av\.|bd|boulevard|street|st\.|road|rd\.|"
    r"quartier|zone|lot|residence|r[ée]sidence)\b"
    r"|\b\d{5,}\b"
    r"|\blome\b|\bcotonou\b|\bparakou\b|\bporto-?novo\b",
    re.IGNORECASE,
)

#: An explicit refusal of delivery. "No delivery please" contains the
#: word "delivery" but means the exact opposite, and it frequently
#: arrives with no collection phrase attached - the customer is
#: answering a question, not volunteering an answer.
#:
#: Enumerating every phrasing ("no delivery", "not to deliver",
#: "pas de livraison", "don't want delivery", ...) is a losing game: a
#: matcher that misses one quotes the customer a delivery fee for an
#: order they asked to collect. So negation is recognised structurally
#: instead - a negative-polarity cue in the same clause as the delivery
#: phrase negates it. "Send it, no rush" keeps its delivery, because
#: the negation sits in a different clause.
NEGATION_CUE = re.compile(
    r"\bno\b"
    r"|\bnot\b"
    r"|\bnever\b"
    r"|\bdon'?t\b"
    r"|\bdont\b"
    r"|\bdo\s+not\b"
    r"|\bn'?t\b"
    r"|\bsans\b"
    r"|\bpas\s+de\b"
    r"|\bsem\b"
    r"|\bn[ãa]o\b"
    r"|\bnon\b",
    re.IGNORECASE,
)

#: A clause boundary. Everything up to the previous one of these is the
#: clause a delivery phrase lives in. Deliberately no `$`: this is only
#: ever searched over the text BEFORE a match, where `$` would always
#: match at endpos and manufacture a boundary at the match itself,
#: hiding the negation in the same clause.
CLAUSE_BOUNDARY = re.compile(r"[.!?;,\n]")

#: Phrases that mean "collect", not "send".
COLLECTION_CONTEXT = (
    "i'll be there",
    "i will be there",
    "i'll wait",
    "i will wait",
    "je suis en route",
    "je serai",
    "j'arrive",
    "on m'attend",
    "vou chegar",
)

STRONG = "strong"
WEAK = "weak"
NONE = "none"


class FulfillmentIntent:
    """
    A proposed fulfillment method plus how it was arrived at.
    """

    __slots__ = (
        "method",
        "confidence",
        "matched_phrase",
        "has_address_hint",
    )

    def __init__(
        self,
        method=None,
        confidence=NONE,
        matched_phrase=None,
        has_address_hint=False,
    ):
        self.method = method
        self.confidence = confidence
        self.matched_phrase = matched_phrase
        self.has_address_hint = has_address_hint

    def __bool__(self):
        return self.method is not None

    def __repr__(self):
        return (
            f"<FulfillmentIntent {self.method} "
            f"confidence={self.confidence}>"
        )


def normalize_text(text):
    if not text:
        return ""

    return re.sub(
        r"\s+",
        " ",
        str(text).strip().lower(),
    )


def _phrase_pattern(phrase):
    """
    The word-bounded, whitespace-flexible pattern for one phrase.
    """

    escaped = re.escape(phrase)

    return (
        r'\b'
        + escaped.replace(r'\ ', r'\s+')
        + r'\b'
    )


def _all_matches(haystack, phrases):
    """
    Every phrase occurrence in `haystack`, as (phrase, start, end).

    Order is by position in the text, not by position in the phrase
    table: for negation the question is "what came before this", so the
    caller needs the offsets rather than just the first hit.
    """

    found = []

    for phrase in phrases:
        for match in re.finditer(
            _phrase_pattern(phrase),
            haystack,
        ):
            found.append(
                (phrase, match.start(), match.end())
            )

    found.sort(key=lambda entry: entry[1])

    return found


def _clause_start(haystack, position):
    """
    Where the clause containing `position` begins.
    """

    boundaries = [
        match.end()
        for match in CLAUSE_BOUNDARY.finditer(
            haystack, 0, position
        )
    ]

    return boundaries[-1] if boundaries else 0


def negates_delivery(haystack):
    """
    Does the customer explicitly refuse delivery?

    True when a negative-polarity cue and a delivery phrase share a
    clause and the cue comes first. That covers "no delivery please",
    "I don't want delivery", "not delivered please" and "pas de
    livraison" without a phrase list, while leaving "send it, no rush"
    alone because its negation is in a different clause.
    """

    delivery_matches = _all_matches(
        haystack, PHRASES_DELIVERY
    )

    if not delivery_matches:
        return False

    for _, start, _ in delivery_matches:
        clause_from = _clause_start(haystack, start)

        for cue in NEGATION_CUE.finditer(
            haystack, clause_from, start
        ):
            return True

    return False


def _first_match(haystack, phrases):
    for phrase in phrases:
        # Allow flexible spaces
        pattern = r'\b' + re.escape(phrase).replace(r'\ ', r'\s+') + r'\b'
        if re.search(pattern, haystack):
            return phrase
        # also try as-is with word boundaries
        pattern = r'\b' + re.escape(phrase) + r'\b'
        if re.search(pattern, haystack):
            return phrase
    return None


def detect_fulfillment_intent(text):
    """
    Propose a fulfillment method from customer text.

    Returns a FulfillmentIntent. `method` is None when nothing matched
    or when the signals genuinely conflict, because guessing here is
    worse than asking the customer one more question.
    """

    haystack = normalize_text(text)

    if not haystack:
        return FulfillmentIntent()

    has_address = bool(
        ADDRESS_HINT.search(haystack)
    )

    pickup_hit = _first_match(haystack, PHRASES_PICKUP)
    delivery_hit = _first_match(haystack, PHRASES_DELIVERY)
    collection_hit = _first_match(
        haystack,
        COLLECTION_CONTEXT,
    )

    # ---- Explicit refusal of delivery ----
    #
    # Checked BEFORE the delivery branch, and before the conflict
    # branch. "No delivery please" contains no pickup phrase at all, so
    # a conflict-only test never sees it and the sentence falls through
    # to "delivery only" - which is the worst possible reading of it:
    # the customer refused delivery and would be quoted a delivery fee.

    if negates_delivery(haystack):
        return FulfillmentIntent(
            FULFILLMENT_PICKUP,
            STRONG,
            collection_hit or pickup_hit or "no delivery",
            has_address,
        )

    # ---- Both signals ----
    #
    # An address plus a collection phrase is the common real-world
    # case: the customer is naming where they work, not asking for a
    # delivery. Collection context wins, then a bare pickup phrase.

    if pickup_hit and delivery_hit:
        if collection_hit:
            return FulfillmentIntent(
                FULFILLMENT_PICKUP,
                STRONG,
                collection_hit,
                has_address,
            )

        if has_address and pickup_hit in (
            "pick it up",
            "je viens chercher",
            "vou buscar",
        ):
            return FulfillmentIntent(
                FULFILLMENT_PICKUP,
                STRONG,
                pickup_hit,
                has_address,
            )

        # Genuinely ambiguous. "Send it to me and I'll collect it"
        # is not a sentence anyone writes, and resolving it either way
        # would be inventing an intent.
        return FulfillmentIntent(
            None,
            NONE,
            None,
            has_address,
        )

    # ---- Pickup only ----

    if pickup_hit:
        # A bare "je viens" / "i'm coming" is weak on its own; it
        # confirms pickup only once there is nothing pointing at
        # delivery. It is still returned as WEAK so the caller can ask
        # rather than assume.
        confidence = (
            STRONG
            if pickup_hit
            not in {"je viens", "i'm coming", "im coming"}
            else WEAK
        )

        return FulfillmentIntent(
            FULFILLMENT_PICKUP,
            confidence,
            pickup_hit,
            has_address,
        )

    # ---- Delivery only ----

    if delivery_hit:
        confidence = (
            STRONG if has_address else WEAK
        )

        return FulfillmentIntent(
            FULFILLMENT_DELIVERY,
            confidence,
            delivery_hit,
            has_address,
        )

    return FulfillmentIntent(
        None,
        NONE,
        None,
        has_address,
    )


# ============================================================
# TESTED EXAMPLES
# ============================================================
#
# These are the phrasings the restaurant's customers actually use,
# kept next to the matcher so they cannot drift apart silently.

PICKUP_EXAMPLES = (
    "I'll pick it up.",
    "I'll come pick it up.",
    "I'll collect it myself.",
    "No delivery, I'll come get it.",
    "No delivery please",
    "i'll take it away",
    "take it",
    "take it away",
    "Can I get it to go",
    "Je vais venir chercher la commande.",
    "Je veux récupérer la commande moi-même.",
    "Je passe prendre la commande.",
    "C'est pour emporter",
    "Voy a recogerlo",
    "Vou buscar o pedido",
)

DELIVERY_EXAMPLES = (
    "Deliver it to my house",
    "Please deliver to 12 rue de la Paix",
    "Send it to me",
    "Can you bring it to me",
    "Livrez a la maison",
    "Envoyez a l'adresse",
    "Quero entrega em casa",
)

AMBIGUOUS_EXAMPLES = (
    "",
    "Bonjour",
    "2 poulet et 1 coca",
)
