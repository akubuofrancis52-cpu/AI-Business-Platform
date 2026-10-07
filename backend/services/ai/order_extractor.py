"""
Thin adapter between the API/agent layer and the canonical order
interpreter.

This module owns no grammar, no aliases and no matching logic. It
only:

* loads the real menu of the current business from the database,
* runs the deterministic interpretation,
* asks the language model for help ONLY when the deterministic pass
  could not understand the message at all, and
* returns the stable legacy shape every existing caller consumes.

The language model never decides what a product is and never
produces a price: it may only re-segment a message into candidate
phrases, which are then resolved against the database exactly like
candidates that came from the deterministic pass.
"""

import json
import logging

from services.ai.openai_provider import OpenAIProvider
from services.ai import order_interpreter

from models.menu import Menu
from services.menu.service import menu_ordering_order


logger = logging.getLogger(__name__)


CURRENCY = "FCFA"

# A brand new order may legitimately be phrased as "order" or "add".
# A removal or an absolute quantity change belongs to the pending-order
# mutation layer and must never create a new order line here.
NEW_ORDER_OPERATIONS = (
    order_interpreter.OPERATION_ORDER,
    order_interpreter.OPERATION_ADD,
)


def empty_result():
    """
    The neutral order result. No lines, no total, nothing pending.
    """

    return {
        "items": [],
        "total": 0.0,
        "currency": CURRENCY,
        "status": "pending",
        "unmatched": [],
    }


# ============================================================
# JSON EXTRACTION
# ============================================================

def _extract_json(response):
    """
    Pull a JSON object out of a language-model reply.
    """

    if not response:
        return None

    response = str(response).strip()

    # Remove markdown fences
    for fence in ("```json", "```JSON", "```"):
        response = response.replace(fence, "")

    response = response.strip()

    # Direct JSON
    try:

        data = json.loads(response)

        if isinstance(data, dict):
            return data

    except json.JSONDecodeError:
        pass

    # Embedded JSON
    start = response.find("{")
    end = response.rfind("}")

    if (
        start != -1
        and end != -1
        and end > start
    ):

        try:

            data = json.loads(
                response[start:end + 1]
            )

            if isinstance(data, dict):
                return data

        except json.JSONDecodeError:
            pass

    return None


# ============================================================
# MENU LOADING
# ============================================================

def load_available_menu(business_id):
    """
    The real, available menu of one business.

    This is the only source of product identity, price and category.
    Nothing in this module may answer for another business.
    """

    return (
        Menu.query
        .filter_by(
            business_id=business_id,
            available=True,
        )
        .order_by(*menu_ordering_order())
        .all()
    )


# ============================================================
# DETERMINISTIC EXTRACTION
# ============================================================

def _try_fast_order_extraction(
    customer_message,
    menu_items,
    business_id=None,
):
    """
    Deterministic extraction, with no language model involved.

    Kept as a named entry point for callers that already hold the
    menu list. Returns None when nothing could be resolved, so the
    caller can decide whether to try another route.
    """

    resolution = order_interpreter.interpret_and_resolve(
        customer_message,
        business_id,
        menu_items=menu_items,
        allowed_operations=NEW_ORDER_OPERATIONS,
    )

    if not resolution.lines:
        return None

    return resolution.to_legacy_dict(currency=CURRENCY)


# ============================================================
# LANGUAGE-MODEL FALLBACK
# ============================================================

def _build_extraction_prompt(
    customer_message,
    menu_items,
):
    """
    Ask the model for candidate phrases only.

    The model is told, explicitly, that it must not name products, must
    not decide identity and must not produce prices, because each of
    those is a decision that has to stay deterministic and
    database-backed.
    """

    menu_names = [
        item.name
        for item in menu_items
    ]

    menu_text = "\n".join(
        "- %s" % name
        for name in menu_names
    )

    return """
You extract the ITEMS a customer is ordering.

You are a parser, not a decision maker.

Rules:
- Return ONLY valid JSON. No markdown, no explanation.
- "items" holds one entry per item the customer explicitly asked for.
- "candidate" must be the customer's OWN words for the item, copied
  from their message. Never replace them with a menu name.
- "quantity" must be a positive integer. Use 1 when no quantity is
  given.
- A request for zero, or for a negative amount, is not an order:
  report it in "unmatched".
- Put anything you cannot read as an item into "unmatched".
- Do NOT choose a menu item. Do NOT invent products.
- Do NOT output prices, totals, categories, currency or ids.
- Do NOT recommend, greet, answer questions or calculate anything.
- If the customer is not ordering food or drinks, return empty "items".

AVAILABLE MENU (context only, for spelling):
{menu_text}

REQUIRED JSON:
{{
  "items": [
    {{"candidate": "customer's own words", "quantity": 1}}
  ],
  "unmatched": []
}}

CUSTOMER:
{customer_message}
""".format(
        menu_text=menu_text,
        customer_message=customer_message,
    )


def _extract_with_language_model(
    business_id,
    customer_message,
    menu_items,
):
    """
    Last resort for a message the grammar could not parse.

    The model's reply is converted into the canonical contract and then
    resolved against the database with exactly the same code path as a
    deterministic extraction. If the reply is unusable the message is
    reported as unresolved instead of being guessed at.
    """

    prompt = _build_extraction_prompt(
        customer_message,
        menu_items,
    )

    ai = OpenAIProvider()

    response = ai.generate(
        prompt,
        temperature=0,
        max_tokens=200,
    )

    logger.info(
        "Order extraction fallback response: %s",
        response,
    )

    data = _extract_json(response)

    if not isinstance(data, dict):
        return None

    interpretation = (
        order_interpreter.interpretation_from_language_model(
            data,
            operation=order_interpreter.OPERATION_ORDER,
            message=customer_message,
        )
    )

    resolution = (
        order_interpreter.resolve_interpretation(
            interpretation,
            business_id,
            menu_items=menu_items,
        )
    )

    return resolution


# ============================================================
# PUBLIC ENTRY POINT
# ============================================================

def interpret_new_order(
    business_id,
    customer_message,
    menu_items=None,
    allow_language_fallback=True,
):
    """
    Interpret one new-order message and return the full canonical
    resolution.

    This is the shared entry point for the API endpoint and for the
    pending-order preview, so both see exactly the same
    interpretation, the same ambiguity reports and the same
    database prices.
    """

    customer_message = str(
        customer_message or ""
    ).strip()

    if menu_items is None:
        menu_items = load_available_menu(
            business_id
        )

    if not customer_message or not menu_items:

        interpretation = (
            order_interpreter.OrderInterpretation(
                operation=(
                    order_interpreter.OPERATION_ORDER
                ),
                message=customer_message,
            )
        )

        return order_interpreter.OrderResolution(
            interpretation=interpretation
        )

    # ========================================================
    # DETERMINISTIC PASS
    # ========================================================

    resolution = order_interpreter.interpret_and_resolve(
        customer_message,
        business_id,
        menu_items=menu_items,
        allowed_operations=NEW_ORDER_OPERATIONS,
    )

    order_interpreter.log_resolution(
        business_id,
        customer_message,
        resolution,
        context="new_order",
    )

    if resolution.lines:
        return resolution

    # ========================================================
    # FALLBACK, ONLY WHEN NOTHING WAS UNDERSTOOD
    # ========================================================

    if not allow_language_fallback:
        return resolution

    if not order_interpreter.needs_language_fallback(
        resolution.interpretation,
        resolution,
    ):
        # A question, an ambiguity or a rejected quantity. The model is
        # not asked to paper over any of those.
        return resolution

    fallback = _extract_with_language_model(
        business_id,
        customer_message,
        menu_items,
    )

    if fallback is None:
        logger.error(
            "Invalid order extraction response for %r",
            customer_message,
        )

        raise ValueError(
            "AI returned invalid order JSON."
        )

    if not fallback.unmatched:
        # The deterministic pass may already have reported what it
        # could not resolve. That report is never dropped in favour
        # of a model reply that stayed silent about it.
        fallback.unmatched = list(
            resolution.unmatched
        )

    order_interpreter.log_resolution(
        business_id,
        customer_message,
        fallback,
        context="new_order_fallback",
    )

    return fallback


def extract_order(
    business_id,
    customer_message,
):
    """
    Interpret one new-order message against the real menu.

    Never creates or mutates an order. The result is a pending-order
    preview shape with database prices, which is what the caller has
    always received.
    """

    resolution = interpret_new_order(
        business_id,
        customer_message,
    )

    return resolution.to_legacy_dict(currency=CURRENCY)
