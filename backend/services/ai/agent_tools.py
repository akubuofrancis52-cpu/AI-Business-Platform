import logging
import os
import re

logger = logging.getLogger(__name__)
import json

from database.db import db

from models.customer import Customer
from models.order import Order
from models.order_item import OrderItem
from models.pending_order import PendingOrder

from services.ai.menu_intelligence import search_menu
from services.ai.menu_intent import (
    is_full_menu_request,
    normalize_menu_text,
    text_for_log,
)
from services.ai.order_extractor import extract_order
from services.ai.order_modifier import interpret_order_request
from services.ai.order_executor import (
    MAX_ITEM_QUANTITY,
    execute_order_action,
    find_available_menu_item,
)

from services.turn_idempotency import (
    build_order_preview_item_effect_key,
    claim_turn_effect,
)

from services.inventory import (
    filter_inventory_available_menu_items,
    reserve_inventory_for_order,
    consume_inventory_for_order,
    release_inventory_for_order,
)

# Canonical status vocabulary. Imported rather than spelled out so the
# AI tool and the lifecycle cannot drift apart on what "cancelled" is
# written as.
from services.orders.lifecycle import (
    STATUS_ACCEPTED,
    STATUS_CANCELLED,
    STATUS_NEW,
    STATUS_PREPARING,
    normalize_status,
)

from services.payments.paydunya import (
    create_checkout_invoice,
)


APP_ENV = os.getenv(
    "APP_ENV",
    "development"
).lower().strip()


def demo_payments_allowed():

    """
    Simulated ("DEMO-") payments mark an order Paid and consume
    physical stock without ever contacting a payment provider.

    The trigger is a customer phone string, and that string is
    attacker-influenced on the dashboard and playground routes. This
    must therefore never be reachable where real money is involved.
    """

    return APP_ENV != "production"


# ============================================================
# CUSTOMER
# ============================================================

def get_customer(business_id, phone):

    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=phone
    ).first()

    if not customer:
        return {
            "success": False,
            "message": "Customer not found."
        }

    return {
        "success": True,
        "customer": {
            "id": customer.id,
            "name": customer.name,
            "phone": customer.phone,
            "language": customer.language
        }
    }


# ============================================================
# MENU SEARCH
# ============================================================

def tool_search_menu(
    business_id,
    query,
    full_menu_override=False,
):

    """
    Search the restaurant menu.

    Broad menu/browsing requests return the complete currently
    available menu from the database. Specific requests use the
    grounded menu search path.

    `full_menu_override` exists so a caller that already holds the
    customer's original message can state that the request is for the
    whole menu. It is set only when is_full_menu_request() matched the
    original message, so an LLM-narrowed query can never reduce a
    full-menu request to one item.

    Inventory filtering is best-effort here: a broken inventory
    lookup must never make a valid restaurant menu disappear.
    """

    query_text = str(
        query or ""
    ).strip().lower()

    if not query_text:
        return {
            "success": True,
            "results": [],
            "full_menu": False,
        }

    # --------------------------------------------------------
    # NORMALIZE CUSTOMER WORDING
    # --------------------------------------------------------

    menu_query = normalize_menu_text(
        query_text
    )

    # --------------------------------------------------------
    # BROAD / FULL MENU REQUESTS
    # --------------------------------------------------------
    #
    # The intent decision itself now lives in one place,
    # services/ai/menu_intent.py, and is shared with
    # classify_message_fast() and resolve_contextual_menu_query(). The
    # phrase tables that used to be duplicated here are gone; they
    # disagreed with each other, which is how the same sentence could
    # return one item or the whole menu.

    is_full_menu = bool(
        full_menu_override
        or is_full_menu_request(
            query_text
        )
    )


    # --------------------------------------------------------
    # LOAD THE REAL AVAILABLE MENU
    # --------------------------------------------------------

    from services.ai.menu_intelligence import (
        get_menu_items,
    )

    try:

        menu_items = get_menu_items(
            business_id
        )

    except Exception:

        logger.exception(
            "Menu database load failed for business_id=%s",
            business_id,
        )

        return {
            "success": False,
            "message": (
                "The menu is temporarily unavailable. "
                "Please try again."
            ),
        }

    if not menu_items:

        return {
            "success": True,
            "results": [],
            "full_menu": is_full_menu,
        }

    # --------------------------------------------------------
    # INVENTORY FILTER
    #
    # Inventory status is useful, but a failure in the inventory
    # subsystem must never make a healthy menu inaccessible.
    # --------------------------------------------------------

    try:

        filtered_items = (
            filter_inventory_available_menu_items(
                menu_items,
                quantity=1,
            )
        )

        if filtered_items is not None:
            menu_items = filtered_items

    except Exception:

        logger.exception(
            "Menu inventory filter failed for business_id=%s; "
            "falling back to Menu.available items.",
            business_id,
        )

    # --------------------------------------------------------
    # FULL MENU
    #
    # IMPORTANT: no search limit here. Every item returned by the
    # grounded menu source is passed to the response builder.
    # --------------------------------------------------------

    if is_full_menu:

        results = []

        for item in menu_items:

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
            })

        logger.info(
            "[MENU ROUTER] transcript=%s intent=full_menu "
            "business_id=%s menu_count=%s",
            text_for_log(query_text),
            business_id,
            len(results),
        )

        return {
            "success": True,
            "results": results,
            "full_menu": True,
        }

    logger.info(
        "[MENU ROUTER] transcript=%s intent=specific "
        "business_id=%s",
        text_for_log(query_text),
        business_id,
    )

    # --------------------------------------------------------
    # NORMAL / SPECIFIC MENU SEARCH
    # --------------------------------------------------------

    # --------------------------------------------------------
    # NORMALIZE NATURAL-LANGUAGE SPECIFIC QUERIES
    #
    # Extract the useful menu subject from conversational
    # questions before handing the query to the grounded search.
    #
    # Examples:
    #   "what pizzas do you have?"       -> "pizzas"
    #   "what kind of pizza do you have?" -> "pizza"
    #   "show me your pizzas"             -> "pizzas"
    #   "which pizzas do you have?"       -> "pizzas"
    #   "wesh t'as quoi comme pizza?"     -> "pizza"
    # --------------------------------------------------------

    search_query = menu_query

    natural_query_patterns = (
        r"^what\s+(?:kind\s+of\s+)?(.+?)\s+do\s+(?:you|yall|you guys)\s+(?:have|got)$",
        r"^what\s+(?:kind\s+of\s+)?(.+?)\s+(?:do\s+)?(?:you|yall|you guys)\s+have$",
        r"^what\s+(?:kind\s+of\s+)?(.+?)\s+(?:do\s+)?(?:you|yall|you guys)\s+got$",
        r"^which\s+(.+?)\s+do\s+(?:you|yall|you guys)\s+have$",
        r"^which\s+(.+?)\s+do\s+(?:you|yall|you guys)\s+got$",
        r"^show\s+me\s+(?:your\s+)?(.+)$",
        r"^what\s+(.+?)\s+(?:are|is)\s+(?:available|on\s+the\s+menu)$",
        r"^what\s+(.+?)\s+(?:you|yall|you guys)\s+got$",
        r"^wesh\s+(?:bro\s+|fr[eé]rot\s+)?t[' ]?as\s+quoi\s+comme\s+(.+)$",
        r"^wech\s+(?:bro\s+|fr[eé]rot\s+)?t[' ]?as\s+quoi\s+comme\s+(.+)$",
        r"^t[' ]?as\s+quoi\s+comme\s+(.+)$",
        r"^tu\s+as\s+quoi\s+comme\s+(.+)$",
        r"^vous\s+avez\s+quoi\s+comme\s+(.+)$",
        r"^t[' ]?as\s+quelles?\s+(.+)$",

        # "Do you have X?" / "Vous avez X ?" — strip the
        # conversational frame and search for X alone. Without
        # this the raw question text itself was scored, and
        # "do you have chicken" could rank an item that has
        # nothing to do with chicken above its real matches.
        r"^do\s+you\s+have\s+(.+)$",
        r"^do\s+you\s+sell\s+(.+)$",
        r"^have\s+you\s+got\s+(.+)$",
        r"^is\s+there\s+(.+)$",
        r"^are\s+there\s+(.+)$",
        r"^avez[-\s]vous\s+(.+)$",
        r"^est[-\s]ce\s+que\s+vous\s+avez\s+(.+)$",
        r"^vous\s+avez\s+(?!quoi)(.+)$",
        r"^tu\s+as\s+(?!quoi)(.+)$",
        r"^t[' ]?as\s+(?!quoi)(.+)$",

    )

    for pattern in natural_query_patterns:
        match = re.match(
            pattern,
            menu_query,
            re.IGNORECASE,
        )

        if match:
            candidate = match.group(1).strip()

            if candidate:
                search_query = candidate
                break

    # Strip conversational filler around the actual menu subject.
    search_query = re.sub(
        r"\b(?:please|pls|plz|stp|svp|bro|brother|fr[eé]rot|fr[eè]re|"
        r"fam|gang|guys|yall|you guys)\b",
        " ",
        search_query,
        flags=re.IGNORECASE,
    )

    search_query = re.sub(
        r"\s+",
        " ",
        search_query,
    ).strip()

    results = search_menu(
        business_id,
        search_query,
        limit=5,
        menu_items=menu_items,
    )

    return {
        "success": True,
        "results": results,
        "full_menu": False,
    }


# ============================================================
# ACTIVE ORDER
# ============================================================

def get_active_order(business_id, phone):

    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=phone
    ).first()

    if not customer:
        return {
            "success": False,
            "message": "Customer not found."
        }

    order = Order.query.filter(
        Order.business_id == business_id,
        Order.customer_id == customer.id,
        Order.status.in_([
            "Pending",
            "Preparing"
        ])
    ).order_by(
        Order.id.desc()
    ).first()

    if not order:
        return {
            "success": False,
            "message": "No active order found."
        }

    return {
        "success": True,
        "order": {
            "id": order.id,
            "status": order.status,
            "payment_status": order.payment_status,
            "total": float(
                order.total_price or 0
            ),
            "items": [
                {
                    "name": item.name,
                    "quantity": item.quantity,
                    "price": float(
                        item.price or 0
                    ),
                    "subtotal": float(
                        item.subtotal or 0
                    )
                }
                for item in order.items
            ]
        }
    }


# ============================================================
# PENDING ORDER
# ============================================================

def get_pending_order(
    business_id,
    phone,
):
    """
    Retrieve the latest pending order using only the database
    columns required by the agent.
    """

    customer = (
        Customer.query
        .with_entities(
            Customer.id,
        )
        .filter(
            Customer.business_id == business_id,
            Customer.phone == phone,
        )
        .first()
    )

    if not customer:
        return {
            "success": False,
            "message": "Customer not found.",
        }

    preview = (
        PendingOrder.query
        .with_entities(
            PendingOrder.id,
            PendingOrder.items_json,
            PendingOrder.total_price,
            PendingOrder.status,
        )
        .filter(
            PendingOrder.business_id == business_id,
            PendingOrder.customer_id == customer.id,
            PendingOrder.status == "pending",
        )
        .order_by(
            PendingOrder.id.desc()
        )
        .first()
    )

    if not preview:
        return {
            "success": False,
            "message": "No pending order preview.",
        }

    try:
        items = json.loads(
            preview.items_json
        )
    except (
        json.JSONDecodeError,
        TypeError,
    ):
        return {
            "success": False,
            "message": (
                "The pending order preview "
                "could not be read."
            ),
        }

    return {
        "success": True,
        "preview": {
            "id": preview.id,
            "items": items,
            "total": float(
                preview.total_price or 0
            ),
            "status": preview.status,
        },
    }


# ============================================================
# CREATE ORDER PREVIEW
# ============================================================

def _collapse_requested_items(
    items
):
    """
    Collapse the items extracted from one inbound message into a
    single contribution per distinct item name.

    The merge sums the requested quantity per line, so folding
    repeated names here keeps that arithmetic identical while giving
    each line item exactly one turn effect key per message.
    """

    collapsed = []
    index_by_name = {}

    for item in items:

        if not isinstance(item, dict):
            continue

        name = str(
            item.get("name") or ""
        ).strip()

        if not name:
            continue

        try:
            quantity = max(
                1,
                int(
                    item.get(
                        "quantity",
                        1
                    )
                    or 1
                )
            )
        except (
            TypeError,
            ValueError,
        ):
            quantity = 1

        try:
            price = float(
                item.get(
                    "price",
                    0
                )
                or 0
            )
        except (
            TypeError,
            ValueError,
        ):
            price = 0.0

        normalized = name.lower()

        if normalized in index_by_name:
            # The first occurrence already fixed the line price.
            index_by_name[normalized]["quantity"] += quantity
            continue

        contribution = {
            "name": name,
            "quantity": quantity,
            "price": price,
        }

        index_by_name[normalized] = contribution

        collapsed.append(contribution)

    return collapsed


def _already_applied_order_preview(
    business_id,
    customer
):

    # --------------------------------------------------------
    # REPLAYED ORDER TURN
    # --------------------------------------------------------
    #
    # Return the authoritative current state of the customer's
    # pending order without writing anything. Re-reading after the
    # losing claim is what makes a replay safe under concurrency:
    # whatever the winning delivery committed is reported as-is.

    existing_preview = (
        PendingOrder.query
        .filter_by(
            business_id=business_id,
            customer_id=customer.id,
            status="pending"
        )
        .order_by(
            PendingOrder.id.desc()
        )
        .first()
    )

    items = []

    if existing_preview:

        try:
            items = json.loads(
                existing_preview.items_json
            )
        except (
            json.JSONDecodeError,
            TypeError,
        ):
            items = []

        if not isinstance(items, list):
            items = []

    return {
        "success": True,
        "already_applied": True,
        "preview": {
            "id": (
                existing_preview.id
                if existing_preview
                else None
            ),
            "items": items,
            "total": float(
                existing_preview.total_price or 0
            ) if existing_preview else 0.0,
            "currency": "FCCA",
            "status": (
                "pending"
                if existing_preview
                else None
            )
        }
    }


def create_order_preview(
    business_id,
    phone,
    message,
    turn_message_id=None
):

    # --------------------------------------------------------
    # CANONICAL INTERPRETATION
    #
    # One interpretation path for every entry point. The customer's
    # words are read once, then tied to this business's real menu
    # rows. There is no per-restaurant alias table here: "margarita"
    # reaches a product because that product's own name contains the
    # word, and becomes ambiguous the moment two products share it.
    # --------------------------------------------------------

    from services.ai.order_extractor import (
        interpret_new_order,
        load_available_menu,
    )

    menu_items = load_available_menu(
        business_id
    )

    resolution = interpret_new_order(
        business_id,
        message,
        menu_items=menu_items,
    )

    items = []

    for line in resolution.lines:
        items.append({
            "name": line.menu.name,
            "quantity": line.quantity,
            "price": line.price,
            "subtotal": line.subtotal,
        })

    unmatched = resolution.unmatched_candidates

    # Items the customer named but that several products of this
    # business could equally be. The caller asks which one instead of
    # picking for them.
    ambiguous_options = {}

    for entry in resolution.unmatched:

        if entry.reason == "ambiguous":
            ambiguous_options[entry.candidate] = list(
                entry.options
            )

    invalid_quantities = [
        entry.candidate
        for entry in resolution.unmatched
        if entry.reason == "invalid_quantity"
    ]

    # --------------------------------------------------------
    # REPEAT ORDER: "same as last time", "my usual"
    # --------------------------------------------------------
    #
    # A repeat request names no product, so the menu search above finds
    # nothing and reports the whole sentence as unmatched. It is
    # resolved from this customer's own order rows instead, with every
    # name, price and availability flag re-read from the current
    # database. The historical price is never reused.
    #
    # This runs before the unmatched refusal so that a repeat request
    # never falls through to a model that would happily invent a meal.

    repeat_items = []

    repeat_context = {}

    if unmatched or not items:

        from services.customer_memory import (
            is_repeat_order_request,
            resolve_repeat_order,
        )

        if is_repeat_order_request(message):

            customer = Customer.query.filter_by(
                business_id=business_id,
                phone=phone,
            ).first()

            if customer is None:

                customer = Customer(
                    name="New Customer",
                    phone=phone,
                    language="English",
                    business_id=business_id,
                )

                db.session.add(customer)
                db.session.flush()

            repeat = resolve_repeat_order(
                business_id,
                customer.id,
            )

            repeat_context = repeat

            if repeat.get("resolved"):

                repeat_items = repeat["items"]
                unmatched = []
                items = repeat_items

            else:

                reason = repeat.get("reason")

                if reason == "no_previous_order":

                    return {
                        "success": False,
                        "message": (
                            "I don't have a previous order for you "
                            "here yet. Tell me what you'd like and "
                            "I'll get it started."
                        ),
                        "unmatched": [],
                        "repeat_reason": reason,
                    }

                unavailable = ", ".join(
                    entry["name"]
                    for entry in repeat.get("unavailable", [])
                )

                return {
                    "success": False,
                    "message": (
                        "I couldn't repeat your last order - none of "
                        "those items are on the menu right now"
                        + (
                            f" ({unavailable})"
                            if unavailable
                            else ""
                        )
                        + ". Tell me what you'd like instead."
                    ),
                    "unmatched": [],
                    "repeat_reason": reason,
                    "unavailable": repeat.get(
                        "unavailable", []
                    ),
                }

    # --------------------------------------------------------

    # --------------------------------------------------------
    # UNMATCHED ITEMS
    # --------------------------------------------------------

    if unmatched:

        return {
            "success": False,
            "message": (
                "Some requested items could not "
                "be found on the menu."
            ),
            "unmatched": unmatched,
            "matched_items": items,
            "ambiguous_options": ambiguous_options,
            "invalid_quantities": invalid_quantities,
        }

    # --------------------------------------------------------
    # NO ITEMS
    # --------------------------------------------------------

    if not items:

        return {
            "success": False,
            "message": (
                "No food or drink items "
                "were specified."
            ),
            "unmatched": []
        }

    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=phone
    ).first()

    if not customer:

        customer = Customer(
            name="New Customer",
            phone=phone,
            language="English",
            business_id=business_id
        )

        db.session.add(
            customer
        )

        db.session.flush()

    # --------------------------------------------------------
    # TURN-LEVEL IDEMPOTENCY
    # --------------------------------------------------------
    #
    # Every line this message contributes to the customer's pending
    # order is claimed against the turn ledger BEFORE any state is
    # written. Each claim is flushed into the transaction that commits
    # the preview below, so this message's contribution and its ledger
    # row become durable together or not at all.
    #
    # The key is derived from the business action, so it is identical
    # for every delivery of this same message and different for a
    # different message. A genuine new turn still adds quantity; a
    # replay of the SAME message must not add it again. Replacing "+"
    # with max() would wrongly collapse two legitimate separate
    # customer messages, so the additive merge is kept and guarded
    # instead.
    #
    # A delivery that loses every claim must write nothing at all:
    # rewriting the row from a stale read would discard whatever the
    # winning delivery committed.

    contributions = []

    for candidate in _collapse_requested_items(
        items
    ):

        if claim_turn_effect(
            turn_message_id,
            build_order_preview_item_effect_key(
                candidate["name"]
            ),
        ):

            contributions.append(
                candidate
            )

    if not contributions:

        # This exact message already contributed every line it had to
        # contribute on an earlier delivery of itself, either directly
        # or by losing the unique constraint to a competing worker.

        return _already_applied_order_preview(
            business_id,
            customer
        )

    # --------------------------------------------------------
    # MERGE INTO EXISTING PENDING PREVIEW (OPTIMISTIC LOCKING)
    #
    # A pending preview represents the customer's current
    # working order. A new turn such as:
    #
    #   "jveux some pizza"
    #   "ajoute une lemonade"
    #
    # must preserve the pizza and add the lemonade.
    #
    # Uses revision-based optimistic locking to prevent lost updates
    # when multiple turns arrive concurrently.
    # --------------------------------------------------------

    max_retries = 3

    for attempt in range(max_retries):
        existing_preview = (
            PendingOrder.query
            .filter_by(
                business_id=business_id,
                customer_id=customer.id,
                status="pending"
            )
            .order_by(
                PendingOrder.id.desc()
            )
            .first()
        )

        if existing_preview:
            try:
                existing_items = json.loads(
                    existing_preview.items_json
                )
            except (
                json.JSONDecodeError,
                TypeError,
            ):
                existing_items = []

            if not isinstance(existing_items, list):
                existing_items = []

            # Merge the lines this delivery was allowed to contribute.
            for new_item in contributions:
                new_name = new_item["name"]
                new_quantity = new_item["quantity"]
                new_price = new_item["price"]

                existing_item = None
                for current_item in existing_items:
                    if not isinstance(current_item, dict):
                        continue
                    current_name = str(
                        current_item.get("name") or ""
                    ).strip()
                    if current_name.lower() == new_name.lower():
                        existing_item = current_item
                        break

                if existing_item:
                    try:
                        current_quantity = max(
                            1,
                            int(
                                existing_item.get("quantity", 1) or 1
                            )
                        )
                    except (TypeError, ValueError):
                        current_quantity = 1
                    existing_item["quantity"] = (
                        current_quantity + new_quantity
                    )
                    try:
                        current_price = float(
                            existing_item.get("price", new_price) or new_price
                        )
                    except (TypeError, ValueError):
                        current_price = new_price
                    existing_item["price"] = current_price
                    existing_item["subtotal"] = (
                        current_price * existing_item["quantity"]
                    )
                else:
                    existing_items.append({
                        "name": new_name,
                        "quantity": new_quantity,
                        "price": new_price,
                        "subtotal": new_price * new_quantity,
                    })

            # Recalculate total.
            merged_total = 0.0
            for item in existing_items:
                if not isinstance(item, dict):
                    continue
                try:
                    quantity = max(1, int(item.get("quantity", 1) or 1))
                    price = float(item.get("price", 0) or 0)
                except (TypeError, ValueError):
                    continue
                item["quantity"] = quantity
                item["price"] = price
                item["subtotal"] = price * quantity
                merged_total += item["subtotal"]

            # Optimistic CAS update with revision.
            expected_revision = existing_preview.revision
            updated = PendingOrder.query.filter(
                PendingOrder.id == existing_preview.id,
                PendingOrder.revision == expected_revision,
            ).update(
                {
                    PendingOrder.items_json: json.dumps(
                        existing_items, ensure_ascii=False
                    ),
                    PendingOrder.total_price: float(merged_total),
                    PendingOrder.revision: PendingOrder.revision + 1,
                },
                synchronize_session=False,
            )

            if updated:
                # Commit the turn-effect ledger reservation together
                # with the successful pending-order mutation.
                db.session.commit()

                preview = existing_preview
                items = existing_items
                break

            # The snapshot was stale. Roll back the turn-effect
            # reservation made during this attempt so the retry can
            # claim the effect again against the fresh revision.
            db.session.rollback()

            if attempt == max_retries - 1:
                return {
                    "success": False,
                    "message": (
                        "The order preview was modified concurrently. "
                        "Please retry."
                    )
                }

            continue

        else:
            # No pending preview exists yet, create the first one.
            preview_items = [
                {
                    "name": line["name"],
                    "quantity": line["quantity"],
                    "price": line["price"],
                    "subtotal": float(
                        line["price"] * line["quantity"]
                    ),
                }
                for line in contributions
            ]

            preview_total = float(
                sum(line["subtotal"] for line in preview_items)
            )

            preview = PendingOrder(
                business_id=business_id,
                customer_id=customer.id,
                items_json=json.dumps(
                    preview_items, ensure_ascii=False
                ),
                total_price=preview_total,
                status="pending",
                revision=0,
            )

            db.session.add(preview)
            db.session.commit()

            items = preview_items
            break

    else:
        # All retries exhausted
        return {
            "success": False,
            "message": (
                "The order preview was modified concurrently. "
                "Please retry."
            )
        }

    return {
        "success": True,
        "preview": {
            "id": preview.id,
            "items": items,
            "total": float(
                preview.total_price or 0
            ),
            "currency": "FCFA",
            "status": "pending"
        },
        "message": (
            "Order preview created. "
            "Customer confirmation is required."
        ),
        "repeated_from_order_id": repeat_context.get(
            "source_order_id"
        ),
        "unavailable": repeat_context.get(
            "unavailable", []
        ),
    }


# ============================================================
# CONFIRM PENDING ORDER
# ============================================================

def _claim_pending_order(
    business_id,
    preview_id,
    from_status,
    to_status,
    expected_revision=None
):
    """
    Atomically move one pending-order row out of its open state using
    optimistic locking.

    The UPDATE matches a row that is still in the open state AND has
    the expected revision. Exactly one caller can ever win. The loser
    is told there is nothing to confirm and creates nothing.

    If expected_revision is None, the function reads the current revision
    first (for backward compatibility with callers that don't have it).
    """

    # business_id is REQUIRED, not optional. These helpers address rows
    # by primary key, so without the tenant predicate any caller that
    # passes a preview_id from an untrusted source could move another
    # tenant's pending order.
    query = PendingOrder.query.filter(
        PendingOrder.id == preview_id,
        PendingOrder.business_id == business_id,
        PendingOrder.status == from_status,
    )

    if expected_revision is not None:
        query = query.filter(PendingOrder.revision == expected_revision)

    claimed = query.update(
        {
            PendingOrder.status: to_status,
            PendingOrder.revision: PendingOrder.revision + 1,
        },
        synchronize_session=False,
    )

    db.session.commit()

    return bool(claimed)


def _release_pending_order(
    business_id,
    preview_id,
    to_status,
    expected_revision=None
):
    """
    Hand a claimed preview back so the customer can retry, using
    optimistic locking.

    A confirmation that claimed the preview and then failed (no
    stock, no payment link) leaves the preview exactly as open as it
    found it. Nothing half-confirmed is left behind.
    """

    try:

        query = PendingOrder.query.filter(
            PendingOrder.id == preview_id,
            PendingOrder.business_id == business_id,
        )

        if expected_revision is not None:
            query = query.filter(PendingOrder.revision == expected_revision)

        query.update(
            {
                PendingOrder.status: to_status,
                PendingOrder.revision: PendingOrder.revision + 1,
            },
            synchronize_session=False,
        )

        db.session.commit()

    except Exception:

        db.session.rollback()

        logger.exception(
            "Failed to release pending order claim: %s",
            preview_id,
        )


def confirm_pending_order(
    business_id,
    phone
):

    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=phone
    ).first()

    if not customer:

        return {
            "success": False,
            "message": "Customer not found."
        }

    preview = PendingOrder.query.filter_by(
        business_id=business_id,
        customer_id=customer.id,
        status="pending"
    ).order_by(
        PendingOrder.id.desc()
    ).first()

    if not preview:

        return {
            "success": False,
            "message": (
                "There is no order waiting "
                "for confirmation."
            )
        }

    try:

        items = json.loads(
            preview.items_json
        )

    except (
        json.JSONDecodeError,
        TypeError
    ):

        return {
            "success": False,
            "message": (
                "The pending order is invalid."
            )
        }

    if not items:

        return {
            "success": False,
            "message": (
                "The pending order is empty."
            )
        }

    # ========================================================
    # REVALIDATE MENU
    # ========================================================

    from models.menu import Menu

    final_items = []
    final_total = 0.0

    for item in items:

        item_name = str(
            item.get(
                "name",
                ""
            )
        ).strip()

        if not item_name:
            continue

        # Preview item names came from the LLM. Resolve them against
        # this tenant's menu with wildcards escaped, and refuse
        # ambiguous names rather than silently pricing a different
        # dish.
        menu = find_available_menu_item(
            business_id,
            item_name,
        )

        if not menu:

            return {
                "success": False,
                "message": (
                    f"{item_name} is no longer available."
                )
            }

        try:

            quantity = int(
                item.get(
                    "quantity",
                    1
                )
            )

        except (
            TypeError,
            ValueError
        ):

            quantity = 1

        quantity = max(1, min(quantity, MAX_ITEM_QUANTITY))

        price = float(
            menu.price or 0
        )

        subtotal = (
            price * quantity
        )

        final_items.append({
            "name": menu.name,
            "quantity": quantity,
            "price": price,
            "subtotal": subtotal
        })

        final_total += subtotal

    if not final_items:

        return {
            "success": False,
            "message": (
                "No valid menu items remain "
                "in the order."
            )
        }

    # ========================================================
    # LOAD BUSINESS
    # ========================================================

    from models.business import Business

    business = Business.query.get(
        business_id
    )

    if not business:

        return {
            "success": False,
            "message": (
                "Restaurant could not be found."
            )
        }

    # ========================================================
    # CLAIM PREVIEW + CREATE ORDER (ATOMIC)
    # ========================================================
    #
    # The claim and order creation happen in a single transaction
    # using optimistic locking on the preview's revision. This
    # eliminates the crash window where a claim could succeed but
    # the order creation fails, leaving a "confirmed" preview with
    # no order.

    preview_revision = preview.revision

    # Atomically claim the preview: status pending->confirmed, revision+1
    claimed = PendingOrder.query.filter(
        PendingOrder.id == preview.id,
        PendingOrder.status == "pending",
        PendingOrder.revision == preview_revision,
    ).update(
        {
            PendingOrder.status: "confirmed",
            PendingOrder.revision: PendingOrder.revision + 1,
        },
        synchronize_session=False,
    )

    if not claimed:
        # Another confirmation won the race, or preview was modified.
        # Re-read to get fresh state for error message.
        preview = PendingOrder.query.get(preview.id)
        if not preview or preview.status != "pending":
            return {
                "success": False,
                "message": (
                    "There is no order waiting "
                    "for confirmation."
                )
            }
        # If still pending but revision changed, retry would be needed.
        # For now, return conflict.
        return {
            "success": False,
            "message": (
                "The order preview was modified. Please retry."
            )
        }

    # Create the real order in the SAME transaction.
    order = Order(
        customer_name=(
            customer.name
            or "Customer"
        ),
        customer_phone=customer.phone,
        delivery_address="Unknown",
        total_price=final_total,
        status="Pending",
        payment_status="Unpaid",
        payment_method=None,
        payment_token=None,
        payment_transaction_id=None,
        paid_at=None,
        business_id=business_id,
        customer_id=customer.id
    )

    db.session.add(order)
    db.session.flush()

    for item in final_items:
        order_item = OrderItem(
            name=item["name"],
            quantity=item["quantity"],
            price=item["price"],
            subtotal=item["subtotal"],
            order_id=order.id
        )
        db.session.add(order_item)

    # ========================================================
    # RESERVE INVENTORY
    # ========================================================

    inventory_result = reserve_inventory_for_order(order)

    if not inventory_result.get("success"):
        # Rollback the entire transaction (claim + order).
        db.session.rollback()

        ingredient_name = inventory_result.get("ingredient_name")
        if ingredient_name:
            message = (
                f"Sorry, this order cannot be confirmed because "
                f"{ingredient_name} is no longer available."
            )
        else:
            message = (
                "Sorry, this order cannot be confirmed because "
                "one or more ingredients are no longer available."
            )
        return {
            "success": False,
            "message": message,
            "inventory_error": inventory_result.get("reason")
        }

    # ========================================================
    # DEMO PAYMENT
    # ========================================================

    # A simulated payment marks the order Paid and consumes physical
    # stock without contacting any provider. It is only ever allowed
    # outside production, so a "DEMO-" phone can never mint free paid
    # orders where real money is taken.
    is_demo_order = (
        demo_payments_allowed()
        and str(phone).startswith("DEMO-")
    )

    if is_demo_order:
        order.mark_as_paid(
            payment_method="Demo",
            transaction_id=f"DEMO-{order.id}",
        )

        consumed = consume_inventory_for_order(order.id)

        if consumed < len(inventory_result.get("reservations", [])):
            db.session.rollback()
            return {
                "success": False,
                "message": (
                    "The demo order could not finalize inventory. "
                    "Please try again."
                )
            }

        order.status = "Completed"
        db.session.commit()

        return {
            "success": True,
            "order": {
                "id": order.id,
                "status": order.status,
                "payment_status": order.payment_status,
                "total": final_total,
                "currency": "FCFA",
                "items": final_items,
            },
            "payment": {
                "provider": "Demo",
                "status": "Paid",
                "checkout_url": None,
                "token": None,
            },
            "message": (
                f"Demo order #{order.id} "
                "has been confirmed successfully. "
                "Payment was simulated for this demonstration."
            ),
        }

    # ========================================================
    # CREATE REAL PAYDUNYA CHECKOUT
    # ========================================================

    try:
        payment = create_checkout_invoice(
            order=order,
            business=business,
            customer=customer,
            items=final_items
        )
    except Exception as exc:
        db.session.rollback()
        return {
            "success": False,
            "message": (
                "I couldn't create the payment "
                "link right now. Please try again."
            ),
            "payment_error": str(exc)
        }

    if not payment.get("success"):
        db.session.rollback()
        return {
            "success": False,
            "message": (
                "I couldn't create the payment "
                "link right now. Please try again."
            )
        }

    payment_token = payment.get("token")
    checkout_url = payment.get("checkout_url")

    if not payment_token or not checkout_url:
        db.session.rollback()
        return {
            "success": False,
            "message": (
                "PayDunya did not return "
                "a valid payment link."
            )
        }

    order.payment_token = payment_token
    order.payment_status = "Unpaid"
    order.payment_method = "PayDunya"

    # Commit the order + claimed preview (single transaction).
    db.session.commit()

    return {
        "success": True,
        "order": {
            "id": order.id,
            "status": order.status,
            "payment_status": order.payment_status,
            "total": final_total,
            "currency": "FCFA",
            "items": final_items
        },
        "payment": {
            "provider": "PayDunya",
            "status": "Unpaid",
            "checkout_url": checkout_url,
            "token": payment_token
        },
        "message": (
            f"Order #{order.id} has been created. "
            "Payment is required to complete the order."
        )
    }


# ============================================================
# DISCARD PREVIEW
# ============================================================

def discard_pending_order(
    business_id,
    phone
):

    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=phone
    ).first()

    if not customer:

        return {
            "success": False,
            "message": "Customer not found."
        }

    preview = PendingOrder.query.filter_by(
        business_id=business_id,
        customer_id=customer.id,
        status="pending"
    ).order_by(
        PendingOrder.id.desc()
    ).first()

    if not preview:

        return {
            "success": False,
            "message": (
                "No pending order preview."
            )
        }

    # Optimistic CAS with revision: discard races confirmation safely.
    preview_revision = preview.revision
    discarded = PendingOrder.query.filter(
        PendingOrder.id == preview.id,
        PendingOrder.status == "pending",
        PendingOrder.revision == preview_revision,
    ).update(
        {
            PendingOrder.status: "cancelled",
            PendingOrder.revision: PendingOrder.revision + 1,
        },
        synchronize_session=False,
    )

    db.session.commit()

    if not discarded:
        return {
            "success": False,
            "message": (
                "No pending order preview."
            )
        }

    return {
        "success": True,
        "message": (
            "The order preview has been cancelled."
        )
    }


# ============================================================
# MODIFY ACTIVE ORDER
# ============================================================

def modify_active_order(
    business_id,
    phone,
    message,
    turn_message_id=None
):

    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=phone
    ).first()

    if not customer:

        return {
            "success": False,
            "message": "Customer not found."
        }

    order = Order.query.filter(
        Order.business_id == business_id,
        Order.customer_id == customer.id,
        Order.status.in_([
            "Pending",
            "Preparing"
        ])
    ).order_by(
        Order.id.desc()
    ).first()

    if not order:

        return {
            "success": False,
            "message": (
                "No active order found."
            )
        }

    command = interpret_order_request(
        message,
        order
    )

    if command.get(
        "action"
    ) == "unknown":

        return {
            "success": False,
            "message": (
                "I couldn't understand "
                "the requested change."
            )
        }

    result = execute_order_action(
        business_id,
        order,
        command,
        turn_message_id=turn_message_id,
    )

    result["order_id"] = order.id

    return result


# ============================================================
# CANCEL ACTIVE ORDER
# ============================================================

def cancel_active_order(
    business_id,
    phone
):

    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=phone
    ).first()

    if not customer:

        return {
            "success": False,
            "message": "Customer not found."
        }

    order = Order.query.filter(
        Order.business_id == business_id,
        Order.customer_id == customer.id,
        Order.status.in_([
            "Pending",
            "Preparing"
        ])
    ).order_by(
        Order.id.desc()
    ).first()

    if not order:

        return {
            "success": False,
            "message": (
                "No active order found."
            )
        }

    # Optimistic CAS with revision. The status filter lists BOTH the
    # canonical vocabulary and the legacy spellings, because this
    # compares raw column values and must match rows written before
    # the lifecycle existed as well as rows written through it.
    order_revision = order.revision
    cancelled = Order.query.filter(
        Order.id == order.id,
        Order.status.in_([
            "NEW",
            "ACCEPTED",
            "PREPARING",
            "Pending",
            "Preparing",
        ]),
        Order.revision == order_revision,
    ).update(
        {
            Order.status: STATUS_CANCELLED,
            Order.revision: Order.revision + 1,
        },
        synchronize_session=False,
    )

    # Free reserved ingredient stock. The CAS update bypassed the ORM
    # object, so this runs in the same transaction as the cancel.
    # Skipping it leaks the reservation permanently.
    if cancelled:
        release_inventory_for_order(order.id)

    db.session.commit()

    if not cancelled:
        return {
            "success": False,
            "message": (
                "No active order found."
            )
        }

    return {
        "success": True,
        "order_id": order.id,
        # The canonical vocabulary, read from the row rather than
        # hard-coded, so this response always describes the state that
        # was actually written.
        "status": normalize_status(
            order.status
        ) or STATUS_CANCELLED,
        "message": (
            f"Order #{order.id} has been cancelled."
        )
    }