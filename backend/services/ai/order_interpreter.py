"""
Canonical order interpretation layer.

ONE customer message in, ONE structured interpretation out:

    customer message
        -> order_interpreter.interpret_order_message()
           (deterministic candidate extraction: the customer's words,
            plus a validated positive integer quantity)
        -> order_interpreter.resolve_interpretation()
           (deterministic identity resolution against the real Menu
            rows of this business, price always read from the database)
        -> pending-order mutation / preview / confirmation

Everything downstream (new orders, multi-item orders, add-item
follow-ups, quantity changes, removals, set-quantity requests,
English, French, code-switching, spelling noise, ambiguous
references, unmatched items, multi-turn ordering) is expressed in
this single contract.

Hard rules enforced here:

* The extractor NEVER creates or mutates a paid order. It produces a
  pending-order preview shape only.
* Candidate text may be fuzzy. Final menu identity is deterministic
  and always tied to a real Menu row of the current business.
* Price always comes from the database, never from the language model.
* A quantity is a positive, validated integer. Zero and negative
  quantities never become order lines.
* Duplicate lines for the same resolved Menu row are merged
  deterministically.
* Anything unresolved or ambiguous stays unmatched. It is never
  guessed.

No restaurant-specific product, category, alias or price appears in
this module. The menu is business data.
"""

import logging

from services.ai.menu_intelligence import (
    TOKEN_MATCH_THRESHOLD,
    resolve_menu_candidate,
    token_pair_similarity,
)
from services.ai.order_text import (
    MAX_QUANTITY,
    MIN_QUANTITY,
    clean_candidate_text,
    detect_operation,
    drop_determiners,
    extract_bare_trailing_quantity,
    extract_leading_quantity,
    extract_trailing_multiplier,
    extract_trailing_quantity,
    is_reference_only,
    looks_like_question,
    merge_contractions,
    parse_quantity,
    split_segments,
    strip_conversational_prefixes,
    tokenize,
)


logger = logging.getLogger(__name__)


# ============================================================
# CANONICAL CONTRACT
# ============================================================

OPERATION_ORDER = "order"
OPERATION_ADD = "add"
OPERATION_REMOVE = "remove"
OPERATION_SET = "set"

REASON_AMBIGUOUS = "ambiguous"
REASON_UNMATCHED = "unmatched"
REASON_INVALID_QUANTITY = "invalid_quantity"
REASON_REFERENCE = "ambiguous_reference"
REASON_REFERENCE_MISSING = "missing_reference"
REASON_UNGROUNDED = "ungrounded"

SOURCE_DETERMINISTIC = "deterministic"
SOURCE_LANGUAGE_MODEL = "language_model"


class OrderItemCandidate(object):
    """
    One interpreted item line, before it is tied to a Menu row.
    """

    __slots__ = (
        "candidate",
        "quantity",
        "explicit_quantity",
        "invalid_quantity",
        "reference",
    )

    def __init__(
        self,
        candidate,
        quantity=1,
        explicit_quantity=False,
        invalid_quantity=False,
        reference=False,
    ):
        self.candidate = str(candidate or "").strip()
        self.quantity = quantity
        self.explicit_quantity = bool(explicit_quantity)
        self.invalid_quantity = bool(invalid_quantity)
        self.reference = bool(reference)

    def to_contract(self):

        return {
            "candidate": self.candidate,
            "quantity": self.quantity,
        }

    def __repr__(self):

        return (
            "OrderItemCandidate(candidate=%r, quantity=%r, "
            "explicit=%r, invalid=%r, reference=%r)"
            % (
                self.candidate,
                self.quantity,
                self.explicit_quantity,
                self.invalid_quantity,
                self.reference,
            )
        )


class UnmatchedCandidate(object):
    """
    A requested item that could not be turned into an order line.
    """

    __slots__ = (
        "candidate",
        "reason",
        "options",
    )

    def __init__(
        self,
        candidate,
        reason=REASON_UNMATCHED,
        options=None,
    ):
        self.candidate = str(candidate or "").strip()
        self.reason = reason
        self.options = tuple(options or ())

    def to_contract(self):

        entry = {
            "candidate": self.candidate,
            "reason": self.reason,
        }

        if self.options:
            entry["options"] = list(self.options)

        return entry

    def __repr__(self):

        return (
            "UnmatchedCandidate(candidate=%r, reason=%r, "
            "options=%r)"
            % (
                self.candidate,
                self.reason,
                list(self.options),
            )
        )


class OrderInterpretation(object):
    """
    The one stable internal representation of a customer request.
    """

    __slots__ = (
        "operation",
        "items",
        "unmatched",
        "source",
        "is_question",
        "message",
    )

    def __init__(
        self,
        operation=OPERATION_ORDER,
        items=None,
        unmatched=None,
        source=SOURCE_DETERMINISTIC,
        is_question=False,
        message="",
    ):
        self.operation = operation
        self.items = list(items or ())
        self.unmatched = list(unmatched or ())
        self.source = source
        self.is_question = bool(is_question)
        self.message = str(message or "")

    def to_contract(self):

        return {
            "items": [
                item.to_contract()
                for item in self.items
            ],
            "unmatched": [
                entry.to_contract()
                for entry in self.unmatched
            ],
        }

    @property
    def has_candidates(self):

        return bool(self.items)

    def __repr__(self):

        return (
            "OrderInterpretation(operation=%r, source=%r, "
            "items=%r, unmatched=%r)"
            % (
                self.operation,
                self.source,
                self.items,
                self.unmatched,
            )
        )


class ResolvedLine(object):
    """
    One order line tied to a real Menu row.
    """

    __slots__ = (
        "menu",
        "quantity",
        "price",
        "subtotal",
        "resolution",
        "candidate",
    )

    def __init__(
        self,
        menu,
        quantity,
        price,
        subtotal,
        resolution=None,
        candidate="",
    ):
        self.menu = menu
        self.quantity = int(quantity)
        self.price = float(price)
        self.subtotal = float(subtotal)
        self.resolution = resolution
        self.candidate = candidate

    def to_legacy_line(self):

        return {
            "name": self.menu.name,
            "quantity": self.quantity,
            "price": self.price,
            "subtotal": self.subtotal,
        }


class OrderResolution(object):
    """
    The deterministic outcome of resolving an interpretation.
    """

    __slots__ = (
        "interpretation",
        "lines",
        "unmatched",
        "resolutions",
    )

    def __init__(
        self,
        interpretation,
        lines=None,
        unmatched=None,
        resolutions=None,
    ):
        self.interpretation = interpretation
        self.lines = list(lines or ())
        self.unmatched = list(unmatched or ())
        self.resolutions = list(resolutions or ())

    @property
    def total(self):

        return float(
            sum(
                line.subtotal
                for line in self.lines
            )
        )

    @property
    def unmatched_candidates(self):

        return [
            entry.candidate
            for entry in self.unmatched
            if entry.candidate
        ]

    def ambiguous(self):

        for entry in self.unmatched:
            if entry.reason == REASON_AMBIGUOUS:
                return True

        return False

    def to_legacy_dict(self, currency="FCFA"):

        """
        The shape every existing caller already consumes.
        """

        return {
            "items": [
                line.to_legacy_line()
                for line in self.lines
            ],
            "total": self.total,
            "currency": currency,
            "status": "pending",
            "unmatched": self.unmatched_candidates,
        }

    def to_diagnostic_dict(self):

        return {
            "interpretation": (
                self.interpretation.to_contract()
            ),
            "lines": [
                {
                    "candidate": line.candidate,
                    "name": line.menu.name,
                    "menu_id": line.menu.id,
                    "quantity": line.quantity,
                    "price": line.price,
                    "subtotal": line.subtotal,
                }
                for line in self.lines
            ],
            "unmatched": [
                entry.to_contract()
                for entry in self.unmatched
            ],
            "resolutions": [
                resolution.to_dict()
                for resolution in self.resolutions
            ],
        }

    def __repr__(self):

        return (
            "OrderResolution(lines=%r, unmatched=%r)"
            % (self.lines, self.unmatched)
        )


# ============================================================
# CANDIDATE EXTRACTION (DETERMINISTIC)
# ============================================================

def _validated_quantity(raw_quantity):
    """
    Turn a parsed quantity into a business-valid one.

    Returns (quantity, invalid).

    A zero or negative quantity is INVALID. It is never coerced to 1,
    because "zero burgers" must not become a real order line.
    """

    if raw_quantity is None:
        return None, False

    if (
        raw_quantity < MIN_QUANTITY
        or raw_quantity > MAX_QUANTITY
    ):
        return None, True

    return int(raw_quantity), False


def _coalesce_segments(
    segments,
    business_id,
    menu_items,
):
    """
    Re-join adjacent segments that are really one product name.

    "chicken and chips" must stay one candidate when this business
    sells a product called "Chicken and Chips", even though the same
    conjunction separates two real products elsewhere.

    The decision is made from this business's own Menu rows, never
    from a guess.
    """

    if not menu_items or len(segments) < 2:
        return segments

    def resolves_exactly(text):
        resolution = resolve_menu_candidate(
            business_id,
            text,
            menu_items=menu_items,
        )

        return resolution.status == "exact"

    whole = " ".join(segments)

    if resolves_exactly(whole):
        return [whole]

    coalesced = []
    index = 0

    while index < len(segments):

        if index + 1 < len(segments):
            merged = (
                segments[index]
                + " "
                + segments[index + 1]
            )

            if resolves_exactly(merged):
                coalesced.append(merged)
                index += 2
                continue

        coalesced.append(segments[index])
        index += 1

    return coalesced


def _candidate_from_segment(
    segment,
    operation,
):
    """
    Interpret one segment into a candidate line.
    """

    text = str(segment or "").strip()

    if not text:
        return None

    quantity = None
    explicit = False

    if operation == OPERATION_SET:
        # "set burgers to 4": the item reference comes first.
        text, quantity, explicit = (
            extract_trailing_quantity(text)
        )

        if quantity is None:
            # "make it 3": the quantity stands alone at the end.
            text, quantity, explicit = (
                extract_bare_trailing_quantity(text)
            )

        if quantity is None:
            # "set 3 burgers": the customer put the number first.
            text, quantity, explicit = (
                extract_leading_quantity(text)
            )
    else:
        text, quantity, explicit = (
            extract_leading_quantity(text)
        )

        if not explicit:
            # "lemonades x 0" and "burgers times 3" put the quantity
            # after the product. Only the multiplier form is read
            # here: the "to N" bridge means an absolute assignment and
            # belongs to the set-quantity path.
            text, quantity, explicit = (
                extract_trailing_multiplier(text)
            )

    text = drop_determiners(
        clean_candidate_text(text)
    )

    if not text:
        if quantity is None:
            return None

        # "make it 3": the quantity is the whole message and the item
        # has to come from the conversation state.
        return OrderItemCandidate(
            candidate="",
            quantity=quantity,
            explicit_quantity=explicit,
            reference=True,
        )

    if is_reference_only(text):
        return OrderItemCandidate(
            candidate="",
            quantity=quantity,
            explicit_quantity=explicit,
            reference=True,
        )

    validated, invalid = _validated_quantity(quantity)

    if quantity is None:
        validated = 1

    return OrderItemCandidate(
        candidate=text,
        quantity=validated,
        explicit_quantity=explicit,
        invalid_quantity=invalid,
    )


def _merge_repeated_candidates(candidates):
    """
    Merge repeated candidate phrases deterministically.

    "two burgers and one burger" is three burgers, not two order
    lines. Summing keeps the arithmetic identical to a customer who
    typed "three burgers", and it gives each product one line, which
    is what the turn-effect ledger and the pending order expect.
    """

    merged = []
    index_by_candidate = {}

    for candidate in candidates:

        key = candidate.candidate.lower()

        if key in index_by_candidate:
            existing = index_by_candidate[key]

            if candidate.reference and not existing.reference:
                continue

            if existing.invalid_quantity or (
                candidate.invalid_quantity
            ):
                existing.invalid_quantity = True
                existing.quantity = None
                continue

            if existing.quantity is None:
                existing.quantity = candidate.quantity

            elif candidate.quantity is not None:
                existing.quantity = (
                    existing.quantity
                    + candidate.quantity
                )
                existing.explicit_quantity = True

            continue

        entry = OrderItemCandidate(
            candidate=candidate.candidate,
            quantity=candidate.quantity,
            explicit_quantity=candidate.explicit_quantity,
            invalid_quantity=candidate.invalid_quantity,
            reference=candidate.reference,
        )

        index_by_candidate[key] = entry
        merged.append(entry)

    return merged


def interpret_order_message(
    message,
    operation=None,
    business_id=None,
    menu_items=None,
    allowed_operations=None,
):
    """
    Deterministically turn one customer message into the canonical
    contract.

    operation may be forced by the caller ("add", "remove", "set")
    when the mutation layer already decided what the turn is. The
    grammar is still read from the message, so "i want to add a coke"
    and "set cokes to 2" lose their verb and keep their item.

    allowed_operations restricts which turn this entry point accepts.
    A new order accepts "order" and "add"; a removal or an absolute
    quantity change belongs to the mutation layer and must never
    create a new order line here.
    """

    raw_message = str(message or "").strip()

    interpretation = OrderInterpretation(
        operation=operation or OPERATION_ORDER,
        message=raw_message,
    )

    if not raw_message:
        return interpretation

    # --------------------------------------------------------
    # A QUESTION IS NEVER AN ORDER
    # --------------------------------------------------------
    #
    # "do you have burgers", "il y a quoi comme pizza" and
    # "combien coûte une limonade" must never create an order line,
    # not even when they contain a product name and a number.

    if operation is None and looks_like_question(
        raw_message
    ):
        interpretation.is_question = True

        return interpretation

    tokens = strip_conversational_prefixes(
        merge_contractions(
            tokenize(raw_message)
        )
    )

    if not tokens:
        return interpretation

    detected_operation, remainder_tokens, _prefix = (
        detect_operation(tokens)
    )

    interpretation.operation = (
        operation
        or detected_operation
        or OPERATION_ORDER
    )

    if (
        allowed_operations is not None
        and interpretation.operation
        not in allowed_operations
    ):
        # The turn belongs to another entry point. Nothing is
        # interpreted here, and nothing is guessed.
        return interpretation

    remainder = " ".join(remainder_tokens).strip()

    if not remainder:
        return interpretation

    segments = split_segments(remainder)

    segments = _coalesce_segments(
        segments,
        business_id,
        menu_items,
    )

    candidates = []

    for segment in segments:
        candidate = _candidate_from_segment(
            segment,
            interpretation.operation,
        )

        if candidate is None:
            continue

        candidates.append(candidate)

    if not candidates:
        return interpretation

    interpretation.items = _merge_repeated_candidates(
        candidates
    )

    return interpretation


def interpret_with_reference(
    message,
    reference_candidate,
    operation=OPERATION_ORDER,
    business_id=None,
    menu_items=None,
    default_quantity=1,
    allowed_operations=None,
):
    """
    Interpret a message that refers to something already ordered.

    "add two more" / "remove one" / "make it 3" carry no product of
    their own. The item comes from the caller's conversation state
    and is only substituted when the message really is a reference.

    When the conversation state cannot supply a reference the result
    is an explicit ambiguity, never a guess.
    """

    interpretation = interpret_order_message(
        message,
        operation=operation,
        business_id=business_id,
        menu_items=menu_items,
        allowed_operations=allowed_operations,
    )

    if not interpretation.items:
        return interpretation

    reference = str(reference_candidate or "").strip()

    for candidate in interpretation.items:
        if not candidate.reference:
            continue

        if not reference:
            continue

        candidate.candidate = reference
        candidate.reference = False

        if not candidate.explicit_quantity:
            candidate.quantity = default_quantity

    still_referencing = [
        candidate
        for candidate in interpretation.items
        if candidate.reference
    ]

    if still_referencing:
        interpretation.items = [
            candidate
            for candidate in interpretation.items
            if not candidate.reference
        ]

        interpretation.unmatched.append(
            UnmatchedCandidate(
                candidate=(
                    still_referencing[0].candidate
                    or "that item"
                ),
                reason=REASON_REFERENCE_MISSING,
            )
        )

    return interpretation


# ============================================================
# DETERMINISTIC RESOLUTION
# ============================================================

def resolve_interpretation(
    interpretation,
    business_id,
    menu_items=None,
):
    """
    Tie every candidate to exactly one real Menu row of this
    business, or explain why it cannot be tied.

    Prices and totals are computed here, from the database.
    """

    lines = []
    unmatched = []
    resolutions = []

    index_by_menu_id = {}

    for candidate in interpretation.items:

        if candidate.invalid_quantity:

            unmatched.append(
                UnmatchedCandidate(
                    candidate=candidate.candidate,
                    reason=REASON_INVALID_QUANTITY,
                )
            )

            continue

        if candidate.reference and not candidate.candidate:
            # "add 2 more" with nothing in context to refer to.
            # Reporting the ambiguity is the only honest answer.
            unmatched.append(
                UnmatchedCandidate(
                    candidate="",
                    reason=REASON_REFERENCE_MISSING,
                )
            )

            continue

        if not candidate.candidate:
            continue

        resolution = resolve_menu_candidate(
            business_id,
            candidate.candidate,
            menu_items=menu_items,
        )

        resolutions.append(resolution)

        if not resolution.resolved:
            unmatched.append(
                UnmatchedCandidate(
                    candidate=candidate.candidate,
                    reason=(
                        REASON_AMBIGUOUS
                        if resolution.status == "ambiguous"
                        else REASON_UNMATCHED
                    ),
                    options=resolution.names,
                )
            )

            continue

        quantity = candidate.quantity

        if not quantity or quantity < MIN_QUANTITY:
            continue

        # The price is the database price, always.
        price = float(
            resolution.item.price or 0
        )

        existing = index_by_menu_id.get(
            resolution.item.id
        )

        if existing is not None:
            # Same product requested twice in one message.
            existing.quantity += quantity
            existing.subtotal = (
                existing.price * existing.quantity
            )
            continue

        line = ResolvedLine(
            menu=resolution.item,
            quantity=quantity,
            price=price,
            subtotal=float(price * quantity),
            resolution=resolution,
            candidate=candidate.candidate,
        )

        index_by_menu_id[resolution.item.id] = line

        lines.append(line)

    # Entries the interpretation already refused to propose (a
    # candidate the language model invented) are reported alongside
    # the ones the resolver could not tie to a Menu row. They are
    # never order lines.
    combined_unmatched = (
        list(interpretation.unmatched) + unmatched
    )

    return OrderResolution(
        interpretation=interpretation,
        lines=lines,
        unmatched=combined_unmatched,
        resolutions=resolutions,
    )


def interpret_and_resolve(
    message,
    business_id,
    operation=None,
    menu_items=None,
    reference_candidate=None,
    default_quantity=1,
    allowed_operations=None,
):
    """
    The single entry point used by every order entry point.
    """

    if reference_candidate:

        interpretation = interpret_with_reference(
            message,
            reference_candidate,
            operation=(
                operation or OPERATION_ORDER
            ),
            business_id=business_id,
            menu_items=menu_items,
            default_quantity=default_quantity,
            allowed_operations=allowed_operations,
        )

    else:

        interpretation = interpret_order_message(
            message,
            operation=operation,
            business_id=business_id,
            menu_items=menu_items,
            allowed_operations=allowed_operations,
        )

    return resolve_interpretation(
        interpretation,
        business_id,
        menu_items=menu_items,
    )


# ============================================================
# LANGUAGE-MODEL FALLBACK
# ============================================================

REPORTABLE_REASONS = frozenset(
    (
        REASON_AMBIGUOUS,
        REASON_REFERENCE,
        REASON_INVALID_QUANTITY,
    )
)


def needs_language_fallback(
    interpretation,
    resolution=None,
):
    """
    Whether the deterministic pass leaves room for the language
    model to help.

    The model may only re-segment a message the deterministic layer
    could not understand at all. Anything else is refused:

    - a question is not an order,
    - an ambiguity, a rejected quantity or a missing reference is a
      decision the customer has to make, not a parsing failure,
    - a candidate that read cleanly but matched no Menu row is not a
      parsing failure either. The words the customer used are already
      in hand, and the product simply is not sold here. Asking a model
      to read the same sentence again, with this business's menu in
      the prompt, is how a language model ends up substituting a
      product the customer never named.

    The reasons checked here include the ones the RESOLVER produced,
    not only the ones the grammar produced, because an ambiguity is
    detected against the database.
    """

    if interpretation.is_question:
        return False

    for entry in interpretation.unmatched:
        if entry.reason in REPORTABLE_REASONS:
            return False

    if resolution is not None:

        for entry in resolution.unmatched:
            if entry.reason in REPORTABLE_REASONS:
                return False

        if resolution.lines:
            # Something was already understood. The rest of the message
            # is reported as unmatched rather than guessed at.
            return False

    # Only a message that produced no candidate at all is a message
    # this layer could not read.
    return not interpretation.has_candidates


# A proposed candidate token counts as "spoken by the customer" at the
# same similarity the resolver already trusts for a menu word. One
# constant, so a spelling mistake ("chiken" / "chicken") is normalised
# but an unrelated word never is.
GROUNDING_MINIMUM_SIMILARITY = TOKEN_MATCH_THRESHOLD


def candidate_is_grounded(candidate, message):
    """
    Whether every content word of a proposed candidate was actually
    spoken by the customer.

    The language model may normalise a candidate the customer really
    gave -- fix a spelling mistake, drop a determiner, singularise a
    plural, read a French word as its menu form -- but it must never
    turn a request that named no product ("something filling", "je
    veux quelque chose de bon") into a real menu item. Every token of
    the candidate therefore has to be traceable, by the same token
    similarity the resolver already trusts, to a token of the original
    message.

    An empty message grounds nothing: with no customer words to check
    against, the only safe answer is that the candidate is not
    grounded.
    """

    candidate_tokens = tokenize(candidate)
    spoken_tokens = tokenize(message)

    if not candidate_tokens or not spoken_tokens:
        return False

    for token in candidate_tokens:

        if not any(
            token_pair_similarity(token, spoken)
            >= GROUNDING_MINIMUM_SIMILARITY
            for spoken in spoken_tokens
        ):
            return False

    return True


def interpretation_from_language_model(
    payload,
    operation=OPERATION_ORDER,
    message="",
):
    """
    Convert the language model's strict JSON into the canonical
    contract.

    The model only proposes candidate phrases and quantities. It
    cannot name a Menu row, a price or a total, and whatever it
    returns is still resolved deterministically afterwards.

    Any line the model reports with an invalid quantity is kept as an
    explicit invalid-quantity entry, never silently repaired.
    """

    if not isinstance(payload, dict):
        return OrderInterpretation(
            operation=operation,
            source=SOURCE_LANGUAGE_MODEL,
            message=message,
        )

    items = payload.get("items")

    if not isinstance(items, list):
        items = []

    candidates = []

    ungrounded = []

    for entry in items:

        if isinstance(entry, dict):

            text = str(
                entry.get("candidate")
                or entry.get("name")
                or ""
            ).strip()

            raw_quantity = entry.get("quantity", None)

        elif isinstance(entry, str):
            text = entry.strip()
            raw_quantity = None

        else:
            continue

        if not text:
            continue

        text = drop_determiners(
            clean_candidate_text(text)
        )

        if not text:
            continue

        if not candidate_is_grounded(text, message):

            # The model proposed a product the customer never named.
            # It is reported, never ordered, and it never reaches the
            # resolver, so it cannot be tied to a real Menu row.
            ungrounded.append(
                UnmatchedCandidate(
                    candidate=text,
                    reason=REASON_UNGROUNDED,
                )
            )

            continue

        quantity = parse_quantity(raw_quantity)

        if quantity is None:
            validated, invalid = (
                1,
                raw_quantity is not None,
            )
            explicit = raw_quantity is not None

        else:
            validated, invalid = _validated_quantity(
                quantity
            )
            explicit = True

        candidates.append(
            OrderItemCandidate(
                candidate=text,
                quantity=validated,
                explicit_quantity=explicit,
                invalid_quantity=invalid,
            )
        )

    interpretation = OrderInterpretation(
        operation=operation,
        source=SOURCE_LANGUAGE_MODEL,
        message=message,
    )

    interpretation.items = _merge_repeated_candidates(
        candidates
    )

    if ungrounded:

        seen = set()
        deduped = []

        for entry in ungrounded:

            if entry.candidate in seen:
                continue

            seen.add(entry.candidate)
            deduped.append(entry)

        interpretation.unmatched = deduped

    return interpretation


def log_resolution(
    business_id,
    message,
    resolution,
    context="order",
):
    """
    One structured trace for every interpreted turn.

    Prices in this log always come from the database, so it is safe
    to read as an audit trail of what was understood and why.
    """

    payload = resolution.to_diagnostic_dict()

    logger.info(
        "Order interpretation [%s] business_id=%s "
        "message=%r operation=%r source=%r lines=%d "
        "unmatched=%r",
        context,
        business_id,
        str(message)[:200],
        resolution.interpretation.operation,
        resolution.interpretation.source,
        len(resolution.lines),
        payload["unmatched"],
    )
