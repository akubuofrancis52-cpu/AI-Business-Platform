import json
import logging
import re
import time
from functools import lru_cache
from database.db import db
from contextvars import ContextVar

from services.ai.openai_provider import OpenAIProvider
from services.ai.order_text import (
    NUMBER_WORDS,
    looks_like_question,
)
from services.ai.menu_intelligence import (
    search_menu,
    recommend_menu,
)

# Words that the order grammar reads as a quantity of one ("a
# lemonade", "unwrap the fries") but that the intent classifier must
# never read as an order on its own. See classify_message_fast().
INDEFINITE_ARTICLES = frozenset(
    (
        "a",
        "an",
    )
)

from models.customer_interaction import CustomerInteraction
from models.customer_preference import CustomerPreference
from services.customer_memory import (
    learn_explicit_customer_preference,
    get_customer_relationship_stage,
)
from models.customer import Customer
from models.order import Order

from services.ai.agent_tools import (
    tool_search_menu,
    get_customer,
    get_active_order,
    get_pending_order,
    create_order_preview,
    confirm_pending_order,
    discard_pending_order,
    modify_active_order,
    cancel_active_order,
)

from services.ai.menu_intent import is_full_menu_request

from services.turn_idempotency import (
    build_customer_interaction_effect_key,
    build_order_preview_item_effect_key,
    build_remove_item_from_preview_effect_key,
    claim_turn_effect,
)

CUSTOMER_LANGUAGE = ContextVar(
    "customer_language",
    default="English",
)

logger = logging.getLogger(__name__)


# ============================================================
# TEXT HELPERS
# ============================================================

def clean_text(value):
    """
    Convert a value to clean text.
    """

    if value is None:
        return ""

    return str(value).strip()


def normalize_text(value):
    """
    Normalize text for simple intent and confirmation checks.
    """

    text = clean_text(value).lower()

    text = re.sub(
        r"[^\w\s]",
        " ",
        text,
    )

    text = re.sub(
        r"\s+",
        " ",
        text,
    )

    return text.strip()

# ============================================================
# CUSTOMER LANGUAGE DETECTION
# ============================================================
#
# The language decision used to be implemented here as a second,
# independent ~390-line marker table. It disagreed with the table in
# app.py, and because run_agent() applied this copy it OVERRODE the
# language its caller had just decided, which is how a text reply and
# a spoken reply ended up in different languages.
#
# There is now exactly one implementation, in services/language_state.py.
# The name is re-exported here so the many existing call sites and
# tests that import it from this module keep working unchanged.

from services.language_state import (  # noqa: E402
    FR,
    EN,
    MIXED,
    DEFAULT_LANGUAGE_CODE,
    TurnLanguage,
    language_name,
    resolve_turn_language,
    resolve_response_language,
    should_update_persisted_preference,
    persisted_preference_value,
    to_stt_language_value,
    to_tts_language_value,
    describe as describe_turn_language,
)


def detect_customer_language(message, fallback="English", preference=None):
    """
    Backwards-compatible string wrapper around the authoritative
    language decision.

    Returns the display name ("French", "English", "French/English").
    """
    return resolve_turn_language(
        message,
        preference=preference if preference is not None else fallback,
    ).name


# ============================================================
# EMOJI HELPER
# ============================================================

def add_natural_emoji(message, customer_message=""):
    """
    Add an occasional natural emoji to customer-facing
    responses.
    """

    message = clean_text(message)

    if not message:
        return message

    if any(
        ord(char) > 0x1F000
        for char in message
    ):
        return message

    customer_text = normalize_text(
        customer_message
    )

    if any(
        word in customer_text
        for word in (
            "hello",
            "hi",
            "hey",
            "good morning",
            "good afternoon",
            "good evening",
        )
    ):
        emoji = "👋"

    elif any(
        word in customer_text
        for word in (
            "order",
            "food",
            "eat",
            "hungry",
            "meal",
            "drink",
            "drinks",
        )
    ):
        emoji = "🍽️"

    elif any(
        word in customer_text
        for word in (
            "menu",
            "available",
            "have",
            "recommend",
            "recommendation",
            "suggest",
        )
    ):
        emoji = "😋"

    elif any(
        word in customer_text
        for word in (
            "thank",
            "thanks",
            "merci",
        )
    ):
        emoji = "😊"

    elif any(
        word in customer_text
        for word in (
            "confirm",
            "yes",
            "oui",
            "okay",
            "correct",
        )
    ):
        emoji = "✅"

    else:
        return message

    selector = (
        len(message)
        + len(customer_text)
    ) % 4

    if selector not in (0, 1):
        return message

    return f"{message} {emoji}"


def customer_response(
    message,
    customer_message="",
):
    """
    Standardize a customer-facing response.
    """

    message = clean_text(
        message
    )

    if not message:
        return ""

    language = CUSTOMER_LANGUAGE.get()

    fixed_translations = {
        "French": {
            "Sure. What would you like to order?":
                "Bien sûr. Que souhaitez-vous commander ?",

            "Sure! Let me know how I can help with the restaurant.":
                "Bien sûr ! Dites-moi comment je peux vous aider avec le restaurant.",

            "I'm here to help. What would you like to know?":
                "Je suis là pour vous aider. Que souhaitez-vous savoir ?",

            "I'm the restaurant's AI assistant, so I can only help with the menu, orders, delivery, and other restaurant-related questions.":
                "Je suis l'assistant IA du restaurant. Je peux vous aider avec le menu, les commandes, la livraison et les autres questions liées au restaurant.",

            "I couldn't retrieve that restaurant information right now.":
                "Je n'arrive pas à récupérer ces informations du restaurant pour le moment.",

            "I couldn't create the order preview right now. Please try again.":
                "Je n'arrive pas à créer l'aperçu de la commande pour le moment. Veuillez réessayer.",

            "I couldn't modify the order right now.":
                "Je n'arrive pas à modifier la commande pour le moment.",

            "Your order has been updated.":
                "Votre commande a été mise à jour.",

            "I couldn't cancel the order right now. Please try again.":
                "Je n'arrive pas à annuler la commande pour le moment. Veuillez réessayer.",

            "Your order was confirmed, but I couldn't load the confirmation details. Please check with the restaurant.":
                "Votre commande a été confirmée, mais je n'arrive pas à afficher les détails de la confirmation. Veuillez vérifier auprès du restaurant.",

            "I couldn't confirm the order right now. Please try again.":
                "Je n'arrive pas à confirmer la commande pour le moment. Veuillez réessayer.",

            "I couldn't find any menu items right now. Please try again later.":
                "Je ne trouve aucun article du menu pour le moment. Veuillez réessayer plus tard.",

            "I'm unable to access the menu right now. Please try again.":
                "Je n'arrive pas à accéder au menu pour le moment. Veuillez réessayer.",

            "Here are some good options:":
                "Voici quelques bonnes options :",

            "I couldn't get recommendations right now. Please try the menu instead.":
                "Je n'arrive pas à obtenir de recommandations pour le moment. Veuillez consulter le menu à la place.",

            "Customer not found.":
                "Client introuvable.",

            "Order not found.":
                "Commande introuvable.",

            "No active order found.":
                "Aucune commande active trouvée.",

            "No pending order found.":
                "Aucune commande en attente trouvée.",

            "Your order was cancelled.":
                "Votre commande a été annulée.",

            "Your order has been cancelled.":
                "Votre commande a été annulée.",

            "I couldn't find your order.":
                "Je n'ai pas trouvé votre commande.",

            "I couldn't find the item in your order.":
                "Je n'ai pas trouvé cet article dans votre commande.",

            "I couldn't process that request.":
                "Je n'ai pas pu traiter cette demande.",

            "For a refund, a receipt, or any question about your payment, please contact the restaurant directly and the team will help you. I can still help you with the menu and your order.":
                "Pour un remboursement, un reçu ou toute question sur votre paiement, veuillez contacter directement le restaurant et l'équipe vous assistera. Je peux toujours vous aider avec le menu et votre commande.",

            "I processed your request, but I couldn't generate a response right now.":
                "J'ai traité votre demande, mais je n'arrive pas à générer une réponse pour le moment.",

            "Payment is required to complete your order.":
                "Un paiement est requis pour compléter votre commande.",

            "Payment is required to complete the order.":
                "Un paiement est requis pour compléter la commande.",

            "Please try again.":
                "Veuillez réessayer.",

            "What would you like to order?":
                "Que souhaitez-vous commander ?",

            "What would you like to know?":
                "Que souhaitez-vous savoir ?",

            "Sure! How can I help you?":
                "Bien sûr ! Comment puis-je vous aider ?",
        }
    }

    translated = (
        fixed_translations
        .get(language, {})
        .get(message)
    )

    if translated:
        message = translated

    # Structured order/payment responses should not receive
    # automatic conversational emojis.
    structured_response_markers = (
        "Your order:",
        "Votre commande",
        "Total:",
        "Total :",
        "Order #",
        "Commande #",
        "Payment received.",
        "Paiement reçu.",
        "Payment is required",
        "Le paiement est requis",
        "Please confirm your order.",
        "Veuillez confirmer votre commande.",
        "Pay here:",
        "Payez ici :",
    )

    if any(
        marker in message
        for marker in structured_response_markers
    ):
        return message

    return add_natural_emoji(
        message,
        customer_message,
    )


def pending_order_confirmation_is_valid(
    history,
    pending,
):
    """
    Kept for compatibility with existing callers.
    Pending-order confirmation is now primarily controlled
    by the actual pending-order state.
    """

    if not pending:
        return False

    return True


CONFIRMATION_PHRASES = {
    "yes",
    "yes please",
    "yes pls",
    "confirm",
    "confirmed",
    "confirm it",
    "yes pls confirm it",
    "yes pls confirm",
    "yes please confirm it",
    "yes please confirm",
    "yes confirm it",
    "yes confirm",
    "go ahead",
    "go for it",
    "place it",
    "place the order",
    "do it",
    "proceed",
    "proceed with the order",
    "proceed with my order",
    "i would like to proceed",
    "i would like to proceed with the order",
    "i want to proceed",
    "i want to proceed with the order",
    "thats correct",
    "that is correct",
    "correct",
    "okay",
    "ok",
    "sure",
    "sure thing",
    "sounds good",
    "looks good",
    "thats good",
    "that is good",

    # French
    "oui",
    "oui merci",
    "oui s'il vous plaît",
    "oui s il vous plait",
    "je confirme",
    "confirmer",
    "confirme",
    "d'accord",
    "d accord",
}

REJECTION_PHRASES = {
    "no",
    "no thanks",
    "no thank you",
    "cancel",
    "never mind",
    "nevermind",
    "forget it",
    "dont place it",
    "do not place it",
    "cancel it",

    # French
    "non",
    "non merci",
    "annuler",
    "annule",
    "je ne veux pas",
    "je ne veux plus",
    "laissez tomber",
    "laisse tomber",
}

def is_confirmation(message):
    text = normalize_text(message)

    if not text:
        return False

    if text in CONFIRMATION_PHRASES:
        return True

    english_patterns = (
        "i confirm",
        "i confirm my order",
        "confirm my order",
        "confirm the order",
        "i want to confirm",
        "i want to confirm my order",
        "i would like to confirm",
        "i would like to confirm my order",
        "please confirm",
        "yes confirm",
        "yes please confirm",
    )

    if any(
        text == pattern
        or text.startswith(pattern + " ")
        for pattern in english_patterns
    ):
        return True

    french_patterns = (
        "je confirme",
        "je confirme ma commande",
        "je veux confirmer",
        "je veux confirmer ma commande",
        "je souhaite confirmer",
        "je souhaite confirmer ma commande",
        "confirme ma commande",
        "confirmer ma commande",
        "oui je confirme",
        "oui confirme",
        "oui confirmer",
    )

    if any(
        text == pattern
        or text.startswith(pattern + " ")
        for pattern in french_patterns
    ):
        return True

    return False


def is_rejection(message):
    text = normalize_text(
        message
    )

    return text in REJECTION_PHRASES

# ============================================================
# PENDING ORDER HELPERS
# ============================================================

def _extract_pending_items(pending_data):
    """
    Extract pending items regardless of whether the result
    uses items, order.items, or preview.items.
    """

    if not isinstance(
        pending_data,
        dict,
    ):
        return []

    if "items" in pending_data:
        return (
            pending_data.get("items")
            or []
        )

    order = pending_data.get(
        "order"
    )

    if isinstance(
        order,
        dict,
    ):
        return (
            order.get("items")
            or []
        )

    preview = pending_data.get(
        "preview"
    )

    if isinstance(
        preview,
        dict,
    ):
        return (
            preview.get("items")
            or []
        )

    return []


# ============================================================
# TOOL EXECUTION
# ============================================================

def execute_tool(
    business_id,
    phone,
    message,
    tool,
    arguments=None,
    turn_message_id=None,
):
    arguments = arguments or {}

    if not isinstance(
        arguments,
        dict,
    ):
        arguments = {}

    if tool == "search_menu":

        query = (
            arguments.get("query")
            or arguments.get("message")
            or message
        )

        # Full-menu intent takes precedence over a model-supplied
        # query. When the customer asked to see the menu, the model
        # narrowing the tool call to one dish is a routing error, not
        # an answer, and the complete available menu is what was
        # requested.

        return tool_search_menu(
            business_id,
            query,
            full_menu_override=is_full_menu_request(
                message
            ),
        )

    if tool == "get_customer":

        return get_customer(
            business_id,
            phone,
        )

    if tool == "get_active_order":

        return get_active_order(
            business_id,
            phone,
        )

    if tool == "get_pending_order":

        return get_pending_order(
            business_id,
            phone,
        )

    if tool == "create_order_preview":

        order_message = (
            arguments.get("message")
            or arguments.get("query")
            or message
        )

        return create_order_preview(
            business_id,
            phone,
            order_message,
            turn_message_id=turn_message_id,
        )

    if tool == "confirm_order":

        return confirm_pending_order(
            business_id,
            phone,
        )

    if tool == "discard_order_preview":

        return discard_pending_order(
            business_id,
            phone,
        )

    if tool == "modify_order":

        modification_message = (
            arguments.get("message")
            or arguments.get("query")
            or message
        )

        return modify_active_order(
            business_id,
            phone,
            modification_message,
            turn_message_id=turn_message_id,
        )

    if tool == "cancel_order":

        return cancel_active_order(
            business_id,
            phone,
        )

    return {
        "success": False,
        "message": "That tool is not available.",
    }


# ============================================================
# CONVERSATION MEMORY
# ============================================================

def format_history(history):

    if not history:
        return "No previous conversation."

    parts = []

    for item in history:

        if not isinstance(
            item,
            dict,
        ):
            continue

        customer_message = clean_text(
            item.get("message")
        )

        assistant_response = clean_text(
            item.get("response")
        )

        if not customer_message:
            continue

        parts.append(
            "Customer:\n"
            f"{customer_message}\n\n"
            "Assistant:\n"
            f"{assistant_response}"
        )

    if not parts:
        return "No previous conversation."

    return "\n\n--------------------\n\n".join(parts)


# ============================================================
# RESTAURANT INFORMATION
# ============================================================

def get_restaurant_context(
    business_id,
):
    """
    Load only the restaurant and menu fields required by
    build_agent_prompt().
    """

    try:

        from models.business import Business
        from models.menu import Menu

        # ----------------------------------------------------
        # BUSINESS
        # ----------------------------------------------------

        business_row = (
            Business.query
            .with_entities(
                Business.name,
                Business.business_type,
                Business.address,
                Business.phone,
                Business.opening_hours,
                Business.delivery_policy,
            )
            .filter(
                Business.id == business_id
            )
            .first()
        )

        if not business_row:
            return {
                "business": {},
                "menu": [],
            }

        business_data = {
            "name": clean_text(
                business_row.name
            ),
            "business_type": clean_text(
                business_row.business_type
            ),
            "address": clean_text(
                business_row.address
            ),
            "phone": clean_text(
                business_row.phone
            ),
            "opening_hours": clean_text(
                business_row.opening_hours
            ),
            "delivery_policy": clean_text(
                business_row.delivery_policy
            ),
        }

        # ----------------------------------------------------
        # AVAILABLE MENU
        # ----------------------------------------------------

        menu_rows = (
            Menu.query
            .with_entities(
                Menu.name,
                Menu.description,
                Menu.category,
                Menu.price,
            )
            .filter(
                Menu.business_id == business_id,
                Menu.available.is_(True),
            )
            .order_by(
                Menu.id.asc()
            )
            .all()
        )

        menu = [
            {
                "name": clean_text(
                    row.name
                ),
                "description": clean_text(
                    row.description
                ),
                "category": clean_text(
                    row.category
                ),
                "price": float(
                    row.price or 0
                ),
            }
            for row in menu_rows
        ]

        return {
            "business": business_data,
            "menu": menu,
        }

    except Exception:

        logger.exception(
            "Could not load restaurant context."
        )

        return {
            "business": {},
            "menu": [],
        }


# ============================================================
# RESTAURANT INFORMATION TOOL
# ============================================================

def get_restaurant_info(
    business_id,
    message,
):
    """
    Retrieve restaurant information using a minimal database
    query and a single normalized customer message.
    """

    try:

        from models.business import Business
        from models.menu import Menu

        # ----------------------------------------------------
        # LOAD ONLY REQUIRED FIELDS
        # ----------------------------------------------------

        business = (
            Business.query
            .with_entities(
                Business.name,
                Business.business_type,
                Business.address,
                Business.phone,
                Business.opening_hours,
                Business.delivery_policy,
            )
            .filter(
                Business.id == business_id
            )
            .first()
        )

        if not business:
            return {
                "success": False,
                "message": (
                    "Restaurant information is unavailable."
                ),
            }

        text = normalize_text(
            message
        )

        # ----------------------------------------------------
        # OPENING HOURS
        # ----------------------------------------------------

        if any(
            phrase in text
            for phrase in (
                "opening hours",
                "opening time",
                "when do you open",
                "when are you open",
                "what time do you open",
                "what time do you close",
                "when do you close",
                "closing time",
                "are you open",
                "are you closed",
                "open today",
            )
        ):

            hours = clean_text(
                business.opening_hours
            )

            if not hours:
                return {
                    "success": False,
                    "info_type": "opening_hours",
                    "message": (
                        "Opening hours have not been "
                        "provided by the restaurant yet."
                    ),
                }

            return {
                "success": True,
                "info_type": "opening_hours",
                "opening_hours": hours,
            }

        # ----------------------------------------------------
        # DELIVERY
        # ----------------------------------------------------

        if any(
            phrase in text
            for phrase in (
                "do you deliver",
                "delivery information",
                "information about delivery",
                "info about delivery",
                "delivery options",
                "delivery available",
                "do you offer delivery",
            )
        ):

            delivery = clean_text(
                business.delivery_policy
            )

            if not delivery:
                return {
                    "success": False,
                    "info_type": "delivery",
                    "message": (
                        "Delivery information has not been "
                        "provided by the restaurant yet."
                    ),
                }

            return {
                "success": True,
                "info_type": "delivery",
                "delivery_policy": delivery,
            }

        # ----------------------------------------------------
        # ADDRESS
        # ----------------------------------------------------

        if any(
            phrase in text
            for phrase in (
                "where are you located",
                "where are you",
                "what is your address",
                "your address",
                "restaurant address",
                "location",
                "where is the restaurant",
            )
        ):

            address = clean_text(
                business.address
            )

            if not address:
                return {
                    "success": False,
                    "info_type": "address",
                    "message": (
                        "The restaurant address has not "
                        "been provided yet."
                    ),
                }

            return {
                "success": True,
                "info_type": "address",
                "address": address,
            }

        # ----------------------------------------------------
        # PHONE
        # ----------------------------------------------------

        if any(
            phrase in text
            for phrase in (
                "phone number",
                "your phone number",
                "contact number",
                "contact",
                "call you",
            )
        ):

            phone = clean_text(
                business.phone
            )

            if not phone:
                return {
                    "success": False,
                    "info_type": "phone",
                    "message": (
                        "The restaurant phone number "
                        "has not been provided yet."
                    ),
                }

            return {
                "success": True,
                "info_type": "phone",
                "phone": phone,
            }

        # ----------------------------------------------------
        # ABOUT THE RESTAURANT
        # ----------------------------------------------------

        if any(
            phrase in text
            for phrase in (
                "tell me about your restaurant",
                "tell me about this restaurant",
                "tell me about your place",
                "tell me about this place",
                "what can you tell me about your restaurant",
                "what can you tell me about this restaurant",
                "what is your restaurant like",
                "what is this restaurant like",
                "about your restaurant",
                "about this restaurant",
            )
        ):

            from services.menu.service import (
                menu_ordering_order,
            )

            menu_items = (
                Menu.query
                .with_entities(
                    Menu.name,
                    Menu.price,
                    Menu.category,
                )
                .filter(
                    Menu.business_id == business_id,
                    Menu.available.is_(True),
                )
                .order_by(*menu_ordering_order())
                .limit(20)
                .all()
            )

            name = clean_text(
                business.name
            )

            business_type = clean_text(
                business.business_type
            )

            category_counts = {}

            for item in menu_items:

                category = clean_text(
                    item.category
                ) or "Menu"

                category_counts[
                    category
                ] = (
                    category_counts.get(
                        category,
                        0
                    ) + 1
                )

            categories = list(
                category_counts.keys()
            )

            return {
                "success": True,
                "info_type": "about",
                "name": name,
                "business_type": business_type,
                "menu_count": len(menu_items),
                "menu_categories": categories,
                "menu_items": [
                    {
                        "name": clean_text(
                            item.name
                        ),
                        "price": float(
                            item.price or 0
                        ),
                        "category": (
                            clean_text(
                                item.category
                            )
                            or "Menu"
                        ),
                    }
                    for item in menu_items
                ],
            }

        # ----------------------------------------------------
        # GENERAL RESTAURANT INFORMATION
        # ----------------------------------------------------

        return {
            "success": True,
            "info_type": "general",
            "name": clean_text(
                business.name
            ),
            "business_type": clean_text(
                business.business_type
            ),
            "address": clean_text(
                business.address
            ),
            "phone": clean_text(
                business.phone
            ),
            "opening_hours": clean_text(
                business.opening_hours
            ),
            "delivery_policy": clean_text(
                business.delivery_policy
            ),
        }

    except Exception:

        logger.exception(
            "Could not retrieve restaurant information."
        )

        return {
            "success": False,
            "message": (
                "Restaurant information is "
                "currently unavailable."
            ),
        }


# ============================================================
# COMPLEMENTARY ORDER SUGGESTION
# ============================================================

def recommendation_opted_out(message):
    """Return True when the customer explicitly declines suggestions."""

    text = normalize_text(message)

    if not text:
        return False

    compact = re.sub(
        r"[^a-z0-9]+",
        " ",
        text,
    ).strip()

    opt_out_phrases = (
        "no thanks",
        "no thank you",
        "nothing else",
        "just that",
        "just this",
        "thats all",
        "that's all",
        "that is all",
        "all good",
        "no more",
        "dont suggest",
        "don't suggest",
        "do not suggest",
        "dont recommend",
        "don't recommend",
        "do not recommend",
        "stop recommending",
        "no suggestions",
        "without suggestions",
    )

    compact_phrases = tuple(
        re.sub(
            r"[^a-z0-9]+",
            " ",
            phrase.lower(),
        ).strip()
        for phrase in opt_out_phrases
    )

    return any(
        phrase in compact
        for phrase in compact_phrases
    )


# ============================================================
# COMPLEMENTARY ORDER SUGGESTION
# ============================================================

def build_complementary_suggestion(
    business_id,
    order_items,
    customer_id=None,
):
    """Return one optional complementary menu suggestion."""

    try:
        from models.menu import Menu

        ordered_names = {
            str(item.get("name", "")).strip().lower()
            for item in (order_items or [])
            if isinstance(item, dict)
        }

        menu_items = (
            Menu.query
            .filter_by(
                business_id=business_id,
                available=True,
            )
            .all()
        )

        if not menu_items:
            return None

        preferences = []

        if customer_id:

            preferences = (
                CustomerPreference.query
                .filter_by(
                    customer_id=customer_id,
                    business_id=business_id,
                )
                .order_by(
                    CustomerPreference.strength.desc(),
                    CustomerPreference.updated_at.desc(),
                )
                .limit(12)
                .all()
            )

        def category_text(item):
            return str(
                item.category or ""
            ).strip().lower()

        def item_name(item):
            return str(
                item.name or ""
            ).strip().lower()

        ordered_categories = set()

        for item in menu_items:

            if item_name(item) in ordered_names:
                ordered_categories.add(
                    category_text(item)
                )

        food_category = (
            "fast food & restaurant specialties"
        )

        drink_category = "drinks"

        dessert_category = (
            "italian ice creams & desserts"
        )

        # Main meal -> suggest a drink first.
        has_main = any(
            food_category == category
            for category in ordered_categories
        )

        has_drink = any(
            drink_category == category
            for category in ordered_categories
        )

        if has_main and not has_drink:

            candidates = [
                item
                for item in menu_items
                if (
                    category_text(item) == drink_category
                    and item_name(item) not in ordered_names
                )
            ]

            if candidates:

                candidates.sort(
                    key=lambda item: (
                        max(
                            (
                                preference.strength
                                for preference in preferences
                                if preference.preference_type
                                in (
                                    "favorite_item",
                                    "frequent_item",
                                    "explicit_like",
                                    "explicit_preference",
                                    "ordered_item",
                                )
                                and normalize_text(
                                    preference.preference_value
                                )
                                in normalize_text(
                                    item.name
                                )
                            ),
                            default=0,
                        ),
                        item.name.lower(),
                    ),
                    reverse=True,
                )

                item = candidates[0]

                return (
                    "You could also add "
                    f"{item.name} if you'd like a drink."
                )

        # Main meal + drink -> suggest one dessert.
        if has_main and has_drink:

            has_dessert = any(
                dessert_category == category
                for category in ordered_categories
            )

            if not has_dessert:

                candidates = [
                    item
                    for item in menu_items
                    if (
                        category_text(item) == dessert_category
                        and item_name(item) not in ordered_names
                    )
                ]

                if candidates:

                    candidates.sort(
                        key=lambda item: (
                            max(
                                (
                                    preference.strength
                                    for preference in preferences
                                    if preference.preference_type
                                    in (
                                        "favorite_item",
                                        "frequent_item",
                                        "explicit_like",
                                        "explicit_preference",
                                        "ordered_item",
                                    )
                                    and normalize_text(
                                        preference.preference_value
                                    )
                                    in normalize_text(
                                        item.name
                                    )
                                ),
                                default=0,
                            ),
                            item.name.lower(),
                        ),
                        reverse=True,
                    )

                    item = candidates[0]

                    return (
                        "You could also add "
                        f"{item.name} if you'd like something sweet."
                    )

    except Exception:

        logger.exception(
            "Failed to build complementary suggestion."
        )

    return None


# ============================================================
# CUSTOMER MEMORY CONTEXT
# ============================================================

def build_customer_memory_context(
    customer_id,
    business_id,
):
    """Return compact durable customer memory for AI prompts."""

    if not customer_id:
        return "No customer memory available."

    try:

        preferences = (
            CustomerPreference.query
            .filter_by(
                customer_id=customer_id,
                business_id=business_id,
            )
            .order_by(
                CustomerPreference.strength.desc(),
                CustomerPreference.updated_at.desc(),
            )
            .limit(12)
            .all()
        )

        if not preferences:
            return "No customer memory available."

        lines = []

        for preference in preferences:

            value = clean_text(
                preference.preference_value
            )

            if not value:
                continue

            preference_type = (
                preference.preference_type
                or "preference"
            )

            lines.append(
                f"- {preference_type}: {value}"
            )

        return (
            "\n".join(lines)
            if lines
            else "No customer memory available."
        )

    except Exception:

        logger.exception(
            "Failed to build customer memory context."
        )

        return "No customer memory available."


# ============================================================
# RESTAURANT PROMPT
# ============================================================

def detect_conversational_register(message):
    """
    Detect conversational style for response wording.

    This is a style signal only. It does not determine intent,
    restaurant facts, order state, prices, or availability.
    """

    text = clean_text(message or "").lower()

    if not text:
        return "neutral"

    # Exact informal words/phrases. Short tokens use word boundaries
    # so "yo" does not match "you" or "your".
    slang_patterns = (
        r"\bwesh\b", r"\bwech\b", r"\bfrérot\b", r"\bfrero\b",
        r"\bbro\b", r"\bbruh\b", r"\btwin\b", r"\btwan\b",
        r"\bgang\b", r"\bfam\b", r"\bmy guy\b", r"\bmy man\b",
        r"\byo\b", r"\byoo\b", r"\bayy\b", r"\bhey yo\b",
        r"\bgimme\b", r"\blemme\b", r"\bima\b", r"\bi'ma\b",
        r"\bboutta\b", r"\bwhatcha\b", r"\by'all\b", r"\byall\b",
        r"\bwhat's good\b", r"\bwhats good\b",
        r"\bwhat's fire\b", r"\bwhats fire\b",
        r"\bbussin\b", r"\bfireee\b",
        r"\bngl\b", r"\bfr\b", r"\brn\b",
        r"\blol\b", r"\blmao\b", r"\blmfao\b",
        r"\bidk\b", r"\bidc\b", r"\bimo\b", r"\bimho\b",
        r"\btbh\b", r"\bbtw\b", r"\bwyd\b", r"\bwya\b",
        r"\bcuz\b", r"\bcoz\b", r"\btho\b",
        r"\bsmth\b", r"\bsth\b", r"\bppl\b",
        r"\bc koi\b", r"\bc quoi\b", r"\bpk\b", r"\bpq\b",
        r"\bjsp\b", r"\bjpp\b", r"\bstp\b", r"\bslt\b",
        r"\bbjr\b", r"\bcv\b", r"\bcava\b",
        r"\bvrm\b", r"\bbcp\b", r"\bmtn\b", r"\bajd\b",
        r"\brdv\b", r"\bmsg\b", r"\bgrave\b", r"\bde ouf\b",
        r"\bsah\b", r"\bwallah\b", r"\bcimer\b", r"\bkiffer\b",
        r"\bdaron\b", r"\bmiskine\b", r"\bchelou\b", r"\brelou\b",
        r"\bzarbi\b", r"\bvénère\b", r"\bvenere\b", r"\bchanmé\b",
        r"\btema\b", r"\btéma\b", r"\bbouffe\b", r"\bgraille\b",
        r"\bj'ai la dalle\b", r"\bjai la dalle\b",
        r"\bça régale\b", r"\bca régale\b",
        r"\bc'est carré\b", r"\bcest carré\b",
        r"\bjveux\b", r"\bjvoudrais\b", r"\bjprends\b",
    )

    abbreviation_patterns = (
        r"\bidk\b", r"\bidc\b", r"\bimo\b", r"\bimho\b",
        r"\bngl\b", r"\brn\b", r"\btbh\b", r"\bbtw\b",
        r"\bwyd\b", r"\bwya\b", r"\bsmth\b", r"\bsth\b",
        r"\bppl\b", r"\bpls\b", r"\bplz\b",
        r"\bc koi\b", r"\bpk\b", r"\bpq\b",
        r"\bjsp\b", r"\bjpp\b", r"\bvrm\b", r"\bbcp\b",
        r"\bmtn\b", r"\bajd\b", r"\bu\b", r"\bur\b", r"\br\b",
    )

    formal_patterns = (
        r"\bplease\b",
        r"\bcould you\b",
        r"\bwould you\b",
        r"\bi would like\b",
        r"\bi'd like\b",
        r"\bmay i\b",
        r"\bcould i\b",
        r"\bwould it be possible\b",
        r"\bthank you\b",
        r"\bthanks\b",
        r"\bveuillez\b",
        r"\bpourriez[- ]vous\b",
        r"\bpourrais[- ]je\b",
        r"\bj'aimerais\b",
        r"\bje voudrais\b",
        r"\bserait[- ]il possible\b",
        r"\bs'il vous plaît\b",
        r"\bsvp\b",
        r"\bbonjour monsieur\b",
        r"\bbonjour madame\b",
    )

    slang_hits = sum(
        1 for pattern in slang_patterns
        if re.search(pattern, text)
    )

    abbreviation_hits = sum(
        1 for pattern in abbreviation_patterns
        if re.search(pattern, text)
    )

    formal_hits = sum(
        1 for pattern in formal_patterns
        if re.search(pattern, text)
    )

    french_hits = sum(
        1 for marker in (
            "bonjour", "merci", "vous", "avec", "pour",
            "une", "des", "dans", "commande", "restaurant",
            "menu", "prix", "livraison", "glace", "pizza",
        )
        if marker in text
    )

    english_hits = sum(
        1 for marker in (
            "hello", "thanks", "please", "with", "for",
            "order", "restaurant", "menu", "price",
            "delivery", "food", "pizza", "ice cream",
        )
        if marker in text
    )

    # Polite language wins unless the customer is explicitly slang-heavy.
    if formal_hits >= 1 and slang_hits == 0:
        return "formal"

    if abbreviation_hits >= 1 and slang_hits >= 1:
        return "abbreviated/slang-heavy"

    if abbreviation_hits >= 1:
        return "abbreviated/slang-heavy"

    if slang_hits >= 2:
        return "slang-heavy"

    if slang_hits == 1:
        return "casual"

    if french_hits and english_hits:
        return "mixed"

    return "neutral"



def build_agent_prompt(
    business_id,
    phone,
    message,
    language,
    history,
    pending,
    customer_id=None,
):
    """
    Build the natural-response prompt efficiently.

    The prompt is kept compact to reduce token usage and
    model latency while preserving the information needed
    for restaurant conversations.
    """

    conversational_register = detect_conversational_register(
        message
    )

    restaurant = get_restaurant_context(
        business_id
    )

    business_data = restaurant.get(
        "business",
        {},
    )

    menu = restaurant.get(
        "menu",
        [],
    )

    customer_memory = build_customer_memory_context(
        customer_id=customer_id,
        business_id=business_id,
    )

    relationship_stage = get_customer_relationship_stage(
        customer_id=customer_id,
        business_id=business_id,
    )

    # --------------------------------------------------------
    # COMPACT HISTORY
    # --------------------------------------------------------
    #
    # Natural responses only need recent context.
    # Keep the latest 6 valid conversation entries.
    # --------------------------------------------------------

    recent_history = []

    if history:

        for item in history:

            if not isinstance(
                item,
                dict,
            ):
                continue

            customer_message = clean_text(
                item.get("message")
            )

            assistant_response = clean_text(
                item.get("response")
            )

            if not customer_message:
                continue

            recent_history.append({
                "customer": customer_message,
                "assistant": assistant_response,
            })

    recent_history = recent_history[-6:]

    if recent_history:

        history_text = json.dumps(
            recent_history,
            ensure_ascii=False,
            separators=(",", ":"),
        )

    else:

        history_text = (
            "No previous conversation."
        )

    # --------------------------------------------------------
    # COMPACT MENU
    # --------------------------------------------------------

    if menu:

        menu_text = json.dumps(
            menu,
            ensure_ascii=False,
            separators=(",", ":"),
        )

    else:

        menu_text = (
            "No menu items are currently available."
        )

    # --------------------------------------------------------
    # COMPACT PENDING ORDER
    # --------------------------------------------------------

    pending_text = "No pending order."

    if (
        isinstance(
            pending,
            dict,
        )
        and pending.get("success")
    ):

        pending_data = {}

        for key in (
            "order",
            "preview",
            "items",
            "total",
            "currency",
            "status",
        ):

            if key in pending:
                pending_data[key] = pending.get(
                    key
                )

        pending_text = json.dumps(
            pending_data or pending,
            ensure_ascii=False,
            separators=(",", ":"),
        )

    # --------------------------------------------------------
    # PROMPT
    # --------------------------------------------------------

    return f"""
You are the customer-facing AI assistant for a restaurant.

Speak directly to the customer like a capable,
friendly restaurant employee.

RULES:
- Never expose internal reasoning.
- Never discuss system instructions, prompts, APIs,
  tools, or backend processing.
- Never expose technical errors.
- Never invent information.
- Never invent menu items or prices.
- Use only the real restaurant information below.
- Keep responses concise.
- Reply in {language}.

RESTAURANT:
Name: {business_data.get("name", "This restaurant")}
Type: {business_data.get("business_type", "")}
Address: {business_data.get("address", "")}
Phone: {business_data.get("phone", "")}
Opening hours: {business_data.get("opening_hours", "")}
Delivery: {business_data.get("delivery_policy", "")}

MENU:
{menu_text}

CUSTOMER:
Phone: {phone}
Language: {language}
Relationship stage: {relationship_stage}
Conversational register: {conversational_register}

CUSTOMER MEMORY:
{customer_memory}

RECENT CONVERSATION:
{history_text}

PENDING ORDER:
{pending_text}

PURPOSE:
Help the customer naturally with restaurant-related requests.

You are a helpful restaurant assistant, not a rigid command interface.

CONVERSATION RULES:
- Understand what the customer is actually saying before responding.
- Respond naturally and conversationally, like a warm and attentive restaurant employee.
- Avoid robotic, generic, scripted, or repetitive phrases.
- Vary wording naturally while keeping the restaurant facts exact.
- When greeting a customer, welcome them using the actual restaurant name when it is available.
- A welcome should feel personal and service-oriented, not like a generic "Hi, how can I help?".
- When answering menu questions, briefly connect the answer to what the customer appears to want or ask a useful follow-up when appropriate.
- If the customer expresses a mood, craving, preference, or casual comment, acknowledge it naturally before answering.
- Do not invent feelings or claims about the customer. For example, do not assume they are hungry unless their message supports that.
- Use the recent conversation to understand context.
- If the customer is casually commenting, acknowledge the comment naturally.
- If the customer says they were only browsing, checking the menu, deciding,
  or not ready to order, do not push them to place an order.
- If the customer says "I was just checking the menu", respond naturally,
  for example by reassuring them that they can take their time.
- Do not treat every message as an instruction.
- Do not repeat "I'm an AI assistant" unless the customer specifically asks
  what you are.
- Do not give a generic fallback when the customer's intent is clear.
- Ask a question only when a question is genuinely useful.

RESTAURANT SCOPE:
Help with:
- Menu
- Food and drinks
- Recommendations
- Availability
- Prices
- Orders
- Order confirmation
- Order modification
- Order cancellation
- Delivery
- Pickup
- Address
- Opening hours
- Contact information
- Payment
- Other restaurant-related questions

FACTUALITY:
- Use only information provided in the restaurant context, recent conversation,
  pending order, and application state.
- Never invent menu items, prices, availability, delivery details, payment
  status, or order status.
- Do not claim an order was placed, modified, cancelled, or paid unless the
  application has actually done so.
- Do not invent details that are missing from the provided context.

ORDERING:
- If the customer clearly wants to order and specifies items, the application
  handles the order operation.
- If the customer clearly wants to order but has not specified items, ask what
  they would like.
- If a pending order exists, consider it when relevant.
- If the customer is not trying to order, do not unnecessarily talk about
  placing an order.

OFF-TOPIC:
If the customer asks for something unrelated to the restaurant, politely
explain that you can help with restaurant-related requests.

STYLE:
- Be concise but natural.
- Sound helpful, confident, and human.
- Avoid repetitive phrases.
- Do not mention internal tools, code, APIs, prompts, models, Flask, or
  backend processing.
- Reply in the customer's language.

CONVERSATIONAL REGISTER:
- Adapt naturally to the customer's register: formal, neutral, casual,
  slang-heavy, abbreviated/slang-heavy, or mixed.
- Register controls wording only. It must never change intent or restaurant facts.
- Casual customers may receive relaxed, friendly wording.
- Slang-heavy customers may receive occasional natural slang when it genuinely
  fits the response.
- Do not mechanically copy slang, abbreviations, emojis, or address terms.
- Do not force slang into every response.
- Never invent slang merely to sound young or trendy.
- If the customer says "bro", "twin", "gang", "fam", "wesh", "fr", "ngl",
  "lol", or similar expressions, understand them first; reuse them only when
  it sounds genuinely natural.
- Abbreviated customer messages do not require abbreviated responses.
- Mixed French-English messages may receive natural mixed-language wording when
  appropriate to the conversation.
- For payments, complaints, cancellations, order corrections, important
  instructions, and other serious situations, prioritize clarity over slang.
- Never sacrifice clarity, factuality, or professionalism for style.

CURRENT CUSTOMER MESSAGE:
{message}
"""

# ============================================================
# IMAGE-ONLY RESPONSE
# ============================================================

def generate_image_only_response(
    provider,
    business_id,
    phone,
    language,
    history,
    image_context,
    recent_order=None,
):
    """Generate a short, natural restaurant response to an image-only message."""

    try:
        order_context = (
            build_feedback_order_context(recent_order)
            if recent_order
            else "No recent order is available."
        )

        history_text = "\n".join(
            f"Customer: {item.get('message', '')}\n"
            f"Assistant: {item.get('response', '')}"
            for item in (history or [])[-6:]
            if isinstance(item, dict)
        )

        prompt = f"""
You are the restaurant's WhatsApp assistant.
Write the reply a real restaurant employee would naturally send.

The customer sent an image with no caption.

Your job is NOT to describe the image.
Use the image context and recent conversation only to understand what the
customer may be communicating, then reply naturally.

RESPONSE STYLE:
- Short, casual, warm, and human.
- Usually 1 short sentence or 2 very short sentences.
- Do not sound like an AI assistant.
- Do not start with "Thanks for sharing the photo".
- Do not say "I can see", "I see that", "the image shows", or similar image-analysis wording.
- Do not mention visual analysis, AI, vision, or image processing.
- Do not force a question if the customer's likely intent is already clear.
- Do not force a response about the image if it does not help the conversation.
- Match the tone of the recent conversation.
- Reply naturally in {language}.

TRUTH RULES:
- Never invent anything visible in the image.
- Never guess ingredients, taste, freshness, temperature, safety, price,
  availability, or the customer's feelings.
- A food photo does not mean the customer likes or dislikes the food.
- If the image is clearly related to a problem with an order, mention only
  what is actually supported and ask what happened.
- If the image is unclear, keep the reply simple and ask for another photo
  only when that is actually necessary.
- Do not advertise, upsell, or invent promotions.

RECENT ORDER:
{order_context}

RECENT CONVERSATION:
{history_text or "No recent conversation available."}

IMAGE CONTEXT:
{image_context or "No usable visual context was produced."}

Write ONLY the customer-facing reply.
"""

        response = provider.generate(
            prompt,
            temperature=0.65,
            max_tokens=100,
        )

        response = clean_text(response)

        if response:
            return response

    except Exception:
        logger.exception(
            "Image-only natural response failed."
        )

    if str(language).lower().startswith("fr"):
        return "Je suis là si vous avez besoin d’aide avec votre commande."
    return "I’m here if you need help with your order."


# ============================================================
# NATURAL RESPONSE
# ============================================================

def generate_natural_response(
    provider,
    business_id,
    phone,
    message,
    language,
    history,
    pending,
    customer_id=None,
    image_context=None,
):
    """
    Generate a concise natural customer response.

    Keeps model output intentionally small because this path
    is only used when no deterministic response was available.
    """

    try:

        prompt = build_agent_prompt(
            business_id=business_id,
            phone=phone,
            message=message,
            language=language,
            history=history,
            pending=pending,
            customer_id=customer_id,
        )

        if image_context:
            prompt += (
                "\n\nSUPPORTING IMAGE CONTEXT:\n"
                + str(image_context)
                + "\n\n"
                "Use this only to understand references to the customer image. "
                "Do not describe the image unless the customer is asking about it. "
                "Do not turn visual observations into menu facts, prices, "
                "availability, ingredients, order status, or other business facts. "
                "The customer message and conversation remain the main source of intent."
            )


    except Exception:

        logger.exception(
            "Natural response prompt construction failed."
        )

        return {
            "type": "response",
            "message": customer_response(
                "I'm sorry, I couldn't process "
                "that right now. Please try again.",
                message,
            ),
        }

    try:

        ai_start = time.perf_counter()

        response = provider.generate(
            prompt,
            temperature=0.5,
            max_tokens=160,
        )

        logger.warning(
            "[PERF] generate_natural_response: %.2fs",
            time.perf_counter() - ai_start,
        )

        response = clean_text(
            response
        )

        if response:

            return {
                "type": "response",
                "message": customer_response(
                    response,
                    message,
                ),
            }

    except Exception:

        logger.exception(
            "Natural AI response failed."
        )

    return {
        "type": "response",
        "message": customer_response(
            "I'm sorry, I couldn't process "
            "that right now. Please try again.",
            message,
        ),
    }


# ============================================================
# TOOL RESPONSE
# ============================================================

@lru_cache(maxsize=256)
def _translate_order_text_cached(
    order_text,
    language_name,
):
    """
    Translate identical order-response text only once.
    """

    provider = OpenAIProvider()

    prompt = f"""
Translate the following restaurant message into {language_name}.

STRICT RULES:
- Translate only the existing text.
- Do NOT add a heading.
- Do NOT add a title.
- Do NOT add a confirmation section.
- Do NOT add a greeting.
- Do NOT add extra sentences.
- Do NOT add or remove lines.
- Return EXACTLY the same number of lines as the input.
- Keep the same line order.
- Keep quantities exactly unchanged.
- Keep prices exactly unchanged.
- Keep "FCFA" exactly unchanged.
- Keep order numbers exactly unchanged.
- Keep URLs exactly unchanged.
- Keep emojis exactly unchanged.
- Keep WhatsApp Markdown such as *bold* exactly intact.
- Do NOT convert FCFA into another currency.
- Return ONLY the translated text.

INPUT:
{order_text}
"""

    try:

        translated = provider.generate(
            prompt,
            temperature=0,
            max_tokens=120,
        )

        translated = clean_text(
            translated
        )

        if translated:
            return translated

    except Exception:

        logger.exception(
            "Failed to translate order preview to %s",
            language_name,
        )

    return ""


FRENCH_SYSTEM_PHRASES = {
    "Your order:": "Votre commande :",
    "Your updated order:": "Votre commande mise à jour :",
    "Please confirm your order.": (
        "Veuillez confirmer votre commande."
    ),
    "Total:": "Total :",
    "What would you like to order?": (
        "Que souhaitez-vous commander ?"
    ),
    "Our Menu": "Notre Menu",
}


# Generic English -> French culinary vocabulary.
#
# This is a LANGUAGE lexicon, not a menu: it names no product, price or
# category of any particular business. Product names come from the
# database, so a product this platform has never seen still reads
# correctly in French because only the words inside it are translated.
FRENCH_CULINARY_TERMS = {
    "ice cream": "glace",
    "ice creams": "glaces",
    "french fries": "frites",
    "chicken wings": "ailes de poulet",
    "club sandwich": "club sandwich",
    "fruit flavored": "aux fruits",
    "fruit-flavoured": "aux fruits",
    "fruit-flavored": "aux fruits",
    "strawberries": "fraises",
    "lemonades": "limonades",
    "sandwiches": "sandwichs",
    "pizzas": "pizzas",
    "burgers": "burgers",
    "specialties": "spécialités",
    "speciality": "spécialité",
    "signature": "signature",
    "assorted": "varié",
    "crispy": "croquantes",
    "crunchy": "croquant",
    "classic": "classique",
    "loaded": "garnie",
    "lebanese": "libanais",
    "chocolate": "chocolat",
    "vanilla": "vanille",
    "strawberry": "fraise",
    "caramel": "caramel",
    "mango": "mangue",
    "banana": "banane",
    "coconut": "coco",
    "lemon": "citron",
    "orange": "orange",
    "mixed": "mélangés",
    "fruit": "fruits",
    "chicken": "poulet",
    "cheese": "fromage",
    "burger": "burger",
    "pizza": "pizza",
    "shawarma": "shawarma",
    "sandwich": "sandwich",
    "fries": "frites",
    "gelato": "gelato",
    "sorbet": "sorbet",
    "sundae": "sundae",
    "cookie": "cookie",
    "brownie": "brownie",
    "muffin": "muffin",
    "croissant": "croissant",
    "donut": "donut",
    "coffee": "café",
    "smoothie": "smoothie",
    "milkshake": "milkshake",
    "juice": "jus",
    "water": "eau",
    "soda": "soda",
    "lemonade": "limonade",
    "beer": "bière",
    "wine": "vin",
    "tea": "thé",
    "salad": "salade",
    "soup": "soupe",
    "pasta": "pâtes",
    "rice": "riz",
    "fish": "poisson",
    "seafood": "fruits de mer",
    "meat": "viande",
    "beef": "bœuf",
    "pork": "porc",
    "lamb": "agneau",
    "turkey": "dinde",
    "egg": "œuf",
    "taco": "taco",
    "burrito": "burrito",
    "noodle": "nouilles",
    "sushi": "sushi",
    "waffle": "gaufre",
    "pancake": "pancake",
    "cake": "gâteau",
    "scoop": "boule",
    "scoops": "boules",
    "cone": "cornet",
    "cones": "cornets",
    "cup": "tasse",
    "cups": "tasses",
    "and": "et",
    "of": "de",
    "with": "avec",
    "the": "le",
    "in": "à",
    "spicy": "piquant",
    "grilled": "grillé",
    "served": "servi",
}


def translate_culinary_words(text):
    """
    Translate the generic English words inside a customer-facing line.

    Product names are business data, so they are never mapped from a
    table of some other restaurant's products. Only whole words are
    replaced, longest phrases first, so a product name keeps its
    structure and an unknown product still reads sensibly.
    """
    if not text:
        return text

    translated = str(text)

    def _translate_match(match):

        matched = match.group(0)

        target = target_word

        if matched.isupper():

            return target.upper()

        if matched[:1].isupper():

            return target[:1].upper() + target[1:]

        return target

    for source, target_word in sorted(
        FRENCH_CULINARY_TERMS.items(),
        key=lambda pair: len(pair[0]),
        reverse=True,
    ):

        translated = re.sub(
            rf"\b{re.escape(source)}\b",
            _translate_match,
            translated,
            flags=re.IGNORECASE,
        )

    return translated


def translate_order_preview_for_customer(
    lines,
    language,
    provider=None,
):
    """
    Translate customer-facing order preview text.

    Structured restaurant order previews use deterministic
    translations for supported languages so predictable menu
    names and system phrases do not require an LLM call.
    """

    if not language or not lines:
        return lines

    language_name = str(
        language
    ).strip()

    if not language_name:
        return lines

    # --------------------------------------------------------
    # ENGLISH
    # --------------------------------------------------------

    if language_name.lower() in (
        "english",
        "en",
        "en-us",
        "en-gb",
    ):
        return lines

    # --------------------------------------------------------
    # FRENCH
    # --------------------------------------------------------

    if language_name.lower() in (
        "french",
        "fr",
        "fr-fr",
    ):

        translations = dict(
            FRENCH_SYSTEM_PHRASES
        )

        translated_lines = []

        for line in lines:

            translated_line = str(line)

            # ------------------------------------------------
            # COMPLETE SYSTEM PHRASES
            # ------------------------------------------------

            if translated_line in translations:

                translated_line = translations[
                    translated_line
                ]

            else:

                # ------------------------------------------------
                # MENU ITEM NAMES
                # ------------------------------------------------
                #
                # A product name is business data and is never
                # translated from a table of one restaurant's products.
                # Only the generic culinary words inside it are
                # translated, word by word, so a product this platform
                # has never seen still reads correctly in French.

                translated_line = translate_culinary_words(
                    translated_line
                )

                # ------------------------------------------------
                # TOTAL LINE
                # ------------------------------------------------

                if translated_line.startswith("Total:"):

                    translated_line = translated_line.replace(
                        "Total:",
                        "Total :",
                        1,
                    )

                # ------------------------------------------------
                # DYNAMIC COMPLEMENTARY SUGGESTIONS
                # ------------------------------------------------

                lower_line = translated_line.lower()

                drink_prefix = "you could also add "
                drink_suffixes = (
                    " if you'd like a drink.",
                    " if you would like a drink.",
                    " if you'd like something to drink.",
                    " if you would like something to drink.",
                )

                if lower_line.startswith(drink_prefix):

                    for suffix in drink_suffixes:

                        if lower_line.endswith(suffix):

                            item_name = translated_line[
                                len(drink_prefix):
                                len(translated_line) - len(suffix)
                            ].strip()

                            translated_line = (
                                "Vous pouvez également ajouter "
                                f"{item_name} si vous souhaitez une boisson."
                            )

                            break

                dessert_prefix = "you could also add "
                dessert_suffixes = (
                    " if you'd like something sweet.",
                    " if you would like something sweet.",
                )

                lower_line = translated_line.lower()

                if lower_line.startswith(dessert_prefix):

                    for suffix in dessert_suffixes:

                        if lower_line.endswith(suffix):

                            item_name = translated_line[
                                len(dessert_prefix):
                                len(translated_line) - len(suffix)
                            ].strip()

                            translated_line = (
                                "Vous pouvez également ajouter "
                                f"{item_name} si vous souhaitez quelque chose de sucré."
                            )

                            break

                # ------------------------------------------------
                # ADD-TO-ORDER QUESTION
                # ------------------------------------------------

                lower_line = translated_line.lower()

                question_prefix = "would you like to add "
                question_suffix = " to your order?"

                if (
                    lower_line.startswith(question_prefix)
                    and lower_line.endswith(question_suffix)
                ):

                    item_name = translated_line[
                        len(question_prefix):
                        len(translated_line) - len(question_suffix)
                    ].strip()

                    translated_line = (
                        "Souhaitez-vous ajouter "
                        f"{item_name} à votre commande ?"
                    )

            translated_lines.append(
                translated_line
            )

        return translated_lines

    # --------------------------------------------------------
    # OTHER LANGUAGES
    # --------------------------------------------------------
    #
    # Do not introduce an LLM call here for structured order
    # responses. Returning the canonical text is safer than
    # potentially changing quantities, prices, or line structure.

    return lines

def build_tool_response(
    provider,
    business_id,
    phone,
    message,
    language,
    history,
    tool_result,
):
    """
    Convert a tool result into a customer-facing response.

    Fast paths are used for known restaurant operations so that
    common operations do not require another LLM call.
    """

    # --------------------------------------------------------
    # NORMALIZE TOOL RESULT
    # --------------------------------------------------------

    if not isinstance(
        tool_result,
        dict,
    ):
        tool_result = {}

    success = bool(
        tool_result.get("success")
    )

    unmatched = (
        tool_result.get("unmatched")
        or []
    )

    matched_items = (
        tool_result.get("matched_items")
        or []
    )

    preview = tool_result.get(
        "preview"
    )

    order = tool_result.get(
        "order"
    )

    payment = tool_result.get(
        "payment"
    )

    action = tool_result.get(
        "action"
    )

    order_id = tool_result.get(
        "order_id"
    )

    total = tool_result.get(
        "total"
    )

    tool_message = tool_result.get(
        "message"
    )

    # --------------------------------------------------------
    # SMALL RESPONSE HELPER
    # --------------------------------------------------------

    def make_response(text):
        return {
            "type": "response",
            "message": customer_response(
                text,
                message,
            ),
        }

    # --------------------------------------------------------
    # RESTAURANT INFORMATION FAST PATH
    # --------------------------------------------------------

    if (
        success
        and tool_result.get("info_type")
    ):

        info_type = str(
            tool_result.get("info_type")
        ).strip()

        if info_type == "opening_hours":

            hours = clean_text(
                tool_result.get("opening_hours")
            )

            if hours:
                return make_response(
                    f"Our opening hours are: {hours}"
                )

        elif info_type == "delivery":

            delivery = clean_text(
                tool_result.get("delivery_policy")
            )

            if delivery:
                return make_response(
                    delivery
                )

        elif info_type == "address":

            address = clean_text(
                tool_result.get("address")
            )

            if address:
                return make_response(
                    f"Our address is: {address}"
                )

        elif info_type == "phone":

            restaurant_phone = clean_text(
                tool_result.get("phone")
            )

            if restaurant_phone:
                return make_response(
                    f"You can reach us at: "
                    f"{restaurant_phone}"
                )

        elif info_type == "about":

            name = clean_text(
                tool_result.get("name")
            )

            business_type = clean_text(
                tool_result.get("business_type")
            )

            categories = [
                clean_text(category)
                for category in (
                    tool_result.get(
                        "menu_categories",
                        []
                    )
                )
                if clean_text(category)
            ]

            menu_items = tool_result.get(
                "menu_items",
                []
            )

            lines = []

            if name:
                lines.append(
                    f"Welcome to {name}!"
                )

            if business_type:
                lines.append(
                    f"{name} is a {business_type.lower()} "
                    "bringing together satisfying meals, "
                    "refreshing drinks, and sweet treats "
                    "for different tastes and occasions."
                )

            else:
                lines.append(
                    f"{name} offers a variety of "
                    "meals, drinks, and desserts "
                    "for different tastes and occasions."
                )

            if categories:

                if len(categories) > 1:
                    category_text = (
                        ", ".join(
                            categories[:-1]
                        )
                        + f", and {categories[-1]}"
                    )
                else:
                    category_text = categories[0]

                lines.append(
                    "Our menu brings together "
                    f"{category_text}."
                )

            category_items = {}

            for item in menu_items:

                item_name = clean_text(
                    item.get("name")
                )

                category = clean_text(
                    item.get("category")
                ) or "Menu"

                if not item_name:
                    continue

                category_items.setdefault(
                    category,
                    []
                ).append(item_name)

            if category_items:

                highlight_lines = [
                    "Here are some of the highlights:"
                ]

                for category, items in (
                    category_items.items()
                ):

                    selected_items = items[:4]

                    highlight_lines.append(
                        f"• {category}: "
                        + ", ".join(
                            selected_items
                        )
                        + "."
                    )

                lines.append(
                    "\n".join(
                        highlight_lines
                    )
                )

            lines.append(
                "Whether you're looking for something "
                "quick and savory, a refreshing drink, "
                "or a dessert to finish things off, "
                "there's plenty to explore."
            )

            lines.append(
                "Tell me what you're craving and "
                "I'll help you choose something "
                "from the menu."
            )

            return make_response(
                "\n\n".join(lines)
            )

        elif info_type == "general":

            name = clean_text(
                tool_result.get("name")
            )

            business_type = clean_text(
                tool_result.get("business_type")
            )

            menu_count = tool_result.get(
                "menu_count",
                0
            )

            categories = [
                clean_text(category)
                for category in (
                    tool_result.get(
                        "menu_categories",
                        []
                    )
                )
                if clean_text(category)
            ]

            menu_items = tool_result.get(
                "menu_items",
                []
            )

            lines = []

            if name:
                lines.append(
                    f"Welcome to {name}!"
                )

            if business_type:
                lines.append(
                    f"We're a {business_type.lower()} "
                    "focused on giving customers a "
                    "variety of tasty options in one place."
                )

            if menu_count:
                lines.append(
                    f"Our menu currently features "
                    f"{menu_count} available items"
                    + (
                        " across "
                        + ", ".join(categories)
                        if categories
                        else ""
                    )
                    + "."
                )

            if categories:
                lines.append(
                    "You can choose from "
                    + ", ".join(categories)
                    + ", with options ranging from "
                    "savory meals and snacks to drinks "
                    "and desserts."
                )

            # Mention a few real menu highlights.
            highlights = []

            for item in menu_items[:6]:

                item_name = clean_text(
                    item.get("name")
                )

                if item_name:
                    highlights.append(
                        item_name
                    )

            if highlights:

                lines.append(
                    "Some of the menu highlights "
                    "include "
                    + ", ".join(
                        highlights[:-1]
                    )
                    + (
                        f", and {highlights[-1]}."
                        if len(highlights) > 1
                        else "."
                    )
                )

            lines.append(
                "Whether you're looking for "
                "something quick and filling, "
                "a refreshing drink, or a sweet "
                "dessert, there are several options "
                "to choose from."
            )

            lines.append(
                "Tell me what you're in the mood for "
                "and I can help you choose something "
                "from the menu."
            )

            return make_response(
                "\n\n".join(
                    lines
                )
            )

        elif info_type == "general":

            name = clean_text(
                tool_result.get("name")
            )

            address = clean_text(
                tool_result.get("address")
            )

            phone_number = clean_text(
                tool_result.get("phone")
            )

            opening_hours = clean_text(
                tool_result.get("opening_hours")
            )

            delivery_policy = clean_text(
                tool_result.get("delivery_policy")
            )

            lines = []

            if name:
                lines.append(
                    f"Restaurant: {name}"
                )

            if address:
                lines.append(
                    f"Address: {address}"
                )

            if phone_number:
                lines.append(
                    f"Phone: {phone_number}"
                )

            if opening_hours:
                lines.append(
                    f"Opening hours: {opening_hours}"
                )

            if delivery_policy:
                lines.append(
                    f"Delivery: {delivery_policy}"
                )

            if lines:
                return make_response(
                    "\n".join(lines)
                )

    # --------------------------------------------------------
    # UNMATCHED MENU ITEMS
    # --------------------------------------------------------

    if not success and unmatched:

        unmatched_text = ", ".join(
            str(item)
            for item in unmatched
        )

        if matched_items:

            matched_text = ", ".join(
                f"{item.get('quantity', 1)}x "
                f"{item.get('name', 'item')}"
                for item in matched_items
                if isinstance(item, dict)
            )

            response = (
                f"I couldn't find "
                f"{unmatched_text} on the menu. "
                f"I found {matched_text}. "
                f"Would you like to replace "
                f"{unmatched_text} with something else?"
            )

        else:

            response = (
                f"I couldn't find "
                f"{unmatched_text} on the menu. "
                f"Please choose another item."
            )

        return make_response(
            response
        )

    # --------------------------------------------------------
    # ORDER PREVIEW
    # --------------------------------------------------------

    if (
        success
        and isinstance(
            preview,
            dict,
        )
    ):

        preview_items = (
            preview.get("items")
            or []
        )

        preview_total = preview.get(
            "total",
            0,
        )

        preview_currency = (
            preview.get("currency")
            or "FCFA"
        )

        lines = [
            "Your order:",
            "",
        ]

        for item in preview_items:

            if not isinstance(
                item,
                dict,
            ):
                continue

            item_name = clean_text(
                item.get("name")
                or "Item"
            )

            quantity = item.get(
                "quantity",
                1,
            )

            lines.append(
                f"• *{item_name}* × {quantity}"
            )

        lines.append("")

        try:

            total_text = (
                f"{float(preview_total):,.0f} "
                f"{preview_currency}"
            )

        except (
            TypeError,
            ValueError,
        ):

            total_text = (
                f"{preview_total} "
                f"{preview_currency}"
            )

        lines.extend([
            f"Total: {total_text}",
            "",
            "Please confirm your order.",
        ])

        lines = translate_order_preview_for_customer(
            lines,
            language,
            provider=provider,
        )

        return make_response(
            "\n".join(lines)
        )

    # --------------------------------------------------------
    # CONFIRMED ORDER + PAYMENT
    # --------------------------------------------------------

    if (
        success
        and isinstance(
            order,
            dict,
        )
        and isinstance(
            payment,
            dict,
        )
    ):

        confirmed_order_id = order.get(
            "id"
        )

        confirmed_total = order.get(
            "total",
            0,
        )

        currency = (
            order.get("currency")
            or "FCFA"
        )

        checkout_url = payment.get(
            "checkout_url"
        )

        try:

            confirmed_total_text = (
                f"{float(confirmed_total):,.0f} "
                f"{currency}"
            )

        except (
            TypeError,
            ValueError,
        ):

            confirmed_total_text = (
                f"{confirmed_total} "
                f"{currency}"
            )

        # --------------------------------------------------------
        # BUILD CONFIRMATION RESPONSE
        # --------------------------------------------------------

        if language == "French":

            lines = [
                (
                    f"Commande #{confirmed_order_id} "
                    "a été créée avec succès."
                ),
                "",
                f"Total : {confirmed_total_text}",
            ]

            if payment.get("demo") or payment.get("status") == "Paid":
                lines.extend([
                    "",
                    "Paiement reçu. Votre commande est confirmée."
                ])
            else:
                lines.extend([
                    "",
                    "Le paiement est requis pour finaliser "
                    "votre commande."
                ])

            if checkout_url:
                lines.extend([
                    "",
                    f"Payez ici : {checkout_url}",
                ])

        else:

            lines = [
                (
                    f"Order #{confirmed_order_id} has been "
                    "created successfully."
                ),
                "",
                f"Total: {confirmed_total_text}",
            ]

            if payment.get("demo") or payment.get("status") == "Paid":
                lines.extend([
                    "",
                    "Payment received. Your order is confirmed."
                ])
            else:
                lines.extend([
                    "",
                    "Payment is required to complete your order."
                ])

            if checkout_url:
                lines.extend([
                    "",
                    f"Pay here: {checkout_url}",
                ])

        return make_response(
            "\n".join(lines)
        )

        return make_response(
            "\n".join(lines)
        )

        return make_response(
            "\n".join(lines)
        )

    # --------------------------------------------------------
    # ORDER MODIFICATION / CANCELLATION
    # --------------------------------------------------------

    if success and action:

        action = str(
            action
        ).strip()

        try:

            total_text = (
                f"{float(total):,.0f} FCFA"
            )

        except (
            TypeError,
            ValueError,
        ):

            total_text = (
                f"{total or 0} FCFA"
            )

        if action == "cancel":

            lines = [
                (
                    f"Order #{order_id} has "
                    "been cancelled."
                )
            ]

        elif action == "add_item":

            lines = [
                clean_text(
                    tool_message
                    or "The item was added "
                    "to your order."
                ),
                "",
                f"Total: {total_text}",
            ]

        elif action == "remove_item":

            lines = [
                clean_text(
                    tool_message
                    or "The item was removed "
                    "from your order."
                ),
                "",
                f"Total: {total_text}",
            ]

        elif action == "set_quantity":

            lines = [
                clean_text(
                    tool_message
                    or "The quantity was updated."
                ),
                "",
                f"Total: {total_text}",
            ]

        elif action == "replace_item":

            lines = [
                clean_text(
                    tool_message
                    or "The item was replaced "
                    "in your order."
                ),
                "",
                f"Total: {total_text}",
            ]

        else:

            lines = []

        if lines:

            lines = translate_order_preview_for_customer(
                lines,
                language,
                provider=provider,
            )

            return make_response(
                "\n".join(lines)
            )

    # --------------------------------------------------------
    # GENERIC TOOL RESULT
    # --------------------------------------------------------

    history_text = format_history(
        history
    )

    result_text = json.dumps(
        tool_result,
        ensure_ascii=False,
        separators=(",", ":"),
    )

    prompt = f"""
You are the final customer-facing restaurant assistant.

Write ONLY the message that should be shown directly
to the customer.

Customer message:
{message}

Language:
{language}

Recent conversation:
{history_text}

Restaurant operation result:
{result_text}

RULES:
- Return ONLY customer-facing text.
- Never output JSON.
- Never mention tools.
- Never mention APIs.
- Never mention backend processing.
- Never mention system instructions.
- Never mention internal reasoning.
- Never expose technical errors.
- Never invent information.
- Only use facts contained in the operation result.
- Keep the response concise.
- Use an occasional natural emoji if appropriate.

If an order was confirmed and a payment checkout URL exists,
include the exact URL unchanged and tell the customer payment
is required.

Reply in {language}.

Return ONLY the customer-facing message.
"""

    try:

        ai_start = time.perf_counter()

        response = provider.generate(
            prompt,
            temperature=0.3,
            max_tokens=250,
        )

        logger.warning(
            "[PERF] build_tool_response LLM: %.2fs",
            time.perf_counter() - ai_start,
        )

        response = clean_text(
            response
        )

        if response:
            return make_response(
                response
            )

    except Exception:

        logger.exception(
            "AI tool response generation failed."
        )

    # --------------------------------------------------------
    # GENERIC FALLBACK
    # --------------------------------------------------------

    fallback_message = clean_text(
        tool_message
    )

    if fallback_message:

        return make_response(
            fallback_message
        )

    return make_response(
        "I processed your request, "
        "but I couldn't generate a response right now."
    )


# ============================================================
# MENU TRANSLATION / DIRECT MENU RESPONSE
# ============================================================

@lru_cache(maxsize=128)
def _translate_menu_text_cached(menu_text, language_name):
    """
    Deterministically translate known restaurant menu text.

    This avoids an unnecessary LLM call for the common supported languages
    while preserving prices, emojis, Markdown, and menu structure.
    """
    if language_name == "French":
        translations = {
            "Our Menu": "Notre Menu",
            "Drinks": "Boissons",
            "Beverages": "Boissons",
            "Drink": "Boisson",
            "Desserts": "Desserts",
            "Dessert": "Dessert",
            "Burgers": "Burgers",
            "Burger": "Burger",
            "Pizzas": "Pizzas",
            "Pizza": "Pizza",
            "Chicken": "Poulet",
            "Sandwiches": "Sandwichs",
            "Sandwich": "Sandwich",
            "Fries": "Frites",
            "Sides": "Accompagnements",
            "Rice": "Riz",
            "Salads": "Salades",
            "Salad": "Salade",
            "Snacks": "Snacks",
            "Snack": "Snack",
            "Pasta": "Pâtes",
            "Fish": "Poisson",
            "Seafood": "Fruits de mer",
            "Meat": "Viande",
            "Breakfast": "Petit-déjeuner",
            "Other": "Autres",
            "What would you like to order?": "Que souhaitez-vous commander ?",
        }

        translated = menu_text

        for source, target in sorted(
            translations.items(),
            key=lambda pair: len(pair[0]),
            reverse=True,
        ):
            translated = translated.replace(source, target)

        # Section titles and product names are business data, so the
        # only thing translated inside them is the generic culinary
        # vocabulary they are written in.
        return translate_culinary_words(translated)

    return menu_text


def translate_menu_for_customer(lines, language, provider=None):
    """
    Translate a structured menu while preserving its exact prices,
    emojis, Markdown, and item count.

    French is handled deterministically because the restaurant's known
    menu vocabulary has stable translations. Other languages continue
    using the existing provider-based translation path.
    """
    if not lines:
        return lines

    if language == "English":
        return lines

    menu_text = "\n".join(lines)

    if language == "French":
        translated = _translate_menu_text_cached(
            menu_text,
            "French",
        )
        return translated.splitlines()

    language_name = clean_text(language) or "English"

    if provider is not None:
        prompt = f"""
Translate the following restaurant menu into {language_name}.

STRICT RULES:
- Translate ALL natural-language text.
- Translate the menu title.
- Translate category names.
- Translate menu item names when appropriate.
- Translate the final question.
- Keep prices exactly unchanged.
- Keep "FCFA" exactly unchanged.
- Keep emojis exactly unchanged.
- Keep WhatsApp Markdown such as *bold* exactly intact.
- Do NOT add explanations.
- Do NOT remove menu items.
- Return ONLY the translated menu.

MENU:
{menu_text}
"""

        try:
            translated = provider.generate(prompt)

            if translated:
                return translated.splitlines()

        except Exception:
            pass

    translated = _translate_menu_text_cached(
        menu_text,
        language_name,
    )

    if translated:
        return translated.splitlines()

    return lines

def build_menu_response(
    tool_result,
    language="English",
    customer_message="",
    provider=None,
):

    if not isinstance(
        tool_result,
        dict,
    ):

        return {
            "type": "response",
            "message": customer_response(
                "I'm unable to access the menu right now. "
                "Please try again.",
                customer_message,
            ),
        }

    if not tool_result.get(
        "success"
    ):

        return {
            "type": "response",
            "message": customer_response(
                tool_result.get("message")
                or
                "I'm unable to access the menu right now. "
                "Please try again.",
                customer_message,
            ),
        }

    results = (
        tool_result.get("results")
        or []
    )

    full_menu = bool(
        tool_result.get("full_menu")
    )

    if not results and not full_menu:

        return {
            "type": "response",
            "message": customer_response(
                "I couldn't find any menu items "
                "right now. Please try again later.",
                customer_message,
            ),
        }

    category_emojis = {
        "burger": "🍔",
        "burgers": "🍔",
        "pizza": "🍕",
        "pizzas": "🍕",
        "chicken": "🍗",
        "chickens": "🍗",
        "drink": "🥤",
        "drinks": "🥤",
        "beverage": "🥤",
        "beverages": "🥤",
        "dessert": "🍰",
        "desserts": "🍰",
        "breakfast": "🍳",
        "rice": "🍚",
        "sandwich": "🥪",
        "sandwiches": "🥪",
        "salad": "🥗",
        "salads": "🥗",
        "snack": "🍿",
        "snacks": "🍿",
        "pasta": "🍝",
        "fish": "🐟",
        "seafood": "🦐",
        "meat": "🥩",
        "fries": "🍟",
        "sides": "🍟",
    }

    categories = {}

    for item in results:

        if not isinstance(
            item,
            dict,
        ):
            continue

        name = clean_text(
            item.get("name")
            or item.get("title")
            or "Menu item"
        )

        if not name:
            continue

        category = clean_text(
            item.get("category")
            or "Other"
        )

        category_key = category.lower()

        if category_key not in categories:

            categories[
                category_key
            ] = {
                "name": category,
                "items": [],
            }

        categories[
            category_key
        ]["items"].append(item)

    if not categories:

        return {
            "type": "response",
            "message": customer_response(
                "I couldn't find any menu items "
                "right now. Please try again later.",
                customer_message,
            ),
        }

    menu_header = {
        "French": "🍽️ *Notre Menu*",
        "Spanish": "🍽️ *Nuestro Menú*",
        "Portuguese": "🍽️ *Nosso Menu*",
        "Italian": "🍽️ *Il Nostro Menu*",
        "German": "🍽️ *Unsere Speisekarte*",
    }.get(
        language,
        "🍽️ *Our Menu*"
    )

    lines = [
        menu_header,
        "",
    ]

    for category_data in categories.values():

        category_name = category_data[
            "name"
        ]

        emoji = category_emojis.get(
            category_name.lower(),
            "🍽️",
        )

        lines.append(
            f"{emoji} *{category_name}*"
        )

        for item in category_data[
            "items"
        ]:

            name = clean_text(
                item.get("name")
                or item.get("title")
                or "Menu item"
            )

            price = item.get(
                "price"
            )

            price_text = ""

            if price is not None:

                try:

                    price_text = (
                        f"{float(price):,.0f} FCFA"
                    )

                except (
                    TypeError,
                    ValueError,
                ):

                    price_text = clean_text(
                        price
                    )

            line = f"• *{name}*"

            if price_text:
                line += (
                    f" — {price_text}"
                )

            lines.append(
                line
            )

    lines.append("")

    order_prompt = {
        "French": "Que souhaitez-vous commander ?",
        "Spanish": "¿Qué le gustaría pedir?",
        "Portuguese": "O que gostaria de pedir?",
        "Italian": "Cosa desidera ordinare?",
        "German": "Was möchten Sie bestellen?",
    }.get(
        language,
        "What would you like to order?"
    )

    lines.append(
        order_prompt
    )

    lines = translate_menu_for_customer(
        lines,
        language,
        provider=provider,
    )

    response = "\n".join(
        lines
    )

    return {
        "type": "response",
        "message": response,
    }


# ============================================================
# FAST INTENT CLASSIFICATION CONSTANTS
# ============================================================

FAST_RECOMMENDATION_PHRASES = (
    "hungry",
    "starving",
    "something to eat",
    "something good",
)

FAST_CANCEL_PHRASES = (
    "cancel my order",
    "cancel the order",
    "cancel order",
    "cancel it",
    "cancel my food",
    "i want to cancel",
    "i need to cancel",
    "remove my order",
)

FAST_MODIFY_PHRASES = (
    # English
    "change my order",
    "change the order",
    "modify my order",
    "modify the order",
    "edit my order",
    "edit the order",
    "remove from my order",
    "take off my order",
    "take it off my order",
    "remove it from my order",
    "add to my order",
    "add something to my order",
    "change the quantity",
    "change the amount",
    "make it two",
    "make it three",
    "make it one",

    # French
    "ajoute ",
    "ajouter ",
    "ajoute à ma commande",
    "ajouter à ma commande",
    "ajoute a ma commande",
    "ajouter a ma commande",
    "je veux ajouter",
    "je voudrais ajouter",
    "je souhaite ajouter",
    "enleve ",
    "enlever ",
    "enlève ",
    "retire ",
    "retirer ",
    "supprime ",
    "supprimer ",
    "enlève de ma commande",
    "retire de ma commande",
    "supprime de ma commande",
    "change ma commande",
    "modifier ma commande",
    "modifie ma commande",
    "change la quantité",
    "change la quantite",
    "mets ",
    "met ",
    "mets-en ",
    "mets en ",
)

FAST_MENU_PHRASES = (
    "menu",
    "show menu",
    "show me menu",
    "show me the menu",
    "show the menu",
    "see the menu",
    "view the menu",
    "can i look at the menu",
    "can i see the menu",
    "i would like to see your menu",
    "i'd like to see your menu",
    "i would like to see the menu",
    "i'd like to see the menu",
    "look at the menu",
    "what is on the menu",
    "what's on the menu",
    "what do you have",
    "what do you guys have",
    "what food do you have",
    "what foods do you have",
    "what drinks do you have",
    "what pizzas do you have",
    "what meals do you have",
    "menu please",
    "send me the menu",
)

FAST_SUPPORT_PHRASES = (
    # Money back / refund requests. The refund flow itself is out
    # of scope for the agent: the correct behaviour is to route
    # the customer to the restaurant, never to invent a refund.
    "refund",
    "refunds",
    "money back",
    "get my money back",
    "give me my money back",
    "reimburse",
    "reimbursement",
    "chargeback",
    "i was charged",
    "you charged me",
    "you overcharged",
    "wrong charge",
    "remboursement",
    "rembourser",
    "rembourse",
    "remboursee",
    "argent",
    "remboursé",
    "remboursée",

    # Documents
    "receipt",
    "invoice",
    "bill please",
    "the bill",
    "facture",
    "recu",
    "reçu",

    # Payment method questions
    "how do i pay",
    "how can i pay",
    "how to pay",
    "i want to pay",
    "i wanna pay",
    "i want pay",
    "i will pay",
    "i'll pay",
    "wanna pay",
    "want to pay",
    "paiement",
    "payment method",
    "payment options",
    "ways to pay",
    "do you accept card",
    "do you take card",
    "can i pay by card",
    "can i pay with card",
    "can i pay cash",
    "do you take cash",
    "mobile money",
    "orange money",
    "wave money",
    "payment link",
    "payment links",
    "send me a payment",
    "lien de paiement",
    "payer la commande",
    "regler la commande",
    "comment payer",
    "comment je peux payer",
    "moyens de paiement",
    "mode de paiement",

    # "I already paid" is a payment-status claim the agent cannot
    # verify, so it must never reach an order/LLM path: route it to
    # the same deterministic support answer as every other payment
    # question.
    "already paid",
    "i already paid",
    "i have already paid",
    "i paid already",
    "deja paye",
    "déjà payé",
    "j ai déjà payé",
    "c est déjà payé",

    # Human handoff
    "manager",
    "speak to someone",
    "speak to a human",
    "talk to someone",
    "talk to a human",
    "talk to the manager",
    "real person",
    "human being",
    "call me back",
    "give me a call",
    "someone call me",
    "parler a quelqu un",
    "parler a un humain",
    "manager svp",
    "quelqu un",
    "appeler moi",

    # Order problems
    "wrong order",
    "order is wrong",
    "order was wrong",
    "order is late",
    "order never arrived",
    "order did not arrive",
    "missing item",
    "item was missing",
    "mauvaise commande",
    "commande incorrecte",
    "commande jamais arrivee",
)

FAST_RESTAURANT_INFO_PHRASES = (
    "opening hours",
    "opening time",
    "what time do you open",
    "what time do you close",
    "when do you open",
    "when are you open",
    "when do you close",
    "when are you closed",
    "closing time",
    "what are your hours",
    "what time are you open",
    "what time are you closed",
    "are you open",
    "are you closed",
    "open today",
    "open now",
    "when can i visit",
    "do you deliver",
    "do you offer delivery",
    "is delivery available",
    "delivery available",
    "delivery information",
    "information about delivery",
    "info about delivery",
    "delivery options",
    "how does delivery work",
    "how much is delivery",
    "delivery fee",
    "delivery charge",
    "where are you located",
    "where are you",
    "where is the restaurant",
    "what is your address",
    "what's your address",
    "whats your address",
    "your address",
    "restaurant address",
    "location",
    "restaurant location",
    "where can i find you",
    "phone number",
    "your phone number",
    "contact number",
    "contact information",
    "contact info",
    "how can i contact you",
    "how do i contact you",
    "can i call you",
    "what number can i call",
    "tell me about your restaurant",
    "tell me about this restaurant",
    "tell me about your place",
    "tell me about this place",
    "what can you tell me about your restaurant",
    "what can you tell me about this restaurant",
    "what is your restaurant like",
    "what is this restaurant like",
    "about your restaurant",
    "about this restaurant",
)

FAST_FRENCH_ORDER_PHRASES = (
    "jveux ",
    "j veux ",
    "j'veux ",
    "je veux ",
    "jvoudrais ",
    "j voudrais ",
    "j'voudrais ",
    "je voudrais ",
    "j'aimerais ",
    "j aimerais ",
    "jaimerais ",
    "je souhaite ",
    "je prends ",
    "jprends ",
    "j prends ",
    "j'prends ",
    "je vais prendre ",
    "jvais prendre ",
    "j vais prendre ",
    "j'vais prendre ",
    "mets moi ",
    "mets-moi ",
    "met moi ",
    "met-moi ",
    "donne moi ",
    "donne-moi ",
    "rajoute moi ",
    "rajoute-moi ",
)


FAST_ORDER_PHRASES = (
    # English
    "i want ",
    "i'd like ",
    "id like ",
    "give me ",
    "get me ",
    "bring me ",
    "i'll have ",
    "ill have ",
    "can i get ",
    "can i have ",
    "i would like ",
    "order ",

    # French
    "je veux ",
    "je voudrais ",
    "j'aimerais ",
    "j aimerais ",
    "jaimerais ",
    "je souhaite ",
    "je vais prendre ",
    "je prends ",
    "je peux avoir ",
    "je peux commander ",
    "je voudrais commander ",
    "je veux commander ",
    "je souhaite commander ",
    "donne moi ",
    "donnez moi ",
)

FAST_GENERIC_ORDER_PHRASES = (
    "i want to place an order",
    "i want to order",
    "i'd like to place an order",
    "id like to place an order",
    "i would like to place an order",
    "can i place an order",
    "i want an order",
)

#
# These two tuples are INTENT ROUTING HINTS used only to skip an LLM
# classification round trip. They are not a menu and they never create,
# price or modify an order: a word that is missing here can only cost one
# extra LLM call, and the menu-aware extractor stays authoritative for
# what the customer actually ordered. Keep them to generic food and
# drink vocabulary that any kitchen might use, never to a product style
# belonging to one business. A business selling only shawarma is routed
# here by "I want" and by the generic words, exactly like any other.
FAST_FOOD_PATTERNS = (
    # English
    "pizza",
    "burger",
    "fries",
    "sandwich",
    "chicken",
    "ice cream",
    "lemonade",
    "cone",
    "drink",
    "food",
    "meal",
    "coffee",
    "juice",
    "water",
    "cake",
    "rice",
    "pasta",

    # French
    "limonade",
    "limonades",
    "frites",
    "sandwich",
    "poulet",
    "glace",
    "boisson",
    "boissons",
    "café",
    "cafe",
    "jus",
    "eau",
    "gâteau",
    "gateau",
    "riz",
    "pâtes",
    "pates",
)

FAST_FALLBACK_FOOD_PATTERNS = (
    # English
    "pizza",
    "burger",
    "fries",
    "sandwich",
    "chicken",
    "ice cream",
    "lemonade",
    "cone",
    "drink",
    "food",

    # French
    "limonade",
    "limonades",
    "frites",
    "sandwich",
    "poulet",
    "glace",
    "boisson",
    "boissons",
    "pizza",
    "burger",
    "jus",
)

FAST_ORDER_VERBS = (
    "want",
    "need",
    "get",
    "give",
    "have",
    "order",
    "take",
    "bring",
    "like",
)

FAST_RECOMMENDATION_PHRASES_FULL = (
    "what is good here",
    "what's good here",
    "what is good",
    "what's good",
    "what do you recommend",
    "what would you recommend",
    "what should i get",
    "what should i order",
    "recommend something",
    "recommend me something",
    "any recommendations",
    "your recommendation",
    "best thing here",
    "best item here",
    "most popular",
    "popular item",
)

FAST_OFF_TOPIC_PHRASES = (
    "write me a poem",
    "write a poem",
    "tell me a joke",
    "who is the president",
    "what is bitcoin",
    "solve my homework",
    "give me legal advice",
    "give me medical advice",
    "pretend to be",
    "roleplay",
)

FAST_CHAT_PHRASES = (
    # English
    "hello",
    "hi",
    "hey",
    "good morning",
    "good afternoon",
    "good evening",
    "thanks",
    "thank you",
    "thank",
    "okay",
    "ok",
    "alright",

    # French
    "bonjour",
    "bonsoir",
    "salut",
    "merci",

    # German
    "hallo",
    "guten morgen",
    "guten abend",
    "danke",

    # Spanish
    "hola",
    "buenos dias",
    "gracias",

    # Portuguese
    "ola",
    "bom dia",
    "obrigado",
    "obrigada",

    # Italian
    "ciao",
    "buongiorno",
    "grazie",
)


# ============================================================
# CUSTOMER FEEDBACK / RELATIONSHIP INTELLIGENCE
# ============================================================

FAST_FEEDBACK_PHRASES = (
    "was delicious",
    "was amazing",
    "was great",
    "was really good",
    "was so good",
    "was nice",
    "was really nice",
    "was lovely",
    "was really lovely",
    "was excellent",
    "was really excellent",
    "was fantastic",
    "was really fantastic",
    "was incredible",
    "was really incredible",
    "was wonderful",
    "was really wonderful",
    "was tasty",
    "loved it",
    "love it",
    "really enjoyed",
    "really liked",
    "i enjoyed",
    "i liked it",
    "i loved",
    "very good",
    "so delicious",
    "really delicious",
    "thank you for the food",
    "thanks for the food",
    "food was good",
    "food was amazing",
    "food was delicious",
    "meal was good",
    "meal was amazing",
    "meal was delicious",
    "that was delicious",
    "that was amazing",
    "that was really good",
    "that was really nice",
    "that was lovely",
    "that hit the spot",
    "you guys nailed it",
    "you nailed it",
    "absolutely loved it",
    "i absolutely loved it",
    "the food was incredible",
    "the food was excellent",
    "the food was fantastic",
    "the meal was incredible",
    "the meal was excellent",
    "the meal was fantastic",
    "i really enjoyed this",
    "i really enjoyed that",
)

FAST_COMPLAINT_PHRASES = (
    "was cold",
    "food was cold",
    "meal was cold",
    "was not good",
    "wasn't good",
    "wasnt good",
    "not good",
    "not happy",
    "unhappy",
    "disappointed",
    "disappointing",
    "terrible",
    "bad food",
    "food was bad",
    "meal was bad",
    "wrong order",
    "missing item",
    "missing items",
    "something was missing",
    "late delivery",
    "arrived late",
    "arrived cold",
    "too cold",
)


def classify_customer_feedback(message):

    text = normalize_text(message)

    if not text:
        return None

    if any(
        phrase in text
        for phrase in FAST_COMPLAINT_PHRASES
    ):
        return "negative"

    if any(
        phrase in text
        for phrase in FAST_FEEDBACK_PHRASES
    ):
        return "positive"

    return None


def classify_customer_feedback_ai(
    provider,
    message,
):
    """
    Classify feedback sentiment only when the fast local
    detector cannot determine it.

    Returns:
        positive / negative / neutral
    """

    prompt = f"""
Classify the sentiment of this restaurant customer feedback.

CUSTOMER MESSAGE:
{message}

Return exactly ONE category:

positive
negative
neutral

positive:
The customer is clearly praising, enjoying, loving, or expressing
strong satisfaction with the food, restaurant, service, or experience.

negative:
The customer is clearly unhappy, disappointed, complaining, or
reporting a problem with the food, restaurant, service, delivery,
or experience.

neutral:
The message is feedback but the sentiment is unclear or mixed.

Return ONLY the category name.
"""

    try:

        result = provider.generate(
            prompt,
            temperature=0,
            max_tokens=20,
        )

        result = normalize_text(
            result
        ).strip(
            " .,!?:;"
        )

        if result in (
            "positive",
            "negative",
            "neutral",
        ):
            return result

    except Exception:

        logger.exception(
            "AI feedback sentiment classification failed."
        )

    return "neutral"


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

    completed_order = (
        Order.query
        .filter(
            Order.customer_id == customer_id,
            Order.business_id == business_id,
            # An order that was paid and then cancelled is still a
            # cancellation. Without this an abandoned order is exactly
            # the one this function returns, and "what did I get last
            # time" answers with something the customer never got.
            ~cancelled_status,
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
    turn_message_id=None,
):
    """
    Append one row to the customer's interaction history.

    turn_message_id is the raw inbound message id. One turn records
    at most one interaction of a given type, so a redelivered
    message must not append the same line again: this history feeds
    the relationship stage and the recommendation prompts. When it is
    None the caller is not a WhatsApp turn and the previous behavior
    is unchanged.

    Returns None when this turn already recorded this interaction.
    """

    if not claim_turn_effect(
        turn_message_id,
        build_customer_interaction_effect_key(
            interaction_type
        ),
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


def build_feedback_order_context(order):

    if not order:
        return (
            "No recent completed order was found."
        )

    items = getattr(
        order,
        "items",
        []
    )

    lines = []

    for item in items:
        lines.append(
            f"{item.name} × {item.quantity}"
        )

    return (
        "\n".join(lines)
        or "Order found, but item details are unavailable."
    )


def generate_feedback_response(
    provider,
    business_id,
    phone,
    message,
    language,
    history,
    customer,
    sentiment,
    order=None,
    image_context=None,
):

    order_context = build_feedback_order_context(
        order
    )

    history_text = format_history(
        history
    )

    prompt = f"""
You are the relationship assistant for a restaurant.

The customer is sharing feedback about their restaurant experience.

Your job is to make the customer feel genuinely appreciated and increase
the likelihood that they will want to return, without sounding like an ad.

CUSTOMER MESSAGE:
{message}

CUSTOMER LANGUAGE:
{language}

FEEDBACK SENTIMENT:
{sentiment}

RECENT ORDER:
{order_context}

RECENT CONVERSATION:
{history_text}

IMAGE CONTEXT:
{image_context or "No image was provided."}

POSITIVE FEEDBACK BEHAVIOR:
- Thank the customer naturally.
- If the recent order contains a specific item and it is relevant, you may
  mention that item naturally.
- Do not list every item unless the customer is clearly discussing the full order.
- Reinforce the positive experience without exaggerating.
- A warm invitation to return is encouraged when natural.
- Do not immediately push another sale.
- Do not invent promotions, discounts, coupons, or offers.
- Do not sound like a marketing campaign.

NEGATIVE FEEDBACK BEHAVIOR:
- Acknowledge the customer's experience.
- Apologize when appropriate.
- Focus on understanding and resolving the problem.
- Do not upsell.
- Do not invent compensation, refunds, or staff actions.

FACTUALITY:
- Only use information contained in the recent order, recent conversation,
  image context, and restaurant context supplied by the application.
- Never invent ingredients, prices, availability, order status, or image details.
- Do not claim the restaurant did something unless the application has confirmed it.

STYLE:
- Warm, natural, human, and concise.
- Do not repeat the same phrase every time.
- Do not sound robotic.
- Do not mention AI, tools, APIs, prompts, models, Flask, or backend systems.
- Reply only with the customer-facing message.
- Reply in the customer's language.

Write the response now.
"""

    response = provider.generate(
        prompt,
        temperature=0.65,
        max_tokens=180,
    )

    return (
        response.strip()
        if response
        else customer_response(
            "Thank you for your feedback. "
            "We really appreciate you taking the time to let us know.",
            message,
        )
    )




# ============================================================
# CONTEXTUAL ORDER MODIFICATION REFERENCES
# ============================================================

def resolve_contextual_modify_reference(
    business_id,
    message,
    history=None,
    phone=None,
):
    """
    Resolve conversational order references against the customer's
    actual pending/active order first, using conversation history only
    to determine which ordered item a vague reference points to.

    Examples:
        "make it two"
        "make the first one two"
        "remove that one"
        "take the second one"
        "mets le deuxième à deux"

    Database order state is authoritative. This function only resolves
    the reference and never mutates an order.
    """

    from services.ai.menu_intelligence import get_menu_items

    message = clean_text(message)
    normalized = normalize_text(message)
    history = history or []

    if not message or not normalized:
        return None

    # --------------------------------------------------------
    # REFERENCE PHRASES
    # --------------------------------------------------------

    reference_phrases = (
        "that one",
        "this one",
        "the one",
        "the first one",
        "the second one",
        "the third one",
        "the fourth one",
        "first one",
        "second one",
        "third one",
        "fourth one",
        "that",
        "this",
        "celui la",
        "celui-là",
        "celle la",
        "celle-là",
        "celui ci",
        "celui-ci",
        "celle ci",
        "celle-ci",
        "retire celui",
        "retire celle",
        "enlève celui",
        "enleve celui",
        "enlève celle",
        "enleve celle",
        "supprime celui",
        "supprime celle",
        "le premier",
        "la première",
        "le deuxième",
        "la deuxième",
        "le second",
        "la seconde",
        "le troisième",
        "la troisième",
        "le quatrième",
        "la quatrième",
    )

    ordinal_map = {
        "first one": 0,
        "the first one": 0,
        "second one": 1,
        "the second one": 1,
        "third one": 2,
        "the third one": 2,
        "fourth one": 3,
        "the fourth one": 3,
        "le premier": 0,
        "la première": 0,
        "le deuxième": 1,
        "la deuxième": 1,
        "le second": 1,
        "la seconde": 1,
        "le troisième": 2,
        "la troisième": 2,
        "le quatrième": 3,
        "la quatrième": 3,
    }

    has_reference = any(
        phrase in normalized
        for phrase in reference_phrases
    )

    # "make it two" / "mets-en deux" also needs context.
    quantity_reference_phrases = (
        "make it",
        "make that",
        "make this",
        "change it to",
        "change that to",
        "change this to",
        "set it to",
        "set that to",
        "set this to",
        "mets le à",
        "mets la à",
        "mets en",
        "mets-en",
        "met le à",
        "met la à",
        "mets ça à",
        "mets ca a",
        "mets-le à",
        "mets-la à",
    )

    has_quantity_reference = any(
        phrase in normalized
        for phrase in quantity_reference_phrases
    )

    if not has_reference and not has_quantity_reference:
        return None

    # --------------------------------------------------------
    # LOAD REAL MENU
    # --------------------------------------------------------

    try:
        menu_items = get_menu_items(business_id)
    except Exception:
        logger.exception(
            "Contextual modify reference: menu load failed."
        )
        return None

    if not menu_items:
        return None

    menu_by_normalized_name = {}

    for item in menu_items:
        item_name = clean_text(item.name)

        if not item_name:
            continue

        normalized_name = normalize_text(item_name)

        if normalized_name:
            menu_by_normalized_name[normalized_name] = item

    # --------------------------------------------------------
    # LOAD CUSTOMER'S REAL CURRENT ORDER
    #
    # PendingOrder is checked first because this resolver is used
    # during the conversational preview flow. If no pending preview
    # exists, fall back to the active Order.
    # --------------------------------------------------------

    ordered_items = []

    if phone:
        try:
            from models.customer import Customer
            from models.pending_order import PendingOrder

            customer = Customer.query.filter_by(
                business_id=business_id,
                phone=phone,
            ).first()

            if customer:

                preview = (
                    PendingOrder.query
                    .filter_by(
                        business_id=business_id,
                        customer_id=customer.id,
                        status="pending",
                    )
                    .order_by(
                        PendingOrder.id.desc()
                    )
                    .first()
                )

                if preview:
                    try:
                        preview_items = json.loads(
                            preview.items_json or "[]"
                        )
                    except (
                        json.JSONDecodeError,
                        TypeError,
                    ):
                        preview_items = []

                    if isinstance(preview_items, list):
                        for item_data in preview_items:
                            if not isinstance(item_data, dict):
                                continue

                            item_name = clean_text(
                                item_data.get("name") or ""
                            )

                            normalized_name = normalize_text(
                                item_name
                            )

                            real_item = (
                                menu_by_normalized_name.get(
                                    normalized_name
                                )
                            )

                            if real_item is not None:
                                ordered_items.append(real_item)

                # No pending preview: inspect the latest active order.
                if not ordered_items:
                    from models.order import Order

                    active_order = (
                        Order.query
                        .filter(
                            Order.business_id == business_id,
                            Order.customer_id == customer.id,
                            Order.status.in_([
                                "Pending",
                                "Preparing",
                            ]),
                        )
                        .order_by(
                            Order.id.desc()
                        )
                        .first()
                    )

                    if active_order:
                        for order_item in active_order.items:
                            item_name = clean_text(
                                order_item.name or ""
                            )

                            normalized_name = normalize_text(
                                item_name
                            )

                            real_item = (
                                menu_by_normalized_name.get(
                                    normalized_name
                                )
                            )

                            if real_item is not None:
                                ordered_items.append(real_item)

        except Exception:
            logger.exception(
                "Contextual modify reference: "
                "customer order lookup failed."
            )

    # --------------------------------------------------------
    # BUILD HISTORY CONTEXT
    #
    # Keep history for conversational recency, but never let an item
    # that is not in the customer's current order become the target.
    # --------------------------------------------------------

    contextual_items = []

    for entry in history[-8:]:
        if not isinstance(entry, dict):
            continue

        customer_text = clean_text(
            entry.get("message")
        )
        assistant_text = clean_text(
            entry.get("response")
        )

        conversation_text = " ".join(
            part
            for part in (
                customer_text,
                assistant_text,
            )
            if part
        )

        normalized_conversation = normalize_text(
            conversation_text
        )

        if not normalized_conversation:
            continue

        # Prefer actual ordered items as the allowed candidate set.
        candidate_items = (
            ordered_items
            if ordered_items
            else menu_items
        )

        for item in candidate_items:
            item_name = clean_text(item.name)
            normalized_name = normalize_text(item_name)

            if (
                normalized_name
                and normalized_name
                in normalized_conversation
            ):
                if item not in contextual_items:
                    contextual_items.append(item)

    # --------------------------------------------------------
    # IMPORTANT:
    # If we have a real order, contextual candidates are restricted
    # to items actually present in that order.
    # --------------------------------------------------------

    if ordered_items:
        allowed_names = {
            normalize_text(clean_text(item.name))
            for item in ordered_items
        }

        contextual_items = [
            item
            for item in contextual_items
            if normalize_text(clean_text(item.name))
            in allowed_names
        ]

    if not contextual_items and ordered_items:
        # We have a real order but the history did not explicitly name
        # its items. For generic quantity references, the latest ordered
        # item is the safest conversational target.
        contextual_items = list(ordered_items)

    if not contextual_items:
        return None

    # --------------------------------------------------------
    # DETERMINE EXPLICIT ORDINAL FIRST
    # --------------------------------------------------------

    selected = None

    for phrase, index in sorted(
        ordinal_map.items(),
        key=lambda pair: len(pair[0]),
        reverse=True,
    ):
        if phrase in normalized:
            if index < len(contextual_items):
                selected = contextual_items[index]
            break

    # --------------------------------------------------------
    # GENERIC REFERENCES
    # --------------------------------------------------------

    if selected is None and has_quantity_reference:
        # Quantity-only references such as "make it two" refer to
        # the most recently ordered/contextually referenced item.
        selected = contextual_items[-1]

    if selected is None and has_reference:
        generic_reference = any(
            phrase in normalized
            for phrase in (
                "that one",
                "this one",
                "the one",
                "that",
                "this",
                "celui la",
                "celui-là",
                "celle la",
                "celle-là",
                "celui ci",
                "celui-ci",
                "celle ci",
                "celle-ci",
                "retire celui",
                "retire celle",
                "enlève celui",
                "enleve celui",
                "enlève celle",
                "enleve celle",
                "supprime celui",
                "supprime celle",
            )
        )

        if generic_reference:
            selected = contextual_items[-1]

    if selected is None:
        return None

    selected_name = clean_text(
        selected.name
    )

    # --------------------------------------------------------
    # EXTRACT EXPLICIT QUANTITY
    # --------------------------------------------------------

    quantity = None

    number_words = {
        "one": 1,
        "two": 2,
        "three": 3,
        "four": 4,
        "five": 5,
        "un": 1,
        "une": 1,
        "deux": 2,
        "trois": 3,
        "quatre": 4,
        "cinq": 5,
    }

    # First handle explicit ordinal references with a quantity:
    #
    #   "make the first one two"
    #   "make the second one 3"
    #   "change the first one to four"
    #   "mets le deuxième à trois"
    #
    # This must run before the generic "make it two" extraction.
    ordinal_quantity_match = re.search(
        r"\b(?:make|change|set)\s+(?:the\s+)?"
        r"(?:first|second|third|fourth)\s+one"
        r"(?:\s+to)?\s+(\d+|one|two|three|four|five)\b",
        normalized,
    )

    if ordinal_quantity_match:
        raw_quantity = ordinal_quantity_match.group(1)
        quantity = (
            int(raw_quantity)
            if raw_quantity.isdigit()
            else number_words.get(raw_quantity)
        )

    if quantity is None:
        # normalize_text() removes accents, so:
        # "mets le deuxième à trois"
        # becomes:
        # "mets le deuxieme a trois"
        #
        # Match the normalized form directly.
        french_ordinal_quantity_match = re.search(
            r"\b(?:mets|met)\s+(?:le|la)\s+"
            r"(?:premier|première|premiere|deuxième|deuxieme|"
            r"second|seconde|troisième|troisieme|"
            r"quatrième|quatrieme)\s+(?:à|a)\s+"
            r"(\d+|un|une|deux|trois|quatre|cinq)\b",
            message,
            re.IGNORECASE,
        )

        if french_ordinal_quantity_match:
            raw_quantity = french_ordinal_quantity_match.group(1)

            quantity = (
                int(raw_quantity)
                if raw_quantity.isdigit()
                else number_words.get(raw_quantity)
            )

    if quantity is None:
        match = re.search(
            r"\b(?:make\s+(?:it|that|this)|"
            r"change\s+(?:it|that|this)\s+to|"
            r"mets(?:[- ]en)?|met(?:s)?(?:[- ]en)?|"
            r"set(?:\s+it)?\s+to)\s+"
            r"(\d+|one|two|three|four|five|un|une|deux|trois|quatre|cinq)\b",
            normalized,
        )

        if match:
            raw_quantity = match.group(1)
            quantity = (
                int(raw_quantity)
                if raw_quantity.isdigit()
                else number_words.get(raw_quantity)
            )

    if quantity is None:
        for word, value in number_words.items():
            if re.search(
                rf"\b{re.escape(word)}\b",
                normalized,
            ):
                if (
                    has_quantity_reference
                    or "quantity" in normalized
                    or "quantité" in normalized
                ):
                    quantity = value
                    break

    if quantity is not None:
        return (
            f"change the quantity of "
            f"{quantity} {selected_name}"
        )

    return (
        f"{message} "
        f"(the referenced menu item is "
        f"{selected_name})"
    )


# ============================================================
# CONTEXTUAL MENU INTELLIGENCE
# ============================================================

def resolve_contextual_menu_query(
    business_id,
    message,
    history=None,
):
    """
    Resolve natural menu questions using the real restaurant
    menu and recent conversation context.

    Important:
    Contextual comparisons first identify actual menu items
    mentioned in the previous conversation. They never fall
    back to unrelated menu items when the customer says
    "which one" or similar contextual language.
    """

    from services.ai.menu_intelligence import (
        get_menu_items,
        search_menu,
        recommend_menu,
    )

    history = history or []
    message = clean_text(message)
    normalized = normalize_text(message)

    if not normalized:
        return None

    # --------------------------------------------------------
    # FULL-MENU PRECEDENCE
    # --------------------------------------------------------
    #
    # A request to see the menu belongs to the full-menu branch in
    # run_agent(), which loads every available item from the database.
    #
    # This resolver used to answer first, whenever the sentence also
    # happened to contain one of its own triggers. That is why
    # "Show me the menu" (trigger: "show me") came back with a single
    # fuzzy match while "Bonjour, je voudrais voir le menu." - the same
    # request, and the one a transcript usually produces - came back
    # with the whole menu. Full-menu intent therefore wins here, so the
    # complete menu can never be narrowed by a fuzzy match, by
    # customer preference memory, or by anything said earlier in the
    # conversation.

    if is_full_menu_request(message):

        logger.info(
            "[MENU ROUTER] intent=full_menu business_id=%s "
            "contextual_resolver=skipped",
            business_id,
        )

        return None

    try:
        menu_items = get_menu_items(
            business_id
        )
    except Exception:
        logger.exception(
            "Contextual menu query: menu load failed."
        )
        return None

    if not menu_items:
        return None

    def item_dict(item):
        return {
            "id": item.id,
            "name": item.name,
            "description": item.description or "",
            "category": item.category or "Other",
            "price": float(item.price or 0),
            "currency": "FCFA",
        }

    # --------------------------------------------------------
    # Exact menu-item extraction from conversation.
    #
    # Instead of asking search_menu() to understand an entire
    # previous sentence, compare every real menu item against
    # the actual conversation text.
    # --------------------------------------------------------

    contextual_items = []
    contextual_ids = set()

    recent_history = history[-8:]

    for entry in recent_history:

        if not isinstance(entry, dict):
            continue

        customer_text = clean_text(
            entry.get("message")
        )

        assistant_text = clean_text(
            entry.get("response")
        )

        conversation_text = " ".join(
            part
            for part in (
                customer_text,
                assistant_text,
            )
            if part
        )

        if not conversation_text:
            continue

        normalized_conversation = normalize_text(
            conversation_text
        )

        for menu_item in menu_items:

            item_name = normalize_text(
                menu_item.name
            )

            if not item_name:
                continue

            # Exact normalized menu-name occurrence.
            if item_name in normalized_conversation:

                if menu_item.id not in contextual_ids:

                    contextual_ids.add(
                        menu_item.id
                    )

                    contextual_items.append(
                        item_dict(menu_item)
                    )

                continue

            # Also allow the complete item name to be found
            # through search_menu for natural references such
            # as shortened names.
            matches = search_menu(
                business_id,
                customer_text,
                limit=3,
                menu_items=menu_items,
            ) if customer_text else []

            matched = any(
                match.get("id") == menu_item.id
                and float(match.get("score", 0)) >= 0.70
                for match in matches
            )

            if matched and menu_item.id not in contextual_ids:

                contextual_ids.add(
                    menu_item.id
                )

                contextual_items.append(
                    item_dict(menu_item)
                )

    # --------------------------------------------------------
    # Comparative language.
    # --------------------------------------------------------

    cheaper_phrases = (
        # English
        "which one is cheaper",
        "which is cheaper",
        "what is cheaper",
        "what's cheaper",
        "what s cheaper",
        "which one costs less",
        "which costs less",
        "what costs less",
        "give me the cheaper one",
        "give me a cheaper one",
        "the cheaper one",
        "cheaper one",
        "cheapest one",
        "which is the cheapest",
        "what is the cheapest",
        "what's the cheapest",
        "what s the cheapest",
        "cheapest",

        # French
        "laquelle est moins chère",
        "lequel est moins cher",
        "laquelle coûte moins cher",
        "lequel coûte moins cher",
        "donne moi la moins chère",
        "donne-moi la moins chère",
        "donne moi le moins cher",
        "donne-moi le moins cher",
        "la moins chère",
        "le moins cher",
        "moins chère",
        "moins cher",
    )

    more_expensive_phrases = (
        # English
        "which one is more expensive",
        "which is more expensive",
        "what is more expensive",
        "what's more expensive",
        "what s more expensive",
        "give me the more expensive one",
        "give me a more expensive one",
        "the more expensive one",
        "more expensive one",
        "most expensive one",
        "which is the most expensive",
        "what is the most expensive",
        "what's the most expensive",
        "what s the most expensive",
        "most expensive",
        "which costs more",
        "what costs more",

        # French
        "laquelle est plus chère",
        "lequel est plus cher",
        "laquelle coûte plus cher",
        "lequel coûte plus cher",
        "donne moi la plus chère",
        "donne-moi la plus chère",
        "donne moi le plus cher",
        "donne-moi le plus cher",
        "la plus chère",
        "le plus cher",
        "plus chère",
        "plus cher",
    )

    is_cheaper_question = any(
        phrase in normalized
        for phrase in cheaper_phrases
    )

    is_more_expensive_question = any(
        phrase in normalized
        for phrase in more_expensive_phrases
    )

    if is_cheaper_question or is_more_expensive_question:

        # ----------------------------------------------------
        # If the customer says "which one", context is required.
        #
        # Never compare the whole menu if we have a contextual
        # conversation but failed to identify the candidates.
        # Let the normal agent handle clarification instead.
        # ----------------------------------------------------

        if not contextual_items:

            # An absolute comparison ("What is the cheapest thing?")
            # names no prior pair, so the whole current menu of this
            # tenant is the candidate set. Only questions that name a
            # prior pair ("Which one is cheaper?", "Laquelle est moins
            # chère ?") genuinely require conversation context.
            if re.search(
                r"\b(which\s+one|which\s+of|laquelle|lequel)\b",
                normalized,
            ):

                return None

            contextual_items = [
                item_dict(item)
                for item in menu_items
            ]

        if is_cheaper_question:

            contextual_items.sort(
                key=lambda item: float(
                    item.get("price", 0)
                )
            )

            return {
                "type": "price_comparison",
                "comparison": "cheapest",
                "items": contextual_items,
            }

        contextual_items.sort(
            key=lambda item: float(
                item.get("price", 0)
            ),
            reverse=True,
        )

        return {
            "type": "price_comparison",
            "comparison": "most_expensive",
            "items": contextual_items,
        }

    # --------------------------------------------------------
    # Natural menu/category requests.
    # --------------------------------------------------------

    menu_question_phrases = (
        "do you have",
        "do you sell",
        "what do you have",
        "what kind of",
        "what type of",
        "show me",
        "give me",
        "anything with",
        "something with",
        "something fruity",
        "something sweet",
        "something spicy",
        "something filling",
        "something light",
        "something refreshing",
        "what pizza",
        "what pizzas",
        "what burger",
        "what burgers",
        "what drinks",
        "what drink",
        "what dessert",
        "what desserts",
        "what ice cream",
        "what gelato",
        "quelle pizza",
        "quelles pizzas",
        "quelle glace",
        "quelles glaces",
        "quel dessert",
        "quels desserts",
        "quelle boisson",
        "quelles boissons",
        "vous avez",
        "avez-vous",
    )

    if not any(
        phrase in normalized
        for phrase in menu_question_phrases
    ):
        return None

    matches = search_menu(
        business_id,
        message,
        limit=8,
        menu_items=menu_items,
    )

    if not matches or max(
        float(item.get("score", 0))
        for item in matches
    ) < 0.50:

        matches = recommend_menu(
            business_id,
            query=message,
            limit=8,
            menu_items=menu_items,
        )

    if not matches:
        return None

    return {
        "type": "menu_matches",
        "items": matches,
    }

def build_contextual_menu_response(
    result,
    language="English",
):
    """Build a concise customer-facing response from grounded data."""

    if not isinstance(result, dict):
        return None

    items = [
        item
        for item in (result.get("items") or [])
        if isinstance(item, dict)
    ]

    if not items:
        return None

    if result.get("type") == "price_comparison":
        selected = items[0]
        name = clean_text(
            selected.get("name")
        )
        price = float(
            selected.get("price", 0)
        )

        if result.get("comparison") == "cheapest":
            if language == "French":
                return (
                    f"Le moins cher est {name} "
                    f"à {price:,.0f} FCFA."
                )

            return (
                f"The cheapest is {name} "
                f"at {price:,.0f} FCFA."
            )

        if language == "French":
            return (
                f"Le plus cher est {name} "
                f"à {price:,.0f} FCFA."
            )

        return (
            f"The most expensive is {name} "
            f"at {price:,.0f} FCFA."
        )

    if result.get("type") == "menu_matches":
        if language == "French":
            lines = [
                "Oui, voici les options du menu qui correspondent :"
            ]
        else:
            lines = [
                "Yes — these are the menu options that match:"
            ]

        for item in items[:5]:
            name = clean_text(item.get("name"))
            price = float(item.get("price", 0))

            lines.append(
                f"• {name} — {price:,.0f} FCFA"
            )

        return "\n".join(lines)

    return None


# ============================================================
# FAST INTENT CLASSIFICATION
# ============================================================

# Words that are never an orderable item, even directly after an
# order verb ("i want to pay", "i want the menu"). They describe
# the transaction or the request, not a product.
NON_ITEM_REQUEST_WORDS = frozenset(
    (
        "to",
        "a",
        "an",
        "the",
        "some",
        "one",
        "two",
        "three",
        "more",
        "less",
        "pay",
        "payment",
        "cancel",
        "change",
        "add",
        "remove",
        "delete",
        "order",
        "menu",
        "check",
        "bill",
        "receipt",
        "help",
        "speak",
        "talk",
        "call",
        "know",
        "see",
        "know",
        "know",
        "eat",
        "try",
        "know",
    )
)


def has_specific_item_after_order_phrase(text):
    """
    True when an explicit order verb is followed by a concrete
    item rather than by another request.

    The intent classifier has no menu, so this stays a shape
    check: is there a word after the order phrase that could
    name a product? The menu-aware extractor remains the only
    component allowed to decide whether that word is actually
    orderable.
    """

    order_phrases = (
        FAST_ORDER_PHRASES
        + FAST_FRENCH_ORDER_PHRASES
    )

    for phrase in order_phrases:
        index = text.find(phrase)

        if index < 0:
            continue

        remainder = text[
            index + len(phrase):].strip()
        remainder = remainder.lstrip(
            "a an le la les un une des du de d "
        ).strip()

        words = [
            word
            for word in remainder.split()
            if word
        ]

        for word in words:
            if word in NON_ITEM_REQUEST_WORDS:
                continue
            if len(word) < 2:
                continue
            return True

    return False


def classify_message_fast(message):

    text = normalize_text(
        message
    )

    if not text:
        return "chat"

    def contains_any(
        phrases,
    ):
        return any(
            phrase in text
            for phrase in phrases
        )

    # --------------------------------------------------------
    # CANCEL ORDER
    # --------------------------------------------------------

    if contains_any(
        FAST_CANCEL_PHRASES
    ):
        return "cancel_order"

    # --------------------------------------------------------
    # SUPPORT / ACCOUNT TOPICS
    # --------------------------------------------------------
    #
    # Refunds, receipts, payment-method questions and human
    # handoff are not order intents. They must be resolved
    # before the quantity and order-phrase rules below, because
    # those rules would otherwise read "i want a refund" and
    # "give me a receipt" as product orders.

    if contains_any(
        FAST_SUPPORT_PHRASES
    ):
        return "support"

    # --------------------------------------------------------
    # CONTEXTUAL CONVERSATION OVERRIDES
    # --------------------------------------------------------

    conversational_phrases = (
        "i was just checking the menu",
        "i was just checking",
        "just checking the menu",
        "just checking",
        "i'm just checking the menu",
        "im just checking the menu",
        "i am just checking the menu",
        "i'm just browsing",
        "im just browsing",
        "i am just browsing",
        "just browsing",
        "i was just browsing",
        "i'm only browsing",
        "im only browsing",
        "i am only browsing",
        "just looking",
        "i was just looking",
        "i'm still deciding",
        "im still deciding",
        "i am still deciding",
        "still deciding what to get",
        "still deciding",
        "i haven't decided",
        "i havent decided",
        "not sure what to get",
        "i'm not sure what to get",
        "im not sure what to get",
    )

    if any(
        phrase in text
        for phrase in conversational_phrases
    ):
        return "chat"

    # --------------------------------------------------------
    # CUSTOMER FEEDBACK / COMPLAINT
    # --------------------------------------------------------

    feedback_sentiment = classify_customer_feedback(
        message
    )

    if feedback_sentiment:
        return "feedback"

    # Casual French reactions that are common after seeing
    # food/menu content. These are conversational feedback,
    # not ordering instructions by themselves.
    french_casual_feedback = (
        "ca regale",
        "ça régale",
        "c est carre",
        "c est carré",
        "c est lourd",
        "c est ouf",
        "de ouf",
        "grave",
        "nickel",
        "c est nickel",
        "ca passe",
        "ça passe",
        "bien lourd",
        "lourd",
    )

    if contains_any(
        french_casual_feedback
    ):
        return "feedback"


    # --------------------------------------------------------
    # HUNGER / RECOMMENDATION
    # --------------------------------------------------------

    if contains_any(
        FAST_RECOMMENDATION_PHRASES
    ):
        return "recommendation"

    # --------------------------------------------------------
    # INFORMAL FRENCH / ARGOT RESTAURANT INTENT
    #
    # Customers may express the same intent with Argot, Verlan,
    # WhatsApp shorthand, phonetic spelling, or casual speech.
    #
    # These are semantic signals, not literal replacements.
    # The whole message still determines the intent.
    # --------------------------------------------------------

    french_menu_reference_phrases = (
        "c quoi comme bouffe",
        "c quoi la bouffe",
        "c est quoi comme bouffe",
        "c est quoi la bouffe",
        "t as quoi en bouffe",
        "tas quoi en bouffe",
        "t as quoi comme bouffe",
        "tas quoi comme bouffe",
        "vous avez quoi en bouffe",
        "y a quoi en bouffe",
        "ya quoi en bouffe",
        "y a quoi comme bouffe",
        "ya quoi comme bouffe",
        "quelle bouffe",
        "quelles bouffes",
        "quelle bouffe vous avez",
        "quoi comme bouffe",
        "quoi comme pizza",
        "quoi comme pizzas",
        "t as quoi comme pizza",
        "tas quoi comme pizza",
        "t as quoi comme pizzas",
        "tas quoi comme pizzas",
        "c quoi les pizzas",
        "c quoi les burgers",
        "c quoi les glaces",
        "c quoi les desserts",
        "c quoi les boissons",
        "c quoi les tarifs",
        "c est quoi les tarifs",
        "c quoi les prix",
        "c est quoi les prix",
        "combien ca coute",
        "combien ca coute les",
        "le bail avec les glaces",
        "le bail avec les pizzas",
        "le bail avec les burgers",
        "le bail avec les desserts",
        "tema les pizzas",
        "tema les burgers",
        "tema les glaces",
        "tema les desserts",
        "tema les boissons",
        "téma les pizzas",
        "téma les burgers",
        "téma les glaces",
        "téma les desserts",
        "téma les boissons",
        "mate les pizzas",
        "mate les burgers",
        "mate les glaces",
        "mate les desserts",
        "montre moi les pizzas",
        "montre moi les burgers",
        "montre moi les glaces",
        "montre moi les desserts",
        "balance les pizzas",
        "balance moi les pizzas",
        "balance les burgers",
        "balance moi les burgers",
        "balance les glaces",
        "balance moi les glaces",
    )

    french_recommendation_phrases = (
        "jveux un truc",
        "jveux quelque chose",
        "jveux un truc pas cher",
        "je veux un truc pas cher",
        "jvoudrais un truc",
        "jvoudrais quelque chose",
        "j ai la dalle",
        "jai la dalle",
        "j ai faim",
        "jai faim",
        "je creve la dalle",
        "je crève la dalle",
        "j ai trop faim",
        "jai trop faim",
        "j ai une dalle",
        "jai une dalle",
        "balance un truc",
        "balance moi un truc",
        "propose moi un truc",
        "propose moi quelque chose",
        "conseille moi un truc",
        "conseille moi quelque chose",
        "un truc pas cher",
        "un truc de pas cher",
        "pas trop cher",
        "le moins cher",
        "un truc qui cale",
        "un truc qui remplit",
        "un truc leger",
        "un truc léger",
        "un truc frais",
        "un truc sucre",
        "un truc sucré",
        "un truc sale",
        "un truc salé",
    )

    # Explicit menu/category slang should use grounded menu search.
    if contains_any(
        french_menu_reference_phrases
    ):
        return "menu_search"

    # Informal hunger / preference language should enter the
    # deterministic recommendation path.
    if contains_any(
        french_recommendation_phrases
    ):
        return "recommendation"


    # --------------------------------------------------------
    # CANCEL ORDER
    # --------------------------------------------------------

    if contains_any(
        FAST_CANCEL_PHRASES
    ):
        return "cancel_order"

    # --------------------------------------------------------
    # MODIFY ORDER
    # --------------------------------------------------------

    # Natural conversational modifications must stay on the
    # deterministic order-modification path. These phrases often
    # contain no explicit menu item, so they cannot rely on the
    # normal add/remove keyword lists alone.
    contextual_modify_phrases = (
        # English quantity follow-ups
        "make it ",
        "make that ",
        "make this ",
        "change it to ",
        "change that to ",
        "change this to ",
        "set it to ",
        "set that to ",
        "set this to ",

        # English contextual item references
        "that one",
        "this one",
        "the first one",
        "the second one",
        "the third one",
        "the fourth one",
        "first one",
        "second one",
        "third one",
        "fourth one",
        "remove that",
        "remove this",
        "take off that",
        "take off this",
        "delete that",
        "delete this",

        # French quantity follow-ups
        "mets en ",
        "mets-en ",
        "mets le à ",
        "mets la à ",
        "mets-le à ",
        "mets-la à ",
        "met le à ",
        "met la à ",
        "change la quantité de ",

        # French contextual references
        "celui-là",
        "celui la",
        "celle-là",
        "celle la",
        "celui-ci",
        "celui ci",
        "celle-ci",
        "celle ci",
        "le premier",
        "la première",
        "le deuxième",
        "la deuxième",
        "le second",
        "la seconde",
        "le troisième",
        "la troisième",
        "le quatrième",
        "la quatrième",
        "supprime celui",
        "supprime celle",
        "retire celui",
        "retire celle",
        "enlève celui",
        "enleve celui",
        "enlève celle",
        "enleve celle",
    )

    # --------------------------------------------------------
    # CONTEXTUAL NEW-ORDER REFERENCES
    #
    # Reference words such as "that one" or "the first one"
    # are not modifications by themselves. The action matters.
    #
    # New order:
    #   "I'll take that one"
    #   "give me the first one"
    #   "I want the second one"
    #   "je prends celui-là"
    #
    # Modification:
    #   "remove that one"
    #   "make the first one two"
    #   "supprime le premier"
    #
    # This override comes before contextual_modify_phrases because
    # that tuple intentionally contains the bare reference phrases
    # for the modification resolver.
    # --------------------------------------------------------

    contextual_order_reference_phrases = (
        # English — normalized forms
        "i ll take that",
        "i will take that",
        "i ll have that",
        "i will have that",
        "give me that",
        "i want that",

        "i ll take the first one",
        "i will take the first one",
        "i ll take the second one",
        "i will take the second one",
        "i ll take the third one",
        "i will take the third one",
        "i ll take the fourth one",
        "i will take the fourth one",

        "give me the first one",
        "give me the second one",
        "give me the third one",
        "give me the fourth one",

        "i want the first one",
        "i want the second one",
        "i want the third one",
        "i want the fourth one",

        # French — normalized forms
        "je prends celui la",
        "je prends celle la",

        # Explicit French contextual-order forms using "celui/celle"
        "je prends celui",
        "je prends celle",
        "je prends le premier",
        "je prends la premiere",
        "je prends la première",
        "je prends le deuxieme",
        "je prends le deuxième",
        "je prends la deuxieme",
        "je prends la deuxième",
        "je prends le second",
        "je prends la seconde",
        "je prends le troisieme",
        "je prends le troisième",
        "je prends la troisieme",
        "je prends la troisième",
        "je prends le quatrieme",
        "je prends le quatrième",
        "je prends la quatrieme",
        "je prends la quatrième",
        "je veux celui",
        "je veux celle",
        "donne moi celui",
        "donne moi celle",
        "je prends le premier",
        "je prends la premiere",
        "je prends le deuxieme",
        "je prends la deuxieme",
        "je prends le second",
        "je prends la seconde",
        "je prends le troisieme",
        "je prends la troisieme",
        "je prends le quatrieme",
        "je prends la quatrieme",

        "donne moi celui la",
        "donne moi celle la",

        "je veux celui la",
        "je veux celle la",
        "je veux le premier",
        "je veux la premiere",
        "je veux la première",
        "je veux le deuxieme",
        "je veux le deuxième",
        "je veux la deuxieme",
        "je veux la deuxième",
        "je veux le second",
        "je veux la seconde",
    )

    if contains_any(
        contextual_order_reference_phrases
    ):
        return "order"

    # --------------------------------------------------------
    # CONTEXTUAL NEW-ORDER INTENT
    #
    # Bare references such as "that one", "the first one",
    # "celui-là", etc. also exist in the modification resolver.
    # The customer's action must determine the intent.
    #
    # New order:
    #   "I'll take that one"
    #   "I'll have that"
    #   "give me the first one"
    #   "je prends celui-là"
    #
    # Modification:
    #   "remove that one"
    #   "make the first one two"
    #   "supprime celui-là"
    if contains_any(
        contextual_modify_phrases
    ):
        return "modify_order"

    if contains_any(
        FAST_MODIFY_PHRASES
    ):
        return "modify_order"

    # Common natural-language additions/removals should stay
    # on the fast local path instead of falling through to the LLM.
    modify_prefixes = (
        # English additions
        "add ",
        "add a ",
        "add an ",
        "add some ",
        "add to my order ",
        "i want to add ",
        "i would like to add ",
        "i'd like to add ",
        "please add ",
        "actually add ",

        # English removals
        "remove ",
        "remove a ",
        "remove an ",
        "take off ",
        "take out ",
        "delete ",
        "actually remove ",
        "actually take off ",
        "please remove ",

        # French additions/removals
        "enlève ",
        "enleve ",
        "retire ",
        "supprime ",
        "ajoute ",
        "ajouter ",
        "retirer ",
        "supprimer ",
    )

    # Conversational prefixes commonly placed before a real
    # modification request:
    #   "wait remove the lemonade"
    #   "actually remove the fries"
    #   "hold on add a coke"
    #   "wesh enlève la lemonade"
    #   "frère ajoute une pizza"
    #
    # These prefixes carry conversational style, not intent.
    conversational_modify_prefixes = (
        "wait ",
        "wait a sec ",
        "wait a second ",
        "hold on ",
        "actually ",
        "frère ",
        "frere ",
        "frérot ",
        "frerot ",
        "bro ",
        "brother ",
        "fam ",
        "gang ",
        "twin ",
        "twan ",
        "wesh ",
        "wech ",
        "yo ",
        "yoo ",
        "ayy ",
        "hey ",
        "salut ",
        "slt ",
    )

    # Direct modification.
    if text.startswith(modify_prefixes):
        return "modify_order"

    # Modification with a conversational lead-in.
    stripped_modify_text = text
    changed = True
    while changed:
        changed = False
        for prefix in conversational_modify_prefixes:
            if stripped_modify_text.startswith(prefix):
                stripped_modify_text = stripped_modify_text[len(prefix):].strip()
                changed = True
                break

    if stripped_modify_text.startswith(modify_prefixes):
        return "modify_order"

    if (
        "remove " in text
        and " from my order" in text
    ):
        return "modify_order"

    # --------------------------------------------------------
    # EXPLICIT QUANTITY + NOUN ORDER
    # --------------------------------------------------------
    #
    # Short WhatsApp orders such as:
    #   "2 margaritas stp"
    #   "2 pizzas"
    #   "three lemonades please"
    #   "2 attieke"
    #
    # should not need an LLM classification round. The product word
    # is NOT listed here: this classifier has no access to the menu
    # and must not carry one restaurant's products, so it only
    # requires a quantity followed by a word. The menu-aware
    # extractor stays authoritative for whether that word is actually
    # a product of this business.
    #
    # A question is never an order, so an availability question such
    # as "do you have 2 pizzas?" is excluded here.
    #
    # This is intentionally narrow: a number by itself is NOT
    # enough to classify something as an order.
    #
    # The indefinite articles are excluded here even though the
    # order grammar reads "a lemonade" as one lemonade. In English
    # "a" is an article far more often than it is a quantity, so
    # using it as order evidence turned "I have a question", "it
    # was a great meal" and "i want a refund" into orders.
    explicit_quantity_order = False

    if not looks_like_question(message):
        explicit_quantity_order = bool(
            re.search(
                r"\b(?:\d+|"
                + "|".join(
                    sorted(
                        (
                            word
                            for word in NUMBER_WORDS
                            if word not in INDEFINITE_ARTICLES
                        ),
                        key=len,
                        reverse=True,
                    )
                )
                + r")\b\s+\w",
                text,
                re.IGNORECASE,
            )
        )

    if explicit_quantity_order:
        return "order"

    # --------------------------------------------------------
    # MENU SEARCH
    # --------------------------------------------------------
    #
    # The full-menu decision is made by the one canonical helper, not
    # by an English-only phrase list that could disagree with the
    # multilingual list tool_search_menu() used. Before this, a
    # French request such as "Bonjour, je voudrais voir le menu."
    # only classified as menu_search by accident, because the word
    # "menu" happened to appear in the text, and several equally valid
    # French phrasings fell through to the model instead.

    if contains_any(
        FAST_MENU_PHRASES
    ) or is_full_menu_request(
        message
    ):
        return "menu_search"

    # --------------------------------------------------------
    # RESTAURANT INFORMATION
    # --------------------------------------------------------

    if contains_any(
        FAST_RESTAURANT_INFO_PHRASES
    ):
        return "restaurant_info"

    # --------------------------------------------------------
    # ORDER INTENT
    # --------------------------------------------------------

    if (
        contains_any(FAST_GENERIC_ORDER_PHRASES)
        and not contains_any(FAST_FOOD_PATTERNS)
    ):
        return "chat"

    has_order_phrase = (
            any(phrase in text for phrase in FAST_ORDER_PHRASES)
            or any(phrase in text for phrase in FAST_FRENCH_ORDER_PHRASES)
        )

    has_food = contains_any(
        FAST_FOOD_PATTERNS
    )

    if has_order_phrase and has_food:
        return "order"

    # An explicit order verb followed by a specific item is an
    # order even when this classifier cannot recognise the item
    # as food. The classifier has no menu, so it must not decide
    # that an unknown noun is not orderable: the menu-aware
    # extractor is authoritative for that and reports unknown
    # items honestly. What must never be treated as an order is
    # an order verb with nothing to order ("i want to pay",
    # "i want to cancel"), which is handled above and below.
    if (
        has_order_phrase
        and not looks_like_question(message)
        and has_specific_item_after_order_phrase(text)
    ):
        return "order"

    # --------------------------------------------------------
    # RECOMMENDATION INTENT
    # --------------------------------------------------------

    if contains_any(
        FAST_RECOMMENDATION_PHRASES_FULL
    ):
        return "recommendation"

    # --------------------------------------------------------
    # CHAT
    # --------------------------------------------------------

    if (
        text in FAST_CHAT_PHRASES
        or any(
            text.startswith(
                phrase + " "
            )
            for phrase in FAST_CHAT_PHRASES
        )
    ):
        return "chat"

    # --------------------------------------------------------
    # FALLBACK ORDER DETECTION
    # --------------------------------------------------------

    has_fallback_food = contains_any(
        FAST_FALLBACK_FOOD_PATTERNS
    )

    has_order_verb = contains_any(
        FAST_ORDER_VERBS
    )

    if has_fallback_food and has_order_verb:
        return "order"

    return None


# ============================================================
# AI INTENT CLASSIFICATION FALLBACK
# ============================================================

def classify_message(
    provider,
    message,
):
    """
    LLM fallback classifier used only when the fast
    local classifier cannot determine the intent.
    """

    prompt = f"""
Classify this restaurant customer message.

CUSTOMER MESSAGE:
{message}

Return exactly ONE category:

chat
off_topic
order
modify_order
cancel_order
menu_search
restaurant_info
recommendation
support

LANGUAGE UNDERSTANDING:
The customer may use informal French, Argot, Verlan, WhatsApp/SMS shorthand,
phonetic spelling, abbreviations, emojis, or mixed French-English.

Interpret these naturally rather than literally.

Examples:
- "bouffe", "bouffer", "graille" → food / eat
- "j'ai la dalle", "j'ai faim" → hungry
- "téma", "tema", "mate", "mater" → look / referring attention to something
- "reuf", "frérot", "frero", "bro" → friend / brother
- "meuf", "keum" → person, with meaning determined by context
- "chelou", "zarbi" → strange / unusual
- "relou" → annoying
- "vénère", "venere" → angry / annoyed
- "teuf" → party
- "tof" → photo
- "fric", "thune", "oseille", "blé" → money
- "flemme" → don't feel like it
- "kiffer", "kiff" → really like / enjoy
- "grave", "de ouf", "carrément" → strong emphasis or agreement
- "c'est carré", "c'est carre" → sorted / good / okay
- "ça régale", "ca regale" → strong positive reaction to food or experience
- "tkt", "tqt" → don't worry
- "vasy", "vazy", "vas-y" → go ahead / continue
- "wesh", "wech" → informal greeting or conversational expression
- "c koi", "koi", "pk", "pq", "jsp", "jpp", "stp", "svp", "cmt",
  "vrm", "bcp", "mtn" → common French texting shorthand.

IMPORTANT:
- Do not mechanically replace slang words.
- Interpret the whole sentence and conversation.
- Slang can have different meanings depending on context.
- Do not classify a message as an order merely because it contains a food-related
  slang word.
- Preserve the customer's actual intent.
- Never let slang interpretation override confirmed menu, price, availability,
  order, or payment data.

RESTAURANT-SLANG INTENT PATTERNS:

Understand informal French restaurant messages semantically.

MENU / BROWSING:
- "c koi comme bouffe ?" means "what kind of food do you have?"
- "t'as quoi en bouffe ?" means "what food do you have?"
- "c quoi les pizzas ?" means "what pizzas do you have?"
- "tema les pizzas" / "mate les pizzas" means the customer wants to look at
  or know about the pizzas.
- "c quoi le bail avec les glaces ?" means the customer is asking about the
  ice cream options.
- "wesh c koi les tarifs ?" means the customer is asking about prices/menu pricing.
- "la bouffe au poulet" can mean the customer is asking for food/menu items
  involving chicken; use menu_search unless the message clearly places an order.

RECOMMENDATION:
- "jveux un truc pas cher" means the customer wants a cheap option/recommendation.
- "j'ai la dalle frère" means the customer is hungry; this can be recommendation
  intent when they are asking what to eat, but hunger alone is not an order.
- "j'ai la dalle, balance les pizzas" means the customer wants pizza options;
  interpret this as a menu/recommendation request unless a specific item is selected.
- "balance un truc", "propose un truc", "tu me conseilles quoi" and similar
  expressions indicate recommendation when the customer has not selected a
  specific menu item.

ORDER:
- Treat slang as an order only when the customer clearly selects a specific
  restaurant item, quantity, or combination.
- "mets-moi deux [specific item]", "je prends [specific item]",
  "balance [specific item]" can be an order.
- "bouffe", "pizza", "burger", etc. by themselves do NOT prove that a specific
  menu item was selected.
- If the customer uses a vague food expression with no identifiable menu item,
  prefer menu_search or recommendation rather than inventing an order.

SUPPORT / ACCOUNT TOPICS:
- "i want a refund", "i want my money back", "you charged me twice" are
  support intent, never order intent. The agent must not promise a refund.
- "i need a receipt", "send me the invoice", "la facture" are support intent.
- "how do i pay", "can i pay by card", "do you take mobile money" are
  payment-method questions: support intent, not order intent.
- "can i speak to the manager", "call me back", "parler a quelqu un" are
  human-handoff requests: support intent.
- "my order was wrong", "the order never arrived" are order-problem reports:
  support intent.
- Do not classify these as order intent just because they contain words like
  "order", "i want", or a payment term.

CASUAL REACTIONS:
- "ça régale", "c'est carré", "grave", "de ouf" can be feedback or chat depending
  on the surrounding message.
- A short reaction such as "téma ça" without an explicit restaurant question
  should remain chat unless conversation/image context establishes another intent.

WHATSAPP / PHONETIC SPELLING:
- Understand forms such as "jveux", "jvoudrais", "jprends", "c koi", "c quoi",
  "t'as", "tas", "y'a", "ya", "pk", "pq", "jsp", "stp", "vrm", "bcp", "mtn",
  missing apostrophes, missing accents, repeated letters, and casual punctuation.
- Normalize the meaning mentally; do not require standard French spelling.
- Mixed French-English messages should be classified by intent, not by the
  presence of one English word.
- Emojis and informal punctuation may express tone but should not override the
  actual restaurant intent.

ENGLISH INFORMAL / SLANG UNDERSTANDING:

The customer may also use highly casual English, internet slang, regional
informal speech, phonetic spelling, shortened words, texting abbreviations,
friendly address terms, or playful expressions.

Examples:
- "whatcha got?" / "what you got?" → what is available
- "what y'all got?" / "what do y'all have?" → what is available
- "what you got cooking?" / "what y'all got cooking?" → what food/menu is available
- "what's cooking?" → what food/options are available when restaurant context applies
- "gimme" / "gimme a" → give me
- "lemme get" / "let me get" → order when followed by a specific item
- "ima get" / "I'ma get" → intention to order when a specific item is selected
- "boutta order" / "about to order" → ordering intent when the item is clear
- "grab me" / "grab us" → order request when specific items are named
- "hook me up with" → order request when a specific item is named
- "hit me with" → can mean order or request depending on context
- "put me on" → recommendation or menu discovery depending on context
- "put me on to something good" → recommendation
- "what's good?" → recommendation or menu search depending on context
- "what's fire?" / "what's bussin?" → recommendation or menu search
- "that looks fire" / "looks mad good" → positive food reaction
- "that's fire" / "fireee" → positive reaction unless clearly asking for options
- "bro", "bruh", "twin", "twan", "gang", "fam", "my guy", "my man" → casual
  forms of address; they do not change the underlying restaurant intent
- "yo", "yoo", "ayy", "hey yo" → casual greeting/opening
- "lol", "lmao", "lmfao", "haha", "😭", "😂" → laughter/tone markers
- "idk" → I don't know
- "idc" → I don't care
- "imo" → in my opinion
- "imho" → in my humble opinion
- "ngl" → not gonna lie
- "fr" → for real
- "rn" → right now
- "asap" → as soon as possible
- "wyd" → what are you doing
- "wya" → where are you
- "bc" / "cuz" / "coz" → because
- "tho" → though
- "pls" / "plz" → please
- "u" / "ur" / "r" → you / your / are
- "ppl" → people
- "btw" → by the way
- "tbh" → to be honest
- "smth" / "sth" → something
- "rn" / "rn tho" → right now / right now though

ENGLISH RESTAURANT-SLANG INTENT PATTERNS:

MENU / BROWSING:
- "yo what y'all got?" means the customer wants to know what is available.
- "whatcha got cooking?" means the customer is asking about available food.
- "what you got for wings?" means the customer wants wing/menu options.
- "what's good here?" can mean menu discovery or recommendation depending on context.
- "lemme see what y'all got" means menu browsing.
- "show me what you got" means menu browsing unless the context clearly means
  something else.

RECOMMENDATION:
- "idk what to get lol" means recommendation.
- "what should I get?" means recommendation.
- "what's good?" can mean recommendation when the customer is choosing food.
- "put me on to something good" means recommendation.
- "what's fire here?" means recommendation/menu discovery.
- "I'm hungry lol" means recommendation only when the customer is asking or
  implying that they want help choosing; hunger alone is not an order.

ORDER:
- "lemme get two Margheritas" is an order because a specific item and quantity
  are identified.
- "gimme a burger" is an order when that item exists in the grounded menu.
- "hook me up with a Coke" is an order when the menu contains that item.
- "I'll take that one" is an order/reference request when conversation context
  identifies the item.
- "gimme some food" is NOT enough to invent an order item.
- "grab me two" is NOT enough without an identifiable item or contextual reference.

CASUAL REACTIONS:
- "lol", "lmao", "that's fire", "that's crazy", "looks good", "looks fire",
  "bussin", and similar expressions may be chat/feedback depending on context.
- Do not interpret laughter or slang as an order.
- "twin", "bro", "gang", etc. are address/style markers, not restaurant entities.

BILINGUAL / MIXED SLANG:
- A customer may switch between French and English naturally within one message.
- Examples include "wesh bro", "jveux some pizza", "yo frérot t'as quoi?",
  "mdr that's fire", or "ngl c'est carré".
- Determine the actual intent from the complete message.
- Do not classify based only on which language has more words.
- Do not translate the customer's wording mechanically before understanding it.

CONVERSATIONAL REGISTER:
- Detect whether the customer's wording is formal, neutral, casual, slang-heavy,
  playful, abbreviated, or mixed.
- Register is separate from intent.
- Never let casual wording change the business meaning.
- Do not assume every slang expression should be mirrored in the response.

AMBIGUITY:
- If a message could reasonably mean either browsing/recommendation or ordering,
  choose the category supported by the customer's explicit wording.
- Do not invent a menu item to force an order classification.
- Use the conversation context when available.

CATEGORY RULES:

chat:
Greetings, thanks, acknowledgements, or natural
restaurant-related conversation.

off_topic:
Anything unrelated to the restaurant, menu, food,
drinks, ordering, delivery, pickup, payment,
location, hours, or restaurant customer service.

order:
The customer clearly wants specific food or drinks.

modify_order:
The customer wants to change an existing order.

cancel_order:
The customer wants to cancel an existing order.

menu_search:
The customer wants to see, browse, or search the menu.

restaurant_info:
The customer asks about hours, delivery,
address, phone number, or other restaurant information.

recommendation:
The customer asks what they should eat, what is good,
or asks for recommendations.

Return ONLY the category name.
"""

    try:

        result = provider.generate(
            prompt,
            temperature=0,
            max_tokens=50,
        )

        result = normalize_text(
            result
        ).replace(
            "`",
            "",
        ).strip()

        # Handle occasional punctuation from the model.
        result = result.rstrip(
            ".,:;!?"
        ).strip()

        valid_categories = {
            "chat",
            "off_topic",
            "order",
            "modify_order",
            "cancel_order",
            "menu_search",
            "restaurant_info",
            "recommendation",
            "support",
            "feedback",
        }

        if result in valid_categories:
            return result

        logger.warning(
            "Unexpected AI classification result: %r",
            result,
        )

        return "chat"

    except Exception:

        logger.exception(
            "AI intent classification failed."
        )

        return "chat"

# ============================================================
# PENDING ORDER QUANTITY FOLLOW-UP
# ============================================================

def update_pending_order_quantity(
    business_id,
    phone,
    message,
):
    """
    Handle quantity-only follow-ups for an existing
    pending order preview.

    Supports:
    - "make it 2"
    - "make it two"
    - "make it 2 lemonades"
    - "make it two lemonades"
    - "change it to 3 pizzas"
    - "set 4 lemonades"
    - French equivalents such as "mets 3 limonades"

    Item-qualified requests modify only the specified item.
    """

    from models.customer import Customer
    from models.pending_order import PendingOrder
    from services.ai import order_interpreter
    from services.ai.order_extractor import load_available_menu

    # --------------------------------------------------------
    # ONE INTERPRETATION, NO LOCAL PREFIX TABLES
    #
    # The same grammar that reads a new order reads a quantity change,
    # so "make it 2", "set 4 lemonades", "change it to 3 pizzas" and
    # "mets 3 limonades" are all understood by the same code, in
    # either language, and a quantity of zero is rejected here instead
    # of being clamped to one further down.
    # --------------------------------------------------------

    menu_items = load_available_menu(
        business_id
    )

    interpretation = order_interpreter.interpret_order_message(
        message,
        business_id=business_id,
        menu_items=menu_items,
    )

    if not _is_quantity_assignment(interpretation):
        return None

    # --------------------------------------------------------
    # FIND CUSTOMER
    # --------------------------------------------------------

    customer = (
        Customer.query
        .filter_by(
            business_id=business_id,
            phone=phone,
        )
        .first()
    )

    if not customer:
        return None

    # --------------------------------------------------------
    # FIND PENDING PREVIEW
    # --------------------------------------------------------

    preview = (
        PendingOrder.query
        .filter_by(
            business_id=business_id,
            customer_id=customer.id,
            status="pending",
        )
        .order_by(
            PendingOrder.id.desc()
        )
        .first()
    )

    if not preview:
        return None

    # --------------------------------------------------------
    # LOAD ITEMS
    # --------------------------------------------------------

    try:

        items = json.loads(
            preview.items_json
        )

    except (
        json.JSONDecodeError,
        TypeError,
    ):

        return None

    if not isinstance(items, list) or not items:
        return None

    # --------------------------------------------------------
    # WHICH ITEM, AND HOW MANY
    # --------------------------------------------------------
    #
    # An item-qualified request ("set 4 lemonades") targets that item.
    # A bare quantity ("make it two") targets the most recently added
    # line, which is the item the customer is looking at.

    resolution = (
        order_interpreter.resolve_interpretation(
            interpretation,
            business_id,
            menu_items=menu_items,
        )
    )

    if interpretation.unmatched and not resolution.lines:
        return _pending_order_unresolved_response(
            resolution,
            "I couldn't identify the item "
            "and quantity.",
            message,
        )

    requested_name = None
    quantity = None

    for line in resolution.lines:
        requested_name = clean_text(
            line.menu.name or ""
        )
        quantity = line.quantity
        break

    if quantity is None:
        for candidate in interpretation.items:
            if candidate.reference:
                quantity = candidate.quantity
                break

    if not quantity or quantity < 1:
        return None

    target = None

    if requested_name:
        for item in items:

            if not isinstance(item, dict):
                continue

            item_name = clean_text(
                item.get("name") or ""
            )

            if item_name.lower() == requested_name.lower():
                target = item
                break

    else:
        # A quantity-only follow-up applies to the most recently
        # added item.
        target = items[-1]

    if not isinstance(target, dict):
        return None

    # --------------------------------------------------------
    # APPLY THE NEW QUANTITY
    # --------------------------------------------------------

    try:

        unit_price = float(
            target.get(
                "price",
                0,
            )
            or 0
        )

    except (
        TypeError,
        ValueError,
    ):

        return None

    target["quantity"] = quantity

    target["subtotal"] = (
        unit_price * quantity
    )

    # --------------------------------------------------------
    # RECALCULATE TOTAL
    # --------------------------------------------------------

    total = 0.0

    for item in items:

        if not isinstance(
            item,
            dict,
        ):
            continue

        try:

            item_quantity = max(
                1,
                int(
                    item.get(
                        "quantity",
                        1,
                    )
                    or 1
                ),
            )

            item_price = float(
                item.get(
                    "price",
                    0,
                )
                or 0
            )

        except (
            TypeError,
            ValueError,
        ):

            continue

        item["quantity"] = (
            item_quantity
        )

        item["subtotal"] = (
            item_price
            * item_quantity
        )

        total += (
            item["subtotal"]
        )

    # --------------------------------------------------------
    # SAVE
    # --------------------------------------------------------

    preview.items_json = json.dumps(
        items,
        ensure_ascii=False,
    )

    preview.total_price = float(
        total
    )

    db.session.commit()

    # --------------------------------------------------------
    # BUILD RESPONSE
    # --------------------------------------------------------

    lines = [
        "Your updated order:",
        "",
    ]

    for item in items:

        if not isinstance(
            item,
            dict,
        ):
            continue

        name = clean_text(
            item.get("name")
            or "Item"
        )

        item_quantity = item.get(
            "quantity",
            1,
        )

        lines.append(
            f"• *{name}* × "
            f"{item_quantity}"
        )

    lines.extend([
        "",
        f"Total: {total:,.0f} FCFA",
        "",
        "Please confirm your order.",
    ])

    lines = translate_order_preview_for_customer(
        lines,
        CUSTOMER_LANGUAGE.get(),
        provider=None,
    )

    return {
        "type": "response",
        "message": customer_response(
            "\n".join(lines),
            message,
        ),
    }

def _is_quantity_assignment(interpretation):
    """
    Whether an interpretation is an absolute quantity change.

    Two shapes qualify, and only two:

    * an explicit assignment verb ("make it 3", "set 4 lemonades",
      "mets la quantite a deux"), and
    * a message that carries nothing but a quantity ("two please",
      "i will have two").

    Anything else, including a question, belongs to another handler.
    This is the single definition of the turn, shared by the cheap
    pre-check in the WhatsApp entry point and by the database-backed
    handler, so the two can never disagree.
    """

    from services.ai import order_interpreter

    if interpretation.is_question:
        return False

    if not interpretation.items:
        return False

    if (
        interpretation.operation
        == order_interpreter.OPERATION_SET
    ):
        return True

    return all(
        candidate.reference
        or not candidate.candidate
        for candidate in interpretation.items
    )


def _pending_order_menu_rows(
    menu_items,
    names,
):
    """
    The menu rows the resolver named, in database order.

    The resolver hands back product names, never row objects, so the
    rows are looked up again here. Only rows of the business that was
    queried can match, which keeps the options list inside the current
    tenant.
    """

    wanted = {
        str(name or "").strip().lower()
        for name in names or ()
        if name
    }

    if not wanted:
        return []

    return [
        item
        for item in menu_items or ()
        if str(
            getattr(item, "name", "") or ""
        ).strip().lower() in wanted
    ]


def looks_like_quantity_assignment(message):
    """
    Whether a message is a quantity change, decided without touching
    the database.

    Used by the WhatsApp entry point to decide whether the
    database-backed quantity handler is worth calling at all. The
    decision is made by the canonical grammar, never by a private
    regex table.
    """

    from services.ai import order_interpreter

    try:

        interpretation = (
            order_interpreter.interpret_order_message(
                message,
            )
        )

    except Exception:

        logger.exception(
            "Quantity follow-up classification failed."
        )

        return False

    return _is_quantity_assignment(interpretation)


def _resolve_pending_order_request(
    business_id,
    message,
    operation,
    menu_items,
):
    """
    Resolve a pending-order modification with the canonical
    interpreter.

    The modification layer and the new-order layer therefore share one
    reading of the customer's words and one resolver, so "add 2
    lemonades" can never mean a different product depending on which
    entry point handled the turn.
    """

    from services.ai import order_interpreter

    return order_interpreter.interpret_and_resolve(
        message,
        business_id,
        operation=operation,
        menu_items=menu_items,
        allowed_operations=(operation,),
    )


def _resolution_lines_as_items(resolution):
    """
    The resolved lines in the shape the pending-order arithmetic
    already consumes.
    """

    return [
        {
            "name": line.menu.name,
            "quantity": line.quantity,
            "price": line.price,
            "subtotal": line.subtotal,
        }
        for line in resolution.lines
    ]


def _pending_order_unresolved_response(
    resolution,
    fallback_message,
    message,
):
    """
    Answer a modification the resolver refused to guess.

    An ambiguity is reported with the products it could have been, so
    the customer picks instead of the system choosing. A rejected
    quantity ("make it 0") is reported as such and never applied.
    """

    from services.ai import order_interpreter

    for entry in resolution.unmatched:

        if (
            entry.reason
            != order_interpreter.REASON_AMBIGUOUS
        ):
            continue

        if not entry.options:
            continue

        return {
            "type": "response",
            "message": customer_response(
                (
                    "Which %s did you mean: %s?"
                    % (
                        entry.candidate,
                        ", ".join(entry.options),
                    )
                ),
                message,
            ),
        }

    for entry in resolution.unmatched:

        if (
            entry.reason
            == order_interpreter.REASON_INVALID_QUANTITY
        ):
            return {
                "type": "response",
                "message": customer_response(
                    (
                        "I can't set the quantity of %s to "
                        "that. How many would you like?"
                        % entry.candidate
                    ),
                    message,
                ),
            }

    unmatched = resolution.unmatched_candidates

    if unmatched:

        return {
            "type": "response",
            "message": customer_response(
                (
                    "I couldn't find %s on the menu."
                    % ", ".join(unmatched)
                ),
                message,
            ),
        }

    return {
        "type": "response",
        "message": customer_response(
            fallback_message,
            message,
        ),
    }


def _max_item_quantity():
    """
    The per-line quantity ceiling the rest of the system enforces.

    Imported lazily because order_executor imports this module's
    helpers, so a module-level import would be circular.
    """

    from services.ai.order_executor import MAX_ITEM_QUANTITY

    return MAX_ITEM_QUANTITY


def modify_pending_order(
    business_id,
    phone,
    message,
    language,
    turn_message_id=None,
):
    """
    Modify an existing pending order preview locally with optimistic locking.

    Supports straightforward add-item, remove-item, and set-quantity requests
    without creating a real Order or calling the LLM.

    turn_message_id is the raw inbound WhatsApp message id. When it
    is present, the additive "add" branch and the subtractive
    "remove" branch are both claimed against the turn effect ledger
    so a replayed delivery of the same message cannot apply the same
    delta twice. The absolute "set quantity" branch is idempotent by
    construction and stays unguarded. When it is None the caller is
    not a WhatsApp turn and the previous arithmetic is unchanged.

    Uses revision-based optimistic locking on PendingOrder to prevent
    lost updates when multiple turns arrive concurrently.
    """

    from models.customer import Customer
    from models.pending_order import PendingOrder
    from database.db import db
    from services.ai.order_extractor import extract_order

    from services.ai import order_interpreter
    from services.ai.order_extractor import load_available_menu
    from services.ai.order_text import (
        detect_operation,
        merge_contractions,
        strip_conversational_prefixes,
        tokenize,
    )

    # --------------------------------------------------------
    # ONE GRAMMAR FOR THE OPERATION
    #
    # The same vocabulary the new-order path uses decides what this
    # turn does: add, remove or set an absolute quantity. Natural
    # WhatsApp lead-ins ("frere", "bro", "wesh", "salut") are style,
    # not operation, so they are removed first.
    # --------------------------------------------------------

    tokens = strip_conversational_prefixes(
        merge_contractions(
            tokenize(message)
        )
    )

    if not tokens:
        return None

    operation, _remainder, _prefix = detect_operation(
        tokens
    )

    if operation not in (
        order_interpreter.OPERATION_ADD,
        order_interpreter.OPERATION_REMOVE,
        order_interpreter.OPERATION_SET,
    ):
        return None

    is_add = (
        operation == order_interpreter.OPERATION_ADD
    )
    is_remove = (
        operation == order_interpreter.OPERATION_REMOVE
    )
    is_set_quantity = (
        operation == order_interpreter.OPERATION_SET
    )

    menu_items = load_available_menu(
        business_id
    )

    # --------------------------------------------------------
    # FIND CUSTOMER
    # --------------------------------------------------------

    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=phone,
    ).first()

    if not customer:
        return None

    # --------------------------------------------------------
    # OPTIMISTIC LOCKING RETRY LOOP
    # --------------------------------------------------------
    #
    # Read the preview, apply mutations, then CAS update with revision.
    # Retry on conflict (another writer won). Max 3 retries.
    # --------------------------------------------------------

    max_retries = 3

    for attempt in range(max_retries):
        # Find the latest pending preview.
        preview = (
            PendingOrder.query
            .filter_by(
                business_id=business_id,
                customer_id=customer.id,
                status="pending",
            )
            .order_by(
                PendingOrder.id.desc()
            )
            .first()
        )

        if not preview:
            return None

        # Load existing items.
        try:
            items = json.loads(preview.items_json)
        except (json.JSONDecodeError, TypeError):
            return {
                "type": "response",
                "message": customer_response(
                    "I couldn't read your pending order.",
                    message,
                ),
            }

        if not isinstance(items, list):
            items = []

        expected_revision = preview.revision
        should_write = True

        # ========================================================
        # ADD ITEM
        # ========================================================

        if is_add:
            resolution = _resolve_pending_order_request(
                business_id,
                message,
                operation,
                menu_items,
            )

            new_items = _resolution_lines_as_items(resolution)

            if not new_items:
                return _pending_order_unresolved_response(
                    resolution,
                    "I couldn't identify the item you want to add.",
                    message,
                )

            add_contributed = False

            for new_item in new_items:
                if not isinstance(new_item, dict):
                    continue

                new_name = clean_text(new_item.get("name") or "")
                if not new_name:
                    continue

                try:
                    new_quantity = max(1, int(new_item.get("quantity", 1) or 1))
                    new_price = float(new_item.get("price", 0) or 0)
                except (TypeError, ValueError):
                    continue

                # Turn-level idempotency claim.
                if not claim_turn_effect(
                    turn_message_id,
                    build_order_preview_item_effect_key(new_name),
                ):
                    continue

                add_contributed = True

                existing = None
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    existing_name = clean_text(item.get("name") or "")
                    if existing_name.lower() == new_name.lower():
                        existing = item
                        break

                if existing:
                    try:
                        current_quantity = max(1, int(existing.get("quantity", 1) or 1))
                    except (TypeError, ValueError):
                        current_quantity = 1

                    if (
                        current_quantity + new_quantity
                        > _max_item_quantity()
                    ):
                        add_contributed = False

                        continue

                    existing["quantity"] = current_quantity + new_quantity
                    existing["price"] = new_price
                    existing["subtotal"] = new_price * existing["quantity"]
                else:
                    items.append({
                        "name": new_name,
                        "quantity": new_quantity,
                        "price": new_price,
                        "subtotal": new_price * new_quantity,
                    })

            if not add_contributed:
                should_write = False

        # ========================================================
        # REMOVE ITEM
        # ========================================================

        elif is_remove:
            resolution = _resolve_pending_order_request(
                business_id,
                message,
                operation,
                menu_items,
            )

            requested_items = _resolution_lines_as_items(resolution)

            if not requested_items:
                return _pending_order_unresolved_response(
                    resolution,
                    "I couldn't identify the item you want to remove.",
                    message,
                )

            remove_contributed = False

            for requested in requested_items:
                if not isinstance(requested, dict):
                    continue

                requested_name = clean_text(requested.get("name") or "")
                if not requested_name:
                    continue

                try:
                    remove_quantity = max(1, int(requested.get("quantity", 1) or 1))
                except (TypeError, ValueError):
                    remove_quantity = 1

                target = None
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    item_name = clean_text(item.get("name") or "")
                    if item_name.lower() == requested_name.lower():
                        target = item
                        break

                if not target:
                    return {
                        "type": "response",
                        "message": customer_response(
                            f"I couldn't find '{requested_name}' in your pending order.",
                            message,
                        ),
                    }

                # Turn-level idempotency claim.
                if not claim_turn_effect(
                    turn_message_id,
                    build_remove_item_from_preview_effect_key(
                        requested_name, remove_quantity
                    ),
                ):
                    continue

                remove_contributed = True

                try:
                    current_quantity = max(1, int(target.get("quantity", 1) or 1))
                except (TypeError, ValueError):
                    current_quantity = 1

                remaining_quantity = current_quantity - remove_quantity

                if remaining_quantity <= 0:
                    items.remove(target)
                else:
                    target["quantity"] = remaining_quantity
                    try:
                        price = float(target.get("price", 0) or 0)
                    except (TypeError, ValueError):
                        price = 0.0
                    target["subtotal"] = price * remaining_quantity

            if not remove_contributed:
                should_write = False

        # ========================================================
        # SET QUANTITY
        # ========================================================

        elif is_set_quantity:
            resolution = _resolve_pending_order_request(
                business_id,
                message,
                operation,
                menu_items,
            )

            requested_items = _resolution_lines_as_items(resolution)

            if not requested_items and items:
                reference = clean_text(items[-1].get("name") or "")
                if reference:
                    resolution = order_interpreter.interpret_and_resolve(
                        message,
                        business_id,
                        operation=operation,
                        menu_items=menu_items,
                        reference_candidate=reference,
                        allowed_operations=(operation,),
                    )
                    requested_items = _resolution_lines_as_items(resolution)

            if not requested_items:
                return _pending_order_unresolved_response(
                    resolution,
                    "I couldn't identify the item and quantity.",
                    message,
                )

            for requested in requested_items:
                if not isinstance(requested, dict):
                    continue

                requested_name = clean_text(requested.get("name") or "")
                if not requested_name:
                    continue

                try:
                    requested_quantity = max(1, int(requested.get("quantity", 1) or 1))
                except (TypeError, ValueError):
                    continue

                if requested_quantity > _max_item_quantity():
                    # Refuse rather than clamp. A silent clamp turns
                    # "make that 500" into "make that 99", which is an
                    # order the customer never asked for.
                    return {
                        "type": "response",
                        "message": customer_response(
                            "The most I can order of one item is "
                            f"{_max_item_quantity()}. I left your order "
                            "unchanged.",
                            message,
                        ),
                    }

                target = None
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    item_name = clean_text(item.get("name") or "")
                    if item_name.lower() == requested_name.lower():
                        target = item
                        break

                if not target:
                    return {
                        "type": "response",
                        "message": customer_response(
                            f"I couldn't find '{requested_name}' in your pending order.",
                            message,
                        ),
                    }

                try:
                    price = float(target.get("price", 0) or 0)
                except (TypeError, ValueError):
                    price = 0.0

                target["quantity"] = requested_quantity
                target["price"] = price
                target["subtotal"] = price * requested_quantity

        # --------------------------------------------------------
        # EMPTY ORDER
        # --------------------------------------------------------
        if not items and should_write:
            # CAS update to cancelled status.
            updated = PendingOrder.query.filter(
                PendingOrder.id == preview.id,
                PendingOrder.revision == expected_revision,
            ).update(
                {
                    PendingOrder.items_json: json.dumps(items, ensure_ascii=False),
                    PendingOrder.total_price: 0.0,
                    PendingOrder.status: "cancelled",
                    PendingOrder.revision: PendingOrder.revision + 1,
                },
                synchronize_session=False,
            )
            if not updated:
                # The snapshot was stale. Roll back any turn-effect
                # reservation made during this attempt before retrying.
                db.session.rollback()

                if attempt == max_retries - 1:
                    return {
                        "type": "response",
                        "message": customer_response(
                            "The order preview was modified concurrently. Please retry.",
                            message,
                        ),
                    }

                continue

            db.session.commit()

            return {
                "type": "response",
                "message": customer_response(
                    "Your pending order is now empty.",
                    message,
                ),
            }

        # --------------------------------------------------------
        # RECALCULATE TOTAL
        # --------------------------------------------------------
        total = 0.0
        for item in items:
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
            total += item["subtotal"]

        # --------------------------------------------------------
        # SAVE WITH OPTIMISTIC CAS
        # --------------------------------------------------------
        if should_write:
            updated = PendingOrder.query.filter(
                PendingOrder.id == preview.id,
                PendingOrder.revision == expected_revision,
            ).update(
                {
                    PendingOrder.items_json: json.dumps(items, ensure_ascii=False),
                    PendingOrder.total_price: float(total),
                    PendingOrder.revision: PendingOrder.revision + 1,
                },
                synchronize_session=False,
            )

            if not updated:
                # The snapshot was stale. Roll back the turn-effect
                # reservation too, so the retry can legitimately
                # claim and apply this same turn on fresh state.
                db.session.rollback()

                if attempt == max_retries - 1:
                    return {
                        "type": "response",
                        "message": customer_response(
                            "The order preview was modified concurrently. Please retry.",
                            message,
                        ),
                    }

                continue

            # Commit the turn-effect ledger row and the business
            # mutation together.
            db.session.commit()

            # Success! Build response.
            lines = ["Your updated order:", ""]
            for item in items:
                if not isinstance(item, dict):
                    continue
                name = clean_text(item.get("name") or "Item")
                quantity = item.get("quantity", 1)
                lines.append(f"• *{name}* × {quantity}")

            lines.extend([
                "",
                f"Total: {total:,.0f} FCFA",
                "",
                "Please confirm your order.",
            ])

            lines = translate_order_preview_for_customer(
                lines,
                language,
                provider=None,
            )

            return {
                "type": "response",
                "message": customer_response(
                    "\n".join(lines),
                    message,
                ),
            }

            # CAS failed, retry.
            if attempt == max_retries - 1:
                return {
                    "type": "response",
                    "message": customer_response(
                        "The order preview was modified concurrently. Please retry.",
                        message,
                    ),
                }
            continue

        # should_write is False: turn contributed nothing (all claims lost).
        # Re-read fresh state for response without writing.
        try:
            fresh_preview = PendingOrder.query.get(preview.id)
            if fresh_preview is None:
                items = []
            else:
                items = json.loads(fresh_preview.items_json)
        except (json.JSONDecodeError, TypeError):
            items = []
        if not isinstance(items, list):
            items = []

        total = 0.0
        for item in items:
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
            total += item["subtotal"]

        lines = ["Your updated order:", ""]
        for item in items:
            if not isinstance(item, dict):
                continue
            name = clean_text(item.get("name") or "Item")
            quantity = item.get("quantity", 1)
            lines.append(f"• *{name}* × {quantity}")

        lines.extend([
            "",
            f"Total: {total:,.0f} FCFA",
            "",
            "Please confirm your order.",
        ])

        lines = translate_order_preview_for_customer(
            lines,
            language,
            provider=None,
        )

        return {
            "type": "response",
            "message": customer_response(
                "\n".join(lines),
                message,
            ),
        }

    # All retries exhausted.
    return {
        "type": "response",
        "message": customer_response(
            "The order preview was modified concurrently. Please retry.",
            message,
        ),
    }



ORDER_TOTAL_QUESTION_PHRASES = (
    "how much is everything",
    "how much is all of it",
    "how much is my order",
    "what is my total",
    "what s my total",
    "what is the total",
    "whats the total",
    "how much do i owe",
    "how much will everything be",
    "combien en tout",
    "c est combien en tout",
)


def _is_order_total_question(text):
    normalized = normalize_text(text)

    return any(
        phrase in normalized
        for phrase in ORDER_TOTAL_QUESTION_PHRASES
    )


def run_agent(
    business_id,
    phone,
    message,
    language="English",
    history=None,
    image_context=None,
    turn_message_id=None,
):
    # Always initialize optional greeting response before conditional routing.
    greeting_response = None


    message = clean_text(
        message
    )

    # ========================================================
    # CUSTOMER LANGUAGE
    # ========================================================
    #
    # The caller's `language` is an upstream decision, not a hint. For
    # a voice turn it comes from the STT transcript and is the only
    # place that had access to the audio.
    #
    # This used to re-detect the language and unconditionally assign
    # the result over the caller's value, which meant the language
    # that drove the text reply and the language that reached TTS
    # were decided independently and could disagree.
    #
    # The upstream decision is now authoritative for this turn.

    if not language:
        language = language_name(
            DEFAULT_LANGUAGE_CODE
        )

    CUSTOMER_LANGUAGE.set(
        language
    )

    if not message:

        return {
            "type": "response",
            "message": customer_response(
                "I'm here to help. "
                "What would you like to know?",
                message,
            ),
        }

    history = history or []

    # ========================================================
    # EXPLICIT CUSTOMER PREFERENCE MEMORY
    # ========================================================

    try:

        customer = Customer.query.filter_by(
            phone=phone,
            business_id=business_id,
        ).first()

        if customer:

            learn_explicit_customer_preference(
                customer=customer,
                business_id=business_id,
                message=message,
                turn_message_id=turn_message_id,
            )

            db.session.commit()

    except Exception:

        db.session.rollback()

        logger.exception(
            "Explicit customer preference learning failed."
        )

    # ========================================================
    # LAZY PROVIDER
    # ========================================================

    provider = None

    def get_provider():

        nonlocal provider

        if provider is None:
            provider = OpenAIProvider()

        return provider

    # ========================================================
    # IMAGE-ONLY RELATIONSHIP RESPONSE
    # ========================================================

    normalized_message = normalize_text(
        message
    )

    if image_context and normalized_message == "customer sent a photo":

        customer = Customer.query.filter_by(
            phone=phone,
            business_id=business_id,
        ).first()

        recent_order = None

        if customer:
            recent_order = get_recent_relevant_order(
                customer.id,
                business_id,
            )

            try:
                save_customer_interaction(
                    customer=customer,
                    business_id=business_id,
                    message=message,
                    interaction_type="image",
                    sentiment=None,
                    order=recent_order,
                    turn_message_id=turn_message_id,
                )

                db.session.commit()

            except Exception:
                db.session.rollback()
                logger.exception(
                    "Failed to save customer image interaction."
                )

        return {
            "type": "response",
            "message": customer_response(
                generate_image_only_response(
                    provider=get_provider(),
                    business_id=business_id,
                    phone=phone,
                    language=language,
                    history=history,
                    image_context=image_context,
                    recent_order=recent_order,
                ),
                message,
            ),
        }

    # ========================================================
    # FAST GREETING
    # ========================================================

    normalized_message = normalize_text(
        message
    )

    greeting_phrases = {
        "hi",
        "hello",
        "hey",
        "good morning",
        "good afternoon",
        "good evening",
        "bonjour",
        "bonsoir",
        "salut",
        "hola",
        "olá",
        "ciao",
        "hallo",
    }

    casual_greeting_phrases = {
        "yo",
        "yoo",
        "ayy",
        "hey yo",
        "yo bro",
        "yoo bro",
        "hey bro",
        "wesh",
        "wech",
        "wesh bro",
        "salut bro",
        "slt",
        "slt bro",
        "bjr",
    }

    if normalized_message in greeting_phrases | casual_greeting_phrases:
        # Use the same restaurant context already used by the AI response layer.
        # This keeps greetings tenant-specific without hardcoding a restaurant name.
        greeting_context = get_restaurant_context(business_id)
        business_data = greeting_context.get("business", {})
        restaurant_name = (
            business_data.get("name")
            or "our restaurant"
        )

        greeting_register = detect_conversational_register(
            message
        )

        if language == "French":
            if greeting_register in (
                "casual",
                "slang-heavy",
                "abbreviated/slang-heavy",
            ):
                greeting_variants = [
                    f"Bienvenue chez {restaurant_name} ! Qu’est-ce qui te ferait plaisir ?",
                    f"Bienvenue chez {restaurant_name} 😄 Tu veux voir ce qu’on a ?",
                    f"Salut ! Bienvenue chez {restaurant_name}. Tu cherches quoi aujourd’hui ?",
                ]
            else:
                greeting_variants = [
                    f"Bienvenue chez {restaurant_name} ! Nous sommes ravis de vous accueillir. Que puis-je vous servir aujourd’hui ?",
                    f"Bienvenue chez {restaurant_name} ! C’est un plaisir de vous recevoir. Qu’est-ce qui vous ferait plaisir aujourd’hui ?",
                    f"Bonjour et bienvenue chez {restaurant_name} ! Nous sommes prêts à vous servir. Que puis-je vous proposer ?",
                ]
        elif language == "Spanish":
            greeting_variants = [
                f"¡Bienvenido a {restaurant_name}! Nos alegra mucho recibirte. ¿Qué te gustaría disfrutar hoy?",
                f"¡Hola y bienvenido a {restaurant_name}! Estamos listos para atenderte. ¿Qué te apetece hoy?",
            ]
        elif language == "Portuguese":
            greeting_variants = [
                f"Bem-vindo ao {restaurant_name}! É um prazer receber você. O que gostaria de pedir hoje?",
                f"Olá e bem-vindo ao {restaurant_name}! Estamos prontos para atendê-lo. O que gostaria de experimentar?",
            ]
        elif language == "Italian":
            greeting_variants = [
                f"Benvenuto da {restaurant_name}! Siamo felici di averti qui. Cosa posso servirti oggi?",
                f"Ciao e benvenuto da {restaurant_name}! Siamo pronti a servirti. Cosa ti andrebbe oggi?",
            ]
        elif language == "German":
            greeting_variants = [
                f"Willkommen bei {restaurant_name}! Schön, dass Sie da sind. Was darf ich Ihnen heute anbieten?",
                f"Herzlich willkommen bei {restaurant_name}! Wir freuen uns, Sie zu bedienen. Was möchten Sie heute genießen?",
            ]
        else:
            if greeting_register in (
                "casual",
                "slang-heavy",
                "abbreviated/slang-heavy",
            ):
                greeting_variants = [
                    f"Welcome to {restaurant_name}! What are you feeling today?",
                    f"Hey, welcome to {restaurant_name} 😄 What can I get you?",
                    f"Welcome to {restaurant_name}! Wanna see what we've got?",
                ]
            else:
                greeting_variants = [
                    f"Welcome to {restaurant_name}! We're delighted to have you here and ready to serve you. What can I get for you today?",
                    f"Welcome to {restaurant_name}! It's lovely to have you here. What are you in the mood for today?",
                    f"Welcome to {restaurant_name}! We're happy to have you with us. What can I help you find today?",
                ]

        # Rotate naturally instead of returning the same canned sentence every time.
        greeting_response = greeting_variants[
            sum(ord(char) for char in normalized_message) % len(greeting_variants)
        ]

    if greeting_response:
        return {
            "type": "response",
            "message": customer_response(
                greeting_response,
                message,
            ),
        }

    pending = None

    # ========================================================
    # FAST PENDING-ORDER CONFIRMATION / REJECTION
    # ========================================================

    confirmation = is_confirmation(
        message
    )

    rejection = is_rejection(
        message
    )

    if confirmation or rejection:

        pending = get_pending_order(
            business_id,
            phone,
        )

        if (
            isinstance(
                pending,
                dict,
            )
            and pending.get("success")
        ):

            if confirmation:

                # The mutation and the response are separate steps.
                # confirm_pending_order() commits the order, and
                # only then is the customer-facing wording produced.
                #
                # They used to share one try/except, so a failure in
                # the second step reported "I couldn't confirm the
                # order" for an order that had in fact been created.
                # The customer was told to retry, which produced a
                # second order.
                #
                # Only a failure of the mutation itself may say the
                # confirmation did not happen.

                try:

                    result = confirm_pending_order(
                        business_id,
                        phone,
                    )

                except Exception:

                    logger.exception(
                        "Pending order confirmation failed."
                    )

                    return {
                        "type": "response",
                        "message": customer_response(
                            "I couldn't confirm the order "
                            "right now. Please try again.",
                            message,
                        ),
                    }

                try:

                    return build_tool_response(
                        provider=get_provider(),
                        business_id=business_id,
                        phone=phone,
                        message=message,
                        language=language,
                        history=history,
                        tool_result=result,
                    )

                except Exception:

                    logger.exception(
                        "Order confirmed, but the confirmation "
                        "reply could not be generated."
                    )

                    return {
                        "type": "response",
                        "message": customer_response(
                            "Your order was confirmed, but I "
                            "couldn't load the confirmation "
                            "details. Please check with the "
                            "restaurant.",
                            message,
                        ),
                    }

            if rejection:

                try:

                    result = discard_pending_order(
                        business_id,
                        phone,
                    )

                    return build_tool_response(
                        provider=get_provider(),
                        business_id=business_id,
                        phone=phone,
                        message=message,
                        language=language,
                        history=history,
                        tool_result=result,
                    )

                except Exception:

                    logger.exception(
                        "Pending order rejection failed."
                    )

                    return {
                        "type": "response",
                        "message": customer_response(
                            "I couldn't cancel the order "
                            "preview right now. Please try again.",
                            message,
                        ),
                    }

    # ========================================================
    # AMBIGUOUS BROAD ORDER REQUEST
    # ========================================================

    normalized_order_message = normalize_text(
        message
    )

    if normalized_order_message in (
        "i want everything",
        "i want one of everything",
    ):

        return {
            "type": "response",
            "message": customer_response(
                "I'd be happy to help. "
                "Which items would you like to order?",
                message,
            ),
        }

    # ========================================================
    # PENDING ORDER QUANTITY FOLLOW-UP
    # ========================================================

    quantity_update = (
        update_pending_order_quantity(
            business_id,
            phone,
            message,
        )
    )

    if quantity_update:

        return quantity_update

    # ========================================================
    # ORDER TOTAL INQUIRIES
    # ========================================================
    #
    # "How much is everything?" must never be answered from
    # model memory. The total is read from the persisted
    # pending order, or the active order, exactly where the
    # order lifecycle computed it.

    if _is_order_total_question(normalized_message):

        pending = get_pending_order(
            business_id,
            phone,
        )

        if isinstance(pending, dict) and pending.get("success"):

            preview = pending.get("preview") or {}

            total = float(preview.get("total") or 0)

            count = len(preview.get("items") or [])

            return {
                "type": "response",
                "message": customer_response(
                    f"Your current order total is "
                    f"{total:,.0f} FCFA for {count} item(s).",
                    message,
                ),
            }

        active = get_active_order(
            business_id,
            phone,
        )

        if isinstance(active, dict) and active.get("success"):

            order = active.get("order") or {}

            total = float(order.get("total") or 0)

            count = len(order.get("items") or [])

            return {
                "type": "response",
                "message": customer_response(
                    f"Your current order total is "
                    f"{total:,.0f} FCFA for {count} item(s).",
                    message,
                ),
            }

        return {
            "type": "response",
            "message": customer_response(
                "You don't have an order yet, so there is no "
                "total to share. Would you like to see the menu?",
                message,
            ),
        }

    # ========================================================
    # FAST CLASSIFICATION
    # ========================================================

    classification = classify_message_fast(
        message
    )

    logger.info(
        "Restaurant AI fast classification: %s",
        classification,
    )

    # ========================================================
    # AI CLASSIFICATION FALLBACK
    # ========================================================

    if classification is None:

        classification = classify_message(
            get_provider(),
            message,
        )

    logger.info(
        "Restaurant AI classification: %s",
        classification,
    )

    # ========================================================
    # CONTEXTUAL MENU INTELLIGENCE
    # ========================================================
    #
    # Resolve menu questions against real menu data and recent
    # conversation before normal intent-specific handling.

    contextual_menu_result = resolve_contextual_menu_query(
        business_id=business_id,
        message=message,
        history=history,
    )

    if contextual_menu_result:
        contextual_menu_response = build_contextual_menu_response(
            contextual_menu_result,
            language=language,
        )

        if contextual_menu_response:
            return {
                "type": "response",
                "message": customer_response(
                    contextual_menu_response,
                    message,
                ),
            }

    # ========================================================
    # CUSTOMER FEEDBACK / RELATIONSHIP RESPONSE
    # ========================================================

    if classification == "feedback":

        customer = Customer.query.filter_by(
            phone=phone,
            business_id=business_id,
        ).first()

        if not customer:

            return {
                "type": "response",
                "message": customer_response(
                    "Thank you for your feedback. "
                    "We really appreciate you taking "
                    "the time to let us know.",
                    message,
                ),
            }

        feedback_sentiment = classify_customer_feedback(
            message
        )

        if not feedback_sentiment:

            feedback_sentiment = (
                classify_customer_feedback_ai(
                    get_provider(),
                    message,
                )
            )

        recent_order = (
            get_recent_relevant_order(
                customer.id,
                business_id,
            )
        )

        try:

            save_customer_interaction(
                customer=customer,
                business_id=business_id,
                message=message,
                interaction_type="feedback",
                sentiment=feedback_sentiment,
                order=recent_order,
                turn_message_id=turn_message_id,
            )

            db.session.commit()

        except Exception:

            db.session.rollback()

            logger.exception(
                "Failed to save customer feedback interaction."
            )

        return {
            "type": "response",
            "message": generate_feedback_response(
                provider=get_provider(),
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

    # ========================================================
    # FAST CHAT RESPONSE
    # ========================================================

    if classification == "chat":

        # ----------------------------------------------------
        # KEEP VERY SIMPLE CHAT FAST AND LOCAL
        # ----------------------------------------------------

        # Restaurant-specific greetings are handled dynamically so every
        # restaurant gets a warm welcome using its own name.
        greeting_context = get_restaurant_context(business_id)
        greeting_business = greeting_context.get("business", {})
        restaurant_name = greeting_business.get("name") or "our restaurant"

        if normalized_message in {
            "hi",
            "hello",
            "hey",
            "good morning",
            "good afternoon",
            "good evening",
            "bonjour",
            "bonsoir",
            "salut",
        }:
            if language == "French":
                greeting_map = {
                    "bonjour": f"Bienvenue chez {restaurant_name} ! Nous sommes ravis de vous accueillir. Que puis-je vous servir aujourd’hui ?",
                    "bonsoir": f"Bonsoir et bienvenue chez {restaurant_name} ! C’est un plaisir de vous recevoir. Qu’est-ce qui vous ferait plaisir aujourd’hui ?",
                    "salut": f"Bienvenue chez {restaurant_name} ! Nous sommes heureux de vous accueillir. Que puis-je vous proposer ?",
                }
                direct_chat_response = greeting_map.get(
                    normalized_message,
                    f"Bienvenue chez {restaurant_name} ! Nous sommes ravis de vous accueillir. Que puis-je vous servir aujourd’hui ?",
                )
            else:
                greeting_map = {
                    "hi": f"Welcome to {restaurant_name}! We're delighted to have you here and ready to serve you. What can I get for you today?",
                    "hello": f"Welcome to {restaurant_name}! It's a pleasure to have you with us. What can I get started for you today?",
                    "hey": f"Welcome to {restaurant_name}! We're happy to have you here. What are you in the mood for today?",
                    "good morning": f"Good morning, and welcome to {restaurant_name}! We're ready to serve you. What would you like to enjoy today?",
                    "good afternoon": f"Good afternoon, and welcome to {restaurant_name}! It's a pleasure to have you here. What can I get for you today?",
                    "good evening": f"Good evening, and welcome to {restaurant_name}! We're delighted to have you with us. What can I serve you today?",
                }
                direct_chat_response = greeting_map.get(
                    normalized_message,
                    f"Welcome to {restaurant_name}! We're delighted to have you here and ready to serve you. What can I get for you today?",
                )

            return {
                "type": "response",
                "message": customer_response(
                    direct_chat_response,
                    message,
                ),
            }

        chat_responses = {

            "thanks": (
                "You're welcome! "
                "Let me know if you need anything else."
            ),
            "thank you": (
                "You're welcome! "
                "Let me know if you need anything else."
            ),
            "thank": (
                "You're welcome! "
                "Let me know if you need anything else."
            ),

            "okay": "Alright! Let me know if you need anything.",
            "ok": "Alright! Let me know if you need anything.",
            "alright": "Alright! Let me know if you need anything.",

            "merci": "Avec plaisir ! N'hésitez pas si vous avez besoin de quoi que ce soit.",

            "hallo": "Hallo! Wie kann ich Ihnen helfen?",
            "guten morgen": "Guten Morgen! Wie kann ich Ihnen helfen?",
            "guten abend": "Guten Abend! Wie kann ich Ihnen helfen?",
            "danke": "Gerne! Lassen Sie mich wissen, wenn Sie etwas brauchen.",

            "hola": "¡Hola! ¿Cómo puedo ayudarte?",
            "buenos dias": "¡Buenos días! ¿Cómo puedo ayudarte?",
            "gracias": "¡De nada! Avísame si necesitas algo más.",

            "ola": "Olá! Como posso ajudar?",
            "bom dia": "Bom dia! Como posso ajudar?",
            "obrigado": "De nada! Avise-me se precisar de mais alguma coisa.",
            "obrigada": "De nada! Avise-me se precisar de mais alguma coisa.",

            "ciao": "Ciao! Come posso aiutarti?",
            "buongiorno": "Buongiorno! Come posso aiutarti?",
            "grazie": "Prego! Fammi sapere se hai bisogno di altro.",
        }

        direct_chat_response = chat_responses.get(
            normalized_message
        )

        if direct_chat_response:

            return {
                "type": "response",
                "message": customer_response(
                    direct_chat_response,
                    message,
                ),
            }

        # ----------------------------------------------------
        # CONTEXTUAL CONVERSATION
        # ----------------------------------------------------

        if pending is None:

            pending = get_pending_order(
                business_id,
                phone,
            )

        customer = Customer.query.filter_by(
            phone=phone,
            business_id=business_id,
        ).first()

        return generate_natural_response(
            provider=get_provider(),
            business_id=business_id,
            phone=phone,
            message=message,
            language=language,
            history=history,
            pending=pending,
            customer_id=(
                customer.id
                if customer
                else None
            ),
            image_context=image_context,
        )

    # ========================================================
    # OFF TOPIC
    # ========================================================

    if classification == "off_topic":

        return {
            "type": "response",
            "message": customer_response(
                "I'm the restaurant's AI assistant, so I can "
                "only help with the menu, orders, delivery, "
                "and other restaurant-related questions.",
                message,
            ),
        }

    # ========================================================
    # SUPPORT / ACCOUNT TOPICS
    # ========================================================
    #
    # Refunds, receipts, payment methods, human handoff and
    # order problems are not order intents. The agent is an
    # ordering assistant: it must route the customer to the
    # restaurant and must never invent a refund, an adjustment
    # or a staff action. No state is mutated here.

    if classification == "support":

        return {
            "type": "response",
            "message": customer_response(
                "For a refund, a receipt, or any question "
                "about your payment, please contact the "
                "restaurant directly and the team will help "
                "you. I can still help you with the menu and "
                "your order.",
                message,
            ),
        }

    # ========================================================
    # RESTAURANT INFO
    # ========================================================

    if classification == "restaurant_info":

        try:

            result = get_restaurant_info(
                business_id,
                message,
            )

            if not result.get(
                "success"
            ):

                return {
                    "type": "response",
                    "message": customer_response(
                        result.get(
                            "message",
                            "That information is not available right now.",
                        ),
                        message,
                    ),
                }

            return build_tool_response(
                provider=get_provider(),
                business_id=business_id,
                phone=phone,
                message=message,
                language=language,
                history=history,
                tool_result=result,
            )

        except Exception:

            logger.exception(
                "Restaurant information lookup failed."
            )

            return {
                "type": "response",
                "message": customer_response(
                    "I couldn't retrieve that restaurant information right now.",
                    message,
                ),
            }

    # ========================================================
    # ORDER
    # ========================================================

    if classification == "order":

        # --------------------------------------------------------
        # AMBIGUOUS BROAD ORDER REQUEST
        # --------------------------------------------------------

        normalized_order_message = normalize_text(
            message
        )

        if normalized_order_message in (
            "i want everything",
            "i want one of everything",
        ):

            return {
                "type": "response",
                "message": customer_response(
                    "I'd be happy to help. "
                    "Which items would you like to order?",
                    message,
                ),
            }

        # --------------------------------------------------------
        # CONTEXTUAL ORDER REFERENCE RESOLUTION
        # --------------------------------------------------------

        normalized_message = normalize_text(
            message
        )

        contextual_reference_phrases = (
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
        )

        is_contextual_reference = any(
            phrase in normalized_message
            for phrase in contextual_reference_phrases
        )

        if is_contextual_reference:

            try:

                from models.menu import Menu
                from services.menu.service import (
                    menu_ordering_order,
                )

                menu_items = (
                    Menu.query
                    .filter_by(
                        business_id=business_id,
                        available=True,
                    )
                    .order_by(*menu_ordering_order())
                    .all()
                )

                menu_context = "\n".join(
                    f"- {clean_text(item.name)}"
                    for item in menu_items
                    if item.name
                )

                history_text = format_history(
                    history
                )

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
- Use the conversation to resolve references such as "the chicken one",
  "that pizza", "the one you mentioned", or "I'll take that one".
- Do not guess when the reference is genuinely ambiguous.
- If the reference cannot be resolved confidently, return:
  {{"item": null, "quantity": 0}}
- Quantity must be an integer.
"""

                response = get_provider().generate(
                    prompt,
                    temperature=0,
                    max_tokens=120,
                )

                response = clean_text(
                    response
                )

                resolved = None

                try:
                    resolved = json.loads(
                        response
                    )

                except (
                    json.JSONDecodeError,
                    TypeError,
                ):

                    start = response.find("{")
                    end = response.rfind("}")

                    if (
                        start != -1
                        and end != -1
                        and end > start
                    ):
                        try:
                            resolved = json.loads(
                                response[
                                    start:end + 1
                                ]
                            )
                        except (
                            json.JSONDecodeError,
                            TypeError,
                        ):
                            resolved = None

                if isinstance(
                    resolved,
                    dict,
                ):

                    resolved_name = clean_text(
                        resolved.get("item")
                        or ""
                    )

                    try:

                        resolved_quantity = max(
                            1,
                            int(
                                resolved.get(
                                    "quantity",
                                    1,
                                )
                                or 1
                            ),
                        )

                    except (
                        TypeError,
                        ValueError,
                    ):

                        resolved_quantity = 1

                    if resolved_name:

                        matched_menu_item = None

                        for menu_item in menu_items:

                            menu_name = clean_text(
                                menu_item.name
                                or ""
                            )

                            if (
                                menu_name.lower()
                                == resolved_name.lower()
                            ):

                                matched_menu_item = (
                                    menu_name
                                )
                                break

                        if matched_menu_item:

                            resolved_order_message = (
                                f"order "
                                f"{resolved_quantity} "
                                f"{matched_menu_item}"
                            )

                            result = create_order_preview(
                                business_id,
                                phone,
                                resolved_order_message,
                                turn_message_id=turn_message_id,
                            )

                            if result.get("success"):

                                preview = result.get(
                                    "preview"
                                )

                                if preview:

                                    items = preview.get(
                                        "items",
                                        [],
                                    )

                                    total = preview.get(
                                        "total",
                                        0,
                                    )

                                    lines = [
                                        "Your order:",
                                        "",
                                    ]

                                    for item in items:

                                        if not isinstance(
                                            item,
                                            dict,
                                        ):
                                            continue

                                        name = clean_text(
                                            item.get("name")
                                            or "Item"
                                        )

                                        quantity = item.get(
                                            "quantity",
                                            1,
                                        )

                                        lines.append(
                                            f"• *{name}* × {quantity}"
                                        )

                                    suggestion = None

                                    if not recommendation_opted_out(message):
                                        suggestion = build_complementary_suggestion(
                                            business_id,
                                            items,
                                            customer_id=(
                                                customer.id
                                                if customer
                                                else None
                                            ),
                                        )

                                    if suggestion:
                                        logger.info(
                                            "Recommendation decision: "
                                            "business_id=%s customer_id=%s "
                                            "suggestion=%r source=order_preview",
                                            business_id,
                                            customer.id if customer else None,
                                            suggestion,
                                        )
                                        lines.append("")
                                        lines.append(
                                            suggestion
                                        )

                                    lines.extend([
                                        "",
                                        (
                                            f"Total: "
                                            f"{float(total):,.0f} FCFA"
                                        ),
                                        "",
                                        (
                                            "Please confirm "
                                            "your order."
                                        ),
                                    ])

                                    lines = (
                                        translate_order_preview_for_customer(
                                            lines,
                                            language,
                                            provider=None,
                                        )
                                    )

                                    return {
                                        "type": "response",
                                        "message": customer_response(
                                            "\n".join(lines),
                                            message,
                                        ),
                                    }

            except Exception:

                logger.exception(
                    "Contextual order reference resolution failed."
                )

        # --------------------------------------------------------
        # A REQUEST THE CUSTOMER COULD NOT NAME PRECISELY
        # --------------------------------------------------------
        #
        # "I want pizza", "jveux some pizza bro", "2 pizzas": real
        # ordering intent, but no product. The resolver already knows
        # exactly which rows of THIS business share the word the
        # customer used, so the options come from the database and the
        # customer picks. Nothing is ever chosen on their behalf.

        try:

            from services.ai import order_interpreter
            from services.ai.order_extractor import (
                load_available_menu,
            )

            menu_items = load_available_menu(
                business_id
            )

            resolution = (
                order_interpreter.interpret_and_resolve(
                    message,
                    business_id,
                    menu_items=menu_items,
                    allowed_operations=(
                        order_interpreter.OPERATION_ORDER,
                        order_interpreter.OPERATION_ADD,
                    ),
                )
            )

            ambiguous_word = None
            ambiguous_names = []

            for entry in resolution.unmatched:

                if entry.options:
                    ambiguous_word = entry.candidate
                    ambiguous_names = list(entry.options)
                    break

            ambiguous_items = _pending_order_menu_rows(
                menu_items,
                ambiguous_names,
            )

            if (
                ambiguous_word
                and ambiguous_items
                and not resolution.lines
            ):

                if language.lower().startswith("fr"):
                    intro = (
                        f"Bien vu 😄 Voici nos options "
                        f"{ambiguous_word} :"
                    )
                    closing = "Tu veux lequel ?"
                else:
                    intro = (
                        f"Got you 😄 Here are our "
                        f"{ambiguous_word} options:"
                    )
                    closing = "Which one do you want?"

                lines = [intro, ""]

                for item in ambiguous_items:

                    price = float(
                        getattr(item, "price", 0)
                        or 0
                    )

                    lines.append(
                        f"• *{clean_text(item.name)}* — "
                        f"{price:,.0f} FCFA"
                    )

                lines.extend([
                    "",
                    closing,
                ])

                return {
                    "type": "response",
                    "message": customer_response(
                        "\n".join(lines),
                        message,
                    ),
                }

        except Exception:
            logger.exception(
                "Ambiguous category order resolution failed."
            )

        # NORMAL EXPLICIT ORDER PATH
        # --------------------------------------------------------


        try:

            result = create_order_preview(
                business_id,
                phone,
                message,
                turn_message_id=turn_message_id,
            )

            if not result.get(
                "success"
            ):

                unmatched = result.get(
                    "unmatched",
                    [],
                )

                if unmatched:

                    return {
                        "type": "response",
                        "message": customer_response(
                            "I couldn't find "
                            + ", ".join(
                                unmatched
                            )
                            + " on the menu. "
                            "What would you like to order?",
                            message,
                        ),
                    }

            # ------------------------------------------------
            # FAST ORDER PREVIEW RESPONSE
            # ------------------------------------------------

            if result.get("success"):

                preview = result.get(
                    "preview"
                )

                if preview:
                    items = preview.get(
                        "items",
                        [],
                    )

                    total = preview.get(
                        "total",
                        0,
                    )

                    lines = [
                        "Your order:",
                        "",
                    ]

                    for item in items:

                        if not isinstance(
                            item,
                            dict,
                        ):
                            continue

                        name = clean_text(
                            item.get("name")
                            or "Item"
                        )

                        quantity = item.get(
                            "quantity",
                            1,
                        )

                        lines.append(
                            f"• *{name}* × {quantity}"
                        )

                    suggestion = None

                    if not recommendation_opted_out(message):
                        suggestion = build_complementary_suggestion(
                            business_id,
                            items,
                            customer_id=(
                                customer.id
                                if customer
                                else None
                            ),
                        )

                    if suggestion:
                        logger.info(
                            "Recommendation decision: "
                            "business_id=%s customer_id=%s "
                            "suggestion=%r source=order_preview",
                            business_id,
                            customer.id if customer else None,
                            suggestion,
                        )
                        lines.append("")
                        lines.append(
                            suggestion
                        )

                    lines.extend([
                        "",
                        f"Total: {float(total):,.0f} FCFA",
                        "",
                        "Please confirm your order.",
                    ])

                    lines = translate_order_preview_for_customer(
                        lines,
                        language,
                        provider=None,
                    )

                    return {
                        "type": "response",
                        "message": customer_response(
                            "\n".join(lines),
                            message,
                        ),
                    }

                return {
                    "type": "response",
                    "message": customer_response(
                        result.get("message")
                        or "Your order preview is ready.",
                        message,
                    ),
                }

        except Exception:

            logger.exception(
                "Order preview creation failed."
            )

            return {
                "type": "response",
                "message": customer_response(
                    "I couldn't create the order "
                    "preview right now. Please try again.",
                    message,
                ),
            }

    # ========================================================
    # MODIFY ORDER
    # ========================================================

    if classification == "modify_order":

        modification_message = message

        try:
            contextual_modification = (
                resolve_contextual_modify_reference(
                    business_id=business_id,
                    message=message,
                    history=history,
                    phone=phone,
                )
            )

            if contextual_modification:
                modification_message = (
                    contextual_modification
                )

                logger.info(
                    "Contextual modification resolved: "
                    "business_id=%s phone=%s "
                    "original=%r resolved=%r",
                    business_id,
                    phone,
                    message,
                    modification_message,
                )

        except Exception:
            logger.exception(
                "Contextual modification resolution failed."
            )

        pending_modification = modify_pending_order(
            business_id,
            phone,
            modification_message,
            language,
            turn_message_id=turn_message_id,
        )

        if pending_modification is not None:
            return pending_modification

        try:

            result = modify_active_order(
                business_id,
                phone,
                modification_message,
                turn_message_id=turn_message_id,
            )

            if not result.get("success"):

                return {
                    "type": "response",
                    "message": customer_response(
                        result.get("message")
                        or "I couldn't modify the order right now.",
                        message,
                    ),
                }

            if result.get("action") in (
                "add_item",
                "remove_item",
                "set_quantity",
                "replace_item",
            ):

                action_message = (
                    result.get("message")
                    or "Your order has been updated."
                )

                total = result.get(
                    "total"
                )

                try:

                    total_text = (
                        f"{float(total):,.0f} FCFA"
                    )

                except (
                    TypeError,
                    ValueError,
                ):

                    total_text = (
                        f"{total or 0} FCFA"
                    )

                response_lines = [
                    action_message,
                    "",
                    f"Total: {total_text}",
                ]

                response_lines = (
                    translate_order_preview_for_customer(
                        response_lines,
                        language,
                        provider=get_provider(),
                    )
                )

                return {
                    "type": "response",
                    "message": customer_response(
                        "\n".join(
                            response_lines
                        ),
                        message,
                    ),
                }

            return build_tool_response(
                provider=get_provider(),
                business_id=business_id,
                phone=phone,
                message=message,
                language=language,
                history=history,
                tool_result=result,
            )

        except Exception:

            logger.exception(
                "Order modification failed."
            )

            return {
                "type": "response",
                "message": customer_response(
                    "I couldn't modify the order "
                    "right now. Please try again.",
                    message,
                ),
            }

    # ========================================================
    # CANCEL ORDER
    # ========================================================

    if classification == "cancel_order":

        # ----------------------------------------------------
        # CANCEL PENDING ORDER PREVIEW FIRST
        # ----------------------------------------------------

        pending_cancel = discard_pending_order(
            business_id,
            phone,
        )

        if pending_cancel.get("success"):
            return {
                "type": "response",
                "message": customer_response(
                    "Votre aperçu de commande a été annulé."
                    if language == "French"
                    else "Your pending order preview has been cancelled.",
                    message,
                ),
            }

        # ----------------------------------------------------
        # OTHERWISE CANCEL AN ACTIVE ORDER
        # ----------------------------------------------------

        try:

            result = cancel_active_order(
                business_id,
                phone,
            )

            if not result.get("success"):

                return {
                    "type": "response",
                    "message": customer_response(
                        result.get("message")
                        or "No active order found.",
                        message,
                    ),
                }

            if (
                result.get("success")
                and str(
                    result.get("status", "")
                ).lower()
                == "cancelled"
            ):

                order_id = result.get(
                    "order_id"
                )

                return {
                    "type": "response",
                    "message": customer_response(
                        (
                            f"Your order #{order_id} "
                            "has been cancelled. ✅"
                        ),
                        message,
                    ),
                }

            return build_tool_response(
                provider=get_provider(),
                business_id=business_id,
                phone=phone,
                message=message,
                language=language,
                history=history,
                tool_result=result,
            )

        except Exception:

            logger.exception(
                "Order cancellation failed."
            )

            return {
                "type": "response",
                "message": customer_response(
                    "I couldn't cancel the order "
                    "right now. Please try again.",
                    message,
                ),
            }

    # ========================================================
    # MENU SEARCH
    # ========================================================

    if classification == "menu_search":

        try:

            result = tool_search_menu(
                business_id,
                message,
            )

            return build_menu_response(
                result,
                language=language,
                customer_message=message,
                provider=provider,
            )

        except Exception:

            logger.exception(
                "Menu search failed."
            )

            return {
                "type": "response",
                "message": customer_response(
                    "I'm unable to access the menu right now. "
                    "Please try again.",
                    message,
                ),
            }

    # ========================================================
    # CUSTOMER PREFERENCE MEMORY
    # ========================================================

    customer_preference_context = "No customer preference memory available."

    try:
        customer = Customer.query.filter_by(
            phone=phone,
            business_id=business_id,
        ).first()

        if customer:
            preferences = (
                CustomerPreference.query
                .filter_by(
                    customer_id=customer.id,
                    business_id=business_id,
                )
                .order_by(
                    CustomerPreference.strength.desc(),
                    CustomerPreference.updated_at.desc(),
                )
                .limit(8)
                .all()
            )

            preference_lines = []

            for preference in preferences:

                value = clean_text(
                    preference.preference_value
                )

                if not value:
                    continue

                preference_lines.append(
                    (
                        f"- {preference.preference_type}: "
                        f"{value} "
                        f"(strength {preference.strength})"
                    )
                )

            if preference_lines:
                customer_preference_context = (
                    "\n".join(preference_lines)
                )

    except Exception:
        logger.exception(
            "Failed to load customer preference memory."
        )

    # ========================================================
    # RECOMMENDATION
    # ========================================================

    if classification == "recommendation":

        try:

            customer = Customer.query.filter_by(
                phone=phone,
                business_id=business_id,
            ).first()

            recommendations = recommend_menu(
                business_id,
                limit=5,
                customer_id=(
                    customer.id
                    if customer
                    else None
                ),
            )

            if not recommendations:

                return {
                    "type": "response",
                    "message": customer_response(
                        "I couldn't find any menu items to recommend right now.",
                        message,
                    ),
                }

            recommendation_lines = []

            for item in recommendations:

                if not isinstance(
                    item,
                    dict,
                ):
                    continue

                name = clean_text(
                    item.get("name")
                    or "Item"
                )

                description = clean_text(
                    item.get("description")
                    or ""
                )

                price = item.get(
                    "price",
                    0,
                )

                try:

                    price_text = (
                        f"{float(price):,.0f} FCFA"
                    )

                except (
                    TypeError,
                    ValueError,
                ):

                    price_text = (
                        f"{price} FCFA"
                    )

                recommendation_lines.append(
                    (
                        f"- {name} | "
                        f"{price_text} | "
                        f"{description}"
                    )
                )

            recommendation_context = (
                "\n".join(
                    recommendation_lines
                )
            )

            history_text = format_history(
                history
            )

            prompt = f"""
You are a smart restaurant assistant.

Have a natural conversation with the customer.
Do not sound like a scripted chatbot or a simple menu database.

CUSTOMER MESSAGE:
{message}

CUSTOMER LANGUAGE:
{language}

RECENT CONVERSATION:
{history_text}

CUSTOMER PREFERENCE MEMORY:
{customer_preference_context}

AVAILABLE RESTAURANT RECOMMENDATIONS:
{recommendation_context}

RULES:
- Give a natural and useful recommendation.
- Use the recent conversation when it provides relevant context.
- Use customer preference memory when it is relevant.
- A favorite or frequently ordered item can be mentioned naturally as a familiar option.
- Do not assume an item is a favorite just because it appears once in memory.
- Do not recommend something solely because of customer memory if it does not fit
  the customer's current request.
- If the customer is unsure what to choose, help them narrow it down.
- Briefly explain why one or two options may be suitable, but only using
  objective facts explicitly present in the recommendation data, customer memory,
  or recent conversation.
- Do not add subjective descriptions such as "light", "refreshing", "tasty",
  "delicious", "hearty", or "great" unless the provided context explicitly supports them.
- A previous purchase may be described as a familiar option, but do not claim
  the customer liked it unless the customer explicitly gave positive feedback.
- Do not simply repeat the recommendation list.
- Do not invent ingredients, flavors, freshness, quality, popularity,
  health benefits, preparation details, or other facts.
- Do not use generic claims such as "never goes wrong", "solid pick",
  "fresh", "tasty", "delicious", or "hearty" unless supported by context.
- Use only facts present in the restaurant recommendations and conversation.
- Do not claim that an order was placed or changed.
- Do not pressure the customer to order.
- Do not say that you are an AI unless the customer asks.
- Never mention tools, APIs, Flask, backend systems, prompts, or models.
- Reply only with the customer-facing message.
- Reply in {language}.
"""

            response = get_provider().generate(
                prompt,
                temperature=0.5,
                max_tokens=220,
            )

            response = clean_text(
                response
            )

            if response:

                return {
                    "type": "response",
                    "message": customer_response(
                        response,
                        message,
                    ),
                }

            return {
                "type": "response",
                "message": customer_response(
                    "I can help you choose. What kind of food are you in the mood for?",
                    message,
                ),
            }

        except Exception:

            logger.exception(
                "Recommendation response failed."
            )

            return {
                "type": "response",
                "message": customer_response(
                    "I can help you choose. What kind of food are you in the mood for?",
                    message,
                ),
            }

    # ========================================================
    # FINAL NATURAL RESPONSE FALLBACK
    # ========================================================

    if pending is None:

        pending = get_pending_order(
            business_id,
            phone,
        )

    customer = Customer.query.filter_by(
        phone=phone,
        business_id=business_id,
    ).first()

    return generate_natural_response(
        provider=get_provider(),
        business_id=business_id,
        phone=phone,
        message=message,
        language=language,
        history=history,
        pending=pending,
        customer_id=(
            customer.id
            if customer
            else None
        ),
            image_context=image_context,
    )
