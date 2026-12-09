import json
from decimal import Decimal
import logging
import re
import time
from functools import lru_cache
from database.db import db
from contextvars import ContextVar

from models.pending_order import PendingOrder
from services.ai.provider import get_provider as create_ai_provider
from services.ai.observability import emit_ai_event
from services.business_config import get_business_currency_symbol
from services.order_pricing import recalculate_record_totals
from services.ai.recommendation_response import build_grounded_recommendation_response
from services.ai.menu_intelligence import (
    search_menu,
    recommend_menu,
    prepare_menu_search_query,
    normalize_text as normalize_menu_text,
)

from models.customer_interaction import CustomerInteraction
from models.customer_preference import CustomerPreference
from services.customer_memory import (
    learn_explicit_customer_preference,
    get_customer_relationship_stage,
    build_customer_memory_context,
    customer_has_food_safety_constraints,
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

from services.ai.execution_context import (
    order_mutations_enabled,
    order_mutations_blocked_result,
)
from services.ai.language import (
    detect_customer_language,
    normalize_language_name,
)
from services.ai.decision_engine import classify_intent as classify_with_decision_engine
from services.ai.feedback_handler import handle_customer_feedback
from services.ai.chat_handler import handle_chat_intent
from services.ai.order_preview_composer import compose_order_preview_lines
from services.ai.contextual_order_workflow import try_resolve_contextual_order_reference
from services.ai.information_handler import (
    handle_off_topic_intent,
    handle_restaurant_info_intent,
)
from services.ai.feedback import (
    get_recent_relevant_order,
    save_customer_interaction,
)
from services.ai.tool_response import compose_tool_response as _compose_tool_response
from services.ai.conversation_shortcuts import (
    get_greeting_response,
    get_greeting_variant_response,
    get_local_conversational_response,
)
from services.ai.response_composer import (
    build_feedback_order_context,
    build_menu_response as _compose_menu_response,
    generate_feedback_response as _compose_feedback_response,
)

from services.ai.conversation_state import (
    is_ambiguous_followup,
    is_contextual_acceptance,
    resolve_quantity_reply_from_history,
    resolve_single_item_from_assistant_response,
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


def _currency_symbol_for_business(business_id):
    try:
        return get_business_currency_symbol(business_id) or "FCFA"
    except Exception:
        logger.debug("Could not load tenant currency label", exc_info=True)
        return "FCFA"


def normalize_text(value):
    """
    Normalize text for simple intent and confirmation checks.
    """

    text = clean_text(value).lower()

    # Normalize apostrophe-based contractions before removing punctuation.
    # This keeps common contractions comparable to their dictionary forms:
    #   "I'm" -> "im"
    #   "I'll" -> "ill"
    #   "don't" -> "dont"
    #   "can't" -> "cant"
    #
    # Only apostrophes between word characters are removed. Other
    # punctuation continues through the existing normalization below.
    text = re.sub(
        r"(?<=\w)['’](?=\w)",
        "",
        text,
    )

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
# PENDING ORDER FULFILLMENT
# ============================================================

def _pending_modifier_signature(modifiers):
    normalized = []
    for modifier in modifiers or []:
        if not isinstance(modifier, dict):
            continue
        normalized.append((
            clean_text(modifier.get("name") or "").casefold(),
            int(modifier.get("quantity") or 1),
            float(modifier.get("price") or 0),
        ))
    return tuple(sorted(normalized))


def _pending_item_customization_signature(item):
    return (
        _pending_modifier_signature(item.get("modifiers") or []),
        clean_text(item.get("special_instructions") or "").casefold(),
    )


def _find_pending_item_variant(items, requested_item):
    requested_name = clean_text(requested_item.get("name") or "").casefold()
    matches = [
        item for item in items
        if isinstance(item, dict)
        and clean_text(item.get("name") or "").casefold() == requested_name
    ]
    if not matches:
        return None, False

    requested_has_customization = bool(
        requested_item.get("modifiers")
        or requested_item.get("special_instructions")
    )
    if requested_has_customization:
        signature = _pending_item_customization_signature(requested_item)
        matches = [
            item for item in matches
            if _pending_item_customization_signature(item) == signature
        ]

    if len(matches) == 1:
        return matches[0], False
    if len(matches) > 1:
        return None, True
    return None, False


def _append_item_customization_lines(lines, item, currency, language="English"):
    if not isinstance(item, dict):
        return

    for modifier in item.get("modifiers") or []:
        if not isinstance(modifier, dict):
            continue
        modifier_name = clean_text(modifier.get("name") or "Add-on")
        modifier_quantity = int(modifier.get("quantity") or 1)
        modifier_price = float(modifier.get("price") or 0)
        lines.append(
            f"  + {modifier_name} × {modifier_quantity} "
            f"({modifier_price:,.0f} {currency})"
        )

    instructions = clean_text(item.get("special_instructions") or "")
    if instructions:
        note_label = "Remarque" if str(language).lower() == "french" else "Note"
        lines.append(f"  {note_label}: {instructions}")


def _append_tax_breakdown(lines, source, currency, language="English"):
    def value(key, default=None):
        if isinstance(source, dict):
            return source.get(key, default)
        return getattr(source, key, default)

    if not bool(value("tax_enabled", False)):
        return
    amount = float(value("tax_amount", 0) or 0)
    if amount <= 0:
        return
    rate = float(value("tax_rate", 0) or 0)
    inclusive = bool(value("tax_inclusive", False))
    delivery_fee_tax = float(value("delivery_fee_tax_amount", 0) or 0)
    code = str(value("currency_code", "") or "").upper()

    def format_amount(number):
        return f"{number:,.0f}" if code in {"XOF", "XAF"} else f"{number:,.2f}"

    menu_tax = max(amount - delivery_fee_tax, 0)
    is_french = str(language).lower() == "french"
    if menu_tax > 0:
        label = ("Taxe incluse" if inclusive else "Taxe") if is_french else ("Tax included" if inclusive else "Tax")
        lines.append(f"{label} ({rate:g}%): {format_amount(menu_tax)} {currency}")
    if delivery_fee_tax > 0:
        label = "Taxe sur la livraison" if is_french else "Tax on delivery fee"
        lines.append(f"{label} ({rate:g}%): {format_amount(delivery_fee_tax)} {currency}")


def build_pending_fulfillment_preview(
    preview,
    language="English",
):
    """
    Build the final pending-order preview after fulfillment
    information has been collected.
    """

    try:
        items = json.loads(
            preview.items_json
        )
    except (
        json.JSONDecodeError,
        TypeError,
    ):
        return customer_response(
            "I couldn't read your order preview. Please create the order again.",
            "",
        )

    lines = [
        "Your order:",
        "",
    ]

    for item in items:
        if not isinstance(item, dict):
            continue

        name = clean_text(
            item.get("name") or "Item"
        )

        quantity = item.get(
            "quantity",
            1,
        )

        lines.append(
            f"• *{name}* × {quantity}"
        )
        _append_item_customization_lines(
            lines, item, _currency_symbol_for_business(preview.business_id)
        )

    lines.append("")

    try:
        total = (
            f"{float(preview.total_price or 0):,.0f} {_currency_symbol_for_business(preview.business_id)}"
        )
    except (
        TypeError,
        ValueError,
    ):
        total = (
            f"{preview.total_price or 0} {_currency_symbol_for_business(preview.business_id)}"
        )

    lines.append(
        f"Total: {total}"
    )
    _append_tax_breakdown(
        lines, preview, _currency_symbol_for_business(preview.business_id)
    )
    delivery_fee = float(getattr(preview, "delivery_fee", 0) or 0)
    if delivery_fee > 0:
        lines.append(
            f"Delivery fee: {delivery_fee:,.0f} {_currency_symbol_for_business(preview.business_id)}"
        )
    prep_minutes = getattr(preview, "estimated_prep_time_minutes", None)
    if prep_minutes:
        lines.append(f"Estimated preparation: {int(prep_minutes)} minutes")

    lines.append("")

    if preview.fulfillment_type == "delivery":
        lines.append("Delivery")
        lines.append(
            f"Address: {preview.delivery_address}"
        )

        lines.append(
            "Instructions: "
            + (
                preview.delivery_instructions
                if preview.delivery_instructions
                else "None"
            )
        )

    else:
        lines.append("Pickup")
        lines.append(
            "Instructions: "
            + (
                preview.delivery_instructions
                if preview.delivery_instructions
                else "None"
            )
        )

    lines.extend([
        "",
        "Please confirm your order.",
    ])

    lines = translate_order_preview_for_customer(
        lines,
        language,
        provider=None,
    )

    return "\n".join(lines)


def _looks_like_unrelated_fulfillment_question(message):
    """Avoid saving obvious questions as delivery addresses/instructions."""
    raw = clean_text(message)
    if not raw:
        return False
    if "?" in raw:
        return True

    normalized = normalize_text(raw)
    question_starters = (
        "what", "whats", "how", "where", "when", "why",
        "can i", "can you", "could you", "do you", "does", "is there",
        "are there", "how much", "how many", "what time",
        "combien", "comment", "pourquoi", "ou", "quel", "quelle",
        "est ce que", "avez vous", "pouvez vous", "est ce possible",
    )
    return any(
        normalized == starter or normalized.startswith(starter + " ")
        for starter in question_starters
    )


def handle_pending_order_fulfillment(
    business_id,
    phone,
    message,
    language="English",
):
    """
    Deterministically collect fulfillment information for the
    latest pending order.

    Returns a response dict when the message belongs to the
    fulfillment flow, otherwise None.
    """

    if not order_mutations_enabled():
        return None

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
        .with_for_update()
        .populate_existing()
        .first()
    )

    if not preview:
        return None

    text = normalize_text(message)

    if not text:
        return None

    is_french = (
        str(language or "").strip().lower()
        == "french"
    )

    from services.fulfillment_config import get_fulfillment_config, validate_fulfillment
    fulfillment_config = get_fulfillment_config(business_id)

    delivery_phrases = {
        "delivery",
        "deliver",
        "home delivery",
        "livraison",
        "livraison a domicile",
        "a domicile",
        "faire livrer",
        "je veux une livraison",
        "je voudrais une livraison",
    }

    pickup_phrases = {
        "pickup",
        "pick up",
        "takeaway",
        "take away",
        "collect",
        "collection",
        "sur place",
        "a emporter",
        "retrait",
        "je viens chercher",
        "je vais chercher",
    }

    none_phrases = {
        "none",
        "no",
        "no instructions",
        "no instruction",
        "nothing",
        "nothing else",
        "no special instructions",
        "aucune",
        "aucune instruction",
        "pas dinstruction",
        "pas d instruction",
        "rien",
        "rien de special",
    }

    # Allow customers to switch fulfilment before confirming the preview.
    if preview.fulfillment_type == "delivery" and text in pickup_phrases:
        if not fulfillment_config["pickup_enabled"]:
            return {"type": "response", "message": customer_response(("Le retrait n'est pas disponible actuellement." if is_french else "Pickup is unavailable right now."), message)}
        preview.fulfillment_type = "pickup"
        preview.delivery_address = None
        preview.delivery_zone = None
        preview.delivery_fee = 0
        preview.delivery_instructions = None
        preview.estimated_prep_time_minutes = fulfillment_config["estimated_prep_time_minutes"]
        from services.order_pricing import apply_pricing_snapshot
        apply_pricing_snapshot(preview, preview.items_subtotal or 0)
        db.session.commit()
        response = ("Avez-vous des instructions pour le retrait ? Vous pouvez dire « aucune » si vous n'en avez pas." if is_french else 'Any pickup instructions? You can say "none" if you do not have any.')
        return {"type": "response", "message": customer_response(response, message)}

    if preview.fulfillment_type == "pickup" and text in delivery_phrases:
        if not fulfillment_config["delivery_enabled"]:
            return {"type": "response", "message": customer_response(("La livraison n'est pas disponible actuellement." if is_french else "Delivery is unavailable right now."), message)}
        preview.fulfillment_type = "delivery"
        preview.delivery_address = None
        preview.delivery_zone = None
        preview.delivery_fee = 0
        preview.delivery_instructions = None
        preview.estimated_prep_time_minutes = None
        from services.order_pricing import apply_pricing_snapshot
        apply_pricing_snapshot(preview, preview.items_subtotal or 0)
        db.session.commit()
        response = ("Quelle est votre adresse de livraison ?" if is_french else "What is your delivery address?")
        return {"type": "response", "message": customer_response(response, message)}

    # --------------------------------------------------------
    # STAGE 1 — CHOOSE DELIVERY OR PICKUP
    # --------------------------------------------------------

    if not preview.fulfillment_type:

        if text in delivery_phrases:
            if not fulfillment_config["delivery_enabled"]:
                return {
                    "type": "response",
                    "message": customer_response(
                        ("La livraison n'est pas disponible actuellement. Vous pouvez choisir le retrait." if is_french and fulfillment_config["pickup_enabled"] else "La livraison n'est pas disponible actuellement." if is_french else "Delivery is unavailable right now. You can choose pickup." if fulfillment_config["pickup_enabled"] else "Delivery is unavailable right now."),
                        message,
                    ),
                }
            minimum = fulfillment_config["minimum_order_amount"]
            if Decimal(str(preview.items_subtotal or 0)) < minimum:
                return {
                    "type": "response",
                    "message": customer_response(
                        (f"Le minimum de commande est de {minimum} {_currency_symbol_for_business(business_id)}." if is_french else f"The minimum order is {minimum} {_currency_symbol_for_business(business_id)}."),
                        message,
                    ),
                }
            preview.fulfillment_type = "delivery"
            db.session.commit()

            response = (
                "Quelle est votre adresse de livraison ?"
                if is_french
                else "What is your delivery address?"
            )

            return {
                "type": "response",
                "message": customer_response(
                    response,
                    message,
                ),
            }

        if text in pickup_phrases:
            if not fulfillment_config["pickup_enabled"]:
                return {
                    "type": "response",
                    "message": customer_response(
                        ("Le retrait n'est pas disponible actuellement." if is_french else "Pickup is unavailable right now."),
                        message,
                    ),
                }
            minimum = fulfillment_config["minimum_order_amount"]
            if Decimal(str(preview.items_subtotal or 0)) < minimum:
                return {
                    "type": "response",
                    "message": customer_response(
                        (f"Le minimum de commande est de {minimum} {_currency_symbol_for_business(business_id)}." if is_french else f"The minimum order is {minimum} {_currency_symbol_for_business(business_id)}."),
                        message,
                    ),
                }
            preview.fulfillment_type = "pickup"
            preview.delivery_fee = 0
            preview.delivery_zone = None
            preview.estimated_prep_time_minutes = fulfillment_config["estimated_prep_time_minutes"]
            from services.order_pricing import apply_pricing_snapshot
            apply_pricing_snapshot(preview, preview.items_subtotal or 0)
            db.session.commit()

            response = (
                "Avez-vous des instructions pour le retrait ? "
                "Vous pouvez dire « aucune » si vous n'en avez pas."
                if is_french
                else (
                    "Any pickup instructions? "
                    'You can say "none" if you don\'t have any.'
                )
            )

            return {
                "type": "response",
                "message": customer_response(
                    response,
                    message,
                ),
            }

        return None

    # --------------------------------------------------------
    # STAGE 2 — DELIVERY ADDRESS
    # --------------------------------------------------------

    if (
        preview.fulfillment_type == "delivery"
        and not clean_text(
            preview.delivery_address
        )
    ):

        if _looks_like_unrelated_fulfillment_question(message):
            return None

        address = clean_text(message)

        if not address:
            return {
                "type": "response",
                "message": customer_response(
                    (
                        "Veuillez indiquer votre adresse de livraison."
                        if is_french
                        else "Please provide your delivery address."
                    ),
                    message,
                ),
            }

        fulfilment = validate_fulfillment(
            business_id,
            "delivery",
            address=address,
            items_subtotal=preview.items_subtotal or 0,
        )
        if not fulfilment["success"]:
            if fulfilment["reason"] == "outside_delivery_zones":
                zones = ", ".join(fulfilment.get("zones") or [])
                response = (
                    f"Cette adresse semble hors de notre zone de livraison. Zones desservies : {zones}. Veuillez préciser votre quartier."
                    if is_french
                    else f"That address appears outside our delivery area. We serve: {zones}. Please include your neighbourhood."
                )
            elif fulfilment["reason"] == "minimum_order_not_met":
                minimum = fulfilment["minimum_order_amount"]
                response = (f"Le minimum de commande est de {minimum} {_currency_symbol_for_business(business_id)}." if is_french else f"The minimum order is {minimum} {_currency_symbol_for_business(business_id)}.")
            elif fulfilment["reason"] in {"address_required", "invalid_address"}:
                response = ("Veuillez fournir une adresse de livraison complète." if is_french else "Please provide a complete delivery address.")
            else:
                response = ("La livraison n'est pas disponible pour cette commande." if is_french else "Delivery is not available for this order.")
            return {"type": "response", "message": customer_response(response, message)}

        preview.delivery_address = address
        preview.delivery_zone = fulfilment.get("zone")
        preview.delivery_fee = float(fulfilment.get("fee") or 0)
        preview.delivery_fee_taxable = bool(fulfilment.get("delivery_fee_taxable"))
        preview.estimated_prep_time_minutes = fulfilment.get("estimated_prep_time_minutes")
        from services.order_pricing import apply_pricing_snapshot
        apply_pricing_snapshot(preview, preview.items_subtotal or 0)
        preview.total_price = float(preview.total_price or 0)
        db.session.commit()

        response = (
            "Avez-vous des instructions de livraison ? "
            "Vous pouvez dire « aucune » si vous n'en avez pas."
            if is_french
            else (
                "Any delivery instructions? "
                'You can say "none" if you don\'t have any.'
            )
        )

        return {
            "type": "response",
            "message": customer_response(
                response,
                message,
            ),
        }

    # --------------------------------------------------------
    # STAGE 3 — OPTIONAL INSTRUCTIONS
    # --------------------------------------------------------

    if preview.delivery_instructions is None:

        if _looks_like_unrelated_fulfillment_question(message):
            return None

        if text in none_phrases:
            preview.delivery_instructions = ""
        else:
            preview.delivery_instructions = clean_text(
                message
            )

        db.session.commit()

        preview_message = build_pending_fulfillment_preview(
            preview,
            language,
        )

        return {
            "type": "response",
            "message": customer_response(
                preview_message,
                message,
            ),
        }

    return None


# ============================================================
# CUSTOMER LANGUAGE DETECTION
# ============================================================


def add_natural_emoji(message, customer_message=""):
    """
    Add an occasional natural emoji to customer-facing
    responses.

    The goal is to make the bot feel friendly without
    putting emojis in every single message.
    """

    message = clean_text(message)

    if not message:
        return message

    # Never add an emoji if the response already contains one.
    if any(
        ord(char) > 0x1F000
        for char in message
    ):
        return message

    customer_text = normalize_text(
        customer_message
    )

    # Contextual emojis.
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
            "pizza",
            "shawarma",
            "burger",
            "drink",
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
            "appreciate",
        )
    ):
        emoji = "😊"

    elif any(
        word in customer_text
        for word in (
            "confirm",
            "yes",
            "okay",
            "correct",
            "place",
        )
    ):
        emoji = "✅"

    else:
        # Keep generic messages mostly emoji-free.
        return message

    # Only add the emoji occasionally so it doesn't become
    # repetitive on every message.
    #
    # Use the message length as a deterministic selector.
    # This avoids random behavior between identical requests.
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
    # Explicit order-confirmation language only. Generic acknowledgements
    # are handled separately and require a recent confirmation prompt.
    "confirm",
    "confirmed",
    "confirm it",
    "place it",
    "place the order",
    "do it",
    "proceed with the order",
    "proceed with my order",
    "i would like to proceed with the order",
    "i want to proceed with the order",
    "i confirm my order",
    "confirm my order",
    "confirm the order",
    "i want to confirm my order",
    "i would like to confirm my order",
    "je confirme ma commande",
    "confirmer ma commande",
    "confirme ma commande",
    "je veux confirmer ma commande",
    "je souhaite confirmer ma commande",
}

GENERIC_CONFIRMATION_ACKS = {
    "yes", "yes please", "yes pls", "okay", "ok", "sure",
    "sure thing", "sounds good", "looks good", "thats good",
    "that is good", "correct", "thats correct", "that is correct",
    "oui", "oui merci", "d accord", "daccord", "bien sur",
}

REJECTION_PHRASES = {
    "cancel",
    "cancel it",
    "cancel the order",
    "cancel my order",
    "dont place it",
    "do not place it",
    "never mind",
    "nevermind",
    "forget it",
    "annuler",
    "annule",
    "annule ma commande",
    "annuler ma commande",
    "je ne veux pas",
    "je ne veux plus",
    "je ne veux plus cette commande",
    "laissez tomber",
    "laisse tomber",
}

GENERIC_REJECTION_ACKS = {
    "no", "no thanks", "no thank you", "non", "non merci",
}

ORDER_CONFIRMATION_PROMPT_MARKERS = (
    "please confirm your order",
    "confirm your order to proceed",
    "would you like to confirm",
    "do you want to confirm",
    "shall i place your order",
    "would you like me to place",
    "ready to place your order",
    "veuillez confirmer votre commande",
    "confirmez votre commande",
    "souhaitez vous confirmer",
    "voulez vous confirmer",
    "merci de confirmer votre commande",
    "validez votre commande",
)


def _last_assistant_response(history):
    if not isinstance(history, (list, tuple)):
        return ""

    for entry in reversed(history):
        if isinstance(entry, dict):
            role = str(entry.get("role") or "").strip().lower()
            if role and role not in {"assistant", "bot"} and not entry.get("response"):
                continue
            response = (
                entry.get("response")
                or entry.get("assistant_response")
                or entry.get("assistant")
                or (entry.get("content") if role in {"assistant", "bot"} else None)
            )
            if response:
                return str(response)
        elif isinstance(entry, str) and entry.strip():
            return entry

    return ""


def _last_assistant_asked_for_order_confirmation(history):
    response = normalize_text(_last_assistant_response(history))
    if not response:
        return False
    return any(marker in response for marker in ORDER_CONFIRMATION_PROMPT_MARKERS)


def is_confirmation(message, history=None):
    text = normalize_text(message)

    if not text:
        return False

    if text in CONFIRMATION_PHRASES:
        return True

    explicit_patterns = (
        "i confirm",
        "confirm my order",
        "confirm the order",
        "i want to confirm",
        "i would like to confirm",
        "please confirm my order",
        "je confirme ma commande",
        "je veux confirmer ma commande",
        "je souhaite confirmer ma commande",
        "confirme ma commande",
        "confirmer ma commande",
    )
    if any(
        text == pattern or text.startswith(pattern + " ")
        for pattern in explicit_patterns
    ):
        return True

    # "OK", "yes", "oui" and similar replies are only confirmation when
    # the immediately preceding assistant message explicitly requested it.
    if text in GENERIC_CONFIRMATION_ACKS:
        return _last_assistant_asked_for_order_confirmation(history)

    return False


def is_rejection(message, history=None):
    text = normalize_text(message)
    if not text:
        return False

    if text in REJECTION_PHRASES:
        return True

    if any(
        text.startswith(prefix + " ")
        for prefix in (
            "cancel my order",
            "cancel the order",
            "annule ma commande",
            "annuler ma commande",
            "je ne veux plus cette commande",
        )
    ):
        return True

    # A bare "no" or "non" can answer a delivery/pickup or menu question.
    # It rejects the order only when the last assistant turn asked to confirm it.
    if text in GENERIC_REJECTION_ACKS:
        return _last_assistant_asked_for_order_confirmation(history)

    return False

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

        return tool_search_menu(
            business_id,
            query,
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
    menu_query=None,
    menu_limit=8,
):
    """
    Load restaurant configuration and only the menu fields relevant
    to the current customer message.
    """

    try:

        from models.business import Business
        from models.business_settings import BusinessSettings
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

        settings_row = (
            BusinessSettings.query
            .with_entities(
                BusinessSettings.currency_code,
                BusinessSettings.currency_symbol,
            )
            .filter(
                BusinessSettings.business_id == business_id
            )
            .first()
        )

        business_data["currency_code"] = clean_text(
            settings_row.currency_code
            if settings_row else None
        )
        business_data["currency_symbol"] = clean_text(
            settings_row.currency_symbol
            if settings_row else None
        )

        # ----------------------------------------------------
        # RELEVANT MENU ONLY
        # ----------------------------------------------------
        #
        # Never place the entire restaurant menu in a natural-
        # response prompt. Rank the menu against the current
        # customer message and include only the best matches.
        # Explicit category browsing is handled separately by
        # tool_search_menu(), which returns one category at a time.
        # ----------------------------------------------------

        menu = []

        normalized_menu_query = prepare_menu_search_query(menu_query)

        if normalized_menu_query:
            menu_rows = (
                Menu.query
                .with_entities(
                    Menu.id,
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

            relevant_matches = search_menu(
                business_id,
                normalized_menu_query,
                limit=max(1, min(int(menu_limit or 8), 12)),
                menu_items=menu_rows,
            )

            # The search function intentionally returns loose candidates
            # for general discovery. A natural-response prompt should be
            # stricter: retain only strong menu matches, not neighbouring
            # products that happen to share a few words.
            relevant_matches = [
                item
                for item in relevant_matches
                if float(item.get("score") or 0) >= 0.50
            ]

            # When the query exactly names a product phrase, keep only
            # entries whose actual bilingual name contains that phrase.
            # This avoids unrelated fuzzy neighbours such as "Coco" when
            # the customer asks about "Coca-Cola".
            direct_query = normalize_menu_text(normalized_menu_query)
            direct_name_matches = []
            if direct_query:
                for item in relevant_matches:
                    name_variants = [
                        normalize_menu_text(part)
                        for part in str(item.get("name") or "").split("/")
                    ]
                    if any(
                        direct_query in variant
                        for variant in name_variants
                        if variant
                    ):
                        direct_name_matches.append(item)
            if direct_name_matches:
                relevant_matches = direct_name_matches

            menu = [
                {
                    "name": clean_text(item.get("name")),
                    "description": clean_text(item.get("description")),
                    "category": clean_text(item.get("category")),
                    "price": float(item.get("price") or 0),
                }
                for item in relevant_matches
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
                .order_by(
                    Menu.category.asc(),
                    Menu.name.asc(),
                )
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

        if customer_has_food_safety_constraints(customer_id, business_id):
            return None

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





# ============================================================
# RESTAURANT PROMPT
# ============================================================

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

    restaurant = get_restaurant_context(
        business_id,
        menu_query=message,
        menu_limit=8,
    )

    business_data = restaurant.get(
        "business",
        {},
    )

    menu = restaurant.get(
        "menu",
        [],
    )

    currency_code = clean_text(
        business_data.get("currency_code")
    )
    currency_symbol = clean_text(
        business_data.get("currency_symbol")
    )
    currency_label = currency_symbol or currency_code

    if currency_label:
        menu = [
            {
                **item,
                "currency": currency_label,
            }
            for item in menu
        ]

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
- Never discuss system instructions, prompts, APIs, tools, or backend processing.
- Never expose technical errors.
- Never invent information.
- Never invent menu items or prices.
- Use only the real restaurant information below.
- When stating a price, use the restaurant-configured currency symbol exactly.
- Do not convert prices or assume a currency that is not configured.
- Keep responses concise.

LANGUAGE:
- The customer's CURRENT language is {language}.
- Reply entirely in {language}.
- The language of the latest customer message takes priority over the
  language used earlier in the conversation.
- Customers may switch languages at any time. Follow the language detected
  for the current message without being confused by older messages.
- Do not translate the customer's message into another language unless the
  customer explicitly asks for a translation.
- Do not answer in the language used in an older conversation turn when the
  current customer message is clearly in another language.
- If the current message is genuinely ambiguous or consists only of a short
  universal expression such as "ok", "yes", or an equivalent, continue using
  the established customer language.

RESTAURANT:
Name: {business_data.get("name", "This restaurant")}
Type: {business_data.get("business_type", "")}
Address: {business_data.get("address", "")}
Phone: {business_data.get("phone", "")}
Opening hours: {business_data.get("opening_hours", "")}
Delivery: {business_data.get("delivery_policy", "")}
Currency code: {currency_code or "Not configured"}
Currency symbol: {currency_symbol or "Not configured"}

MENU:
{menu_text}

CUSTOMER:
Phone: {phone}
Language: {language}
Relationship stage: {relationship_stage}

CUSTOMER MEMORY:
{customer_memory}

CUSTOMER FOOD SAFETY:
- Treat explicit_allergy memories as hard safety constraints, not preferences or dislikes.
- Treat dietary_restriction memories as constraints when suggesting or discussing food.
- Never infer that a menu item is allergen-free or safe from its name, description, or customer memory alone.
- Only state that an item is safe for an allergy when authoritative restaurant/menu allergen data explicitly confirms it.
- If allergen information is missing or uncertain, clearly say you cannot verify it and ask restaurant staff to confirm before the customer orders.
- Never silently ignore, downgrade, or contradict a stored allergy.
- Customer memory is scoped to this restaurant and customer; do not reveal it to anyone else.

RECENT CONVERSATION:
{history_text}

PENDING ORDER:
{pending_text}

PURPOSE:
Help the customer naturally with restaurant-related requests.

You are a helpful restaurant assistant, not a rigid command interface.

CONTEXT PRIORITY:
When information conflicts, use this priority:
1. The current customer message.
2. The current application state, including the pending order.
3. The most recent relevant conversation turns.
4. Older conversation history.
5. General knowledge only when it does not contradict restaurant data.

Do not assume that the customer is continuing the same topic simply because
the previous message was about that topic. Understand the current message
first, then use history to resolve references such as "that one", "the second
one", "yes", "no", "add it", or "remove it".

CONVERSATION RULES:
- Understand what the customer is actually saying before responding.
- Respond naturally and conversationally.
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
- If required information is missing, say that it is unavailable rather than
  guessing.
- Distinguish between what the customer asked for and what the application
  has actually completed.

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
    """Generate a warm, neutral response for an image with no caption."""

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
You are a warm restaurant customer relationship assistant.

The customer sent an image without a caption.
Respond naturally based on the visual context and recent conversation.

IMPORTANT:
- Do not assume the customer is praising the food just because they sent a photo.
- Do not invent what is visible.
- Do not guess taste, freshness, temperature, safety, or customer feelings.
- NEVER describe food as delicious, tasty, amazing, good, fresh, or appealing unless the customer explicitly said so.
- A food photo alone is not evidence that the customer enjoyed the food.
- If the image appears to show their meal, acknowledge the photo naturally.
- If the image is unclear or unusable, politely ask them to resend it.
- If it clearly shows a possible issue, acknowledge only what is visibly supported
  and ask what happened.
- Do not advertise, upsell, or invent promotions.
- Keep the response concise and human.
- Reply in {language}.

RECENT ORDER:
{order_context}

RECENT CONVERSATION:
{history_text or "No recent conversation available."}

IMAGE CONTEXT:
{image_context or "No usable visual context was produced."}
"""

        response = provider.generate(
            prompt,
            temperature=0.5,
            max_tokens=120,
        )

        response = clean_text(response)

        if response:
            return response

    except Exception:
        logger.exception(
            "Image-only natural response failed."
        )

    return (
        "Thanks for sharing the photo. "
        "If there's anything you'd like me to know about it, "
        "feel free to tell me."
    )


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

    provider = create_ai_provider()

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
- Keep every currency label exactly unchanged.
- Keep order numbers exactly unchanged.
- Keep URLs exactly unchanged.
- Keep emojis exactly unchanged.
- Keep WhatsApp Markdown such as *bold* exactly intact.
- Do NOT convert or reinterpret any currency label.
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

    language_name = normalize_language_name(language)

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

        translations = {
            "Your order:": "Votre commande :",
            "Your updated order:": "Votre commande mise à jour :",
            "Please confirm your order.": (
                "Veuillez confirmer votre commande."
            ),
            "Total:": "Total :",

            "Lemonade": "Limonade",

            "Classic Margherita Pizza": (
                "Pizza Margherita Classique"
            ),

            "Loaded Chicken & Cheese Pizza": (
                "Pizza Poulet & Fromage Garnie"
            ),

            "Crispy French Fries": (
                "Frites Croquantes"
            ),

            "Assorted Club Sandwich": (
                "Club Sandwich Varié"
            ),

            "Classic Vanilla Cornetto Cone": (
                "Cornetto Classique à la Vanille"
            ),

            "Chocolate Overload Scoop / Cone": (
                "Tasse / Corne de Chocolat Surchargé"
            ),

            "Strawberry Fruit Gelato": (
                "Gelato aux Fraises"
            ),

            "Caramel Crunch Sundae": (
                "Sundae Caramel Croquant"
            ),

            "Mixed Fruit-Flavored Ice Cream Cup": (
                "Tasse de Glace aux Fruits Mélangés"
            ),

            "Signature Lebanese Shawarma": (
                "Shawarma Libanais Signature"
            ),
        }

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

                for english_name, french_name in translations.items():

                    translated_line = translated_line.replace(
                        f"*{english_name}*",
                        f"*{french_name}*",
                    )

                    translated_line = translated_line.replace(
                        english_name,
                        french_name,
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
    """Compatibility façade for customer-facing tool-result composition."""
    return _compose_tool_response(
        provider=provider,
        business_id=business_id,
        phone=phone,
        message=message,
        language=language,
        history=history,
        tool_result=tool_result,
        clean_text_fn=clean_text,
        customer_response_fn=customer_response,
        currency_symbol_for_business_fn=_currency_symbol_for_business,
        append_item_customization_lines_fn=_append_item_customization_lines,
        append_tax_breakdown_fn=_append_tax_breakdown,
        translate_order_preview_for_customer_fn=translate_order_preview_for_customer,
        format_history_fn=format_history,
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
            "Fast Food & Restaurant Specialties": "Fast Food & Spécialités de Restaurant",
            "Italian Gelato & Desserts": "Glaces italiennes & Desserts",
            "Italian Ice Creams & Desserts": "Glaces italiennes & Desserts",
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
            "Lemonade": "Limonade",
            "Classic Margherita Pizza": "Pizza Margherita Classique",
            "Loaded Chicken & Cheese Pizza": "Pizza Poulet & Fromage Garnie",
            "Crispy French Fries": "Frites Croquantes",
            "Assorted Club Sandwich": "Club Sandwich Varié",
            "Classic Vanilla Cornetto Cone": "Cornetto Classique à la Vanille",
            "Chocolate Overload Scoop / Cone": "Glace au Chocolat Intense / Cornet",
            "Strawberry Fruit Gelato": "Gelato aux Fraises",
            "Caramel Crunch Sundae": "Sundae Caramel Croquant",
            "Mixed Fruit-Flavored Ice Cream Cup": "Coupe de Glace aux Fruits Mélangés",
            "Signature Lebanese Shawarma": "Shawarma Libanais Signature",
            "What would you like to order?": "Que souhaitez-vous commander ?",
        }

        translated = menu_text

        for source, target in sorted(
            translations.items(),
            key=lambda pair: len(pair[0]),
            reverse=True,
        ):
            translated = translated.replace(source, target)

        return translated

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
- Keep every currency label exactly unchanged.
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
    business_id=None,
):
    """Compatibility facade for tenant-aware menu response composition."""
    return _compose_menu_response(
        tool_result,
        language=language,
        customer_message=customer_message,
        provider=provider,
        business_id=business_id,
        clean_text_fn=clean_text,
        customer_response_fn=customer_response,
        currency_symbol_for_business_fn=_currency_symbol_for_business,
        translate_menu_for_customer_fn=translate_menu_for_customer,
    )


def generate_feedback_response(
    provider, business_id, phone, message, language, history, customer,
    sentiment, order=None, image_context=None,
):
    """Compatibility facade retaining the original agent API."""
    return _compose_feedback_response(
        provider, business_id, phone, message, language, history, customer,
        sentiment, order=order, image_context=image_context,
        format_history_fn=format_history,
        customer_response_fn=customer_response,
    )





# ============================================================
# FAST INTENT CLASSIFICATION CONSTANTS
# ============================================================

from services.ai.intent_classifier import (
    classify_customer_feedback,
    classify_customer_feedback_ai,
    classify_message_fast,
    classify_message,
    FAST_CANCEL_PHRASES,
    FAST_CHAT_PHRASES,
    FAST_COMPLAINT_PHRASES,
    FAST_FALLBACK_FOOD_PATTERNS,
    FAST_FEEDBACK_PHRASES,
    FAST_FOOD_PATTERNS,
    FAST_GENERIC_ORDER_PHRASES,
    FAST_MENU_PHRASES,
    FAST_MODIFY_PHRASES,
    FAST_OFF_TOPIC_PHRASES,
    FAST_ORDER_PHRASES,
    FAST_ORDER_VERBS,
    FAST_RECOMMENDATION_PHRASES,
    FAST_RECOMMENDATION_PHRASES_FULL,
    FAST_RESTAURANT_INFO_PHRASES,
)
















# ============================================================
# FAST INTENT CLASSIFICATION
# ============================================================



# ============================================================
# AI INTENT CLASSIFICATION FALLBACK
# ============================================================


# ============================================================
# PENDING ORDER QUANTITY FOLLOW-UP
# ============================================================

def _lock_pending_preview_if_unchanged(
    preview,
    business_id,
    customer_id,
    source_items_json,
):
    """Lock a pending preview and reject writes based on stale item JSON.

    Menu extraction can involve a provider call, so callers capture the source
    JSON before extraction and acquire the row lock only immediately before
    saving. PostgreSQL then serializes competing writes without holding the
    lock while external model work is running.
    """
    current = (
        PendingOrder.query
        .filter_by(
            id=preview.id,
            business_id=business_id,
            customer_id=customer_id,
            status="pending",
        )
        .with_for_update()
        .populate_existing()
        .first()
    )
    if current is None:
        return None, "not_active"
    if current.items_json != source_items_json:
        return None, "changed"
    return current, None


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

    # This early routing helper is reached before normal intent/tool dispatch.
    # It must respect the same request-scoped mutation fence as the other
    # order writers, especially the read-only developer playground.
    if not order_mutations_enabled():
        return None

    from models.customer import Customer
    from models.pending_order import PendingOrder

    text = normalize_text(
        message
    )

    if not text:
        return None

    # --------------------------------------------------------
    # QUANTITY / ITEM FOLLOW-UP PREFIXES
    # --------------------------------------------------------

    quantity_prefixes = (
        "make it ",
        "make that ",
        "change it to ",
        "change it ",
        "set ",
        "mets ",
        "met ",
        "mets en ",
        "mets-en ",
        "change la quantité de ",
        "change la quantite de ",
    )

    # --------------------------------------------------------
    # DETERMINE WHETHER THIS IS A QUANTITY FOLLOW-UP
    # --------------------------------------------------------

    matched_prefix = None

    for prefix in quantity_prefixes:

        if text.startswith(prefix):
            matched_prefix = prefix
            break

    # Keep support for the original quantity-only forms.
    if matched_prefix is None:

        quantity_only_match = re.fullmatch(
            r"(?:"
            r"i will have|"
            r"i ll have|"
            r"ill have|"
            r"i want|"
            r"i would like|"
            r"make it|"
            r"make that|"
            r"give me|"
            r"two please|"
            r"three please|"
            r"four please|"
            r"five please|"
            r"one please"
            r")?"
            r"\s*"
            r"(?:"
            r"\d+|"
            r"one|"
            r"two|"
            r"three|"
            r"four|"
            r"five"
            r")"
            r"\s*(?:please)?",
            text,
        )

        if not quantity_only_match:
            return None

        quantity_text = (
            quantity_only_match.group(0)
            .strip()
            .split()[-1]
        )

        item_text = ""

    else:

        remainder = (
            text[len(matched_prefix):]
            .strip()
        )

        if not remainder:
            return None

        item_text = remainder

        quantity_match = re.match(
            r"^(?P<quantity>\d+|one|two|three|four|five)"
            r"(?:\s+please)?"
            r"(?:\s+)?"
            r"(?P<item>.*)$",
            remainder,
        )

        if not quantity_match:
            return None

        quantity_text = (
            quantity_match.group(
                "quantity"
            )
        )

        item_text = (
            quantity_match.group(
                "item"
            )
            .strip()
        )

    # --------------------------------------------------------
    # QUANTITY WORDS
    # --------------------------------------------------------

    word_quantities = {
        "one": 1,
        "two": 2,
        "three": 3,
        "four": 4,
        "five": 5,

        # French
        "un": 1,
        "une": 1,
        "deux": 2,
        "trois": 3,
        "quatre": 4,
        "cinq": 5,
    }

    try:

        if quantity_text.isdigit():

            quantity = int(quantity_text)

        else:

            quantity = word_quantities.get(
                quantity_text
            )

    except (
        TypeError,
        ValueError,
    ):

        return None

    if quantity is None:
        return None

    from services.ai.menu_customizations import MAX_ORDER_ITEM_QUANTITY
    if quantity < 1 or quantity > MAX_ORDER_ITEM_QUANTITY:
        return {
            "type": "response",
            "message": customer_response(
                f"Quantity must be between 1 and {MAX_ORDER_ITEM_QUANTITY}.",
                message,
            ),
        }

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

    source_items_json = preview.items_json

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

    if not isinstance(
        items,
        list,
    ) or not items:

        return None

    if not item_text and len(items) > 1:
        return {
            "type": "response",
            "message": customer_response(
                "Which item should I change the quantity for? Please name it.",
                message,
            ),
        }

    # --------------------------------------------------------
    # FIND TARGET
    # --------------------------------------------------------

    target = None

    if item_text:

        # Remove polite words that can appear after the item.
        item_text = re.sub(
            r"\s+please$",
            "",
            item_text,
        ).strip()

        # Resolve the requested item through the existing
        # fast menu extractor.
        from services.ai.order_extractor import extract_order

        extraction_message = (
            f"je voudrais {quantity_text} {item_text}"
        )

        extracted = extract_order(
            business_id,
            extraction_message,
        )

        if extracted.get("unmatched"):
            return None

        requested_items = extracted.get(
            "items",
            [],
        )

        if not requested_items:
            return None

        requested = requested_items[0]

        requested_name = clean_text(
            requested.get("name")
            or ""
        )

        if not requested_name:
            return None

        target, ambiguous_variant = _find_pending_item_variant(
            items,
            requested,
        )
        if ambiguous_variant:
            return {
                "type": "response",
                "message": customer_response(
                    "This item has multiple customized versions. Please specify its add-ons so I change the right one.",
                    message,
                ),
            }

    else:

        # Original behavior:
        # a quantity-only follow-up applies to the
        # most recently added item.
        target = items[-1]

    if not isinstance(
        target,
        dict,
    ):

        return None

    # --------------------------------------------------------
    # UPDATE QUANTITY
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
    # Re-check after order edits and before persisting the preview.
    from services.allergen_safety import (
        evaluate_customer_allergen_safety,
        format_allergen_safety_message,
    )
    safety = evaluate_customer_allergen_safety(
        business_id, customer.id, items,
    )
    if not safety["safe"]:
        return {
            "type": "response",
            "message": customer_response(
                format_allergen_safety_message(
                    safety, customer.language or CUSTOMER_LANGUAGE.get(),
                ),
                message,
            ),
        }

    # SAVE: lock and verify that the preview has not changed while menu
    # extraction and safety checks were running. Never overwrite a newer turn.
    # --------------------------------------------------------

    locked_preview, lock_error = _lock_pending_preview_if_unchanged(
        preview, business_id, customer.id, source_items_json,
    )
    if lock_error == "not_active":
        return {
            "type": "response",
            "message": customer_response(
                "Your pending order is no longer active. Please start a new order.",
                message,
            ),
        }
    if lock_error == "changed":
        return {
            "type": "response",
            "message": customer_response(
                "Your pending order changed while I was processing that request. Please review it and send your change again.",
                message,
            ),
        }
    preview = locked_preview

    preview.items_json = json.dumps(
        items,
        ensure_ascii=False,
    )

    recalculate_record_totals(preview, total)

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
        _append_item_customization_lines(
            lines, item, _currency_symbol_for_business(business_id)
        )

    _append_tax_breakdown(lines, preview, _currency_symbol_for_business(business_id))
    lines.extend([
        "",
        f"Total: {float(preview.total_price or 0):,.0f} {_currency_symbol_for_business(business_id)}",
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

def modify_pending_order(
    business_id,
    phone,
    message,
    language,
):
    """
    Modify an existing pending order preview locally.

    Supports straightforward add-item and remove-item requests
    without creating a real Order or calling the LLM.
    """

    if not order_mutations_enabled():
        return order_mutations_blocked_result()

    from models.customer import Customer
    from models.pending_order import PendingOrder
    from database.db import db
    from services.ai.order_extractor import extract_order

    text = normalize_text(
        message
    )

    # --------------------------------------------------------
    # DETECT MODIFICATION TYPE
    # --------------------------------------------------------

    add_markers = (
        "ajoute ",
        "ajouter ",
        "ajoute-moi ",
        "ajoute moi ",
        "ajouter-moi ",
        "ajouter moi ",
        "je veux ajouter ",
        "je voudrais ajouter ",
        "je souhaite ajouter ",
        "add ",
        "add to my order ",
        "i want to add ",
        "i would like to add ",
    )

    remove_markers = (
        "enlève ",
        "enleve ",
        "enlever ",
        "retire ",
        "retirer ",
        "supprime ",
        "supprimer ",
        "enlève de ma commande ",
        "enleve de ma commande ",
        "retire de ma commande ",
        "supprime de ma commande ",
        "remove ",
        "actually remove ",
        "please remove ",
        "remove from my order ",
        "actually remove from my order ",
        "take off ",
        "actually take off ",
        "take it off ",
        "delete ",
    )

    set_quantity_markers = (
        "mets ",
        "met ",
        "mets en ",
        "mets-en ",
        "change ",
        "change la quantité de ",
        "change la quantite de ",
        "set ",
        "make ",
    )

    is_add = any(
        text.startswith(marker)
        for marker in add_markers
    )

    is_remove = any(
        text.startswith(marker)
        for marker in remove_markers
    )

    is_set_quantity = any(
        text.startswith(marker)
        for marker in set_quantity_markers
    )

    if not is_add and not is_remove and not is_set_quantity:
        return None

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

    source_items_json = preview.items_json

    # --------------------------------------------------------
    # LOAD EXISTING PREVIEW
    # --------------------------------------------------------

    try:

        items = json.loads(
            preview.items_json
        )

    except (
        json.JSONDecodeError,
        TypeError,
    ):

        return {
            "type": "response",
            "message": customer_response(
                "I couldn't read your pending order.",
                message,
            ),
        }

    if not isinstance(items, list):
        items = []

    # ========================================================
    # ADD ITEM
    # ========================================================

    if is_add:

        extracted = extract_order(
            business_id,
            message,
        )

        new_items = extracted.get(
            "items",
            [],
        )

        if extracted.get("unmatched"):
            return {
                "type": "response",
                "message": customer_response(
                    "I couldn't add those items because one or more requested products or add-ons are not configured on this menu: "
                    + ", ".join(str(value) for value in extracted.get("unmatched", [])),
                    message,
                ),
            }

        if not new_items:
            return {
                "type": "response",
                "message": customer_response(
                    "I couldn't identify the item you want to add.",
                    message,
                ),
            }

        for new_item in new_items:

            if not isinstance(
                new_item,
                dict,
            ):
                continue

            new_name = clean_text(
                new_item.get("name")
                or ""
            )

            if not new_name:
                continue

            from services.ai.menu_customizations import MAX_ORDER_ITEM_QUANTITY

            try:
                new_quantity = int(new_item.get("quantity", 1) or 1)
                new_price = float(new_item.get("price", 0) or 0)
                new_base_price = float(new_item.get("base_price", new_price) or 0)
            except (TypeError, ValueError):
                return {
                    "type": "response",
                    "message": customer_response(
                        "The requested quantity or price is invalid.",
                        message,
                    ),
                }

            if new_quantity < 1 or new_quantity > MAX_ORDER_ITEM_QUANTITY:
                return {
                    "type": "response",
                    "message": customer_response(
                        f"Quantity must be between 1 and {MAX_ORDER_ITEM_QUANTITY}.",
                        message,
                    ),
                }

            new_modifiers = new_item.get("modifiers") or []
            new_instructions = clean_text(new_item.get("special_instructions") or "")
            existing, ambiguous_variant = _find_pending_item_variant(items, new_item)

            # Adding an uncustomized item when several customized versions
            # already exist creates a separate line instead of merging them.
            if ambiguous_variant:
                existing = None

            if existing:
                try:
                    current_quantity = int(existing.get("quantity", 1) or 1)
                except (TypeError, ValueError):
                    current_quantity = 1

                combined_quantity = current_quantity + new_quantity
                if combined_quantity > MAX_ORDER_ITEM_QUANTITY:
                    return {
                        "type": "response",
                        "message": customer_response(
                            f"Quantity must not exceed {MAX_ORDER_ITEM_QUANTITY} per item.",
                            message,
                        ),
                    }

                existing["quantity"] = combined_quantity
                existing["price"] = new_price
                existing["base_price"] = new_base_price
                existing["modifiers"] = new_modifiers
                existing["special_instructions"] = new_instructions
                existing["subtotal"] = new_price * combined_quantity

            else:
                items.append({
                    "name": new_name,
                    "quantity": new_quantity,
                    "price": new_price,
                    "base_price": new_base_price,
                    "modifiers": new_modifiers,
                    "special_instructions": new_instructions,
                    "subtotal": new_price * new_quantity,
                })

    # ========================================================
    # REMOVE ITEM
    # ========================================================

    elif is_remove:

        # Convert a removal request into a normal order-style
        # phrase so the existing fast extractor can identify
        # the menu item and quantity locally.
        remove_prefixes = (
            "enlève ",
            "enleve ",
            "enlever ",
            "retire ",
            "retirer ",
            "supprime ",
            "supprimer ",
            "enlève de ma commande ",
            "enleve de ma commande ",
            "retire de ma commande ",
            "supprime de ma commande ",
            "remove ",
            "actually remove ",
            "please remove ",
            "remove from my order ",
            "actually remove from my order ",
            "take off ",
            "actually take off ",
            "take it off ",
            "delete ",
        )

        extraction_message = text

        for prefix in remove_prefixes:

            if extraction_message.startswith(prefix):
                extraction_message = (
                    extraction_message[len(prefix):].strip()
                )
                break

        if not extraction_message:
            return {
                "type": "response",
                "message": customer_response(
                    "I couldn't identify the item you want to remove.",
                    message,
                ),
            }

        extraction_message = (
            f"je voudrais {extraction_message}"
        )

        extracted = extract_order(
            business_id,
            extraction_message,
        )

        requested_items = extracted.get(
            "items",
            [],
        )

        if extracted.get("unmatched"):
            return {
                "type": "response",
                "message": customer_response(
                    "I couldn't identify that exact item/customization to remove.",
                    message,
                ),
            }

        if not requested_items:

            return {
                "type": "response",
                "message": customer_response(
                    "I couldn't identify the item you want to remove.",
                    message,
                ),
            }

        for requested in requested_items:

            if not isinstance(
                requested,
                dict,
            ):
                continue

            requested_name = clean_text(
                requested.get("name")
                or ""
            )

            if not requested_name:
                continue

            from services.ai.menu_customizations import MAX_ORDER_ITEM_QUANTITY
            try:
                remove_quantity = int(requested.get("quantity", 1) or 1)
            except (TypeError, ValueError):
                remove_quantity = 0

            if remove_quantity < 1 or remove_quantity > MAX_ORDER_ITEM_QUANTITY:
                return {
                    "type": "response",
                    "message": customer_response(
                        f"Quantity must be between 1 and {MAX_ORDER_ITEM_QUANTITY}.",
                        message,
                    ),
                }

            target, ambiguous_variant = _find_pending_item_variant(
                items,
                requested,
            )
            if ambiguous_variant:
                return {
                    "type": "response",
                    "message": customer_response(
                        "This item has multiple customized versions. Please specify its add-ons so I remove the right one.",
                        message,
                    ),
                }

            if not target:

                return {
                    "type": "response",
                    "message": customer_response(
                        (
                            f"I couldn't find "
                            f"'{requested_name}' "
                            "in your pending order."
                        ),
                        message,
                    ),
                }

            try:

                current_quantity = max(
                    1,
                    int(
                        target.get(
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

                current_quantity = 1

            remaining_quantity = (
                current_quantity
                - remove_quantity
            )

            if remaining_quantity <= 0:

                items.remove(
                    target
                )

            else:

                target["quantity"] = (
                    remaining_quantity
                )

                try:

                    price = float(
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

                    price = 0.0

                target["subtotal"] = (
                    price
                    * remaining_quantity
                )

    # ========================================================
    # SET QUANTITY
    # ========================================================

    elif is_set_quantity:

        extraction_message = text

        for prefix in set_quantity_markers:

            if extraction_message.startswith(prefix):
                extraction_message = (
                    extraction_message[len(prefix):].strip()
                )
                break

        if not extraction_message:
            return {
                "type": "response",
                "message": customer_response(
                    "I couldn't identify the item and quantity.",
                    message,
                ),
            }

        extraction_message = (
            f"je voudrais {extraction_message}"
        )

        extracted = extract_order(
            business_id,
            extraction_message,
        )

        requested_items = extracted.get(
            "items",
            [],
        )

        if extracted.get("unmatched"):
            return {
                "type": "response",
                "message": customer_response(
                    "I couldn't identify that exact item/customization and quantity.",
                    message,
                ),
            }

        if not requested_items:
            return {
                "type": "response",
                "message": customer_response(
                    "I couldn't identify the item and quantity.",
                    message,
                ),
            }

        for requested in requested_items:

            if not isinstance(
                requested,
                dict,
            ):
                continue

            requested_name = clean_text(
                requested.get("name")
                or ""
            )

            if not requested_name:
                continue

            from services.ai.menu_customizations import MAX_ORDER_ITEM_QUANTITY
            try:
                requested_quantity = int(requested.get("quantity", 1) or 1)
            except (TypeError, ValueError):
                requested_quantity = 0

            if requested_quantity < 1 or requested_quantity > MAX_ORDER_ITEM_QUANTITY:
                return {
                    "type": "response",
                    "message": customer_response(
                        f"Quantity must be between 1 and {MAX_ORDER_ITEM_QUANTITY}.",
                        message,
                    ),
                }

            target, ambiguous_variant = _find_pending_item_variant(
                items,
                requested,
            )
            if ambiguous_variant:
                return {
                    "type": "response",
                    "message": customer_response(
                        "This item has multiple customized versions. Please specify its add-ons so I change the right one.",
                        message,
                    ),
                }

            if not target:

                return {
                    "type": "response",
                    "message": customer_response(
                        (
                            f"I couldn't find "
                            f"'{requested_name}' "
                            "in your pending order."
                        ),
                        message,
                    ),
                }

            try:

                price = float(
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

                price = 0.0

            target["quantity"] = requested_quantity

            target["price"] = price

            target["subtotal"] = (
                price
                * requested_quantity
            )

    # --------------------------------------------------------
    # EMPTY ORDER CHECK
    # --------------------------------------------------------

    if not items:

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

        if not isinstance(
            item,
            dict,
        ):
            continue

        try:

            quantity = max(
                1,
                int(
                    item.get(
                        "quantity",
                        1,
                    )
                    or 1
                ),
            )

            price = float(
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

        item["quantity"] = quantity
        item["price"] = price
        item["subtotal"] = (
            price * quantity
        )

        total += item["subtotal"]

    # --------------------------------------------------------
    # Re-check after order edits and before persisting the preview.
    from services.allergen_safety import (
        evaluate_customer_allergen_safety,
        format_allergen_safety_message,
    )
    safety = evaluate_customer_allergen_safety(
        business_id, customer.id, items,
    )
    if not safety["safe"]:
        return {
            "type": "response",
            "message": customer_response(
                format_allergen_safety_message(
                    safety, customer.language or CUSTOMER_LANGUAGE.get(),
                ),
                message,
            ),
        }

    # SAVE: lock and verify that the preview has not changed while menu
    # extraction and safety checks were running. Never overwrite a newer turn.
    # --------------------------------------------------------

    locked_preview, lock_error = _lock_pending_preview_if_unchanged(
        preview, business_id, customer.id, source_items_json,
    )
    if lock_error == "not_active":
        return {
            "type": "response",
            "message": customer_response(
                "Your pending order is no longer active. Please start a new order.",
                message,
            ),
        }
    if lock_error == "changed":
        return {
            "type": "response",
            "message": customer_response(
                "Your pending order changed while I was processing that request. Please review it and send your change again.",
                message,
            ),
        }
    preview = locked_preview

    preview.items_json = json.dumps(
        items,
        ensure_ascii=False,
    )

    recalculate_record_totals(preview, total)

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

        quantity = item.get(
            "quantity",
            1,
        )

        lines.append(
            f"• *{name}* × {quantity}"
        )
        _append_item_customization_lines(
            lines, item, _currency_symbol_for_business(business_id)
        )

    _append_tax_breakdown(lines, preview, _currency_symbol_for_business(business_id))
    lines.extend([
        "",
        f"Total: {float(preview.total_price or 0):,.0f} {_currency_symbol_for_business(business_id)}",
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

# ============================================================
# MAIN AGENT
# ============================================================

def _load_contextual_order_menu_items(business_id):
    """Load only this restaurant's currently available menu items."""
    from models.menu import Menu

    return (
        Menu.query
        .filter_by(
            business_id=business_id,
            available=True,
        )
        .order_by(
            Menu.category.asc(),
            Menu.name.asc(),
        )
        .all()
    )


def _blocked_order_action_response(message, language):
    """Return the playground's order-mutation block in the customer's language."""
    normalized_language = normalize_language_name(language)
    if normalized_language == "French":
        response_text = (
            "Les actions de commande sont désactivées dans cet espace de test. "
            "Je peux toujours vous aider avec le menu et les recommandations."
        )
    else:
        response_text = order_mutations_blocked_result().get(
            "message",
            "Order actions are disabled in this developer playground.",
        )
    return {
        "type": "response",
        "message": customer_response(response_text, message),
    }


def run_agent(
    business_id,
    phone,
    message,
    language="English",
    history=None,
    image_context=None,
    customer=None,
):

    _agent_total_start = time.perf_counter()

    message = clean_text(
        message
    )

    # ========================================================
    # CUSTOMER LANGUAGE
    # ========================================================

    # Language is detected by run_customer_agent() before run_agent().
    # Do not detect it again here: this avoids duplicate work and keeps
    # language state consistent across the WhatsApp and AI paths.

    language = normalize_language_name(language)

    CUSTOMER_LANGUAGE.set(
        language
    )

    logger.warning(
        "[PERF AGENT] pre-provider stages: %.3fs",
        time.perf_counter() - _agent_total_start,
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

    # Customer-controlled preference memory: handle explicit forget requests
    # before order tools, intent classifiers, or any provider initialization.
    from services.customer_memory import (
        extract_preference_forget_request,
        forget_customer_preferences,
    )
    memory_forget_request = extract_preference_forget_request(message)
    if memory_forget_request is not None:
        if customer is None:
            customer = Customer.query.filter_by(
                phone=phone,
                business_id=business_id,
            ).first()
        memory_result = forget_customer_preferences(
            customer, business_id, memory_forget_request
        )
        db.session.flush()
        deleted_count = int(memory_result.get("deleted_count") or 0)
        preserved_safety_count = int(memory_result.get("preserved_safety_count") or 0)
        if language == "French":
            if memory_forget_request.get("scope") == "specific":
                target = clean_text(memory_forget_request.get("preference_value"))
                reply = (
                    f"J’ai supprimé votre préférence enregistrée concernant {target}."
                    if deleted_count else
                    f"Je n’ai trouvé aucune préférence enregistrée correspondant exactement à {target}; aucune donnée n’a été supprimée."
                )
            else:
                reply = (
                    "J’ai effacé vos préférences alimentaires enregistrées."
                    if deleted_count else
                    "Je n’avais aucune préférence alimentaire enregistrée à effacer."
                )
            if preserved_safety_count:
                reply += " Vos informations d’allergies et restrictions alimentaires sont conservées pour votre sécurité; contactez l’équipe pour les faire vérifier ou corriger."
        else:
            if memory_forget_request.get("scope") == "specific":
                target = clean_text(memory_forget_request.get("preference_value"))
                reply = (
                    f"I've forgotten your saved preference about {target}."
                    if deleted_count else
                    f"I couldn't find an exact saved preference for {target}, so nothing was deleted."
                )
            else:
                reply = (
                    "I've cleared your saved food preferences."
                    if deleted_count else
                    "I didn't have any saved food preferences to clear."
                )
            if preserved_safety_count:
                reply += " I kept allergy and dietary-safety information to protect you; please ask the team to review or correct those records."
        return {"type": "response", "message": customer_response(reply, message)}

    # ========================================================
    # LAZY PROVIDER
    # ========================================================

    provider = None

    def get_provider():

        nonlocal provider

        if provider is None:
            _provider_start = time.perf_counter()
            provider = create_ai_provider()

            logger.warning(
                "[PERF AGENT] provider initialization: %.3fs",
                time.perf_counter() - _provider_start,
            )

        return provider

    # ========================================================
    # IMAGE-ONLY RELATIONSHIP RESPONSE
    # ========================================================

    normalized_message = normalize_text(
        message
    )

    if image_context and normalized_message == "customer sent a photo":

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

    greeting_response = get_greeting_response(normalized_message, language)

    if greeting_response:
        return {
            "type": "response",
            "message": customer_response(
                greeting_response,
                message,
            ),
        }

    # ========================================================
    # FAST GREETING VARIANTS
    # ========================================================
    #
    # These are deterministic greetings expressed as a slightly
    # longer sentence. Keep them local instead of sending them
    # through the LLM.

    fast_greeting_variant_response = get_greeting_variant_response(normalized_message)

    if fast_greeting_variant_response:
        logger.info(
            "Restaurant AI fast greeting variant: %s",
            normalized_message,
        )

        return {
            "type": "response",
            "message": customer_response(
                fast_greeting_variant_response,
                message,
            ),
        }

    pending = None

    # ========================================================
    # FAST PENDING-ORDER CONFIRMATION / REJECTION
    # ========================================================

    confirmation = is_confirmation(message, history)

    rejection = is_rejection(message, history)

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

                try:

                    result = confirm_pending_order(
                        business_id,
                        phone,
                    )

                    return build_tool_response(
                        provider=None,
                        business_id=business_id,
                        phone=phone,
                        message=message,
                        language=language,
                        history=history,
                        tool_result=result,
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

            if rejection:

                try:

                    result = discard_pending_order(
                        business_id,
                        phone,
                    )

                    return build_tool_response(
                        provider=None,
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
    # PENDING ORDER FULFILLMENT
    # ========================================================

    try:

        fulfillment_response = (
            handle_pending_order_fulfillment(
                business_id=business_id,
                phone=phone,
                message=message,
                language=language,
            )
        )

        if fulfillment_response:
            return fulfillment_response

    except Exception:

        logger.exception(
            "Pending order fulfillment handling failed."
        )

    # ========================================================
    # PENDING ORDER QUANTITY FOLLOW-UP
    # ========================================================
    #
    # Quantity follow-ups belong to pending-order state and must
    # be resolved before preference learning or general intent
    # classification. This prevents messages such as:
    #   "make that two"
    #   "change it to 3"
    #   "mets-en deux"
    # from falling through to unnecessary AI work.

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
    # EXPLICIT CUSTOMER PREFERENCE MEMORY
    # ========================================================

    # Greetings return before reaching this point, so simple
    # greetings do not perform unnecessary preference-memory work.
    # Normal messages still learn explicit preferences.

    try:

        # run_customer_agent() already loaded this customer.
        # Reuse the object instead of performing another query.
        # Keep a fallback lookup for direct callers of run_agent().

        if customer is None:

            customer = Customer.query.filter_by(
                phone=phone,
                business_id=business_id,
            ).first()

        if customer:

            learned_preference = (
                learn_explicit_customer_preference(
                    customer=customer,
                    business_id=business_id,
                    message=message,
                )
            )

            # Do not commit ordinary messages.
            # The normal conversation commit in run_customer_agent()
            # will persist any newly learned preference as well.
            if learned_preference is not None:
                db.session.flush()

    except Exception:

        db.session.rollback()

        logger.exception(
            "Explicit customer preference learning failed."
        )

    # Resolve "same as last time" only from this customer's most recent
    # successfully fulfilled order for this restaurant. Never use another
    # customer's history or an unfulfilled/cancelled order as a template.
    if normalize_text(message) in (
        "same as last time", "same as usual", "the usual",
        "comme la derniere fois", "comme d habitude",
    ):
        if not order_mutations_enabled():
            return _blocked_order_action_response(message, language)
        try:
            from models.customer import Customer
            from models.order import Order
            from models.order_item import OrderItem
            from models.menu import Menu
            customer_for_history = Customer.query.filter_by(
                business_id=business_id, phone=phone
            ).first()
            if customer_for_history:
                previous_order = (
                    Order.query.filter(
                        Order.business_id == business_id,
                        Order.customer_id == customer_for_history.id,
                        db.func.lower(Order.status).in_(("delivered", "completed")),
                    )
                    .order_by(Order.created_at.desc(), Order.id.desc())
                    .first()
                )
                previous_items = (
                    OrderItem.query.filter_by(order_id=previous_order.id).all()
                    if previous_order else []
                )
                available_names = {
                    normalize_text(item.name): item.name
                    for item in Menu.query.filter_by(
                        business_id=business_id, available=True
                    ).all() if item.name
                }
                has_historical_customization = any(
                    bool(getattr(item, "modifiers", []) or [])
                    or bool(getattr(item, "special_instructions", None))
                    for item in previous_items
                )
                if has_historical_customization:
                    return {
                        "type": "response",
                        "message": customer_response(
                            "I found your previous order, but it included custom add-ons or kitchen instructions. Please tell me which customizations you want this time so I don't assume they are unchanged.",
                            message,
                        ),
                    }
                if previous_items and not all(
                    normalize_text(item.name) in available_names
                    and 1 <= int(item.quantity or 0) <= 20
                    for item in previous_items
                ):
                    return {
                        "type": "response",
                        "message": customer_response(
                            "Some items from your previous order are no longer available. I can help you choose from the current menu instead.",
                            message,
                        ),
                    }
                if previous_items and all(
                    normalize_text(item.name) in available_names
                    and 1 <= int(item.quantity or 0) <= 20
                    for item in previous_items
                ):
                    historical_order_text = "order " + ", ".join(
                        f"{int(item.quantity)} {available_names[normalize_text(item.name)]}"
                        for item in previous_items
                    )
                    historical_preview = create_order_preview(
                        business_id, phone, historical_order_text
                    )
                    if historical_preview.get("success"):
                        return build_tool_response(
                            provider=None, business_id=business_id, phone=phone,
                            message=message, language=language, history=history,
                            tool_result=historical_preview,
                        )
        except Exception:
            logger.exception("Customer's previous-order context resolution failed.")

    # Resolve a bare quantity answer only when the recent assistant explicitly
    # asked for quantity and exactly one available menu item is identifiable.
    from services.ai.conversation_state import parse_quantity_only_reply
    contextual_quantity = parse_quantity_only_reply(message)
    if contextual_quantity is not None and history:
        try:
            from models.menu import Menu
            menu_items_for_context = Menu.query.filter_by(
                business_id=business_id, available=True
            ).all()
            resolved_quantity = resolve_quantity_reply_from_history(
                message, history, menu_items_for_context
            )
            if resolved_quantity:
                quantity_order = create_order_preview(
                    business_id, phone,
                    f"order {resolved_quantity['quantity']} {resolved_quantity['name']}",
                )
                if quantity_order.get("success"):
                    return build_tool_response(
                        provider=None, business_id=business_id, phone=phone,
                        message=message, language=language, history=history,
                        tool_result=quantity_order,
                    )
                if quantity_order.get("blocked"):
                    return _blocked_order_action_response(message, language)
        except Exception:
            logger.exception("Contextual quantity reply resolution failed.")

    # ========================================================
    # FAST CLASSIFICATION
    # ========================================================

    contextual_followup = is_ambiguous_followup(message)
    classification = (
        None
        if contextual_followup
        else classify_message_fast(message)
    )

    logger.info(
        "Restaurant AI fast classification: %s",
        classification,
    )
    emit_ai_event(
        "ai_intent_classified",
        business_id=business_id,
        stage="fast_classifier",
        outcome="deferred_to_model" if classification is None else "classified",
        intent=classification or "llm_required",
    )

    # ========================================================
    # LOCAL CONVERSATIONAL FAST PATH
    # ========================================================
    #
    # Simple conversational messages should never require:
    #   1. an AI classification call
    #   2. a second AI natural-response call
    #
    # Keep this intentionally conservative. Only messages with
    # an unmistakable conversational meaning are handled here.
    # Ambiguous messages continue through the normal AI classifier.

    if classification is None:

        local_conversational_response = get_local_conversational_response(normalized_message)

        if local_conversational_response:

            logger.info(
                "Restaurant AI local conversational fast path: %s",
                normalized_message,
            )

            return {
                "type": "response",
                "message": customer_response(
                    local_conversational_response,
                    message,
                ),
            }

    # ========================================================
    # AI CLASSIFICATION FALLBACK
    # ========================================================

    if classification is None and not contextual_followup:

        # The structured Decisions API is the first model fallback. It only
        # classifies intent; all order/payment actions remain in existing
        # deterministic tools and validation paths.
        classification = classify_with_decision_engine(message)

        if classification is None:
            classification = classify_message(
                get_provider(),
                message,
            )

    logger.info(
        "Restaurant AI classification: %s",
        classification,
    )

    # Resolve a concise acceptance of the assistant's latest single-item offer.
    # Existing pending-order confirmations are processed earlier above.
    if is_contextual_acceptance(message) and history:
        try:
            from models.menu import Menu

            last_assistant_response = next(
                (
                    clean_text(entry.get("response"))
                    for entry in reversed(history)
                    if isinstance(entry, dict) and clean_text(entry.get("response"))
                ),
                "",
            )
            available_menu_items = (
                Menu.query
                .filter_by(business_id=business_id, available=True)
                .all()
            )
            recent_offer = resolve_single_item_from_assistant_response(
                last_assistant_response,
                available_menu_items,
            )
            if recent_offer:
                resolved_order_text = (
                    f"order {recent_offer['quantity']} {recent_offer['name']}"
                )
                result = create_order_preview(
                    business_id, phone, resolved_order_text
                )
                if result.get("blocked"):
                    return _blocked_order_action_response(message, language)
                if result.get("success"):
                    preview = result.get("preview") or {}
                    preview_items = preview.get("items") or []
                    currency = (
                        clean_text(preview.get("currency"))
                        or _currency_symbol_for_business(business_id)
                    )
                    response_lines = ["Your order:", ""]
                    for preview_item in preview_items:
                        response_lines.append(
                            f"• *{clean_text(preview_item.get('name'))}* × "
                            f"{int(preview_item.get('quantity') or 1)}"
                        )
                        _append_item_customization_lines(
                            response_lines, preview_item, currency
                        )
                    _append_tax_breakdown(response_lines, preview, currency)
                    response_lines.extend([
                        "",
                        f"Total: {float(preview.get('total') or 0):,.0f} {currency}",
                        "",
                        "Would you like delivery or pickup?"
                        if language != "French"
                        else "Souhaitez-vous une livraison ou un retrait ?",
                    ])
                    response_lines = translate_order_preview_for_customer(
                        response_lines, language, provider=None
                    )
                    return {
                        "type": "response",
                        "message": customer_response("\n".join(response_lines), message),
                    }
                if result.get("blocked"):
                    blocked_message = (
                        "Les actions de commande sont désactivées dans cet espace de test. "
                        "Je n’ai donc rien ajouté à votre commande."
                        if language == "French"
                        else "Order actions are disabled in this developer playground. "
                             "I have not added anything to your order."
                    )
                    return {
                        "type": "response",
                        "message": customer_response(blocked_message, message),
                    }
        except Exception:
            logger.exception("Recent menu-offer acceptance resolution failed.")

    # Never let a context-free model guess what a short reference means.
    # A single, clearly identified recent menu offer may already have been
    # resolved above; all other ambiguous follow-ups require clarification.
    if contextual_followup:
        clarification = (
            "Pouvez-vous préciser ce que vous souhaitez dire ? "
            "Quel article et quelle quantité voulez-vous ?"
            if language == "French"
            else "Just to make sure I get it right, which item do you mean, "
                 "and what would you like me to do with it?"
        )
        return {
            "type": "response",
            "message": customer_response(clarification, message),
        }

    # ========================================================
    # CUSTOMER FEEDBACK / RELATIONSHIP RESPONSE
    # ========================================================

    if classification == "feedback":
        return handle_customer_feedback(
            customer=customer,
            business_id=business_id,
            phone=phone,
            message=message,
            language=language,
            history=history,
            image_context=image_context,
            provider_factory=get_provider,
            classify_customer_feedback_fn=classify_customer_feedback,
            classify_customer_feedback_ai_fn=classify_customer_feedback_ai,
            get_recent_relevant_order_fn=get_recent_relevant_order,
            save_customer_interaction_fn=save_customer_interaction,
            generate_feedback_response_fn=generate_feedback_response,
            db_session=db.session,
            customer_response_fn=customer_response,
        )

    # ========================================================
    # FAST CHAT RESPONSE
    # ========================================================

    if classification == "chat":
        return handle_chat_intent(
            normalized_message=normalized_message,
            business_id=business_id,
            phone=phone,
            message=message,
            language=language,
            history=history,
            pending=pending,
            customer_id=(customer.id if customer else None),
            get_pending_order_fn=get_pending_order,
            provider_factory=get_provider,
            generate_natural_response_fn=generate_natural_response,
            customer_response_fn=customer_response,
        )

    # ========================================================
    # OFF TOPIC
    # ========================================================

    if classification == "off_topic":
        return handle_off_topic_intent(
            message=message,
            customer_response_fn=customer_response,
        )

    # ========================================================
    # RESTAURANT INFO
    # ========================================================

    if classification == "restaurant_info":
        return handle_restaurant_info_intent(
            business_id=business_id,
            phone=phone,
            message=message,
            language=language,
            history=history,
            get_restaurant_info_fn=get_restaurant_info,
            provider_factory=get_provider,
            build_tool_response_fn=build_tool_response,
            customer_response_fn=customer_response,
        )

    # ========================================================
    # ORDER INTENT
    # ========================================================

    if classification == "order":

        if not order_mutations_enabled():
            return _blocked_order_action_response(message, language)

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

        contextual_order_response = try_resolve_contextual_order_reference(
            normalized_message=normalize_text(message),
            message=message,
            history=history,
            language=language,
            business_id=business_id,
            phone=phone,
            customer_id=(customer.id if customer else None),
            menu_items_loader_fn=_load_contextual_order_menu_items,
            format_history_fn=format_history,
            provider_factory=get_provider,
            clean_text_fn=clean_text,
            create_order_preview_fn=create_order_preview,
            recommendation_opted_out_fn=recommendation_opted_out,
            build_complementary_suggestion_fn=build_complementary_suggestion,
            currency_symbol_for_business_fn=_currency_symbol_for_business,
            compose_order_preview_lines_fn=compose_order_preview_lines,
            append_item_customization_lines_fn=_append_item_customization_lines,
            append_tax_breakdown_fn=_append_tax_breakdown,
            translate_order_preview_fn=translate_order_preview_for_customer,
            customer_response_fn=customer_response,
        )
        if contextual_order_response is not None:
            return contextual_order_response

        # --------------------------------------------------------
        # NORMAL EXPLICIT ORDER PATH
        # --------------------------------------------------------


        try:

            result = create_order_preview(
                business_id,
                phone,
                message,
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
                    items = preview.get("items", [])
                    suggestion = None
                    if not recommendation_opted_out(message):
                        suggestion = build_complementary_suggestion(
                            business_id,
                            items,
                            customer_id=(customer.id if customer else None),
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
                    lines = compose_order_preview_lines(
                        preview=preview,
                        currency_symbol=_currency_symbol_for_business(business_id),
                        closing_prompt="Please confirm your order.",
                        language=language,
                        clean_text_fn=clean_text,
                        append_item_customization_lines_fn=_append_item_customization_lines,
                        append_tax_breakdown_fn=_append_tax_breakdown,
                        translate_order_preview_fn=translate_order_preview_for_customer,
                        suggestion=suggestion,
                    )
                    return {
                        "type": "response",
                        "message": customer_response("\n".join(lines), message),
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

        pending_modification = modify_pending_order(
            business_id,
            phone,
            message,
            language,
        )

        if pending_modification is not None:
            return pending_modification

        try:

            result = modify_active_order(
                business_id,
                phone,
                message,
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
                        f"{float(total):,.0f} {_currency_symbol_for_business(business_id)}"
                    )

                except (
                    TypeError,
                    ValueError,
                ):

                    total_text = (
                        f"{total or 0} {_currency_symbol_for_business(business_id)}"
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
                business_id=business_id,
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
    # RECOMMENDATION
    # ========================================================

    if classification == "recommendation":
        try:
            if customer and customer_has_food_safety_constraints(
                customer.id, business_id
            ):
                safety_response = (
                    "Je note votre allergie ou restriction alimentaire. "
                    "Les informations actuelles du menu ne me permettent pas "
                    "de vérifier quels plats sont adaptés. Je préfère demander "
                    "confirmation à l'équipe du restaurant avant de vous recommander un plat."
                    if language == "French"
                    else "I have your allergy or dietary restriction noted. "
                    "The current menu information does not let me verify which "
                    "dishes are suitable, so I'll need the restaurant team to "
                    "confirm before recommending a dish."
                )
                return {
                    "type": "response",
                    "message": customer_response(safety_response, message),
                }

            recommendations = recommend_menu(
                business_id,
                limit=5,
                customer_id=customer.id if customer else None,
            )
            response_text = build_grounded_recommendation_response(
                message=message,
                language=language,
                recommendations=recommendations,
                currency_symbol=_currency_symbol_for_business(business_id),
            )
            return {
                "type": "response",
                "message": customer_response(response_text, message),
            }
        except Exception:
            logger.exception("Grounded recommendation response failed.")
            fallback = (
                "Je peux vous aider à choisir. Quel type de plat recherchez-vous ?"
                if language == "French"
                else "I can help you choose. What kind of food are you in the mood for?"
            )
            return {
                "type": "response",
                "message": customer_response(fallback, message),
            }

    # ========================================================
    # FINAL NATURAL RESPONSE FALLBACK
    # ========================================================

    if pending is None:

        pending = get_pending_order(
            business_id,
            phone,
        )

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
    )
