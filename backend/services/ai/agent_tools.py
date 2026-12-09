from sqlalchemy.exc import IntegrityError
from services.business_config import get_business_currency_symbol
from services.customer_service import get_or_create_customer
from services.order_pricing import (
    apply_pricing_snapshot,
    calculate_totals,
    get_pricing_snapshot,
    pricing_snapshot_from_record,
)

from services.ai.execution_context import (
    order_mutations_enabled,
    order_mutations_blocked_result,
)
import re
import json
import unicodedata

from database.db import db

from models.customer import Customer
from models.order import Order
from models.order_item import OrderItem
from models.pending_order import PendingOrder

from services.ai.menu_intelligence import (
    get_menu_items,
    search_menu,
    prepare_menu_search_query,
)
from services.ai.order_extractor import extract_order
from services.ai.order_modifier import interpret_order_request
from services.ai.menu_customizations import (
    MAX_ORDER_ITEM_QUANTITY,
    validate_requested_customizations,
)
from services.ai.order_executor import execute_order_action

from services.inventory import (
    filter_inventory_available_menu_items,
    reserve_inventory_for_order,
    consume_inventory_for_order,
)

from services.order_lifecycle import transition_order

from services.payments.paydunya import (
    create_checkout_invoice,
)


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

def _normalize_menu_browse_text(value):
    """Normalize menu/category text, including French accents."""
    value = unicodedata.normalize(
        "NFKD",
        str(value or "").lower(),
    )
    value = "".join(
        char for char in value
        if not unicodedata.combining(char)
    )
    value = re.sub(r"[^a-z0-9\s]", " ", value)
    return " ".join(value.split())


def _menu_phrase_in_text(phrase, text):
    phrase = _normalize_menu_browse_text(phrase)
    text = _normalize_menu_browse_text(text)

    if not phrase or not text:
        return False

    return re.search(
        r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])",
        text,
    ) is not None


def _matching_menu_categories(query, category_names):
    """
    Resolve an explicitly requested menu category.

    Returns category labels only; callers decide whether to show
    a category's items or ask the customer to choose a subcategory.
    """
    normalized_query = _normalize_menu_browse_text(query)

    alias_groups = {
        "pizza": ("pizza",),
        "pizzas": ("pizza",),
        "burger": ("burger",),
        "burgers": ("burger",),
        "salad": ("salad", "salade", "cold starter", "cold starters", "entree froide", "entrees froides"),
        "salads": ("salad", "salade", "cold starter", "cold starters", "entree froide", "entrees froides"),
        "salade": ("salad", "salade", "cold starter", "cold starters", "entree froide", "entrees froides"),
        "salades": ("salad", "salade", "cold starter", "cold starters", "entree froide", "entrees froides"),
        "sandwich": ("sandwich",),
        "sandwiches": ("sandwich",),
        "sandwichs": ("sandwich",),
        "pasta": ("pasta", "pate"),
        "pates": ("pasta", "pate"),
        "seafood": ("seafood", "fruit de mer"),
        "drinks": (
            "drink", "beverage", "boisson", "boissons", "cocktail", "cocktails",
            "juice", "juices", "jus", "beer", "biere", "wine", "vin",
            "spirit", "spirits", "alcool", "champagne",
        ),
        "drink": (
            "drink", "beverage", "boisson", "boissons", "cocktail", "cocktails",
            "juice", "juices", "jus", "beer", "biere", "wine", "vin",
            "spirit", "spirits", "alcool", "champagne",
        ),
        "boisson": (
            "drink", "beverage", "boisson", "boissons", "cocktail", "cocktails",
            "juice", "juices", "jus", "beer", "biere", "wine", "vin",
            "spirit", "spirits", "alcool", "champagne",
        ),
        "boissons": (
            "drink", "beverage", "boisson", "boissons", "cocktail", "cocktails",
            "juice", "juices", "jus", "beer", "biere", "wine", "vin",
            "spirit", "spirits", "alcool", "champagne",
        ),
        "cocktails": ("cocktail", "cocktails"),
        "jus": ("juice", "juices", "jus"),
        "dessert": (
            "dessert", "glace", "ice cream", "gelato",
            "pastry", "pastries", "patisserie", "patisseries",
            "cake", "cakes", "gateau", "gateaux", "tart", "mousse", "mousses",
        ),
        "desserts": (
            "dessert", "glace", "ice cream", "gelato",
            "pastry", "pastries", "patisserie", "patisseries",
            "cake", "cakes", "gateau", "gateaux", "tart", "mousse", "mousses",
        ),
        "ice cream": ("ice cream", "glace", "gelato"),
        "glace": ("ice cream", "glace", "gelato"),
        "glaces": ("ice cream", "glace", "gelato"),
        "starter": ("starter", "entree"),
        "starters": ("starter", "entree"),
        "entree": ("starter", "entree"),
        "entrees": ("starter", "entree"),
        "breakfast": ("breakfast", "petit dejeuner"),
        "petit dejeuner": ("breakfast", "petit dejeuner"),
        "main dishes": ("main dish", "plat"),
        "plats": ("main dish", "plat"),
        "snacks": ("snack", "bouchee", "bite"),
        "bouchees": ("snack", "bouchee", "bite"),
    }

    matched = []

    for category in category_names:
        normalized_category = _normalize_menu_browse_text(category)
        parts = [
            _normalize_menu_browse_text(part)
            for part in str(category).split("/")
        ]

        # A full category label or one of its bilingual names.
        if any(
            _menu_phrase_in_text(part, normalized_query)
            for part in parts
            if part
        ):
            matched.append(category)
            continue

        # Short category aliases such as "drinks" or "desserts"
        # can intentionally map to several subcategories.
        for alias, category_terms in alias_groups.items():
            if not _menu_phrase_in_text(alias, normalized_query):
                continue

            if any(
                _menu_phrase_in_text(term, normalized_category)
                for term in category_terms
            ):
                matched.append(category)
                break

    return sorted(set(matched))


def tool_search_menu(business_id, query):
    """
    Search the menu without returning the entire restaurant catalogue.

    A general menu request returns category names only. Explicit category
    browsing returns that category's items. A specific item query remains
    a focused, ranked search.
    """
    query_text = str(query or "").strip()
    normalized_query = _normalize_menu_browse_text(query_text)

    menu_items = get_menu_items(business_id)
    menu_items = filter_inventory_available_menu_items(
        menu_items,
        quantity=1,
    )

    category_names = sorted({
        str(item.category or "Other").strip()
        for item in menu_items
        if str(item.category or "").strip()
    })

    matching_categories = _matching_menu_categories(
        normalized_query,
        category_names,
    )

    browse_intent_phrases = (
        # English
        "show", "see", "view", "list", "browse", "available",
        "options", "do you have", "what do you have",
        "what are your", "what kinds", "how much are",
        "price of", "prices for", "menu",
        # French
        "voir", "montre", "montrez", "liste", "disponible",
        "quels", "quelles", "avez vous", "proposez",
        "quels sont", "menu",
    )

    category_parts = {
        _normalize_menu_browse_text(part)
        for category in category_names
        for part in str(category).split("/")
        if _normalize_menu_browse_text(part)
    }

    alias_only_query = normalized_query in category_parts or any(
        normalized_query == alias
        for alias in (
            "pizza", "pizzas", "burger", "burgers",
            "salad", "salads", "salade", "salades", "drink", "drinks",
            "boisson", "boissons", "cocktails", "jus",
            "sandwich", "sandwiches", "sandwichs",
            "pasta", "pates", "seafood", "drinks", "boissons",
            "dessert", "desserts", "ice cream", "glace", "glaces",
            "starter", "starters", "entree", "entrees",
            "breakfast", "petit dejeuner", "main dishes", "plats",
            "snacks", "bouchees",
        )
    )

    has_category_browse_intent = (
        alias_only_query
        or any(
            _menu_phrase_in_text(phrase, normalized_query)
            for phrase in browse_intent_phrases
        )
    )

    # Category matching must run before generic "menu" detection so
    # "show me the pizza menu" opens only the pizza category.
    if matching_categories and has_category_browse_intent:
        if len(matching_categories) > 1:
            return {
                "success": True,
                "results": [],
                "category_overview": True,
                "categories": matching_categories,
            }

        selected_category = matching_categories[0]
        results = []
        currency_symbol = get_business_currency_symbol(business_id)

        for item in menu_items:
            item_category = str(item.category or "Other").strip()
            if item_category != selected_category:
                continue

            results.append({
                "id": item.id,
                "name": item.name,
                "description": item.description or "",
                "category": item_category,
                "price": float(item.price or 0),
                "currency": currency_symbol,
            })

        return {
            "success": True,
            "results": results,
            "category_browse": True,
            "selected_category": selected_category,
            "full_menu": False,
        }

    full_menu_phrases = {
        "menu",
        "full menu",
        "show menu",
        "show me menu",
        "show me the menu",
        "show me your menu",
        "send me the menu",
        "send me your menu",
        "give me the menu",
        "give me your menu",
        "view menu",
        "view the menu",
        "see menu",
        "see the menu",
        "list menu",
        "list the menu",
        "available menu",
        "what is on the menu",
        "whats on the menu",
        "what do you have",
        "what do you guys have",
        "what food do you have",
        "what foods do you have",
        "what do you serve",
        "voir le menu",
        "voir votre menu",
        "je peux voir le menu",
        "je voudrais voir le menu",
        "je veux voir le menu",
        "montrez moi le menu",
        "montrez moi votre menu",
        "montre moi le menu",
        "montre moi votre menu",
        "donnez moi le menu",
        "donnez moi votre menu",
        "quel est le menu",
        "que proposez vous",
        "que servez vous",
    }

    has_menu_word = any(
        _menu_phrase_in_text(word, normalized_query)
        for word in ("menu", "menú", "menü", "menyu")
    )

    generic_menu_intent = any(
        _menu_phrase_in_text(phrase, normalized_query)
        for phrase in (
            "what do you have",
            "what do you guys have",
            "what food do you have",
            "what foods do you have",
            "what do you serve",
            "que proposez vous",
            "que servez vous",
        )
    )

    if (
        normalized_query in full_menu_phrases
        or has_menu_word
        or generic_menu_intent
    ):
        return {
            "success": True,
            "results": [],
            "category_overview": True,
            "categories": category_names,
        }

    # A specific dish lookup is ranked and capped. Remove request
    # wording first so the scorer compares actual dish terms, and
    # discard weak fuzzy matches before returning customer-facing data.
    prepared_query = prepare_menu_search_query(query_text)

    results = search_menu(
        business_id,
        prepared_query,
        limit=8,
        menu_items=menu_items,
    )

    results = [
        item
        for item in results
        if float(item.get("score") or 0) >= 0.50
    ]

    if results:
        normalized_item_query = _normalize_menu_browse_text(prepared_query)
        direct_name_results = [
            item
            for item in results
            if normalized_item_query
            and (
                _menu_phrase_in_text(
                    normalized_item_query,
                    _normalize_menu_browse_text(item.get("name", "")),
                )
                or _menu_phrase_in_text(
                    _normalize_menu_browse_text(item.get("name", "")),
                    normalized_item_query,
                )
            )
        ]

        if direct_name_results:
            results = direct_name_results

    return {
        "success": True,
        "results": results,
        "category_browse": False,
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
            "Accepted",
            "Preparing"
        ])
    ).order_by(
        Order.id.desc()
    ).with_for_update().first()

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
            PendingOrder.items_subtotal,
            PendingOrder.tax_amount,
            PendingOrder.tax_rate,
            PendingOrder.tax_enabled,
            PendingOrder.tax_inclusive,
            PendingOrder.currency_code,
            PendingOrder.currency_symbol,
            PendingOrder.status,
            PendingOrder.fulfillment_type,
            PendingOrder.delivery_address,
            PendingOrder.delivery_instructions,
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
            "total": float(preview.total_price or 0),
            "items_subtotal": float(preview.items_subtotal or 0),
            "tax_amount": float(preview.tax_amount or 0),
            "tax_rate": float(preview.tax_rate or 0),
            "tax_enabled": bool(preview.tax_enabled),
            "tax_inclusive": bool(preview.tax_inclusive),
            "currency": preview.currency_symbol or get_business_currency_symbol(business_id),
            "currency_code": preview.currency_code,
            "status": preview.status,
            "fulfillment_type": preview.fulfillment_type,
            "delivery_address": preview.delivery_address,
            "delivery_instructions": preview.delivery_instructions,
        },
    }


# ============================================================
# CREATE ORDER PREVIEW
# ============================================================

def create_order_preview(
    business_id,
    phone,
    message
):

    if not order_mutations_enabled():
        return order_mutations_blocked_result()

    from services.fulfillment_config import validate_customer_order_window
    order_window = validate_customer_order_window(business_id)
    if not order_window["success"]:
        reason = order_window.get("reason")
        if reason == "orders_paused":
            message_text = "This restaurant is not accepting new orders right now."
        elif reason == "outside_business_hours":
            message_text = "This restaurant is currently outside its opening hours and cannot accept a new order."
        else:
            message_text = "This restaurant's opening-hours settings need attention before it can accept orders."
        return {"success": False, "message": message_text}

    extracted = extract_order(
        business_id,
        message
    )

    items = extracted.get(
        "items",
        []
    )

    unmatched = extracted.get(
        "unmatched",
        []
    )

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

    customer, _customer_created = get_or_create_customer(
        business_id=business_id,
        phone=phone,
        name="New Customer",
        language="English",
    )
    # Serialize concurrent preview replacement per customer on PostgreSQL.
    customer = (
        Customer.query
        .filter_by(id=customer.id, business_id=business_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if customer is None:
        return {"success": False, "message": "Customer could not be loaded."}

    # Allergy safety is deterministic and runs before replacing any existing preview.
    from services.allergen_safety import (
        evaluate_customer_allergen_safety,
        format_allergen_safety_message,
    )
    safety = evaluate_customer_allergen_safety(
        business_id, customer.id, items,
    )
    if not safety["safe"]:
        return {
            "success": False,
            "safety_blocked": True,
            "message": format_allergen_safety_message(
                safety, customer.language,
            ),
        }

    # --------------------------------------------------------
    from services.turn_idempotency import claim_turn_effect
    from services.whatsapp_lease import current_whatsapp_message_id
    if not claim_turn_effect(current_whatsapp_message_id(), "create_order_preview"):
        return {
            "success": True,
            "idempotent_replay": True,
            "message": "I already processed that order message. Send any changes in a new message.",
        }

    # Remove previous pending preview
    # --------------------------------------------------------

    PendingOrder.query.filter_by(
        business_id=business_id,
        customer_id=customer.id,
        status="pending"
    ).delete(
        synchronize_session=False
    )

    items_subtotal = float(extracted.get("total", 0) or 0)
    pricing_snapshot = get_pricing_snapshot(business_id)

    preview = PendingOrder(
        business_id=business_id,
        customer_id=customer.id,
        items_json=json.dumps(
            items,
            ensure_ascii=False
        ),
        total_price=items_subtotal,
        status="pending",
        fulfillment_type=None,
        delivery_address=None,
        delivery_instructions=None,
    )
    apply_pricing_snapshot(
        preview,
        items_subtotal,
        snapshot=pricing_snapshot,
    )

    db.session.add(
        preview
    )

    db.session.commit()

    return {
        "success": True,
        "preview": {
            "id": preview.id,
            "items": items,
            "total": float(preview.total_price or 0),
            "items_subtotal": float(preview.items_subtotal or 0),
            "tax_amount": float(preview.tax_amount or 0),
            "tax_rate": float(preview.tax_rate or 0),
            "tax_enabled": bool(preview.tax_enabled),
            "tax_inclusive": bool(preview.tax_inclusive),
            "currency": preview.currency_symbol or get_business_currency_symbol(business_id),
            "currency_code": preview.currency_code,
            "status": "pending",
            "fulfillment_type": preview.fulfillment_type,
            "delivery_address": preview.delivery_address,
            "delivery_instructions": preview.delivery_instructions,
        },
        "message": (
            "Order preview created. "
            "Customer confirmation is required."
        )
    }


# ============================================================
# CONFIRM PENDING ORDER
# ============================================================

def confirm_pending_order(
    business_id,
    phone
):

    if not order_mutations_enabled():
        return order_mutations_blocked_result()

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
    ).with_for_update().first()

    if not preview:

        confirmed_preview = PendingOrder.query.filter_by(
            business_id=business_id,
            customer_id=customer.id,
            status="confirmed"
        ).order_by(
            PendingOrder.id.desc()
        ).first()

        if confirmed_preview:
            existing_order = Order.query.filter_by(
                business_id=business_id,
                pending_order_id=confirmed_preview.id
            ).first()

            if existing_order:
                return {
                    "success": True,
                    "already_confirmed": True,
                    "order": {
                        "id": existing_order.id,
                        "status": existing_order.status,
                        "payment_status": existing_order.payment_status,
                        "total": existing_order.total_price,
                    },
                    "payment": {
                        "provider": existing_order.payment_method or "PayDunya",
                        "status": existing_order.payment_status,
                        "checkout_url": None,
                        "token": existing_order.payment_token,
                    },
                    "message": (
                        f"Order #{existing_order.id} has already been "
                        "confirmed. No additional order was created."
                    ),
                }

        return {
            "success": False,
            "message": (
                "There is no order waiting "
                "for confirmation."
            )
        }

    from services.fulfillment_config import validate_customer_order_window
    order_window = validate_customer_order_window(business_id)
    if not order_window["success"]:
        reason = order_window.get("reason")
        message_text = (
            "This restaurant is not accepting new orders right now."
            if reason == "orders_paused"
            else "This restaurant is currently outside its opening hours."
            if reason == "outside_business_hours"
            else "This restaurant's opening-hours settings need attention."
        )
        return {"success": False, "message": message_text}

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
    # VALIDATE FULFILLMENT BEFORE CONFIRMATION
    # ========================================================

    fulfillment_type = str(
        preview.fulfillment_type or ""
    ).strip().lower()

    if fulfillment_type not in {
        "delivery",
        "pickup",
    }:
        return {
            "success": False,
            "message": (
                "Please choose delivery or pickup "
                "before confirming your order."
            ),
        }

    if (
        fulfillment_type == "delivery"
        and not str(
            preview.delivery_address or ""
        ).strip()
    ):
        return {
            "success": False,
            "message": (
                "Please provide your delivery address "
                "before confirming your order."
            ),
        }

    from services.fulfillment_config import validate_fulfillment
    fulfillment_result = validate_fulfillment(
        business_id,
        fulfillment_type,
        address=preview.delivery_address,
        items_subtotal=preview.items_subtotal or preview.total_price or 0,
    )
    if not fulfillment_result["success"]:
        reason = fulfillment_result.get("reason")
        if reason == "minimum_order_not_met":
            message = f"The minimum order is {fulfillment_result['minimum_order_amount']}."
        elif reason == "outside_delivery_zones":
            message = "Delivery is not available at that address. Please update the delivery address."
        elif reason == "delivery_unavailable":
            message = "Delivery is not currently available. Please choose pickup."
        elif reason == "pickup_unavailable":
            message = "Pickup is not currently available. Please choose delivery."
        else:
            message = "The selected fulfilment method is not available."
        return {"success": False, "message": message}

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

        menu = Menu.query.filter(
            Menu.business_id == business_id,
            Menu.name.ilike(item_name),
            Menu.available.is_(True)
        ).first()

        if not menu:

            return {
                "success": False,
                "message": (
                    f"{item_name} is no longer available."
                )
            }

        try:
            quantity = int(item.get("quantity", 1))
        except (TypeError, ValueError, OverflowError):
            return {
                "success": False,
                "message": f"The quantity for {menu.name} is invalid. Please review the order.",
            }

        if quantity < 1 or quantity > MAX_ORDER_ITEM_QUANTITY:
            return {
                "success": False,
                "message": (
                    f"Quantity for {menu.name} must be between "
                    f"1 and {MAX_ORDER_ITEM_QUANTITY}."
                ),
            }

        customization = validate_requested_customizations(
            menu,
            requested_modifiers=item.get("modifiers"),
            special_instructions=item.get("special_instructions"),
        )
        if customization["unmatched"]:
            return {
                "success": False,
                "message": (
                    "One or more requested add-ons are no longer available: "
                    + ", ".join(customization["unmatched"])
                ),
            }

        price = float(customization["price"])
        subtotal = price * quantity

        final_items.append({
            "name": menu.name,
            "quantity": quantity,
            "price": price,
            "base_price": float(customization["base_price"]),
            "modifiers": customization["modifiers"],
            "special_instructions": customization["special_instructions"],
            "subtotal": subtotal,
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

    # Last deterministic safety check: customer memory and menu assessments
    # may have changed since the preview was first created.
    from services.allergen_safety import (
        evaluate_customer_allergen_safety,
        format_allergen_safety_message,
    )
    safety = evaluate_customer_allergen_safety(
        business_id, customer.id, final_items,
    )
    if not safety["safe"]:
        return {
            "success": False,
            "safety_blocked": True,
            "message": format_allergen_safety_message(
                safety, customer.language,
            ),
        }

    # ========================================================
    # LOAD BUSINESS
    # ========================================================

    from models.business import Business

    business = db.session.get(Business, business_id)

    if not business:

        return {
            "success": False,
            "message": (
                "Restaurant could not be found."
            )
        }

    # ========================================================
    # CREATE REAL ORDER
    # ========================================================

    # Revalidate the policy against the current tenant configuration and
    # final live menu subtotal immediately before order creation.
    fulfillment_result = validate_fulfillment(
        business_id,
        fulfillment_type,
        address=preview.delivery_address,
        items_subtotal=final_total,
    )
    if not fulfillment_result["success"]:
        return {"success": False, "message": "The fulfilment policy or minimum order requirement changed. Please update your order details."}

    pricing_snapshot = pricing_snapshot_from_record(preview)
    pricing_snapshot["delivery_fee_taxable"] = bool(
        fulfillment_result.get("delivery_fee_taxable")
    )
    delivery_fee = float(fulfillment_result.get("fee") or 0)
    preview.delivery_fee = delivery_fee
    preview.delivery_fee_taxable = bool(fulfillment_result.get("delivery_fee_taxable"))
    preview.delivery_zone = fulfillment_result.get("zone")
    preview.estimated_prep_time_minutes = fulfillment_result.get("estimated_prep_time_minutes")
    pricing = calculate_totals(
        final_total, pricing_snapshot, delivery_fee=delivery_fee
    )
    apply_pricing_snapshot(
        preview,
        final_total,
        snapshot=pricing_snapshot,
    )

    order = Order(
        customer_name=(
            customer.name
            or "Customer"
        ),
        customer_phone=customer.phone,
        delivery_address=(
            preview.delivery_address
            if fulfillment_type == "delivery"
            else None
        ),
        fulfillment_type=fulfillment_type,
        delivery_instructions=preview.delivery_instructions,
        delivery_fee=delivery_fee,
        delivery_fee_taxable=bool(fulfillment_result.get("delivery_fee_taxable")),
        delivery_zone=fulfillment_result.get("zone"),
        estimated_prep_time_minutes=fulfillment_result.get("estimated_prep_time_minutes"),
        total_price=float(pricing["total_price"]) + delivery_fee,
        status="Pending",

        # IMPORTANT:
        # The order is NOT paid yet.
        payment_status="Unpaid",

        payment_method=None,
        payment_token=None,
        payment_transaction_id=None,
        paid_at=None,

        business_id=business_id,
        customer_id=customer.id,
        pending_order_id=preview.id
    )
    apply_pricing_snapshot(
        order,
        final_total,
        snapshot=pricing_snapshot,
    )

    db.session.add(
        order
    )

    confirming_preview_id = preview.id

    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()

        existing_order = Order.query.filter_by(
            business_id=business_id,
            pending_order_id=confirming_preview_id
        ).first()

        if existing_order:
            return {
                "success": True,
                "already_confirmed": True,
                "order": {
                    "id": existing_order.id,
                    "status": existing_order.status,
                    "payment_status": existing_order.payment_status,
                    "total": existing_order.total_price,
                    "items_subtotal": existing_order.items_subtotal,
                    "tax_amount": existing_order.tax_amount or 0,
                    "tax_rate": existing_order.tax_rate or 0,
                    "tax_inclusive": bool(existing_order.tax_inclusive),
                    "currency": existing_order.currency_symbol or get_business_currency_symbol(business_id),
                },
                "payment": {
                    "provider": existing_order.payment_method or "PayDunya",
                    "status": existing_order.payment_status,
                    "checkout_url": None,
                    "token": existing_order.payment_token,
                },
                "message": (
                    f"Order #{existing_order.id} has already been "
                    "confirmed. No additional order was created."
                ),
            }

        return {
            "success": False,
            "message": (
                "This order is already being confirmed. "
                "Please check its status before trying again."
            ),
        }

    # ========================================================
    # CREATE ORDER ITEMS
    # ========================================================

    for item in final_items:

        order_item = OrderItem(
            name=item["name"],
            quantity=item["quantity"],
            price=item["price"],
            subtotal=item["subtotal"],
            base_price=item.get("base_price", item["price"]),
            modifiers_json=json.dumps(
                item.get("modifiers") or [],
                ensure_ascii=False,
            ),
            special_instructions=item.get("special_instructions") or None,
            order_id=order.id,
        )

        db.session.add(
            order_item
        )

        # ========================================================
    # RESERVE INVENTORY
    # ========================================================

    inventory_result = reserve_inventory_for_order(order)

    if not inventory_result.get("success"):

        db.session.rollback()

        ingredient_name = inventory_result.get(
            "ingredient_name"
        )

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

    # Every customer order uses the configured real payment provider.
    # An order remains Unpaid until process_paydunya_payment verifies the
    # PayDunya transaction through the provider's confirmation endpoint/IPN.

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

        print(
            f"PAYDUNYA CHECKOUT ERROR: {exc}"
        )

        db.session.rollback()

        return {
            "success": False,
            "message": (
                "I couldn't create the payment "
                "link right now. Please try again."
            ),
            "payment_error": str(exc)
        }

    if not payment.get(
        "success"
    ):

        db.session.rollback()

        return {
            "success": False,
            "message": (
                "I couldn't create the payment "
                "link right now. Please try again."
            )
        }

    # ========================================================
    # SAVE PAYDUNYA TOKEN
    # ========================================================

    payment_token = payment.get(
        "token"
    )

    checkout_url = payment.get(
        "checkout_url"
    )

    if not payment_token or not checkout_url:

        db.session.rollback()

        return {
            "success": False,
            "message": (
                "PayDunya did not return "
                "a valid payment link."
            )
        }

    order.payment_token = (
        payment_token
    )

    order.payment_status = "Unpaid"

    order.payment_method = (
        "PayDunya"
    )

    # ========================================================
    # COMPLETE PREVIEW
    # ========================================================

    preview.status = "confirmed"

    print(
        "[DEBUG] About to commit PayDunya order",
        flush=True,
    )

    db.session.commit()

    print(
        "[DEBUG] PayDunya order commit completed",
        flush=True,
    )

    # ========================================================
    # RETURN PAYMENT INFORMATION
    # ========================================================

    print(
        "[DEBUG] Returning PayDunya payment result",
        flush=True,
    )

    return {
        "success": True,

        "order": {
            "id": order.id,
            "status": order.status,
            "payment_status": order.payment_status,
            "total": float(order.total_price or 0),
            "items_subtotal": pricing["items_subtotal"],
            "delivery_fee": float(order.delivery_fee or 0),
            "delivery_zone": order.delivery_zone,
            "estimated_prep_time_minutes": order.estimated_prep_time_minutes,
            "tax_amount": pricing["tax_amount"],
            "tax_rate": pricing["tax_rate"],
            "tax_inclusive": pricing["tax_inclusive"],
            "currency": pricing["currency_symbol"],
            "currency_code": pricing["currency_code"],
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

    if not order_mutations_enabled():
        return order_mutations_blocked_result()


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
    ).with_for_update().first()

    if not preview:

        return {
            "success": False,
            "message": (
                "No pending order preview."
            )
        }

    from services.turn_idempotency import claim_turn_effect
    from services.whatsapp_lease import current_whatsapp_message_id
    if not claim_turn_effect(
        current_whatsapp_message_id(),
        f"discard_order_preview:{preview.id}",
    ):
        return {
            "success": True,
            "idempotent_replay": True,
            "message": "The order preview was already cancelled from this message.",
        }

    preview.status = "cancelled"

    db.session.commit()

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
    message
):

    if not order_mutations_enabled():
        return order_mutations_blocked_result()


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
    ).with_for_update().first()

    if not order:

        return {
            "success": False,
            "message": (
                "No active order found."
            )
        }

    command = interpret_order_request(
        message,
        order,
        business_id=business_id,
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
        command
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

    if not order_mutations_enabled():
        return order_mutations_blocked_result()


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
            "Accepted",
            "Preparing"
        ])
    ).order_by(
        Order.id.desc()
    ).with_for_update().first()

    if not order:

        return {
            "success": False,
            "message": (
                "No active order found."
            )
        }

    from services.turn_idempotency import build_order_action_effect_key, claim_turn_effect
    from services.whatsapp_lease import current_whatsapp_message_id
    if not claim_turn_effect(
        current_whatsapp_message_id(),
        build_order_action_effect_key(order.id, "cancel_active_order"),
    ):
        return {
            "success": True,
            "idempotent_replay": True,
            "order_id": order.id,
            "status": order.status,
            "message": f"Order #{order.id} was already cancelled from this message.",
        }

    try:

        transition_order(
            order,
            "Cancelled",
            reason="Customer requested cancellation",
        )

        db.session.commit()

    except ValueError as exc:

        db.session.rollback()

        return {
            "success": False,
            "order_id": order.id,
            "message": str(exc),
        }

    except RuntimeError as exc:

        db.session.rollback()

        return {
            "success": False,
            "order_id": order.id,
            "message": str(exc),
        }

    return {
        "success": True,
        "order_id": order.id,
        "status": "Cancelled",
        "message": (
            f"Order #{order.id} has been cancelled."
        )
    }


# Wrap externally callable tools once the definitions are complete.
# The wrapper records only tenant/tool/outcome/timing metadata.
from services.ai.observability import observe_tool as _observe_tool

for _tool_name in (
    "tool_search_menu",
    "get_customer",
    "get_active_order",
    "get_pending_order",
    "create_order_preview",
    "confirm_pending_order",
    "discard_pending_order",
    "modify_active_order",
    "cancel_active_order",
):
    globals()[_tool_name] = _observe_tool(_tool_name)(globals()[_tool_name])
