"""Feedback-intent orchestration for the restaurant assistant.

The handler owns the feedback-specific flow while receiving provider, response,
and persistence dependencies from the main agent boundary.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def handle_customer_feedback(
    *,
    customer,
    business_id,
    phone,
    message,
    language,
    history,
    image_context,
    provider_factory,
    classify_customer_feedback_fn,
    classify_customer_feedback_ai_fn,
    get_recent_relevant_order_fn,
    save_customer_interaction_fn,
    generate_feedback_response_fn,
    db_session,
    customer_response_fn,
):
    """Run the established feedback flow and return its response payload."""

    if not customer:

        return {
            "type": "response",
            "message": customer_response_fn(
                "Thank you for your feedback. "
                "We really appreciate you taking "
                "the time to let us know.",
                message,
            ),
        }

    feedback_sentiment = classify_customer_feedback_fn(
        message
    )

    if not feedback_sentiment:

        feedback_sentiment = (
            classify_customer_feedback_ai_fn(
                provider_factory(),
                message,
            )
        )

    recent_order = (
        get_recent_relevant_order_fn(
            customer.id,
            business_id,
        )
    )

    try:

        save_customer_interaction_fn(
            customer=customer,
            business_id=business_id,
            message=message,
            interaction_type="feedback",
            sentiment=feedback_sentiment,
            order=recent_order,
        )

        db_session.commit()

    except Exception:

        db_session.rollback()

        logger.exception(
            "Failed to save customer feedback interaction."
        )

    return {
        "type": "response",
        "message": generate_feedback_response_fn(
            provider=provider_factory(),
            business_id=business_id,
            phone=phone,
            message=message,
            language=language,
            history=history,
            customer=customer,
            sentiment=feedback_sentiment,
            order=recent_order,
            image_context=image_context,
        ),
    }
