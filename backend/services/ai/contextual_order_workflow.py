"""Context-aware resolution of short restaurant order references.

This workflow resolves phrases such as "I'll take that one" against the
customer's recent conversation and the tenant's available menu. Database
access, provider creation, order-preview creation, and response formatting are
injected by the main agent so the workflow does not own persistence or payment
state.
"""

from __future__ import annotations

import json
import logging

from services.ai.language import normalize_language_name

logger = logging.getLogger(__name__)

_CONTEXTUAL_ORDER_REFERENCE_PHRASES = (
    "the one",
    "that one",
    "this one",
    "the chicken one",
    "the pizza one",
    "that pizza",
    "this pizza",
    "i'll take that",
    "ill take that",
    "i will take that",
    "i'll take the",
    "ill take the",
    "i will take the",
    "give me that",
    "give me the",
    "i want that one",
    "i want the",
    "i'll have that",
    "ill have that",
    "i will have that",
    # French contextual references (normalized by the agent before routing).
    "celui là",
    "celui la",
    "celui ci",
    "celle là",
    "celle la",
    "celle ci",
    "ceux-là",
    "ceux là",
    "ceux la",
    "celles là",
    "celles la",
    "je vais prendre ça",
    "je vais prendre ca",
    "je vais prendre cela",
    "je vais prendre celui",
    "je vais prendre celle",
    "je prends ça",
    "je prends ca",
    "je prends cela",
    "je prends celui",
    "je prends celle",
    "je voudrais celui",
    "je voudrais celle",
    "je veux celui",
    "je veux celle",
    "je choisis celui",
    "je choisis celle",
    "je choisis cette option",
    "prends celui",
    "prends celle",
    "donne moi ça",
    "donne moi ca",
    "donne moi cela",
    "donne moi celui",
    "donne moi celle",
    "donnez moi ça",
    "donnez moi ca",
    "donnez moi cela",
    "donnez moi celui",
    "donnez moi celle",
    "je prends le même",
    "je prends la même",
    "je veux le même",
    "je veux la même",
    "je voudrais le même",
    "je voudrais la même",
    "la même chose",
    "je prends le meme",
    "je prends la meme",
    "je veux le meme",
    "je veux la meme",
    "je voudrais le meme",
    "je voudrais la meme",
    "la meme chose",
    "ce dernier",
    "cette option",
)


def _parse_resolution_payload(response_text):
    """Parse direct JSON or a JSON object embedded in provider text."""
    try:
        resolved = json.loads(response_text)
    except (json.JSONDecodeError, TypeError):
        start = response_text.find("{")
        end = response_text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return None
        try:
            resolved = json.loads(response_text[start:end + 1])
        except (json.JSONDecodeError, TypeError):
            return None

    return resolved if isinstance(resolved, dict) else None


def try_resolve_contextual_order_reference(
    *,
    normalized_message,
    message,
    history,
    language,
    business_id,
    phone,
    customer_id,
    menu_items_loader_fn,
    format_history_fn,
    provider_factory,
    clean_text_fn,
    create_order_preview_fn,
    recommendation_opted_out_fn,
    build_complementary_suggestion_fn,
    currency_symbol_for_business_fn,
    compose_order_preview_lines_fn,
    append_item_customization_lines_fn,
    append_tax_breakdown_fn,
    translate_order_preview_fn,
    customer_response_fn,
):
    """Return a composed preview when a contextual reference resolves exactly.

    Returns ``None`` when the current text is not a contextual reference, the
    provider cannot resolve a concrete menu item, the exact menu-name check
    fails, or preview creation does not succeed. The caller can then preserve
    its normal explicit-order fallback behavior.
    """
    language = normalize_language_name(language)

    if not any(
        phrase in normalized_message
        for phrase in _CONTEXTUAL_ORDER_REFERENCE_PHRASES
    ):
        return None

    try:
        menu_items = menu_items_loader_fn(business_id)
        menu_context = "\n".join(
            f"- {clean_text_fn(item.name)}"
            for item in menu_items
            if getattr(item, "name", None)
        )
        history_text = format_history_fn(history)

        prompt = f"""
You resolve a customer's contextual restaurant order reference.

CUSTOMER MESSAGE:
{message}

RECENT CONVERSATION:
{history_text}

AVAILABLE MENU:
{menu_context}

TASK:
Determine whether the customer is referring to one specific menu item
based on the current message and recent conversation.

Return ONLY valid JSON:

{{
  "item": "Exact Menu Item Name",
  "quantity": 1
}}

RULES:
- Use ONLY an exact item from the available menu.
- Resolve the current message using the conversation, whether the customer
  writes in English or French.
- English examples include "the chicken one", "that pizza", and
  "I'll take that one".
- French examples include "celui-là", "celle-ci", "je vais prendre ça",
  and "je prends le même".
- Return the exact menu item name as written in the available menu; do not
  translate or invent menu names.
- Do not guess when the reference is genuinely ambiguous.
- If the reference cannot be resolved confidently, return:
  {{"item": null, "quantity": 0}}
- Quantity must be an integer.
"""

        response = provider_factory().generate(
            prompt,
            temperature=0,
            max_tokens=120,
        )
        response_text = clean_text_fn(response)
        resolved = _parse_resolution_payload(response_text)
        if not isinstance(resolved, dict):
            return None

        resolved_name = clean_text_fn(resolved.get("item") or "")
        if not resolved_name:
            return None

        try:
            resolved_quantity = max(
                1,
                int(resolved.get("quantity", 1) or 1),
            )
        except (TypeError, ValueError):
            resolved_quantity = 1

        matched_menu_item = None
        for menu_item in menu_items:
            menu_name = clean_text_fn(getattr(menu_item, "name", None) or "")
            if menu_name.lower() == resolved_name.lower():
                matched_menu_item = menu_name
                break

        if not matched_menu_item:
            return None

        resolved_order_message = (
            f"order {resolved_quantity} {matched_menu_item}"
        )
        result = create_order_preview_fn(
            business_id,
            phone,
            resolved_order_message,
        )
        if not result.get("success"):
            return None

        preview = result.get("preview")
        if not preview:
            return None

        items = preview.get("items", [])
        suggestion = None
        if not recommendation_opted_out_fn(message):
            suggestion = build_complementary_suggestion_fn(
                business_id,
                items,
                customer_id=customer_id,
            )

        if suggestion:
            logger.info(
                "Recommendation decision: "
                "business_id=%s customer_id=%s "
                "suggestion=%r source=order_preview",
                business_id,
                customer_id,
                suggestion,
            )

        closing_prompt = (
            "Would you like delivery or pickup?"
            if language != "French"
            else "Souhaitez-vous une livraison ou un retrait ?"
        )
        lines = compose_order_preview_lines_fn(
            preview=preview,
            currency_symbol=currency_symbol_for_business_fn(business_id),
            closing_prompt=closing_prompt,
            language=language,
            clean_text_fn=clean_text_fn,
            append_item_customization_lines_fn=append_item_customization_lines_fn,
            append_tax_breakdown_fn=append_tax_breakdown_fn,
            translate_order_preview_fn=translate_order_preview_fn,
            suggestion=suggestion,
        )
        return {
            "type": "response",
            "message": customer_response_fn(
                "\n".join(lines),
                message,
            ),
        }

    except Exception:
        logger.exception("Contextual order reference resolution failed.")
        return None
