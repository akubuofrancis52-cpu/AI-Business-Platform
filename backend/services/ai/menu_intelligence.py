import re
from difflib import SequenceMatcher

from sqlalchemy.orm import load_only

from models.menu import Menu
from services.menu.service import menu_ordering_order
from models.customer_preference import CustomerPreference
from services.ai.order_text import (
    normalize_text as _normalize_order_text,
    token_form_set,
    token_forms,
    token_sequence,
    tokenize as tokenize_order_text,
)
from services.inventory import filter_inventory_available_menu_items


# ==========================
# TEXT NORMALIZATION & CLEANING
# ==========================

def normalize_text(text):
    """
    Normalize text for reliable menu matching.

    Accents are folded because a customer writing "crepe" must reach a
    menu row named "Crêpe", and because French is a first-class
    language on this platform. Punctuation and case never carry
    product identity either.
    """

    if not text:
        return ""

    return _normalize_order_text(text)


def clean_query(query):
    """
    Remove stray quantity words or articles 
    if accidentally included in item lookups.

    Both English and French number words are stripped, so
    "deux limonades" is searched for as "limonades".
    """
    if not query:
        return ""

    query = normalize_text(query)

    stopwords = {
        "one", "two", "three", "four", "five",
        "six", "seven", "eight", "nine", "ten",
        "a", "an", "the", "some",

        # French
        "un", "une", "deux", "trois", "quatre", "cinq",
        "six", "sept", "huit", "neuf", "dix",
        "le", "la", "les", "des",
    }

    words = query.split()
    filtered = [
        w for w in words 
        if w not in stopwords
    ]

    return " ".join(filtered) if filtered else query


# ==========================
# STRING SIMILARITY
# ==========================

# ==========================
# STRING SIMILARITY
# ==========================

def _similarity_normalized(
    first,
    second,
):
    """
    Compare already-normalized strings.
    """

    if not first or not second:
        return 0.0

    if first == second:
        return 1.0

    if first in second:
        return 0.95

    if second in first:
        return 0.95

    return SequenceMatcher(
        None,
        first,
        second,
    ).ratio()


def similarity(
    first,
    second,
):
    """
    Compare two strings and return a score from 0 to 1.
    """

    first = normalize_text(first)
    second = normalize_text(second)

    return _similarity_normalized(
        first,
        second,
    )


# ==========================
# TOKEN OVERLAP
# ==========================

def _token_overlap_normalized(
    first,
    second,
):
    """
    Compare token overlap between already-normalized strings.
    """

    first_tokens = set(
        first.split()
    )

    second_tokens = set(
        second.split()
    )

    if not first_tokens or not second_tokens:
        return 0.0

    return len(
        first_tokens & second_tokens
    ) / max(
        len(first_tokens),
        len(second_tokens),
    )


def token_overlap(
    first,
    second,
):
    """
    Compare shared words between two strings.
    """

    first = normalize_text(first)
    second = normalize_text(second)

    return _token_overlap_normalized(
        first,
        second,
    )


def _normalize_menu_token(token):
    """
    Normalize a single menu-search token.

    Keeps this generic: no restaurant-specific product names or
    hardcoded categories are required.
    """

    token = normalize_text(token)

    if len(token) <= 3:
        return token

    # Common plural forms.
    if token.endswith("ies") and len(token) > 4:
        return token[:-3] + "y"

    if token.endswith("s") and not token.endswith("ss"):
        return token[:-1]

    return token


def _semantic_tokens(text):
    """
    Convert text into normalized searchable tokens.
    """

    return {
        _normalize_menu_token(token)
        for token in normalize_text(text).split()
        if token
    }


def token_pair_similarity(first, second):
    """
    Similarity between two single tokens in [0, 1].

    Two tokens are identical when their legitimate surface forms
    intersect ("lemonades" / "lemonade"), which is how singular and
    plural forms are handled generically. Otherwise a character-level
    ratio absorbs ordinary spelling mistakes.

    The best score across every pair of surface forms is used, and
    never one arbitrarily chosen form. Picking a single "best" form by
    length looks harmless and is not: "fries" carries the forms "fri"
    and "fry", which are both three characters, so the winner would
    depend on the iteration order of a set, and therefore on the
    process hash seed. The same message would then order differently
    from one restart to the next.
    """

    if not first or not second:
        return 0.0

    if first == second:
        return 1.0

    first_forms = token_forms(first)
    second_forms = token_forms(second)

    if first_forms & second_forms:
        return 1.0

    return max(
        SequenceMatcher(
            None,
            first_form,
            second_form,
        ).ratio()
        for first_form in first_forms
        for second_form in second_forms
    )


# Two tokens count as "the same word" above this ratio, which is
# roughly one typo in a short word.
TOKEN_MATCH_THRESHOLD = 0.75


def token_similarity(first, second):
    """
    Symmetric token-level similarity in [0, 1].

    Unlike a character-level ratio, a word can never match by being a
    substring of another: "burger" is not 0.95 similar to
    "cheeseburger", it is a different word. That distinction is what
    stops a "cheeseburger" request from also matching a plain
    "Burger" row.
    """

    first_tokens = [
        token
        for token in tokenize_order_text(first)
    ]

    second_tokens = [
        token
        for token in tokenize_order_text(second)
    ]

    if not first_tokens or not second_tokens:
        return 0.0

    remaining = list(second_tokens)
    matched_score = 0.0

    for token in first_tokens:

        best_index = None
        best_score = 0.0

        for index, other in enumerate(remaining):

            score = token_pair_similarity(
                token,
                other,
            )

            if score > best_score:
                best_index = index
                best_score = score

        if (
            best_index is not None
            and best_score >= TOKEN_MATCH_THRESHOLD
        ):
            matched_score += best_score
            remaining.pop(best_index)

    if not matched_score:
        return 0.0

    return matched_score / max(
        len(first_tokens),
        len(second_tokens),
    )


def _query_token_coverage(query, candidate):
    """
    Measure how much of the customer's query is represented
    in the candidate text.

    Example:
        pizza -> Margherita Pizza = 1.0
        pizzas -> Margherita Pizza = 1.0
        strawberry -> Strawberry Ice Cream = 1.0

    This is intentionally query-focused. A customer does not
    need to type the complete menu item name.
    """

    query_tokens = _semantic_tokens(query)
    candidate_tokens = _semantic_tokens(candidate)

    if not query_tokens or not candidate_tokens:
        return 0.0

    matched = query_tokens & candidate_tokens

    return len(matched) / len(query_tokens)



# ==========================
# SCORE MENU ITEM
# ==========================

def score_menu_item(
    query,
    item,
    cleaned_query=None,
    substring_boost=True,
):
    """
    Calculate how well a menu item matches a query.

    Priority:
    - name
    - description
    - category

    Normalization is performed once per field so the same
    strings are not repeatedly processed.

    substring_boost keeps the historical behaviour of treating a
    query that is contained in a name as a strong match. That is
    acceptable when ranking a search result and unsafe when the score
    decides a customer's order line, because "burger" is contained in
    "cheeseburger". resolve_menu_candidate() turns it off and applies
    its own token-aware tiers instead.
    """

    if cleaned_query is None:
        cleaned_query = clean_query(
            query
        )

    name_normalized = normalize_text(
        item.name
    )

    # --------------------------------------------------------
    # DIRECT NAME MATCH
    # --------------------------------------------------------

    if cleaned_query == name_normalized:
        return 1.0

    if substring_boost and (
        cleaned_query in name_normalized
        or name_normalized in cleaned_query
    ):
        return 0.95

    # Full-string difflib on the whole normalized name was
    # removed: it ranked "chicken" against "Chocolate Cake"
    # (~0.48) and let a question like "Do you have chicken?"
    # answer with an unrelated item. Character-level ratios
    # on multi-word names reward shared prefixes, not real
    # matches. Token-level signals (which already include a
    # difflib ratio per token pair, so genuine typos still
    # match) carry the score now.
    name_score = max(
        token_similarity(
            cleaned_query,
            name_normalized,
        ),
        _token_overlap_normalized(
            cleaned_query,
            name_normalized,
        ),
        _query_token_coverage(
            cleaned_query,
            name_normalized,
        ),
    )

    # A complete query-token match inside the real item name is
    # strong evidence even when the customer only supplied a
    # category/product concept.
    if _query_token_coverage(
        cleaned_query,
        name_normalized,
    ) >= 1.0:
        name_score = max(
            name_score,
            0.82,
        )

    # --------------------------------------------------------
    # DESCRIPTION
    # --------------------------------------------------------

    description_score = 0.0

    if item.description:

        description_normalized = normalize_text(
            item.description
        )

        description_score = max(
            _token_overlap_normalized(
                cleaned_query,
                description_normalized,
            ),
            _query_token_coverage(
                cleaned_query,
                description_normalized,
            ),
        )

    # --------------------------------------------------------
    # CATEGORY
    # --------------------------------------------------------

    category_score = 0.0

    if item.category:

        category_normalized = normalize_text(
            item.category
        )

        category_score = max(
            _token_overlap_normalized(
                cleaned_query,
                category_normalized,
            ),
            _query_token_coverage(
                cleaned_query,
                category_normalized,
            ),
        )

    return (
        name_score * 0.60
        + description_score * 0.25
        + category_score * 0.15
    )


# ==========================
# LOAD MENU
# ==========================

def get_menu_items(
    business_id,
):
    """
    Load only the menu fields used by the AI menu
    intelligence functions.
    """

    return (
        Menu.query
        .options(
            load_only(
                Menu.id,
                Menu.name,
                Menu.description,
                Menu.category,
                Menu.price,
            )
        )
        .filter(
            Menu.business_id == business_id,
            Menu.available.is_(True),
        )
        .order_by(*menu_ordering_order())
        .all()
    )


# ==========================
# SEARCH MENU
# ==========================

def search_menu(
    business_id,
    query,
    limit=5,
    menu_items=None,
):
    """
    Search available menu items.

    Reuses the loaded menu when supplied and avoids
    unnecessary full-result sorting when only the top
    few matches are needed.
    """

    query = str(
        query or ""
    ).strip()

    if not query:
        return []

    if menu_items is None:

        menu_items = get_menu_items(
            business_id
        )

    if not menu_items:
        return []

    cleaned_query = clean_query(
        query
    )

    results = []

    for item in menu_items:

        score = score_menu_item(
            query,
            item,
            cleaned_query=cleaned_query,
        )

        if score < 0.30:
            continue

        results.append({
            "id": item.id,
            "name": item.name,
            "description": (
                item.description
                or ""
            ),
            "category": (
                item.category
                or "Other"
            ),
            "price": float(
                item.price or 0
            ),
            "currency": "FCFA",
            "score": round(
                score,
                3,
            ),
        })

    if not results:
        return []

    results.sort(
        key=lambda item: item["score"],
        reverse=True,
    )

    return results[:limit]


# ==========================
# RESOLVE MENU ITEM
# ==========================

def resolve_menu_item(
    business_id,
    name,
    minimum_score=0.55,
    menu_items=None
):
    """
    Return a structured match for a
    customer-provided menu name.
    """

    results = search_menu(
        business_id,
        name,
        limit=1,
        menu_items=menu_items
    )

    if not results:
        return None

    best = results[0]

    if best["score"] < minimum_score:
        return None

    return best


# ==========================
# RESOLVE MENU OBJECT
# ==========================

def resolve_menu_object(
    business_id,
    name,
    minimum_score=0.55,
    menu_items=None,
):
    """
    Return the actual SQLAlchemy Menu object, or None.

    This is a thin compatibility adapter over
    resolve_menu_candidate(), the single order-grade resolver, so
    there is exactly one place where a candidate becomes a product.

    It avoids a second database query when the menu list was already
    loaded.
    """

    resolution = resolve_menu_candidate(
        business_id,
        name,
        menu_items=menu_items,
    )

    if resolution.resolved:
        return resolution.item

    return None


# ==========================
# STRICT ORDER-GRADE RESOLVER
# ==========================
#
# search_menu()/resolve_menu_object() rank a menu so the best matches
# can be shown to a customer. Ranking must never guess: a request is
# only an order line when exactly one Menu row of THIS business can
# reasonably be the product the customer named.
#
# The resolver below reuses the scoring primitives above and layers
# explicit, auditable tiers on top of them:
#
#   exact     the candidate is the product name
#   alias     the candidate is a unique part of the product name
#             ("margherita" for "Classic Margherita Pizza"), derived
#             from the business's own rows, never from a table of
#             one restaurant's products
#   fuzzy     spelling noise, with a clear margin over the runner-up
#   ambiguous several rows are equally plausible -> ask the customer
#   unmatched nothing on this business's menu matches
#
# A candidate that only names a category shared by several products
# ("pizza" for three different pizzas) can never reach the fuzzy tier,
# so no product is ever selected just because its name happens to
# contain a generic word.

FUZZY_MINIMUM_SCORE = 0.72

# How much better the best row must be than the runner-up before a
# fuzzy match is trusted. Below this the customer is asked instead.
FUZZY_AMBIGUITY_MARGIN = 0.08


class MenuResolution(object):
    """
    Deterministic outcome of resolving one candidate phrase against
    the current business's menu.
    """

    __slots__ = (
        "status",
        "item",
        "score",
        "alternatives",
        "candidate",
    )

    def __init__(
        self,
        status,
        item=None,
        score=0.0,
        alternatives=None,
        candidate="",
    ):
        self.status = status
        self.item = item
        self.score = float(score or 0.0)
        self.alternatives = tuple(
            alternatives or ()
        )
        self.candidate = candidate

    @property
    def resolved(self):
        return self.status in (
            "exact",
            "alias",
            "fuzzy",
        ) and self.item is not None

    @property
    def names(self):
        return tuple(
            item.name
            for item in self.alternatives
            if item is not None
        )

    def __repr__(self):

        return (
            "MenuResolution(status=%r, item=%r, "
            "score=%.3f, alternatives=%r)"
            % (
                self.status,
                getattr(self.item, "name", None),
                self.score,
                list(self.names),
            )
        )

    def to_dict(self):

        return {
            "candidate": self.candidate,
            "status": self.status,
            "name": (
                self.item.name
                if self.item is not None
                else None
            ),
            "menu_id": (
                self.item.id
                if self.item is not None
                else None
            ),
            "score": round(self.score, 3),
            "alternatives": list(self.names),
        }


def derive_generic_terms(menu_items):
    """
    Derive the category words of THIS business's menu.

    A word is generic when at least two distinct products on this
    menu carry it, either in their name or through a shared category.
    Nothing here is a hardcoded food category: a business that sells
    no pizza simply has no "pizza" term, and one that sells three
    kinds of attieke gets "attieke" back.

    Returns (name_terms, category_terms).
    """

    name_counts = {}
    category_counts = {}
    category_terms = set()

    for item in menu_items or ():

        name = normalize_text(
            getattr(item, "name", "")
        )

        if name:
            forms = token_form_set(name.split())

            for form in forms:
                name_counts[form] = (
                    name_counts.get(form, 0) + 1
                )

        category = normalize_text(
            getattr(item, "category", "")
        )

        if category:
            forms = token_form_set(category.split())

            for form in forms:
                category_counts[form] = (
                    category_counts.get(form, 0) + 1
                )

                if category_counts[form] > 1:
                    category_terms.add(form)

    generic_name_terms = {
        form
        for form, count in name_counts.items()
        if count > 1
    }

    return generic_name_terms, category_terms


def _candidate_forms(candidate):

    return token_form_set(
        tokenize_order_text(candidate)
    )


def _name_forms(item):

    return token_form_set(
        tokenize_order_text(
            getattr(item, "name", "")
        )
    )


def _token_forms(text):

    return token_sequence(text)


def _every_token_matches(
    candidate_forms,
    name_forms,
):
    """
    Whether every word the customer used appears in the product name.

    "lemonades" matches "Lemonade" and "chicken burgers" matches
    "Chicken Burger" because each word matches one word of the name,
    which is what makes those requests an alias of a real product
    rather than a fuzzy guess.

    The test is deliberately asymmetric: extra words in the product
    name are allowed ("Burger" for "Cheeseburger"), missing words in
    the candidate are not.
    """

    if not candidate_forms or not name_forms:
        return False

    for forms in candidate_forms:

        if not any(
            forms & name_form
            for name_form in name_forms
        ):
            return False

    return True


def _all_tokens_are_generic(
    candidate_forms,
    generic_terms,
):
    """
    Whether the customer only used words that several products of this
    business share.
    """

    if not candidate_forms or not generic_terms:
        return False

    for forms in candidate_forms:

        if not forms & generic_terms:
            return False

    return True


def resolve_menu_candidate(
    business_id,
    candidate,
    menu_items=None,
    fuzzy_minimum=FUZZY_MINIMUM_SCORE,
    ambiguity_margin=FUZZY_AMBIGUITY_MARGIN,
):
    """
    Resolve one customer phrase to exactly one Menu row of this
    business, or explain why it cannot be resolved.

    This is the only function allowed to decide the identity of an
    order line. It never invents a product and never returns a row
    when several rows are equally plausible.
    """

    candidate_text = str(candidate or "").strip()

    if menu_items is None:
        menu_items = get_menu_items(
            business_id
        )

    if not candidate_text or not menu_items:

        return MenuResolution(
            status="unmatched",
            candidate=candidate_text,
        )

    candidate_forms = _candidate_forms(candidate_text)

    if not candidate_forms:

        return MenuResolution(
            status="unmatched",
            candidate=candidate_text,
        )

    candidate_tokens = _token_forms(candidate_text)

    # --------------------------------------------------------
    # TIER 1: EXACT
    # --------------------------------------------------------
    #
    # "Lemonade" for a row named "Lemonade", "limonades" for
    # "Lemonade", "crepe" for "Crêpe", "club sandwich" for
    # "Club Sandwich". Case, punctuation and accents never matter.

    exact_matches = [
        item
        for item in menu_items
        if _name_forms(item) == candidate_forms
    ]

    if exact_matches:
        return _single_best(
            exact_matches,
            "exact",
            1.0,
            candidate_text,
        )

    # --------------------------------------------------------
    # TIER 2: ALIAS
    # --------------------------------------------------------
    #
    # The customer named a part of the product. This is the generic
    # replacement for a hand-written alias table: "margherita" reaches
    # "Classic Margherita Pizza" because the words overlap, and if two
    # products overlap the same way the answer is "ambiguous" instead
    # of a coin flip.

    alias_matches = [
        item
        for item in menu_items
        if _every_token_matches(
            candidate_tokens,
            _token_forms(
                getattr(item, "name", "")
            ),
        )
    ]

    if alias_matches:
        return _single_best(
            alias_matches,
            "alias",
            0.9,
            candidate_text,
        )

    # --------------------------------------------------------
    # TIER 3: FUZZY
    # --------------------------------------------------------
    #
    # Spelling noise only ("cheezburger"), with a margin so a near
    # tie is reported as ambiguous rather than resolved by position.

    generic_name_terms, generic_category_terms = (
        derive_generic_terms(menu_items)
    )

    generic_terms = (
        generic_name_terms | generic_category_terms
    )

    scored = []

    for item in menu_items:

        score = token_similarity(
            candidate_text,
            getattr(item, "name", ""),
        )

        if score > 0:
            scored.append((score, item))

    if scored:
        scored.sort(
            key=lambda entry: (-entry[0], entry[1].id)
        )

        best_score, best_item = scored[0]

        if (
            candidate_tokens
            and _all_tokens_are_generic(
                candidate_tokens,
                generic_terms,
            )
        ):
            # "dessert" / "pizza" with no product of that exact name:
            # the customer named a category, not a product.
            return MenuResolution(
                status="unmatched",
                candidate=candidate_text,
                alternatives=[
                    item
                    for _score, item in scored
                ],
            )

        if best_score >= fuzzy_minimum:

            runner_up_score = (
                scored[1][0]
                if len(scored) > 1
                else 0.0
            )

            if (
                runner_up_score
                and (
                    best_score - runner_up_score
                ) < ambiguity_margin
            ):

                return MenuResolution(
                    status="ambiguous",
                    item=best_item,
                    score=best_score,
                    alternatives=[
                        item
                        for _score, item in scored
                        if _score >= fuzzy_minimum
                    ],
                    candidate=candidate_text,
                )

            return MenuResolution(
                status="fuzzy",
                item=best_item,
                score=best_score,
                candidate=candidate_text,
            )

    # A category the customer named but that this business does not
    # serve is simply unmatched, never a guess.
    if _all_tokens_are_generic(
        candidate_tokens,
        generic_terms,
    ):
        return MenuResolution(
            status="unmatched",
            candidate=candidate_text,
        )

    return MenuResolution(
        status="unmatched",
        candidate=candidate_text,
    )


def _single_best(
    items,
    status,
    score,
    candidate,
):
    """
    Return the deterministic winner of one tier.

    Rows are ordered by primary key so the outcome cannot depend on
    database row order, and duplicate rows with the same product name
    are reported as alternatives instead of being hidden.
    """

    ordered = sorted(
        items,
        key=lambda item: item.id,
    )

    best = ordered[0]

    alternatives = [
        item
        for item in ordered
        if item.id != best.id
    ]

    if not alternatives:
        return MenuResolution(
            status=status,
            item=best,
            score=score,
            candidate=candidate,
        )

    return MenuResolution(
        status="ambiguous",
        item=best,
        score=score,
        alternatives=[best] + alternatives,
        candidate=candidate,
    )

QUERY_HINTS = {
    "filling": {
        "hearty",
        "generous",
        "abundant",
        "stacked",
        "chunks",
    },
    "light": {
        "light",
        "cooling",
        "refreshing",
    },
    "refreshing": {
        "refreshing",
        "cooling",
        "cold",
        "fresh",
    },
    "sweet": {
        "sweet",
        "caramel",
        "chocolate",
        "fruit",
    },
    "quick": {
        "quick",
        "snack",
        "fast",
    },
    "chocolate": {
        "chocolate",
        "cocoa",
        "fudge",
    },
    "fruity": {
        "fruit",
        "strawberry",
        "seasonal",
    },
}


def natural_query_score(
    query,
    item,
):
    """Score how well a natural request is supported by menu text."""

    normalized_query = normalize_text(
        query
    )

    item_text = normalize_text(
        " ".join(
            [
                str(item.name or ""),
                str(item.description or ""),
                str(item.category or ""),
            ]
        )
    )

    if not normalized_query:
        return 0.0

    score = 0.0

    for request, hints in QUERY_HINTS.items():

        if request not in normalized_query:
            continue

        matches = sum(
            1
            for hint in hints
            if normalize_text(hint) in item_text
        )

        if matches:
            score += min(
                0.50,
                0.20 * matches,
            )

    return score


# ==========================
# CUSTOMER PREFERENCE MATCHING
# ==========================

# No synonym table lives here. A customer preference is matched against
# an item using the words the item itself carries, so it works for any
# business without naming the products of one restaurant. The
# preference "sandwich" matches "Assorted Club Sandwich", and the
# preference "lemonade" matches an item called "Lemonade", purely
# because the words of the preference are present in the item.


def preference_matches_menu(
    preference_value,
    item,
):
    """
    Return whether a stored preference matches a menu item.

    The preference matches when every word of the preference is
    present in the item's own name, description or category, so no
    per-business synonym table is involved.
    """

    preference_tokens = set(
        token_sequence(
            preference_value
        )
    )

    if not preference_tokens:
        return False

    item_tokens = set(
        token_sequence(
            " ".join(
                [
                    str(item.name or ""),
                    str(item.description or ""),
                    str(item.category or ""),
                ]
            )
        )
    )

    if not item_tokens:
        return False

    return preference_tokens.issubset(item_tokens)


# ==========================
# RECOMMEND MENU
# ==========================

def recommend_menu(
    business_id,
    query=None,
    limit=3,
    menu_items=None,
    customer_id=None,
):
    """
    Return menu recommendations with optional customer-memory ranking.

    Query-specific searches remain primarily driven by the customer's
    current request. When there is no query, customer preferences can
    influence the recommendation ranking.
    """

    if menu_items is None:

        menu_items = get_menu_items(
            business_id
        )

    if not menu_items:
        return []

    # ========================================================
    # LIVE INVENTORY FILTER
    # ========================================================
    #
    # Menu.available handles manual availability.
    # Inventory handles ingredient-level availability.
    #
    # Businesses without configured ingredient recipes are
    # intentionally left unchanged by the inventory filter.
    menu_items = filter_inventory_available_menu_items(
        menu_items,
        quantity=1,
    )

    if not menu_items:
        return []

    preferences = []

    if customer_id:

        try:
            preferences = (
                CustomerPreference.query
                .filter_by(
                    customer_id=customer_id,
                    business_id=business_id,
                )
                .order_by(
                    CustomerPreference.strength.desc(),
                )
                .limit(12)
                .all()
            )

        except Exception:
            preferences = []

    if query:

        lexical_results = search_menu(
            business_id,
            query,
            limit=max(
                limit * 2,
                10,
            ),
            menu_items=menu_items,
        )

        lexical_by_id = {
            item["id"]: item
            for item in lexical_results
        }

        hybrid_results = []

        for position, menu_item in enumerate(menu_items):

            lexical_score = float(
                lexical_by_id.get(
                    menu_item.id,
                    {},
                ).get(
                    "score",
                    0.0,
                )
            )

            semantic_score = natural_query_score(
                query,
                menu_item,
            )

            preference_score = 0.0
            matched_preferences = []

            for preference in preferences:

                if not preference_matches_menu(
                    preference.preference_value,
                    menu_item,
                ):
                    continue

                strength = max(
                    int(preference.strength or 1),
                    1,
                )

                preference_type = (
                    preference.preference_type
                    or ""
                )

                matched_preferences.append({
                    "type": preference_type,
                    "value": preference.preference_value,
                    "strength": strength,
                })

                if preference_type == "explicit_dislike":
                    preference_score -= min(
                        0.75,
                        0.45 + (0.05 * strength),
                    )

                elif preference_type == "favorite_item":
                    preference_score += min(
                        0.40,
                        0.25 + (0.05 * strength),
                    )

                elif preference_type == "frequent_item":
                    preference_score += min(
                        0.30,
                        0.15 + (0.04 * strength),
                    )

                elif preference_type == "explicit_preference":
                    preference_score += min(
                        0.30,
                        0.18 + (0.04 * strength),
                    )

                elif preference_type == "explicit_like":
                    preference_score += min(
                        0.25,
                        0.15 + (0.03 * strength),
                    )

                elif preference_type == "ordered_item":
                    preference_score += min(
                        0.12,
                        0.06 + (0.02 * strength),
                    )

            # The customer's current request has priority.
            # Customer memory only boosts an item when the item is
            # already reasonably relevant to the current request.
            if (
                semantic_score == 0
                and lexical_score < 0.50
            ):
                preference_score = 0.0
            else:
                preference_score *= 0.35

            combined_score = (
                lexical_score
                + semantic_score
                + preference_score
            )

            if (
                lexical_score >= 0.30
                or semantic_score > 0
                or preference_score > 0
            ):
                hybrid_results.append({
                    "id": menu_item.id,
                    "name": menu_item.name,
                    "description": (
                        menu_item.description
                        or ""
                    ),
                    "category": (
                        menu_item.category
                        or "Other"
                    ),
                    "price": float(
                        menu_item.price or 0
                    ),
                    "currency": "FCFA",
                    "score": round(
                        combined_score,
                        3,
                    ),
                    "reason": {
                        "source": "hybrid",
                        "lexical_score": round(
                            lexical_score,
                            3,
                        ),
                        "semantic_score": round(
                            semantic_score,
                            3,
                        ),
                        "preference_score": round(
                            preference_score,
                            3,
                        ),
                        "matched_preferences": matched_preferences,
                    },
                })

        hybrid_results.sort(
            key=lambda item: item["score"],
            reverse=True,
        )

        return hybrid_results[:limit]

    if customer_id:

        try:
            preferences = (
                CustomerPreference.query
                .filter_by(
                    customer_id=customer_id,
                    business_id=business_id,
                )
                .order_by(
                    CustomerPreference.strength.desc(),
                )
                .limit(12)
                .all()
            )

        except Exception:
            preferences = []

    def item_text(item):
        return normalize_text(
            " ".join(
                [
                    str(item.name or ""),
                    str(item.description or ""),
                    str(item.category or ""),
                ]
            )
        )

    scored_items = []

    for position, item in enumerate(menu_items):

        text = item_text(item)
        score = 1.0
        matched_preferences = []

        for preference in preferences:

            preference_value = normalize_text(
                preference.preference_value
            )

            if not preference_value:
                continue

            preference_type = (
                preference.preference_type or ""
            )

            strength = max(
                int(preference.strength or 1),
                1,
            )

            preference_tokens = [
                token
                for token in preference_value.split()
                if len(token) >= 3
                and token not in {
                    "food",
                    "item",
                    "items",
                    "meal",
                    "meals",
                    "dish",
                    "dishes",
                    "stuff",
                }
            ]

            matched = preference_matches_menu(
                preference_value,
                item,
            )

            if not matched:
                matched = any(
                    token in text
                    for token in preference_tokens
                )

            if not matched:
                continue

            matched_preferences.append({
                "type": preference_type,
                "value": preference.preference_value,
                "strength": strength,
            })

            # An explicit customer dislike is a hard exclusion for
            # preference-based recommendations. Penalizing the score
            # is not sufficient because the item could still appear
            # when the recommendation list is large enough.
            if preference_type == "explicit_dislike":
                score = None
                break

            elif preference_type == "favorite_item":

                score += min(
                    0.40,
                    0.25 + (0.05 * strength),
                )

            elif preference_type == "frequent_item":

                score += min(
                    0.30,
                    0.15 + (0.04 * strength),
                )

            elif preference_type == "explicit_preference":

                score += min(
                    0.30,
                    0.18 + (0.04 * strength),
                )

            elif preference_type == "explicit_like":

                score += min(
                    0.25,
                    0.15 + (0.03 * strength),
                )

            elif preference_type == "ordered_item":

                score += min(
                    0.12,
                    0.06 + (0.02 * strength),
                )

        # Explicit dislikes are hard exclusions.
        if score is None:
            continue

        scored_items.append(
            (
                score,
                position,
                item,
                matched_preferences,
            )
        )

    scored_items.sort(
        key=lambda entry: (
            entry[0],
            -entry[1],
        ),
        reverse=True,
    )

    recommendations = []

    for score, _, item, matched_preferences in scored_items[:limit]:

        recommendations.append({
            "id": item.id,
            "name": item.name,
            "description": (
                item.description
                or ""
            ),
            "category": (
                item.category
                or "Other"
            ),
            "price": float(
                item.price
            ),
            "currency": "FCFA",
            "score": round(
                score,
                3,
            ),
            "reason": {
                "source": "preference_ranked",
                "base_score": 1.0,
                "final_score": round(
                    score,
                    3,
                ),
                "matched_preferences": matched_preferences,
            },
        })

    return recommendations
