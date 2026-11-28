"""Deterministic helpers for resolving concise replies to recent menu offers."""
import re
import unicodedata

from services.ai.menu_customizations import MAX_ORDER_ITEM_QUANTITY


def _normalize(value):
    value = unicodedata.normalize("NFKD", str(value or "").lower())
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return " ".join(value.split())


def is_contextual_acceptance(message):
    text = _normalize(message)
    phrases = {
        "ok je prends", "okay je prends", "oui je prends", "je prends",
        "je vais prendre", "je le prends", "d accord je prends",
        "ca marche je prends", "parfait je prends", "oui parfait",
        "ok parfait", "vas y je prends", "yes please", "i ll take it",
        "ill take it", "i will take it", "i ll have that",
        "ill have that", "i will have that", "that sounds good", "go ahead",
        "i ll take that", "ill take that", "i will take that",
    }
    return text in phrases


def resolve_single_item_from_assistant_response(assistant_response, menu_items):
    response = _normalize(assistant_response)
    if not response:
        return None

    offer_markers = (
        "would you like", "shall i", "want me to", "do you want",
        "souhaitez vous", "voulez vous", "voudriez vous",
        "je vous recommande", "je recommande", "je vous conseille",
        "je conseille", "recommend", "specialite", "specialty",
        "meilleur", "meilleure", "excellent choix", "excellent option",
        "great choice", "good choice", "best choice", "best option",
        "excellent pick", "you could try", "you may like",
    )
    if not any(marker in response for marker in offer_markers):
        return None

    matches = {}
    for item in menu_items or []:
        item_id = getattr(item, "id", None)
        item_name = str(getattr(item, "name", "") or "").strip()
        if item_id is None or not item_name:
            continue
        variants = [item_name]
        variants.extend(part.strip() for part in item_name.split("/") if part.strip())
        if any(
            re.search(r"(?<![a-z0-9])" + re.escape(_normalize(variant)) + r"(?![a-z0-9])", response)
            for variant in variants if _normalize(variant)
        ):
            matches[item_id] = item

    if len(matches) != 1:
        return None

    item = next(iter(matches.values()))
    quantity = 1
    quantity_match = re.search(
        r"\b(?:add|adding|ajoute|ajoutez|ajouter|en ajouter)\s+(\d+)\b",
        response,
    )
    if quantity_match:
        quantity = int(quantity_match.group(1))
        if quantity < 1 or quantity > MAX_ORDER_ITEM_QUANTITY:
            return None

    return {
        "id": item.id,
        "name": str(item.name).strip(),
        "price": float(getattr(item, "price", 0) or 0),
        "quantity": quantity,
    }
