"""Grounded, deterministic customer-facing menu recommendations."""

import re


def build_grounded_recommendation_response(
    message,
    language,
    recommendations,
    currency_symbol,
):
    """Build a concise recommendation using only returned menu facts."""
    items = [item for item in (recommendations or []) if isinstance(item, dict)][:2]
    if not items:
        return (
            "Je n’ai pas trouvé de plat disponible à proposer pour le moment."
            if language == "French"
            else "I couldn't find an available menu item to recommend right now."
        )

    normalized = re.sub(r"[^a-z0-9\s]", " ", str(message or "").lower())
    normalized = " ".join(normalized.split())
    asks_popularity = any(
        term in normalized
        for term in ("popular", "most ordered", "best seller", "best-selling", "best", "meilleur", "meilleure", "populaire")
    )

    if language == "French":
        lines = []
        if asks_popularity:
            lines.append(
                "Je n’ai pas de données vérifiées sur les ventes pour désigner le plat le plus populaire. "
                "Voici toutefois une option du menu :"
            )
        else:
            lines.append("Voici une option du menu que vous pouvez considérer :")
    else:
        lines = []
        if asks_popularity:
            lines.append(
                "I don't have verified sales data to identify the most popular dish. "
                "Here is an option from the menu:"
            )
        else:
            lines.append("Here is an option from the menu you could consider:")

    for item in items:
        name = str(item.get("name") or "Menu item").strip()
        description = str(item.get("description") or "").strip()
        try:
            price = f"{float(item.get('price')):,.0f} {currency_symbol}"
        except (TypeError, ValueError):
            price = None

        line = f"• *{name}*"
        if description:
            line += f" — {description}"
        if price:
            line += f" ({price})"
        lines.append(line)

    lines.append(
        "Lequel vous intéresse ?" if language == "French" else "Would you like one of these?"
    )
    return "\n".join(lines)
