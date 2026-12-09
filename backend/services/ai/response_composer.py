"""Pure customer-facing response composition helpers.

Business and conversation access are supplied by the orchestration layer.
This module formats data and prompts; it never performs order/payment writes.
"""

from __future__ import annotations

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

def build_menu_response(
    tool_result,
    language="English",
    customer_message="",
    provider=None,
    *,
    business_id=None,
    clean_text_fn,
    customer_response_fn,
    currency_symbol_for_business_fn,
    translate_menu_for_customer_fn,
):

    if not isinstance(
        tool_result,
        dict,
    ):

        return {
            "type": "response",
            "message": customer_response_fn(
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
            "message": customer_response_fn(
                tool_result.get("message")
                or
                "I'm unable to access the menu right now. "
                "Please try again.",
                customer_message,
            ),
        }

    if tool_result.get("category_overview"):
        categories = [
            clean_text_fn(category)
            for category in (tool_result.get("categories") or [])
            if clean_text_fn(category)
        ]

        if not categories:
            return {
                "type": "response",
                "message": customer_response_fn(
                    "No menu categories are currently available.",
                    customer_message,
                ),
            }

        if language == "French":
            header = "🍽️ *Catégories du menu*"
            question = "Quelle catégorie souhaitez-vous consulter ?"
        else:
            header = "🍽️ *Menu Categories*"
            question = "Which category would you like to explore?"

        lines = [header, ""]

        for category in categories:
            parts = [
                clean_text_fn(part)
                for part in category.split("/")
                if clean_text_fn(part)
            ]

            if len(parts) > 1:
                display_name = (
                    parts[-1]
                    if language == "French"
                    else parts[0]
                )
            else:
                display_name = parts[0]

            lines.append(f"• {display_name}")

        lines.extend(["", question])

        return {
            "type": "response",
            "message": customer_response_fn(
                "\n".join(lines),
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
            "message": customer_response_fn(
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

        name = clean_text_fn(
            item.get("name")
            or item.get("title")
            or "Menu item"
        )

        if not name:
            continue

        category = clean_text_fn(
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
            "message": customer_response_fn(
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

            name = clean_text_fn(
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
                        f"{float(price):,.0f} "
                        f"{clean_text_fn(item.get('currency')) or currency_symbol_for_business_fn(business_id)}"
                    )

                except (
                    TypeError,
                    ValueError,
                ):

                    price_text = clean_text_fn(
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

    lines = translate_menu_for_customer_fn(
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
    *,
    format_history_fn,
    customer_response_fn,
):

    order_context = build_feedback_order_context(
        order
    )

    history_text = format_history_fn(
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
        else customer_response_fn(
            "Thank you for your feedback. "
            "We really appreciate you taking the time to let us know.",
            message,
        )
    )
