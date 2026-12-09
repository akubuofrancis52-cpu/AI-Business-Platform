"""Deterministic helpers for resolving concise replies to recent menu offers."""
import re
import unicodedata

from services.ai.menu_customizations import MAX_ORDER_ITEM_QUANTITY


def _normalize(value):
    value = unicodedata.normalize("NFKD", str(value or "").lower())
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return " ".join(value.split())



_AMBIGUOUS_FOLLOWUPS = {
    # English: these messages need a prior turn or an explicit clarification.
    "two please", "that one", "same as last time", "make it bigger",
    "yes do that", "the usual", "one more", "change it",
    "i will take that", "can you do it like before",
    # French equivalents.
    "deux s il vous plait", "celui la", "comme la derniere fois",
    "faites le plus grand", "oui faites ca", "comme d habitude",
    "encore un", "changez le", "je vais prendre ca",
    "vous pouvez faire comme avant",
}


def is_ambiguous_followup(message):
    """Return True for short references whose intent depends on prior turns."""
    text = _normalize(message).rstrip(" ?!.,")
    return text in _AMBIGUOUS_FOLLOWUPS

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
        "that one", "this one", "yes do that", "celui la",
        "oui faites ca", "je vais prendre ca", "je prends celui la",
        "oui celui la", "c est bon je prends",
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


_QUANTITY_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "un": 1, "une": 1, "deux": 2, "trois": 3, "quatre": 4, "cinq": 5,
}


def parse_quantity_only_reply(message):
    """Parse a bare quantity answer; return None for non-quantity text."""
    text = _normalize(message)
    text = re.sub(r"^(?:please|s il vous plait)\s+", "", text)
    text = re.sub(r"\s+(?:please|s il vous plait)$", "", text)
    match = re.fullmatch(r"(\d+|one|two|three|four|five|un|une|deux|trois|quatre|cinq)", text)
    if not match:
        return None
    try:
        quantity = int(match.group(1)) if match.group(1).isdigit() else _QUANTITY_WORDS[match.group(1)]
    except (ValueError, KeyError):
        return None
    if not 1 <= quantity <= MAX_ORDER_ITEM_QUANTITY:
        return None
    return quantity


def resolve_quantity_reply_from_history(message, history, menu_items):
    """Resolve a bare quantity only when the recent assistant explicitly asked quantity."""
    quantity = parse_quantity_only_reply(message)
    if quantity is None or not isinstance(history, list) or not history:
        return None

    recent_assistant = next((
        _normalize(entry.get("response"))
        for entry in reversed(history[-4:])
        if isinstance(entry, dict) and _normalize(entry.get("response"))
    ), "")
    quantity_prompts = (
        "how many", "what quantity", "how much would you like",
        "how many would you like", "combien", "quelle quantite",
        "combien en voulez vous", "vous en voulez combien",
    )
    if not any(prompt in recent_assistant for prompt in quantity_prompts):
        return None

    # Prefer the most recent assistant/user context, but require exactly one
    # distinct available menu item across that short context window.
    context = " ".join(
        _normalize(entry.get(key))
        for entry in history[-4:] if isinstance(entry, dict)
        for key in ("message", "response") if entry.get(key)
    )
    matches = {}
    for item in menu_items or []:
        item_id = getattr(item, "id", None)
        name = _normalize(getattr(item, "name", ""))
        if item_id is None or not name:
            continue
        if re.search(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])", context):
            matches[item_id] = item
    if len(matches) != 1:
        return None
    item = next(iter(matches.values()))
    return {"id": item.id, "name": str(item.name).strip(), "quantity": quantity}
