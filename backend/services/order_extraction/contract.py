"""
Structured order extraction: the contract between the model and the
deterministic core.

The rule
--------
The model interprets language. The backend validates truth.

Whatever the model returns, the following are NEVER taken on trust:

    menu_item_id     re-resolved against this tenant's menu
    price            discarded; Menu.price is read at order time
    available        re-checked against Menu.available
    business_id      comes from the authenticated turn, never from the
                     model
    total            recomputed from resolved items
    fulfillment      validated against the restaurant's config
    quantity         bounded and stock-checked

A model that hallucinates "Pad thai, 4 units, 12,000 FCFA" produces
either a correctly-priced Pad thai or an error. It cannot produce a
free meal.

Nothing in this module calls a language model. It defines the shape,
validates it, and re-resolves it. The model-facing side is a separate
concern and the existing services/ai/order_extractor.py keeps its
legacy dict contract until the intelligence layer is rebuilt on top of
this.
"""

import logging

from datetime import datetime, timezone

from database.db import db

from models.menu import Menu
from services.ai.order_executor import (
    MAX_ITEM_QUANTITY,
    escape_like,
)
from services.orders.lifecycle import (
    ALL_FULFILLMENT_METHODS,
    FULFILLMENT_DELIVERY,
    FULFILLMENT_PICKUP,
    OrderLifecycleError,
    validate_fulfillment,
)


logger = logging.getLogger(__name__)


class ExtractionValidationError(Exception):
    """
    A model-produced intent could not be validated.

    Carries the specific field that failed so the caller can decide
    whether to ask the customer or give up. The message never echoes
    the model's prices or ids, because those are the untrusted part.
    """

    def __init__(self, message, field=None):
        super().__init__(message)

        self.field = field


# ============================================================
# THE SHAPE
# ============================================================

def empty_intent():
    """
    A neutral structured intent.

    Every key is present and explicitly null/empty so a consumer never
    has to guess whether a missing key means "not provided" or
    "defaulted".
    """

    return {
        "items": [],
        "fulfillment_method": None,
        "delivery_address": None,
        "delivery_notes": None,
        "requested_pickup_time": None,
    }


def _coerce_quantity(value):
    """
    Model quantities arrive as ints, strings, or floats that are
    really ints. Anything else is a model error, not something to
    round.
    """

    if value is None:
        return 1

    if isinstance(value, bool):
        raise ExtractionValidationError(
            "Quantity must be a number.",
            field="items.quantity",
        )

    try:
        if isinstance(value, float) and not value.is_integer():
            raise ValueError

        return int(value)

    except (TypeError, ValueError):
        raise ExtractionValidationError(
            f"Unusable quantity: {value!r}.",
            field="items.quantity",
        )


def normalize_intent(raw, business):
    """
    Validate a model-produced intent and re-resolve it against the
    database.

    `raw` is whatever the model produced. It may be missing keys, may
    carry extra keys, and may carry wrong values. What comes back is
    the same intent with every truth-bearing field replaced by a value
    read from the database.

    Raises ExtractionValidationError on anything that cannot be
    resolved. Raising rather than silently dropping is deliberate: an
    order that quietly lost an item is worse than an order the
    customer was asked to confirm again.
    """

    intent = empty_intent()

    if not isinstance(raw, dict):
        raise ExtractionValidationError(
            "The extracted order was not an object.",
            field=None,
        )

    raw_items = raw.get("items") or []

    if not isinstance(raw_items, list):
        raise ExtractionValidationError(
            "The extracted items were not a list.",
            field="items",
        )

    resolved = []

    for entry in raw_items:
        if not isinstance(entry, dict):
            raise ExtractionValidationError(
                "An extracted item was not an object.",
                field="items",
            )

        quantity = _coerce_quantity(entry.get("quantity"))

        if quantity < 1 or quantity > MAX_ITEM_QUANTITY:
            raise ExtractionValidationError(
                f"Quantity {quantity} is outside 1-"
                f"{MAX_ITEM_QUANTITY}.",
                field="items.quantity",
            )

        menu = _resolve_menu_item(
            business,
            entry,
        )

        if menu is None:
            raise ExtractionValidationError(
                "An item in the extracted order is not on this "
                "restaurant's menu.",
                field="items.menu_item_reference",
            )

        if not menu.available:
            raise ExtractionValidationError(
                f"{menu.name} is currently unavailable.",
                field="items.menu_item_reference",
            )

        # `price` from the model, if present, is ignored without
        # comment. The database price is the price.
        resolved.append({
            "menu_id": menu.id,
            "menu_item_reference": menu.name,
            "quantity": quantity,
            "unit_price": float(menu.price or 0.0),
            "modifiers": _normalize_modifiers(
                entry.get("modifiers")
            ),
        })

    intent["items"] = resolved

    # ---- Fulfillment ----

    fulfillment = raw.get("fulfillment_method")

    if fulfillment is not None:
        try:
            method = validate_fulfillment(
                fulfillment,
                delivery_address=raw.get(
                    "delivery_address"
                ),
            )
        except OrderLifecycleError as exc:
            raise ExtractionValidationError(
                str(exc),
                field="fulfillment_method",
            ) from exc

        # Note what is NOT checked here: whether this restaurant
        # currently offers PICKUP. That is checked by
        # validate_for_checkout(), and again by create_order().
        #
        # It is deliberately not checked during normalization because
        # "is pickup switched on right now" is a mutable operational
        # fact, not a property of the model's output. Refusing here
        # would make extraction depend on configuration that can change
        # a second later, and would fail a customer whose pickup window
        # reopened between extraction and checkout. The guard is not
        # removed, only moved to the last moment before the order
        # exists, which is where a race with the restaurant turning
        # pickup off actually matters.
        intent["fulfillment_method"] = method

    intent["delivery_address"] = (
        _clean_text(raw.get("delivery_address"))
    )
    intent["delivery_notes"] = (
        _clean_text(raw.get("delivery_notes"))
    )
    intent["requested_pickup_time"] = (
        parse_requested_pickup_time(
            raw.get("requested_pickup_time")
        )
    )

    return intent


def _clean_text(value):
    if value is None:
        return None

    text = str(value).strip()

    return text or None


def _normalize_modifiers(value):
    """
    Modifiers are accepted and carried, but not priced.

    There is no modifier price model yet. Accepting them and ignoring
    the price is honest: a modifier that changes what a customer pays
    must be validated against a database row, and inventing a price
    here would put the model's number into an order total.
    """

    if not value:
        return []

    if not isinstance(value, list):
        raise ExtractionValidationError(
            "Modifiers were not a list.",
            field="items.modifiers",
        )

    modifiers = []

    for entry in value:
        if isinstance(entry, str):
            name = _clean_text(entry)
            if name:
                modifiers.append(
                    {"name": name, "price": None}
                )
            continue

        if isinstance(entry, dict):
            name = _clean_text(entry.get("name"))

            if name:
                modifiers.append({
                    "name": name,
                    # Never the model's price.
                    "price": None,
                })

    return modifiers


def _resolve_menu_item(business, entry):
    """
    Resolve one model-named item to ONE menu row of this tenant.

    The model's own `menu_id` is used only as a hint, and only after
    the tenant filter, so a hallucinated id belonging to another
    restaurant resolves to nothing rather than to that restaurant's
    dish.
    """

    menu_id = entry.get("menu_id")

    if menu_id is not None:
        try:
            menu_id = int(menu_id)
        except (TypeError, ValueError):
            menu_id = None

    if menu_id is not None:
        menu = (
            db.session.query(Menu)
            .filter(
                Menu.id == menu_id,
                Menu.business_id == business.id,
            )
            .first()
        )

        if menu is not None:
            return menu

    reference = (
        _clean_text(entry.get("menu_item_reference"))
        or _clean_text(entry.get("name"))
    )

    if not reference:
        return None

    exact = (
        db.session.query(Menu)
        .filter(
            Menu.business_id == business.id,
            db.func.lower(Menu.name) == reference.lower(),
        )
        .first()
    )

    if exact is not None:
        return exact

    # Wildcard-escaped fuzzy fallback, accepted only when it resolves
    # to exactly one row. Ambiguity is refused rather than guessed.
    fuzzy = (
        db.session.query(Menu)
        .filter(
            Menu.business_id == business.id,
            Menu.name.ilike(
                f"%{escape_like(reference)}%",
                escape="\\",
            ),
        )
        .limit(2)
        .all()
    )

    if len(fuzzy) == 1:
        return fuzzy[0]

    return None


def parse_requested_pickup_time(value):
    """
    Parse a requested pickup time.

    Accepts a datetime, an ISO string, or None. Deliberately does NOT
    parse "in 20 minutes" or "at 7": that is language understanding,
    which belongs to the model, which must hand over a concrete
    datetime. The backend's job is to sanity-check what it is given,
    not to interpret prose.

    Rejects a time in the past: a customer asking to collect an order
    before they placed it has made an error, and silently storing it
    would produce an order the restaurant cannot fulfil.
    """

    if value is None:
        return None

    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()

        if not text:
            return None

        try:
            parsed = datetime.fromisoformat(
                text.replace("Z", "+00:00")
            )
        except ValueError:
            raise ExtractionValidationError(
                f"Unparseable requested pickup time: {text!r}.",
                field="requested_pickup_time",
            )

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    now = datetime.now(timezone.utc)

    if parsed < now:
        raise ExtractionValidationError(
            "The requested pickup time is in the past.",
            field="requested_pickup_time",
        )

    return parsed


def validate_for_checkout(intent, business):
    """
    Final gate before an intent becomes an order.

    `validate_intent` guarantees every field is trustworthy. This adds
    the two questions that need the whole intent at once: is there
    anything to order, and has the customer said how it will be
    fulfilled?

    A missing fulfillment method is NOT defaulted here. Defaulting
    would silently send a pickup order out for delivery, which is a
    worse failure than asking the customer.
    """

    if not intent.get("items"):
        raise ExtractionValidationError(
            "The order has no items.",
            field="items",
        )

    method = intent.get("fulfillment_method")

    if method not in ALL_FULFILLMENT_METHODS:
        raise ExtractionValidationError(
            "How the order should be fulfilled was not "
            "established.",
            field="fulfillment_method",
        )

    validate_fulfillment(
        method,
        delivery_address=intent.get("delivery_address"),
    )

    if not business.fulfillment_enabled(method):
        raise ExtractionValidationError(
            f"This restaurant is not offering {method}.",
            field="fulfillment_method",
        )

    from services.inventory import check_menu_items_stock

    requested = [
        {
            "menu_id": item["menu_id"],
            "quantity": item["quantity"],
        }
        for item in intent["items"]
    ]

    unavailable = check_menu_items_stock(requested)

    if unavailable:
        raise ExtractionValidationError(
            "Some items are no longer available in the quantity "
            "requested: "
            + ", ".join(
                str(entry) for entry in unavailable
            ),
            field="items",
        )

    return intent


def intent_to_order_kwargs(intent):
    """
    Translate a validated intent into create_order() kwargs.

    The mapping is explicit rather than a dict splat, so adding a field
    to the intent shape cannot silently start feeding it to the order
    constructor.
    """

    return {
        "items": [
            {
                "menu_id": item["menu_id"],
                "name": item["menu_item_reference"],
                "quantity": item["quantity"],
            }
            for item in intent["items"]
        ],
        "fulfillment_method": intent["fulfillment_method"],
        "delivery_address": intent.get("delivery_address"),
        "delivery_notes": intent.get("delivery_notes"),
        "requested_pickup_time": intent.get(
            "requested_pickup_time"
        ),
    }


def intent_total(intent):
    """
    The total, computed from validated database prices.

    Provided so a caller can show the customer what the order will cost
    before committing to it. The value is derived, never read from the
    model's own arithmetic.
    """

    return sum(
        float(item["unit_price"]) * int(item["quantity"])
        for item in intent.get("items", [])
    )
