"""Non-order intent handlers for off-topic and restaurant information.

The main agent injects the tenant-aware information lookup, lazy provider,
response composer, and customer-response wrapper.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def handle_off_topic_intent(*, message, customer_response_fn):
    """Return the existing restaurant-scope boundary response."""
    return {
        "type": "response",
        "message": customer_response_fn(
            "I'm the restaurant's AI assistant, so I can "
            "only help with the menu, orders, delivery, "
            "and other restaurant-related questions.",
            message,
        ),
    }


def handle_restaurant_info_intent(
    *,
    business_id,
    phone,
    message,
    language,
    history,
    get_restaurant_info_fn,
    provider_factory,
    build_tool_response_fn,
    customer_response_fn,
):
    """Look up and compose restaurant information without owning tenant data.

    Provider initialization remains lazy: the provider is only requested after
    a successful information lookup, matching the original agent route.
    """
    try:
        result = get_restaurant_info_fn(business_id, message)

        if not result.get("success"):
            return {
                "type": "response",
                "message": customer_response_fn(
                    result.get(
                        "message",
                        "That information is not available right now.",
                    ),
                    message,
                ),
            }

        return build_tool_response_fn(
            provider=provider_factory(),
            business_id=business_id,
            phone=phone,
            message=message,
            language=language,
            history=history,
            tool_result=result,
        )

    except Exception:
        logger.exception("Restaurant information lookup failed.")
        return {
            "type": "response",
            "message": customer_response_fn(
                "I couldn't retrieve that restaurant information right now.",
                message,
            ),
        }
