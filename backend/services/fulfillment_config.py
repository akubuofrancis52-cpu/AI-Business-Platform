"""Tenant-scoped deterministic fulfilment policy and delivery-zone matching."""

import re
import unicodedata
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from services.business_config import get_business_settings, get_business_currency


def _decimal(value, *, field_name="amount"):
    try:
        amount = Decimal(str(value if value is not None else 0).strip())
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"{field_name} must be a valid amount.")
    if not amount.is_finite() or amount < 0:
        raise ValueError(f"{field_name} must be a finite non-negative amount.")
    return amount


def normalize_zone_text(value):
    value = unicodedata.normalize("NFKD", str(value or ""))
    value = "".join(char for char in value if not unicodedata.combining(char))
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", value.lower())).strip()


def parse_delivery_zones(raw):
    """Parse one zone per line as `zone name|fee`; blank input means unrestricted."""
    zones = []
    seen = set()
    for line_number, line in enumerate(str(raw or "").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        if "|" not in line:
            raise ValueError(f"Delivery zone line {line_number} must use: Zone name|Fee")
        name, fee_raw = (part.strip() for part in line.split("|", 1))
        normalized = normalize_zone_text(name)
        if not name or len(name) > 120 or not normalized:
            raise ValueError(f"Delivery zone line {line_number} has an invalid name.")
        if normalized in seen:
            raise ValueError(f"Delivery zone '{name}' is duplicated.")
        fee = _decimal(fee_raw, field_name=f"Delivery fee on line {line_number}")
        seen.add(normalized)
        zones.append({"name": name, "normalized": normalized, "fee": fee})
    return zones


def get_fulfillment_config(business_id):
    settings = get_business_settings(business_id)
    if settings is None:
        return {
            "delivery_enabled": True,
            "pickup_enabled": True,
            "minimum_order_amount": Decimal("0"),
            "base_delivery_fee": Decimal("0"),
            "delivery_fee_taxable": False,
            "delivery_zones": [],
            "estimated_prep_time_minutes": 30,
            "accepting_orders": True,
            "enforce_business_hours": False,
            "opening_schedule_text": None,
            "timezone": "Africa/Porto-Novo",
        }
    zones = parse_delivery_zones(settings.delivery_zones_text or "")
    currency_code = str(get_business_currency(business_id).get("code") or "XOF").upper()
    zero_decimal = currency_code in {"XOF", "XAF"}
    cent = Decimal("0.01")
    minimum_order = _decimal(settings.minimum_order_amount or 0)
    base_fee = _decimal(settings.base_delivery_fee or 0)
    amounts = [minimum_order, base_fee] + [zone["fee"] for zone in zones]
    if any(amount != amount.quantize(cent) for amount in amounts):
        raise ValueError(f"{currency_code} fulfilment amounts support at most two decimal places.")
    if zero_decimal:
        if any(amount != amount.to_integral_value() for amount in amounts):
            raise ValueError(f"{currency_code} fulfilment amounts must be whole numbers.")
    return {
        "delivery_enabled": bool(settings.delivery_enabled),
        "pickup_enabled": bool(settings.pickup_enabled),
        "minimum_order_amount": minimum_order,
        "base_delivery_fee": base_fee,
        "delivery_fee_taxable": bool(settings.delivery_fee_taxable),
        "delivery_zones": zones,
        "estimated_prep_time_minutes": int(settings.estimated_prep_time_minutes or 30),
        "accepting_orders": bool(settings.accepting_orders),
        "enforce_business_hours": bool(settings.enforce_business_hours),
        "opening_schedule_text": settings.opening_schedule_text,
        "timezone": str(settings.timezone or "Africa/Porto-Novo"),
    }


def resolve_delivery_zone(business_id, address):
    config = get_fulfillment_config(business_id)
    raw_address = str(address or "").strip()
    address_normalized = normalize_zone_text(raw_address)
    if not address_normalized:
        return {"success": False, "reason": "address_required"}
    if len(raw_address) < 5 or len(raw_address) > 255:
        return {"success": False, "reason": "invalid_address"}
    zones = config["delivery_zones"]
    if not zones:
        return {
            "success": True,
            "zone": None,
            "fee": config["base_delivery_fee"],
            "delivery_fee_taxable": config["delivery_fee_taxable"],
            "estimated_prep_time_minutes": config["estimated_prep_time_minutes"],
        }
    matches = [zone for zone in zones if zone["normalized"] in address_normalized]
    if not matches:
        return {
            "success": False,
            "reason": "outside_delivery_zones",
            "zones": [zone["name"] for zone in zones],
        }
    # Prefer the most specific/longest matching zone if names overlap.
    zone = max(matches, key=lambda item: len(item["normalized"]))
    return {
        "success": True,
        "zone": zone["name"],
        "fee": zone["fee"],
        "delivery_fee_taxable": config["delivery_fee_taxable"],
        "estimated_prep_time_minutes": config["estimated_prep_time_minutes"],
    }


def validate_fulfillment(business_id, fulfillment_type, address=None, items_subtotal=0):
    config = get_fulfillment_config(business_id)
    fulfillment = str(fulfillment_type or "").strip().lower()
    subtotal = _decimal(items_subtotal, field_name="Order subtotal")
    if subtotal < config["minimum_order_amount"]:
        return {
            "success": False,
            "reason": "minimum_order_not_met",
            "minimum_order_amount": config["minimum_order_amount"],
        }
    if fulfillment == "pickup":
        if not config["pickup_enabled"]:
            return {"success": False, "reason": "pickup_unavailable"}
        return {
            "success": True,
            "fulfillment_type": "pickup",
            "zone": None,
            "fee": Decimal("0"),
            "delivery_fee_taxable": config["delivery_fee_taxable"],
            "estimated_prep_time_minutes": config["estimated_prep_time_minutes"],
        }
    if fulfillment == "delivery":
        if not config["delivery_enabled"]:
            return {"success": False, "reason": "delivery_unavailable"}
        zone = resolve_delivery_zone(business_id, address)
        if not zone["success"]:
            return zone
        return {
            "success": True,
            "fulfillment_type": "delivery",
            "zone": zone["zone"],
            "fee": zone["fee"],
            "estimated_prep_time_minutes": zone["estimated_prep_time_minutes"],
        }
    return {"success": False, "reason": "invalid_fulfillment_type"}


_DAY_ALIASES = {
    "mon": 0, "monday": 0, "lun": 0, "lundi": 0,
    "tue": 1, "tues": 1, "tuesday": 1, "mar": 1, "mardi": 1,
    "wed": 2, "wednesday": 2, "mer": 2, "mercredi": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3, "jeu": 3, "jeudi": 3,
    "fri": 4, "friday": 4, "ven": 4, "vendredi": 4,
    "sat": 5, "saturday": 5, "sam": 5, "samedi": 5,
    "sun": 6, "sunday": 6, "dim": 6, "dimanche": 6,
}


def parse_opening_schedule(raw, *, require_all_days=False):
    """Parse `Mon|09:00|18:00` or `Mon|closed`, one line per weekday."""
    schedule = {}
    for line_number, line in enumerate(str(raw or "").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        parts = [part.strip() for part in line.split("|")]
        day_key = parts[0].lower() if parts else ""
        if day_key not in _DAY_ALIASES:
            raise ValueError(f"Opening-hours line {line_number} has an unknown weekday.")
        day = _DAY_ALIASES[day_key]
        if day in schedule:
            raise ValueError(f"Opening hours for {parts[0]} are duplicated.")
        if len(parts) == 2 and parts[1].lower() == "closed":
            schedule[day] = None
            continue
        if len(parts) != 3:
            raise ValueError(f"Opening-hours line {line_number} must use Day|HH:MM|HH:MM or Day|closed.")
        try:
            opens = time.fromisoformat(parts[1])
            closes = time.fromisoformat(parts[2])
        except ValueError:
            raise ValueError(f"Opening-hours line {line_number} must use 24-hour HH:MM times.")
        if opens == closes:
            raise ValueError(f"Opening-hours line {line_number} cannot have identical opening and closing times.")
        schedule[day] = (opens, closes)
    if require_all_days and set(schedule) != set(range(7)):
        raise ValueError("When business-hours enforcement is enabled, configure all seven weekdays (use Day|closed for days off).")
    return schedule


def validate_customer_order_window(business_id, *, now=None):
    """Fail closed when a tenant has paused orders or configured closing hours."""
    config = get_fulfillment_config(business_id)
    if not config["accepting_orders"]:
        return {"success": False, "reason": "orders_paused"}
    if not config["enforce_business_hours"]:
        return {"success": True}
    try:
        schedule = parse_opening_schedule(
            config["opening_schedule_text"], require_all_days=True
        )
        zone = ZoneInfo(config["timezone"])
    except (ValueError, ZoneInfoNotFoundError):
        return {"success": False, "reason": "business_hours_misconfigured"}
    local_now = now.astimezone(zone) if now and now.tzinfo else (now.replace(tzinfo=zone) if now else datetime.now(zone))
    weekday = local_now.weekday()
    current_time = local_now.timetz().replace(tzinfo=None)
    today = schedule.get(weekday)
    if today:
        opens, closes = today
        if opens < closes and opens <= current_time < closes:
            return {"success": True}
        if opens > closes and current_time >= opens:
            return {"success": True}
    previous = schedule.get((weekday - 1) % 7)
    if previous:
        opens, closes = previous
        if opens > closes and current_time < closes:
            return {"success": True}
    return {"success": False, "reason": "outside_business_hours"}
