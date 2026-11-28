import json
import math
import re
from decimal import Decimal, InvalidOperation


MAX_ORDER_ITEM_QUANTITY = 1000


def _normalize_name(value):
    return re.sub(r"\s+", " ", str(value or "").strip().casefold())


def normalize_menu_modifiers_json(raw_value):
    """Validate and normalize restaurant-configured menu add-ons."""
    raw_value = str(raw_value or "").strip()
    if not raw_value:
        return None

    try:
        parsed = json.loads(raw_value)
    except json.JSONDecodeError as exc:
        raise ValueError("Add-ons must be valid JSON.") from exc

    if not isinstance(parsed, list):
        raise ValueError("Add-ons must be a JSON array.")
    if len(parsed) > 20:
        raise ValueError("A menu item can have at most 20 add-ons.")

    normalized = []
    seen = set()

    for index, option in enumerate(parsed, start=1):
        if not isinstance(option, dict):
            raise ValueError(f"Add-on {index} must be an object.")

        name = str(option.get("name") or "").strip()
        if not name or len(name) > 80:
            raise ValueError(f"Add-on {index} needs a name of 1–80 characters.")

        key = _normalize_name(name)
        if key in seen:
            raise ValueError(f"Duplicate add-on name: {name}.")
        seen.add(key)

        try:
            price = Decimal(str(option.get("price", 0)))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError(f"Add-on {name} has an invalid price.") from exc
        if not price.is_finite() or price < 0:
            raise ValueError(f"Add-on {name} price must be non-negative.")

        try:
            max_quantity = int(option.get("max_quantity", 10))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Add-on {name} has an invalid max_quantity.") from exc
        if not 1 <= max_quantity <= 10:
            raise ValueError(f"Add-on {name} max_quantity must be between 1 and 10.")

        normalized.append({
            "name": name,
            "price": float(price),
            "max_quantity": max_quantity,
        })

    return json.dumps(normalized, ensure_ascii=False)


def get_menu_modifiers(menu_item):
    raw_value = getattr(menu_item, "modifiers_json", None)
    if not raw_value:
        return []
    try:
        parsed = json.loads(raw_value)
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict) and item.get("name")]


def validate_requested_customizations(
    menu_item,
    requested_modifiers=None,
    special_instructions=None,
):
    """Resolve only configured add-ons and price them from database config."""
    available = get_menu_modifiers(menu_item)
    by_name = {
        _normalize_name(option.get("name")): option
        for option in available
    }

    if requested_modifiers is None:
        requested_modifiers = []
    elif isinstance(requested_modifiers, (str, dict)):
        requested_modifiers = [requested_modifiers]
    elif not isinstance(requested_modifiers, list):
        requested_modifiers = [requested_modifiers]

    selected = []
    unmatched = []

    for requested in requested_modifiers:
        if isinstance(requested, dict):
            name = str(requested.get("name") or "").strip()
            raw_quantity = requested.get("quantity", 1)
        else:
            name = str(requested or "").strip()
            raw_quantity = 1

        if not name:
            continue

        option = by_name.get(_normalize_name(name))
        if not option:
            unmatched.append(name)
            continue

        try:
            quantity = int(raw_quantity or 1)
        except (TypeError, ValueError):
            quantity = 1

        max_quantity = int(option.get("max_quantity", 10) or 10)
        if quantity < 1 or quantity > max_quantity:
            unmatched.append(
                f"{name} (quantity must be between 1 and {max_quantity})"
            )
            continue

        try:
            unit_price = float(option.get("price", 0) or 0)
        except (TypeError, ValueError):
            unmatched.append(name)
            continue
        if not math.isfinite(unit_price) or unit_price < 0:
            unmatched.append(name)
            continue

        selected.append({
            "name": str(option["name"]),
            "price": unit_price,
            "quantity": quantity,
        })

    instructions = str(special_instructions or "").strip()
    instructions = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", instructions)
    instructions = re.sub(r"\s+", " ", instructions).strip()
    if len(instructions) > 500:
        unmatched.append("Special instructions exceed 500 characters")
        instructions = instructions[:500]

    try:
        base_price = float(getattr(menu_item, "price", 0) or 0)
    except (TypeError, ValueError):
        base_price = 0.0
        unmatched.append("Menu item has an invalid price")
    if not math.isfinite(base_price) or base_price < 0:
        base_price = 0.0
        unmatched.append("Menu item has an invalid price")

    modifiers_total = sum(
        modifier["price"] * modifier["quantity"]
        for modifier in selected
    )

    return {
        "base_price": base_price,
        "price": base_price + modifiers_total,
        "modifiers": selected,
        "special_instructions": instructions,
        "unmatched": unmatched,
    }
