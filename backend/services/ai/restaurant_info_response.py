"""Deterministic customer-facing restaurant-information responses.

This helper is deliberately independent of Flask, database models, and agent
orchestration. Formatting callbacks are injected by the caller.
"""

from __future__ import annotations


def compose_restaurant_info_response(
    *,
    success,
    tool_result,
    language,
    clean_text_fn,
    make_response_fn,
):
    """Compose a known restaurant-information response, or return ``None``.

    Returning ``None`` preserves the caller's existing fallback behavior when
    the payload is not an information result or lacks the requested value.
    """
    is_french = str(language or "").strip().casefold() in {
        "french", "fr", "fr-fr",
    }

    def make_response(text):
        return make_response_fn(text)

    if (
        success
        and tool_result.get("info_type")
    ):

        info_type = str(
            tool_result.get("info_type")
        ).strip()

        if info_type == "opening_hours":

            hours = clean_text_fn(
                tool_result.get("opening_hours")
            )

            if hours:
                return make_response(
                    f"Nos horaires d'ouverture sont : {hours}" if is_french else f"Our opening hours are: {hours}"
                )

        elif info_type == "delivery":

            delivery = clean_text_fn(
                tool_result.get("delivery_policy")
            )

            if delivery:
                return make_response(
                    delivery
                )

        elif info_type == "address":

            address = clean_text_fn(
                tool_result.get("address")
            )

            if address:
                return make_response(
                    f"Notre adresse est : {address}" if is_french else f"Our address is: {address}"
                )

        elif info_type == "phone":

            restaurant_phone = clean_text_fn(
                tool_result.get("phone")
            )

            if restaurant_phone:
                return make_response(
                    (
                        f"Vous pouvez nous joindre au : {restaurant_phone}"
                        if is_french
                        else f"You can reach us at: {restaurant_phone}"
                    )
                )

        elif info_type == "about":

            name = clean_text_fn(
                tool_result.get("name")
            )

            business_type = clean_text_fn(
                tool_result.get("business_type")
            )

            categories = [
                clean_text_fn(category)
                for category in (
                    tool_result.get(
                        "menu_categories",
                        []
                    )
                )
                if clean_text_fn(category)
            ]

            menu_items = tool_result.get(
                "menu_items",
                []
            )

            lines = []

            if name:
                lines.append(
                    f"Bienvenue chez {name} !" if is_french else f"Welcome to {name}!"
                )

            if business_type:
                lines.append(
                    (
                        f"{name} est un établissement de type {business_type.lower()}, "
                        "proposant des repas, des boissons rafraîchissantes "
                        "et des desserts pour tous les goûts."
                        if is_french
                        else (
                            f"{name} is a {business_type.lower()} "
                            "bringing together satisfying meals, "
                            "refreshing drinks, and sweet treats "
                            "for different tastes and occasions."
                        )
                    )
                )

            else:
                lines.append(
                    (
                        f"{name} propose une variété de repas, de boissons "
                        "et de desserts pour tous les goûts."
                        if is_french
                        else (
                            f"{name} offers a variety of "
                            "meals, drinks, and desserts "
                            "for different tastes and occasions."
                        )
                    )
                )

            if categories:

                if len(categories) > 1:
                    category_text = (
                        ", ".join(
                            categories[:-1]
                        )
                        + (
                            f" et {categories[-1]}"
                            if is_french
                            else f", and {categories[-1]}"
                        )
                    )
                else:
                    category_text = categories[0]

                lines.append(
                    (f"Notre menu propose : {category_text}." if is_french else f"Our menu brings together {category_text}.")
                )

            category_items = {}

            for item in menu_items:

                item_name = clean_text_fn(
                    item.get("name")
                )

                category = clean_text_fn(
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
                    "Voici quelques incontournables :" if is_french else "Here are some of the highlights:"
                ]

                for category, items in (
                    category_items.items()
                ):

                    selected_items = items[:4]

                    highlight_lines.append(
                        f"• {category}{' : ' if is_french else ': '}"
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
                (
                    "Que vous ayez envie d'un repas savoureux, d'une boisson "
                    "rafraîchissante ou d'un dessert, plusieurs options s'offrent à vous."
                    if is_french
                    else (
                        "Whether you're looking for something "
                        "quick and savory, a refreshing drink, "
                        "or a dessert to finish things off, "
                        "there's plenty to explore."
                    )
                )
            )

            lines.append(
                (
                    "Dites-moi ce qui vous ferait envie et je vous aiderai "
                    "à choisir parmi notre menu."
                    if is_french
                    else (
                        "Tell me what you're craving and "
                        "I'll help you choose something "
                        "from the menu."
                    )
                )
            )

            return make_response(
                "\n\n".join(lines)
            )

        elif info_type == "general":

            name = clean_text_fn(
                tool_result.get("name")
            )

            business_type = clean_text_fn(
                tool_result.get("business_type")
            )

            menu_count = tool_result.get(
                "menu_count",
                0
            )

            categories = [
                clean_text_fn(category)
                for category in (
                    tool_result.get(
                        "menu_categories",
                        []
                    )
                )
                if clean_text_fn(category)
            ]

            menu_items = tool_result.get(
                "menu_items",
                []
            )

            lines = []

            if name:
                lines.append(
                    f"Bienvenue chez {name} !" if is_french else f"Welcome to {name}!"
                )

            if business_type:
                lines.append(
                    (
                        f"Nous sommes un établissement de type {business_type.lower()}, "
                        "avec une variété de plats, de boissons et de desserts."
                        if is_french
                        else (
                            f"We're a {business_type.lower()} "
                            "focused on giving customers a "
                            "variety of tasty options in one place."
                        )
                    )
                )

            # General restaurant-information results carry these public
            # business details. Include them in the reachable branch rather
            # than leaving the old duplicate `general` branch dead.
            address = clean_text_fn(tool_result.get("address"))
            phone_number = clean_text_fn(tool_result.get("phone"))
            opening_hours = clean_text_fn(tool_result.get("opening_hours"))
            delivery_policy = clean_text_fn(tool_result.get("delivery_policy"))

            if address:
                lines.append(f"Adresse : {address}" if is_french else f"Address: {address}")
            if phone_number:
                lines.append(f"Téléphone : {phone_number}" if is_french else f"Phone: {phone_number}")
            if opening_hours:
                lines.append(f"Horaires d'ouverture : {opening_hours}" if is_french else f"Opening hours: {opening_hours}")
            if delivery_policy:
                lines.append(f"Livraison : {delivery_policy}" if is_french else f"Delivery: {delivery_policy}")

            if menu_count:
                lines.append(
                    (f"Notre menu propose actuellement {menu_count} articles disponibles" if is_french else f"Our menu currently features {menu_count} available items")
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
                    (
                    "Vous pouvez choisir parmi " + ", ".join(categories)
                    + ", avec des plats, des collations, des boissons et des desserts."
                    if is_french
                    else (
                        "You can choose from " + ", ".join(categories)
                        + ", with options ranging from savory meals and snacks to drinks and desserts."
                    )
                )
                )

            # Mention a few real menu highlights.
            highlights = []

            for item in menu_items[:6]:

                item_name = clean_text_fn(
                    item.get("name")
                )

                if item_name:
                    highlights.append(
                        item_name
                    )

            if highlights:

                lines.append(
                    ("Quelques incontournables du menu : " if is_french else "Some of the menu highlights include ")
                    + ", ".join(
                        highlights[:-1]
                    )
                    + (
                        f"{' et ' if is_french else ', and '}{highlights[-1]}."
                        if len(highlights) > 1
                        else "."
                    )
                )

            lines.append(
                (
                    "Que vous cherchiez un repas copieux, une boisson rafraîchissante "
                    "ou un dessert, plusieurs options sont disponibles."
                    if is_french
                    else (
                        "Whether you're looking for "
                        "something quick and filling, "
                        "a refreshing drink, or a sweet "
                        "dessert, there are several options "
                        "to choose from."
                    )
                )
            )

            lines.append(
                (
                    "Dites-moi ce qui vous ferait envie et je vous aiderai "
                    "à choisir parmi notre menu."
                    if is_french
                    else (
                        "Tell me what you're in the mood for "
                        "and I can help you choose something "
                        "from the menu."
                    )
                )
            )

            return make_response(
                "\n\n".join(
                    lines
                )
            )

    return None
