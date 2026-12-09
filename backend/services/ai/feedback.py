"""Tenant-scoped feedback and recent-order persistence helpers."""

from __future__ import annotations

import json

from database.db import db
from models.customer_interaction import CustomerInteraction
from models.order import Order


def get_recent_relevant_order(
    customer_id,
    business_id,
):

    """
    Return the most relevant recent customer order.

    Priority:
    1. Completed / Delivered / Paid orders
    2. Most recent non-cancelled order
    """

    completed_statuses = (
        "Completed",
        "Delivered",
        "Paid",
    )

    completed_order = (
        Order.query
        .filter(
            Order.customer_id == customer_id,
            Order.business_id == business_id,
            (
                Order.status.in_(completed_statuses)
                | (
                    db.func.lower(
                        db.func.coalesce(
                            Order.payment_status,
                            ""
                        )
                    ) == "paid"
                )
            ),
        )
        .order_by(
            Order.id.desc()
        )
        .first()
    )

    if completed_order:
        return completed_order

    cancelled_status = db.func.lower(
        db.func.coalesce(
            Order.status,
            ""
        )
    ).in_(
        (
            "cancelled",
            "canceled",
        )
    )

    return (
        Order.query
        .filter(
            Order.customer_id == customer_id,
            Order.business_id == business_id,
            ~cancelled_status,
        )
        .order_by(
            Order.id.desc()
        )
        .first()
    )

def save_customer_interaction(
    customer,
    business_id,
    message,
    interaction_type,
    sentiment=None,
    order=None,
    metadata=None,
):

    if not customer or getattr(customer, "business_id", None) != business_id:
        return None

    if order and (
        getattr(order, "business_id", None) != business_id
        or getattr(order, "customer_id", None) != customer.id
    ):
        return None

    interaction = CustomerInteraction(
        customer_id=customer.id,
        business_id=business_id,
        order_id=(
            order.id
            if order
            else None
        ),
        interaction_type=interaction_type,
        sentiment=sentiment,
        message=message,
        metadata_json=(
            json.dumps(
                metadata,
                ensure_ascii=False
            )
            if metadata
            else None
        ),
    )

    db.session.add(
        interaction
    )

    return interaction
