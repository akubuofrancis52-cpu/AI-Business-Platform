"""Pure formatting for customer-facing pending-order previews.

Order creation, recommendation selection, pricing, and persistence remain in
the orchestration/services. This helper only formats an already-created
preview using callbacks supplied by the agent.
"""

from __future__ import annotations

from services.ai.language import normalize_language_name


def compose_order_preview_lines(
    *,
    preview,
    currency_symbol,
    closing_prompt,
    language,
    clean_text_fn,
    append_item_customization_lines_fn,
    append_tax_breakdown_fn,
    translate_order_preview_fn,
    suggestion=None,
):
    """Build translated preview lines without performing business operations."""
    language = normalize_language_name(language)
    items = preview.get("items", [])
    total = preview.get("total", 0)

    lines = ["Your order:", ""]
    for item in items:
        if not isinstance(item, dict):
            continue

        name = clean_text_fn(item.get("name") or "Item")
        quantity = item.get("quantity", 1)
        lines.append(f"• *{name}* × {quantity}")
        append_item_customization_lines_fn(
            lines,
            item,
            currency_symbol,
            language,
        )

    if suggestion:
        lines.extend(["", suggestion])

    append_tax_breakdown_fn(
        lines,
        preview,
        currency_symbol,
        language,
    )
    lines.extend([
        "",
        f"Total: {float(total):,.0f} {currency_symbol}",
        "",
        closing_prompt,
    ])

    return translate_order_preview_fn(
        lines,
        language,
        provider=None,
    )
