"""
Botify AI — Authoritative per-turn language state.

This module is the single source of truth for "which language is this
turn in, and in which language do we answer?".

Why this exists
---------------
Before this module the codebase had FOUR language decision sites, TWO
independent implementations, and THREE different hardcoded fallbacks:

    app.py:5964        detect_customer_language(fallback="French")
    app.py:5702        detect_customer_language(fallback="English")
    app.py:1551        detect_customer_language(fallback=customer.language)
    agent.py:8354      a *second, different* detector which overrode
                       the language its caller had just decided

The customer-visible consequence was that the text reply and the
spoken reply could be in different languages, and that a short
ambiguous message silently forced the conversation to English.

Design
------
Three distinct concepts, deliberately not collapsed:

    persisted preference  the customer's established language, stored
                          on Customer.language. Changes rarely, and
                          only on confident evidence.
    turn language         what THIS message is written or said in. May
                          be mixed. Never persisted as a preference.
    response language     what we answer in. Always the single
                          authoritative decision for the turn.

Mixed French/English is a first-class result, not an error. Customers
in this market code-switch constantly ("je veux two pizzas delivery"),
and forcing one language onto that loses information in both the
transcript and the reply.

The agent decides WHAT to say. This module decides WHICH LANGUAGE to
say it in. It never invents content and never rewrites text.

Detection method
----------------
Per-token classification, then contiguous-run analysis for
code-switching. Two reasons this is used instead of a single global
score ratio:

1. Code-switching is a *positional* phenomenon. "je veux two pizzas"
   and "two pizzas je veux" contain the same words and are both
   mixed, but a single ratio cannot see that. Runs can.
2. A global ratio is dominated by the majority language and hides a
   short but decisive foreign clause, which is exactly the case in
   this market.

Tokens are classified FR / EN / SHARED / UNKNOWN. Only FR and EN
tokens create evidence. SHARED and UNKNOWN tokens never do.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field, replace
from typing import Optional

# ============================================================
# CANONICAL CODES
# ============================================================

FR = "fr"
EN = "en"
MIXED = "mixed"

SUPPORTED_TURN_LANGUAGES = (FR, EN, MIXED)

#: Used only when there is no evidence AND no stored preference.
#: English is the documented product default, not a detection result.
DEFAULT_LANGUAGE_CODE = EN

LANGUAGE_NAMES = {
    FR: "French",
    EN: "English",
    MIXED: "French/English",
}

_ALIASES = {
    "fr": FR, "fra": FR, "fre": FR, "french": FR, "francais": FR,
    "en": EN, "eng": EN, "english": EN, "anglais": EN,
    "mixed": MIXED, "fr/en": MIXED, "french/english": MIXED,
    "fr-en": MIXED, "bilingual": MIXED, "code-switch": MIXED,
    "code-switching": MIXED, "fr+en": MIXED,
}

# ============================================================
# WHISPER / STT LANGUAGE HINTING
# ============================================================
#
# Whisper's ``language`` request field is a hard ISO-639-1 code. When
# supplied it CONSTRAINS decoding to that language rather than merely
# hinting, so it actively harms code-switched speech: a French/English
# turn forced to "fr" drops the English tokens.
#
#     fr     -> "fr"    hard hint, the audio really is French
#     en     -> "en"    hard hint, the audio really is English
#     mixed  -> None    deliberately unconstrained; let Whisper
#                       detect the code switch itself and convey
#                       the context softly in the prompt instead
#
# This is why MIXED is its own state rather than being collapsed into
# whichever language scored marginally higher.

WHISPER_HINTS = {
    FR: "fr",
    EN: "en",
    MIXED: None,
}

# ============================================================
# VOCABULARY
# ============================================================
#
# Deliberately symmetric in size and kind. An earlier draft listed
# ~120 French markers and far fewer English ones and omitted English
# number words entirely, so "je veux two delivery" found no English
# evidence at all and was reported as monolingual French even though
# "two" is unmistakably English.

#: Cognates, loanwords, and ambiguous short forms. Cannot discriminate
#: and must never create evidence.
#:
#: Two distinct failure modes had to be handled here:
#:   cognates - "menu", "delivery", "pizza" are identical in both
#:              languages, so they prove nothing.
#:   ambiguous - "a" is the French verb avoir AND the English
#:              article; "on" is the French pronoun AND English "on".
#:              Assigning these to one side manufactures evidence for
#:              a language the customer did not use. "I'm looking for
#:              a menu" was reported bilingual purely because "a" sat
#:              in the French set.
SHARED_RESTAURANT_VOCABULARY = frozenset({
    "menu", "restaurant", "pizza", "pizzas", "burger", "burgers",
    "salad", "salade", "sandwich", "wrap", "taco", "tacos",
    "chicken", "poulet", "steak", "fries", "frite", "frites",
    "dessert", "boisson", "boissons", "drink", "drinks",
    "delivery", "livraison", "order", "commande", "appetizer",
    "entree", "side", "sauce", "water", "eau", "coffee", "cafe",
    "beer", "biere", "wine", "vin", "special", "speciale", "duo",
    "combo", "meal", "repas", "portion", "size", "taille",
    "price", "prix", "dish", "plat", "plats", "supper", "diner",
    "a", "on", "son", "ca", "va", "me", "te", "us", "no", "so",
    "la", "le", "les", "an", "as", "at", "be", "am",
})

FRENCH_EXCLUSIVE = frozenset({
    # pronouns / determiners
    "je", "tu", "il", "elle", "ils", "elles", "nous", "vous",
    "ce", "cet", "cette", "ces", "mon", "ma", "mes", "ton", "ta",
    "tes", "notre", "nos", "votre", "vos", "leur", "leurs", "y",
    # articles / quantities
    "un", "une", "des", "du", "au", "aux", "tout", "tous", "toute",
    "deux", "trois", "quatre", "cinq", "six", "sept", "huit",
    "neuf", "dix", "onze", "douze",
    # prepositions / conjunctions
    "et", "ou", "mais", "donc", "avec", "sans", "pour", "par",
    "dans", "sur", "sous", "chez", "vers", "entre", "depuis",
    "pendant", "contre", "malgre", "aussi", "alors", "enfin",
    "tres", "trop", "bien",
    # verbs
    "est", "sont", "etait", "etaient", "ai", "as", "avons", "avez",
    "ont", "suis", "es", "sommes", "etes", "vais", "vas", "va",
    "allons", "allez", "vont", "veux", "veut", "voulais", "vouloir",
    "voudrais", "voudrait", "aimerais", "aime", "aiment", "prendre",
    "prends", "prenons", "pouvez", "peux", "peut", "peuvent",
    "faire", "faites", "donner", "donne", "venez", "viens",
    "voir", "savoir", "sais", "connais", "faut", "fallait",
    "etre", "sera", "seront", "voudra",
    # questions
    "combien", "quel", "quelle", "quels", "quelles", "qui", "quoi",
    "comment", "pourquoi", "quand", "assez", "peu", "encore",
    "toujours", "jamais", "vraiment", "peut-etre",
    # politeness / greetings
    "merci", "bonjour", "bonsoir", "salut", "coucou", "svp", "stp",
    "plait", "excusez", "monsieur", "madame", "sil",
    # domain
    "livrer", "commander", "carte", "accompagnement", "apero",
    # informal / verlan / texting
    "wesh", "yop", "cv", "bjr", "bsr", "dalle", "miam",
    "bouffe", "bouffer", "bouff", "creve", "faim", "jveux",
    "jveut", "jvoudrais", "jaimerais", "jprends", "jpense",
    "jvois", "koi", "kiffe", "grave", "bcp", "pk", "pq", "pcq",
    "auj", "aujourdhui", "tkt", "tava", "trouve", "envoie",
    "releve", "ya", "cest", "sais",
})

ENGLISH_EXCLUSIVE = frozenset({
    # pronouns / determiners
    "i", "you", "he", "she", "it", "we", "they", "him", "her",
    "them", "my", "mine", "your", "yours", "our", "ours",
    "their", "theirs", "this", "that", "these", "those",
    # articles / quantities
    "one", "two", "three", "four", "five", "six", "seven",
    "eight", "nine", "ten", "half", "dozen", "some", "any",
    "all", "both", "each", "every", "another",
    # prepositions / conjunctions
    "and", "but", "or", "because", "with", "without", "for",
    "from", "into", "onto", "over", "under", "about", "during",
    "after", "before", "until", "since", "while", "whereas",
    "also", "then", "than", "as", "if", "though", "although",
    # verbs
    "is", "are", "was", "were", "be", "been", "being", "have",
    "has", "had", "do", "does", "did", "will", "would", "shall",
    "should", "can", "could", "may", "might", "must", "want",
    "need", "like", "get", "give", "take", "make", "know", "think",
    "see", "come", "go", "look", "find", "deliver", "bring",
    "send", "ask", "tell", "help", "try", "let", "have",
    # questions / adverbs
    "how", "what", "which", "who", "whom", "whose", "where",
    "why", "much", "many", "very", "really", "quite", "still",
    "just", "now", "today", "tomorrow", "tonight", "maybe",
    "never", "always", "sometimes", "again", "too", "not",
    # politeness / greetings
    "thanks", "thank", "hello", "hi", "hey", "cheers", "excuse",
    "sir", "madam", "maam", "dear", "welcome",
    # domain
    "check", "bill", "food", "starter", "specials", "drink",
    "appetizer", "desserts",
    # informal / texting
    "gonna", "wanna", "gotta", "lemme", "gimme", "aint", "kinda",
    "sorta", "dude", "bro", "nah", "yep", "yup", "lol", "haha",
    "omg", "btw", "asap",
})

# Anything in both sets, or in the shared set, is removed from both so
# it can never generate phantom evidence for the other language.
_CONTESTED = (
    (FRENCH_EXCLUSIVE & ENGLISH_EXCLUSIVE) | SHARED_RESTAURANT_VOCABULARY
)
FRENCH_EXCLUSIVE = frozenset(FRENCH_EXCLUSIVE - _CONTESTED)
ENGLISH_EXCLUSIVE = frozenset(ENGLISH_EXCLUSIVE - _CONTESTED)

# ============================================================
# STRUCTURAL SIGNALS
# ============================================================
#
# These carry signal without needing a lexicon, and they are the
# highest-quality evidence available. French elision in particular
# ("j'", "d'", "qu'", "n'", "s'il") is essentially never produced by
# English text, and English contractions with English-only stems
# ("i'm", "don't", "can't", "it's") are likewise distinctive.

#: French: leading apostrophe on a short stem, or a French-only
#: elided function word.
_FRENCH_ELISION = re.compile(
    r"^(?:j|d|l|n|qu|c|s|t|m|qu|l)[’']"
)

#: English contraction stems that do not exist in French.
_ENGLISH_CONTRACTION = re.compile(
    r"^(?:i|you|we|they|he|she|it|that|there|what|who|let|"
    r"don|doesn|does|isn|is|aren|wasn|was|weren|wer|haven|hasn|"
    r"hadn|had|can|couldn|could|wouldn|would|shouldn|should|"
    r"ain|won|willn|will|mustn|must)[’']"
)

#: English-only orthographic digraphs.
_ENGLISH_DIGRAPHS = ("th", "ing", "ould", "ough", "sh", "ch", "wh", "ck")

#: French-only orthographic endings, checked on longer tokens only.
_FRENCH_ENDINGS = ("eux", "eau", "oux", "aine", "aine", "iere", "iere",
                  "ement", "ement", "ance", "ence", "ique", "ment")

#: A token must be at least this long for a digraph/ending check,
#: otherwise "ch" and "a" produce noise.
_MIN_STRUCTURAL_LEN = 4


def _structural_language(token: str) -> Optional[str]:
    """
    Classify a token by orthography alone.

    Returns FR, EN, or None. Used to (a) rescue tokens missing from
    the lexicon and (b) strengthen tokens the lexicon knows.
    """
    if len(token) < _MIN_STRUCTURAL_LEN:
        return None

    if _FRENCH_ELISION.match(token):
        return FR

    if _ENGLISH_CONTRACTION.match(token):
        return EN

    if any(digraph in token for digraph in _ENGLISH_DIGRAPHS):
        return EN

    if any(token.endswith(ending) for ending in _FRENCH_ENDINGS):
        return FR

    return None


# ============================================================
# NORMALIZATION
# ============================================================

def normalize_message_text(message) -> str:
    """
    Fold accents and case so "ECLAIR" and "éclair" score identically.

    The old detector only stripped punctuation, so accented French
    words fell through the English keyword lists and were scored as
    English noise.
    """
    if not message:
        return ""

    text = unicodedata.normalize("NFKD", str(message))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower()
    text = text.replace("’", "'")
    text = re.sub(r"[^\w\s']", " ", text, flags=re.UNICODE)
    text = text.replace("_", " ")

    return " ".join(text.split())


def _tokenize(text: str):
    """
    Split into words while keeping contractions and elisions whole.

    "j'ai" must stay one token so the apostrophe signal survives.
    """
    return [t for t in re.split(r"[\s]+", text) if t]


def _classify_token(token: str) -> str:
    """
    Classify one token as FR, EN, SHARED, or UNKNOWN.

    SHARED and UNKNOWN are equally non-evidence; they are separated
    only so runs can be built without being broken by filler words.
    """
    if token in FRENCH_EXCLUSIVE:
        return FR
    if token in ENGLISH_EXCLUSIVE:
        return EN
    if token in SHARED_RESTAURANT_VOCABULARY:
        return "SHARED"

    structural = _structural_language(token)
    if structural:
        return structural

    return "UNKNOWN"


# ============================================================
# RUN ANALYSIS
# ============================================================

@dataclass
class _Evidence:
    fr_tokens: int = 0
    en_tokens: int = 0
    #: longest contiguous run of FR-exclusive tokens
    fr_run: int = 0
    #: longest contiguous run of EN-exclusive tokens
    en_run: int = 0
    #: True when both languages appear in separate runs, which is
    #: the signature of code-switching rather than bilingual
    #: vocabulary.
    switched: bool = False


def _analyze(tokens) -> _Evidence:
    """
    Classify tokens and detect code-switching as run structure.

    SHARED and UNKNOWN tokens are transparent: they neither add
    evidence nor break a run, because "je veux 2 pizzas" and
    "je veux two pizzas" are the same sentence and the digit in the
    first must not hide the English switch in the second.
    """
    evidence = _Evidence()
    labels = [_classify_token(t) for t in tokens]

    for label in labels:
        if label == FR:
            evidence.fr_tokens += 1
        elif label == EN:
            evidence.en_tokens += 1

    # Longest run of each language, ignoring transparent tokens.
    current_label = None
    current_run = 0

    for label in labels:
        if label in (FR, EN):
            if label == current_label:
                current_run += 1
            else:
                current_label = label
                current_run = 1

            if label == FR:
                evidence.fr_run = max(evidence.fr_run, current_run)
            else:
                evidence.en_run = max(evidence.en_run, current_run)
        else:
            # Transparent: do not break a run.
            continue

    # Code-switch signature: at least one run of each language that is
    # not merely a single incidental token.
    if (
        evidence.fr_tokens >= 1
        and evidence.en_tokens >= 1
        and (evidence.fr_run >= 2 or evidence.en_run >= 2)
    ):
        evidence.switched = True

    return evidence


# ============================================================
# DECISION THRESHOLDS
# ============================================================
#
# The old rule was "<= 8 words -> return the fallback", applied before
# looking at any evidence. That is what forced short French messages
# to English, because the caller's fallback was often the hardcoded
# "English".
#
# Word count is not confidence. "merci beaucoup" is two words and
# unmistakably French; "ok" is one word and says nothing. Length is
# used only to decide whether a *thin* detection may override a known
# preference, never to fabricate a language.

#: Below this many informative tokens, a detection must clear a
#: higher bar before it may overturn a stored preference.
THIN_EVIDENCE_TOKENS = 3

#: Score ratio required before a thin turn may override a preference.
MIN_RATIO_TO_SWITCH = 0.60

#: Absolute minimum evidence for a language, at any message length.
MIN_EVIDENCE_FOR_DECISION = 2

#: Evidence volume at which confidence saturates. Below this, a turn
#: is answered in the detected language but is not confident enough to
#: rewrite the customer's stored preference.
MIN_CONFIDENCE_EVIDENCE_TOKENS = 4

#: Confidence below this may not rewrite the persisted preference.
MIN_CONFIDENCE_TO_PERSIST = 0.75


def normalize_language_code(value) -> Optional[str]:
    """
    Coerce any historical or free-text language value to a canonical
    code, or None.

    The column is free text and historically held
    Spanish/Portuguese/Italian/German, so this must never raise.
    """
    if value is None:
        return None

    text = str(value).strip().lower()

    if not text:
        return None

    if text in _ALIASES:
        return _ALIASES[text]

    collapsed = re.sub(r"[\s_()\-/]+", "", text)

    if collapsed in _ALIASES:
        return _ALIASES[collapsed]

    for prefix, code in (("fr", FR), ("en", EN)):
        if collapsed.startswith(prefix):
            return code

    return None


def language_name(code: str) -> str:
    """Display name used by prompts and the persisted column."""
    return LANGUAGE_NAMES.get(code, LANGUAGE_NAMES[DEFAULT_LANGUAGE_CODE])


# ============================================================
# THE TURN DECISION
# ============================================================

@dataclass(frozen=True)
class TurnLanguage:
    """
    The authoritative language decision for exactly one turn.

    Frozen: a turn's language must not drift after the agent has
    started generating a reply in it.
    """

    code: str = DEFAULT_LANGUAGE_CODE
    confidence: float = 0.0
    source: str = "default"
    preference: Optional[str] = None
    evidence: tuple = field(default_factory=tuple)

    # -- derived: one place to ask these questions ---------------

    @property
    def is_mixed(self) -> bool:
        return self.code == MIXED

    @property
    def name(self) -> str:
        return language_name(self.code)

    @property
    def primary_code(self) -> str:
        """
        The non-mixed language to use where one code is required,
        e.g. choosing a single-voice TTS model.
        """
        if not self.is_mixed:
            return self.code

        for entry in self.evidence:
            if len(entry) == 3 and entry[0] == "primary":
                return entry[1]

        return FR

    @property
    def whisper_hint(self) -> Optional[str]:
        """
        Value to send the STT provider, or None to leave it
        unconstrained. None for mixed turns is intentional and
        load-bearing; see WHISPER_HINTS.
        """
        return WHISPER_HINTS.get(self.code)

    @property
    def fr_share(self) -> float:
        for entry in self.evidence:
            if len(entry) == 2 and entry[0] == "fr_share":
                return float(entry[1])
        return 0.0

    @property
    def en_share(self) -> float:
        for entry in self.evidence:
            if len(entry) == 2 and entry[0] == "en_share":
                return float(entry[1])
        return 0.0

    def with_confidence(self, confidence: float) -> "TurnLanguage":
        return replace(self, confidence=float(confidence))


def resolve_turn_language(
    message,
    preference=None,
    *,
    force=None,
    allow_mixed=True,
) -> TurnLanguage:
    """
    Produce the one authoritative language decision for a turn.

    Parameters
    ----------
    message:
        Customer text, or the STT transcript for a voice turn.
    preference:
        The customer's established language. Any historical or
        free-text value is tolerated. Never overwritten here; this
        function only defers to it.
    force:
        Pin the result. For tests and for callers that already hold
        an authoritative decision.
    allow_mixed:
        When False, a code-switched turn resolves to its primary
        language. The persisted preference column uses this, because
        one column cannot hold "mixed".

    Returns
    -------
    TurnLanguage
    """
    pref_code = normalize_language_code(preference)

    if force is not None:
        forced = normalize_language_code(force) or DEFAULT_LANGUAGE_CODE
        return TurnLanguage(
            code=forced,
            confidence=1.0,
            source="forced",
            preference=pref_code,
        )

    normalized = normalize_message_text(message)
    tokens = _tokenize(normalized)

    if not tokens:
        # No content at all. Defer entirely to the preference.
        return TurnLanguage(
            code=pref_code or DEFAULT_LANGUAGE_CODE,
            confidence=0.1 if pref_code else 0.0,
            source="preference" if pref_code else "default",
            preference=pref_code,
        )

    evidence = _analyze(tokens)
    total = evidence.fr_tokens + evidence.en_tokens

    detail = (
        ("fr_tokens", evidence.fr_tokens),
        ("en_tokens", evidence.en_tokens),
        ("fr_run", evidence.fr_run),
        ("en_run", evidence.en_run),
    )

    if total == 0:
        # Nothing recognisable: digits, emoji, "???", a bare menu-item
        # noun. Defer to the preference rather than defaulting to
        # English. This is the "do not silently force short messages
        # to English" rule.
        return TurnLanguage(
            code=pref_code or DEFAULT_LANGUAGE_CODE,
            confidence=0.15 if pref_code else 0.0,
            source="preference" if pref_code else "default",
            preference=pref_code,
        )

    # -- code-switch -------------------------------------------
    if allow_mixed and evidence.switched:
        winner = FR if evidence.fr_tokens >= evidence.en_tokens else EN
        fr_share = evidence.fr_tokens / total
        en_share = evidence.en_tokens / total
        balance = min(fr_share, en_share)

        mixed_evidence = detail + (
            ("primary", winner),
            ("fr_share", round(fr_share, 3)),
            ("en_share", round(en_share, 3)),
        )

        return TurnLanguage(
            code=MIXED,
            confidence=min(0.95, 0.65 + 0.3 * balance * 2),
            source="mixed",
            preference=pref_code,
            evidence=mixed_evidence,
        )

    # -- single language ---------------------------------------
    winner = FR if evidence.fr_tokens > evidence.en_tokens else EN
    winner_count = (
        evidence.fr_tokens if winner == FR else evidence.en_tokens
    )
    share = winner_count / total

    informative = total < THIN_EVIDENCE_TOKENS

    # Thin evidence, or a preference we would be overturning, both
    # raise the bar. "ok" after a French conversation must not flip
    # the customer to English; "merci beaucoup" must not be ignored.
    if pref_code and pref_code != winner:
        if informative and share < MIN_RATIO_TO_SWITCH:
            return TurnLanguage(
                code=pref_code,
                confidence=0.3,
                source="preference",
                preference=pref_code,
                evidence=detail,
            )

        if share < MIN_RATIO_TO_SWITCH:
            return TurnLanguage(
                code=pref_code,
                confidence=0.45,
                source="preference",
                preference=pref_code,
                evidence=detail,
            )

    # A single informative token is enough to name the language, but
    # not enough to be confident. Language choice and confidence are
    # separate questions: "est" is French even when it is the only
    # evidence, but one token must never rewrite a stored preference.
    #
    # An earlier version of this branch returned the product default
    # whenever evidence was thin, which discarded a decisive
    # detection entirely: "Le menu est bon" reported English because
    # "est" was the only recognisable token. The winner is now always
    # respected, and thin evidence only lowers confidence.
    if total < MIN_EVIDENCE_FOR_DECISION and not pref_code:
        return TurnLanguage(
            code=winner,
            confidence=0.35,
            source="marker",
            preference=None,
            evidence=detail,
        )

    # Confidence rises with the winner's share of the evidence and
    # with how much evidence there is. The persistence gate reads this
    # value, so a one-token turn can be answered in that language
    # without being allowed to overwrite the customer's stored
    # preference.
    volume = min(1.0, total / float(MIN_CONFIDENCE_EVIDENCE_TOKENS))
    confidence = min(0.99, 0.45 + 0.30 * share + 0.24 * volume)

    return TurnLanguage(
        code=winner,
        confidence=confidence,
        source="marker",
        preference=pref_code,
        evidence=detail,
    )


def resolve_response_language(turn: TurnLanguage) -> TurnLanguage:
    """
    The language the reply is written and spoken in.

    Currently the turn language, which is correct: the customer should
    be answered in the language they just used. Separate function so
    "fall back to the established language when the turn is
    unintelligible" can be introduced without touching every call
    site again.
    """
    if turn.source == "default" and turn.preference:
        return replace(
            turn,
            code=turn.preference,
            source="preference",
            confidence=max(turn.confidence, 0.2),
        )

    return turn


def should_update_persisted_preference(
    turn: TurnLanguage,
    *,
    current_preference=None,
    min_confidence=MIN_CONFIDENCE_TO_PERSIST,
) -> bool:
    """
    Whether this turn is strong enough to rewrite Customer.language.

    The old code rewrote the stored preference whenever the detector
    returned anything different, with no confidence gate at all, so a
    single ambiguous "ok" permanently rewrote a French customer's
    stored language to English.

    Rules:
      - never store "mixed"; the column holds one language
      - require real confidence
      - require a genuine single-language decision
    """
    if turn.code == MIXED:
        return False

    if turn.source not in ("marker", "forced"):
        return False

    if turn.confidence < min_confidence:
        return False

    return normalize_language_code(current_preference) != turn.code


def persisted_preference_value(turn: TurnLanguage) -> str:
    """
    Value to store on Customer.language for a turn.

    A mixed turn maps to its primary language so the single column
    keeps meaning "the language this customer normally uses".
    """
    if turn.code == MIXED:
        return language_name(turn.primary_code)

    return language_name(turn.code)


#: Sources that describe what we actually know about the speaker.
#:
#: "default" is the absence of knowledge, not a decision: it is what
#: resolve_turn_language() returns when there is no text, no
#: recognisable marker and no established customer preference. It is
#: the only source that must not constrain the STT decoder.
STT_HINTABLE_SOURCES = frozenset({
    "forced",
    "preference",
    "marker",
    "mixed",
})


def to_stt_language_value(turn: TurnLanguage) -> Optional[str]:
    """
    Exact value to hand the STT provider, or None to leave the
    decoder unconstrained.

    None for mixed, by design. See WHISPER_HINTS.

    None is also correct when nothing is known about the speaker yet.
    Whisper's `language` request field does not hint, it pins the
    decoder, so a customer whose language has never been established
    would otherwise be forced through the DEFAULT_LANGUAGE_CODE
    decoder. For a first-time French customer that means an English
    constraint on their first voice note, and the transcript is
    degraded or comes back in the wrong language before the agent
    ever sees it.

    A turn that carries an established preference, forced decision or
    real textual evidence still gets its hint: that is the case where
    pinning genuinely improves accuracy.
    """

    if turn.source not in STT_HINTABLE_SOURCES:

        return None

    return turn.whisper_hint


def to_tts_language_value(turn: TurnLanguage) -> str:
    """
    Exact value to hand the TTS provider.

    TTS always needs something, because a voice model must commit to
    one language. A renderer that can segment per language uses the
    turn object; a single-voice provider uses the primary language.
    """
    if turn.code == MIXED:
        return language_name(turn.primary_code)

    return turn.name


def describe(turn: TurnLanguage) -> str:
    """One-liner for logs and test failure messages."""
    return (
        f"code={turn.code} name={turn.name} source={turn.source} "
        f"confidence={turn.confidence:.2f} preference={turn.preference} "
        f"whisper_hint={turn.whisper_hint} evidence={turn.evidence}"
    )
