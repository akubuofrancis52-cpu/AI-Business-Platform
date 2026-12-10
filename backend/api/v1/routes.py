"""Initial session-authenticated API endpoints for the Lovable frontend.

Keep legacy HTML routes and /api endpoints unchanged during migration.
"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Blueprint, request, session
from sqlalchemy import and_, case, func

from database.db import db
from models.business import Business
from models.business_settings import BusinessSettings
from models.customer import Customer
from models.customer_preference import CustomerPreference
from models.conversation import Conversation
from models.menu import Menu
from models.order import Order
from models.order_item import OrderItem
from models.user import User
from services.ai.menu_customizations import normalize_menu_modifiers_json, get_menu_modifiers

api_v1 = Blueprint("api_v1", __name__, url_prefix="/api/v1")


def _authenticated_user():
    """Resolve the user from Serva's existing signed browser session."""
    user_id = session.get("user_id")
    if not user_id:
        return None
    user = db.session.get(User, user_id)
    if user is None:
        session.clear()
    return user


def _business_owned_by_user(business_id, user_id):
    """Fetch a tenant only when its owner matches the authenticated user."""
    return Business.query.filter_by(id=business_id, owner_id=user_id).first()


def _business_settings(business_id):
    return BusinessSettings.query.filter_by(business_id=business_id).first()


def _business_timezone(settings):
    name = settings.timezone if settings and settings.timezone else "Africa/Porto-Novo"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("Africa/Porto-Novo")


def _serialize_menu_item(item):
    return {
        "id": item.id,
        "name": item.name,
        "description": item.description,
        "category": item.category,
        "price": item.price,
        "available": bool(item.available),
        "modifiers": get_menu_modifiers(item),
    }


def _json_body():
    """Require bounded JSON object bodies for API writes; reject arrays/scalars."""
    if request.content_length is not None and request.content_length > 64 * 1024:
        return None, ({"success": False, "error": "JSON request body exceeds the 64 KiB limit."}, 413)
    if not request.is_json:
        return None, ({"success": False, "error": "Content-Type must be application/json."}, 415)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return None, ({"success": False, "error": "Request body must be a JSON object."}, 400)
    return payload, None


def _validate_menu_payload(payload, *, partial=False):
    """Validate supported Menu fields; PATCH leaves omitted values unchanged."""
    allowed = {"name", "description", "category", "price", "available", "modifiers"}
    unknown = sorted(set(payload) - allowed)
    if unknown:
        return None, f"Unsupported menu fields: {', '.join(unknown)}."
    values = {}
    if not partial or "name" in payload:
        name = payload.get("name")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 150:
            return None, "Name must contain 1–150 characters."
        values["name"] = name.strip()
    if not partial or "price" in payload:
        raw_price = payload.get("price")
        if isinstance(raw_price, bool):
            return None, "Price must be a finite, non-negative number."
        try:
            price = float(raw_price)
        except (TypeError, ValueError):
            return None, "Price must be a finite, non-negative number."
        import math
        if not math.isfinite(price) or price < 0:
            return None, "Price must be a finite, non-negative number."
        values["price"] = price
    for field, limit in (("description", 500), ("category", 100)):
        if field in payload:
            value = payload[field]
            if value is not None and not isinstance(value, str):
                return None, f"{field.capitalize()} must be a string or null."
            value = value.strip() if isinstance(value, str) else None
            if value is not None and len(value) > limit:
                return None, f"{field.capitalize()} must be at most {limit} characters."
            values[field] = value
        elif not partial:
            values[field] = None
    if "available" in payload:
        if not isinstance(payload["available"], bool):
            return None, "Available must be a boolean."
        values["available"] = payload["available"]
    elif not partial:
        values["available"] = True
    if "modifiers" in payload:
        try:
            raw_modifiers = payload["modifiers"]
            if not isinstance(raw_modifiers, str):
                import json
                raw_modifiers = json.dumps(raw_modifiers, ensure_ascii=False)
            values["modifiers_json"] = normalize_menu_modifiers_json(raw_modifiers)
        except ValueError as exc:
            return None, str(exc)
    elif not partial:
        values["modifiers_json"] = None
    return values, None


def _serialize_order(order):
    return {
        "id": order.id,
        "customer_name": order.customer_name,
        "customer_phone": order.customer_phone,
        "delivery_address": order.delivery_address,
        "fulfillment_type": order.fulfillment_type,
        "status": order.status,
        "payment_status": order.payment_status,
        "is_paid": order.is_paid,
        "payment_method": order.payment_method,
        "items_subtotal": order.items_subtotal,
        "tax_amount": order.tax_amount,
        "delivery_fee": order.delivery_fee,
        "total_price": order.total_price,
        "currency_code": order.currency_code,
        "currency_symbol": order.currency_symbol,
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "items": [
            {
                "name": item.name,
                "quantity": item.quantity,
                "unit_price": item.price,
                "subtotal": item.subtotal,
                "modifiers": item.modifiers,
                "special_instructions": item.special_instructions,
            }
            for item in order.items
        ],
    }


def _serialize_customer(customer, *, order_count=0, paid_spent=0, conversation_count=0, latest_activity=None):
    return {
        "id": customer.id,
        "name": customer.name,
        "phone": customer.phone,
        "language": customer.language or "English",
        "human_takeover": bool(customer.human_takeover),
        "human_takeover_updated_at": customer.human_takeover_updated_at.isoformat() if customer.human_takeover_updated_at else None,
        "order_count": int(order_count or 0),
        "paid_spent": float(paid_spent or 0),
        "conversation_count": int(conversation_count or 0),
        "latest_activity": latest_activity,
    }


def _serialize_conversation(conversation):
    return {
        "id": conversation.id,
        "message": conversation.message,
        "response": conversation.response,
        "response_source": conversation.response_source,
        "whatsapp_message_id": conversation.whatsapp_message_id,
        "created_at": conversation.created_at.isoformat() if conversation.created_at else None,
    }


@api_v1.get("/me")
def get_current_user():
    """Return a minimal safe account profile; never expose password/hash."""
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401

    return {
        "success": True,
        "user": {
            "id": user.id,
            "username": user.username,
            "email": user.email,
            "language": user.language or "English",
            "restaurant_name": user.restaurant_name,
            "avatar_id": user.avatar_id,
        },
    }


@api_v1.get("/businesses")
def list_businesses():
    """List only businesses owned by the authenticated account."""
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401

    businesses = Business.query.filter_by(owner_id=user.id).order_by(Business.id.asc()).all()
    business_ids = [business.id for business in businesses]
    settings_by_business_id = {
        row.business_id: row
        for row in BusinessSettings.query.filter(
            BusinessSettings.business_id.in_(business_ids)
        ).all()
    } if business_ids else {}

    return {
        "success": True,
        "businesses": [
            {
                "id": business.id,
                "name": business.name,
                "business_type": business.business_type,
                "address": business.address,
                "phone": business.phone,
                "settings": {
                    "currency_code": settings_by_business_id[business.id].currency_code,
                    "currency_symbol": settings_by_business_id[business.id].currency_symbol,
                    "locale": settings_by_business_id[business.id].locale,
                    "timezone": settings_by_business_id[business.id].timezone,
                    "accepting_orders": settings_by_business_id[business.id].accepting_orders,
                } if business.id in settings_by_business_id else None,
            }
            for business in businesses
        ],
    }


@api_v1.get("/businesses/<int:business_id>")
def get_business_detail(business_id):
    """Return safe detail for a business owned by the current account."""
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401

    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404

    settings = _business_settings(business.id)
    return {
        "success": True,
        "business": {
            "id": business.id,
            "name": business.name,
            "business_type": business.business_type,
            "address": business.address,
            "phone": business.phone,
            "opening_hours": business.opening_hours,
            "delivery_policy": business.delivery_policy,
            "settings": {
                "currency_code": settings.currency_code,
                "currency_symbol": settings.currency_symbol,
                "locale": settings.locale,
                "timezone": settings.timezone,
                "accepting_orders": settings.accepting_orders,
            } if settings else None,
        },
    }


@api_v1.get("/businesses/<int:business_id>/integrations")
def get_business_integrations_api(business_id):
    """Expose provider connection/configuration status without secrets."""
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401
    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404
    import app as app_module
    whatsapp_phone_id = str(getattr(business, "whatsapp_phone_number_id", None) or "").strip()
    return {
        "success": True,
        "integrations": {
            "whatsapp": {
                "provider": "Meta WhatsApp Cloud API",
                "configured_for_business": bool(whatsapp_phone_id),
                "phone_number_id": whatsapp_phone_id or None,
                "access_token_configured": bool(app_module.WHATSAPP_TOKEN),
                "app_secret_configured": bool(app_module.WHATSAPP_APP_SECRET),
                "verify_token_configured": bool(app_module.WHATSAPP_VERIFY_TOKEN),
                "ready_for_inbound": bool(
                    whatsapp_phone_id
                    and app_module.WHATSAPP_APP_SECRET
                    and app_module.WHATSAPP_VERIFY_TOKEN
                ),
                "ready_for_outbound": bool(whatsapp_phone_id and app_module.WHATSAPP_TOKEN),
            },
            "paydunya": {
                "provider": "PayDunya",
                "mode": app_module.PAYDUNYA_MODE,
                "credentials_configured": bool(app_module.paydunya_configured()),
                "master_key_configured": bool(app_module.PAYDUNYA_MASTER_KEY),
                "private_key_configured": bool(app_module.PAYDUNYA_PRIVATE_KEY),
                "token_configured": bool(app_module.PAYDUNYA_TOKEN),
                "return_url_configured": bool(app_module.PAYDUNYA_RETURN_URL),
                "callback_url_configured": bool(app_module.PAYDUNYA_CALLBACK_URL),
                "dashboard_can_change_paid_state": False,
            },
        },
    }


@api_v1.get("/businesses/<int:business_id>/settings")
def get_business_settings_api(business_id):
    """Read business profile and settings without exposing provider secrets."""
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401
    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404
    settings = _business_settings(business.id)
    return {
        "success": True,
        "business": {
            "id": business.id, "name": business.name, "business_type": business.business_type,
            "address": business.address, "phone": business.phone,
            "opening_hours": business.opening_hours, "delivery_policy": business.delivery_policy,
        },
        "settings": {
            "currency_code": settings.currency_code, "currency_symbol": settings.currency_symbol,
            "locale": settings.locale, "timezone": settings.timezone,
            "tax_enabled": settings.tax_enabled, "tax_rate": float(settings.tax_rate or 0),
            "tax_inclusive": settings.tax_inclusive,
            "delivery_enabled": settings.delivery_enabled, "pickup_enabled": settings.pickup_enabled,
            "minimum_order_amount": float(settings.minimum_order_amount or 0),
            "base_delivery_fee": float(settings.base_delivery_fee or 0),
            "delivery_fee_taxable": settings.delivery_fee_taxable,
            "delivery_zones_text": settings.delivery_zones_text,
            "estimated_prep_time_minutes": settings.estimated_prep_time_minutes,
            "accepting_orders": settings.accepting_orders,
            "enforce_business_hours": settings.enforce_business_hours,
            "opening_schedule_text": settings.opening_schedule_text,
            "brand_primary_color": settings.brand_primary_color,
            "brand_logo_url": settings.brand_logo_url,
        },
    }


@api_v1.patch("/businesses/<int:business_id>/settings")
def update_business_settings_api(business_id):
    """Validated partial settings update reusing existing configuration rules."""
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401
    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404
    settings = _business_settings(business.id)
    if settings is None:
        from services.business_config import ensure_business_settings
        settings = ensure_business_settings(business.id)
    payload, error = _json_body()
    if error:
        return error
    allowed = {
        "name", "business_type", "address", "phone", "opening_hours", "delivery_policy",
        "currency_code", "currency_symbol", "locale", "timezone", "tax_enabled", "tax_rate",
        "tax_inclusive", "delivery_enabled", "pickup_enabled", "minimum_order_amount",
        "base_delivery_fee", "delivery_fee_taxable", "delivery_zones_text",
        "estimated_prep_time_minutes", "accepting_orders", "enforce_business_hours",
        "opening_schedule_text", "brand_primary_color", "brand_logo_url",
    }
    unknown = sorted(set(payload) - allowed)
    if unknown:
        return {"success": False, "error": f"Unsupported settings fields: {', '.join(unknown)}."}, 400
    if not payload:
        return {"success": False, "error": "At least one settings field is required."}, 400
    # Build a complete form-style candidate from current DB values; partial API
    # updates therefore preserve fields not present in the JSON body.
    candidate = {
        "name": business.name, "business_type": business.business_type,
        "address": business.address or "", "phone": business.phone or "",
        "opening_hours": business.opening_hours or "", "delivery_policy": business.delivery_policy or "",
        "currency_code": settings.currency_code, "currency_symbol": settings.currency_symbol,
        "locale": settings.locale, "timezone": settings.timezone,
        "tax_enabled": settings.tax_enabled, "tax_rate": str(settings.tax_rate or 0),
        "tax_inclusive": settings.tax_inclusive, "delivery_enabled": settings.delivery_enabled,
        "pickup_enabled": settings.pickup_enabled, "minimum_order_amount": str(settings.minimum_order_amount or 0),
        "base_delivery_fee": str(settings.base_delivery_fee or 0),
        "delivery_fee_taxable": settings.delivery_fee_taxable,
        "delivery_zones_text": settings.delivery_zones_text or "",
        "estimated_prep_time_minutes": str(settings.estimated_prep_time_minutes or 30),
        "accepting_orders": settings.accepting_orders,
        "enforce_business_hours": settings.enforce_business_hours,
        "opening_schedule_text": settings.opening_schedule_text or "",
        "brand_primary_color": settings.brand_primary_color,
    }
    candidate.update(payload)
    for field in ("tax_enabled", "tax_inclusive", "delivery_enabled", "pickup_enabled", "delivery_fee_taxable", "accepting_orders", "enforce_business_hours"):
        if not isinstance(candidate[field], bool):
            return {"success": False, "error": f"{field} must be a boolean."}, 400
    for field in ("name", "business_type", "address", "phone", "opening_hours", "delivery_policy", "currency_code", "currency_symbol", "locale", "timezone", "delivery_zones_text", "opening_schedule_text", "brand_primary_color"):
        if not isinstance(candidate[field], str):
            return {"success": False, "error": f"{field} must be a string."}, 400
    name = candidate["name"].strip()
    business_type = candidate["business_type"].strip()
    currency_code = candidate["currency_code"].strip().upper()
    currency_symbol = candidate["currency_symbol"].strip()
    locale = candidate["locale"].strip().lower()
    timezone_name = candidate["timezone"].strip()
    color = candidate["brand_primary_color"].strip()
    if not name or len(name) > 150 or not business_type or len(business_type) > 50:
        return {"success": False, "error": "Business name and type are required and must fit their field limits."}, 400
    if candidate["address"].strip() and len(candidate["address"].strip()) > 255:
        return {"success": False, "error": "Address must be at most 255 characters."}, 400
    if candidate["phone"].strip() and len(candidate["phone"].strip()) > 30:
        return {"success": False, "error": "Phone must be at most 30 characters."}, 400
    if len(currency_code) != 3 or not currency_code.isalpha():
        return {"success": False, "error": "Currency code must contain three letters."}, 400
    from services.business_config import can_change_business_currency
    currency_change_allowed, currency_change_error = can_change_business_currency(business.id, currency_code)
    if not currency_change_allowed:
        return {"success": False, "error": currency_change_error}, 409
    if not currency_symbol or len(currency_symbol) > 10:
        return {"success": False, "error": "Currency symbol is invalid."}, 400
    if locale not in {"en", "fr"}:
        return {"success": False, "error": "Supported locales are English and French."}, 400
    try:
        from decimal import Decimal
        from zoneinfo import ZoneInfo
        from services.fulfillment_config import parse_delivery_zones, parse_opening_schedule
        tax_rate = float(candidate["tax_rate"])
        minimum_order = Decimal(str(candidate["minimum_order_amount"] or 0))
        delivery_fee = Decimal(str(candidate["base_delivery_fee"] or 0))
        prep_time = int(candidate["estimated_prep_time_minutes"])
        zones = parse_delivery_zones(candidate["delivery_zones_text"])
        parse_opening_schedule(candidate["opening_schedule_text"], require_all_days=candidate["enforce_business_hours"])
        ZoneInfo(timezone_name)
    except Exception as exc:
        return {"success": False, "error": str(exc) or "Settings values are invalid."}, 400
    if not __import__("math").isfinite(tax_rate) or not 0 <= tax_rate <= 100:
        return {"success": False, "error": "Tax rate must be between 0 and 100."}, 400
    if not minimum_order.is_finite() or minimum_order < 0 or not delivery_fee.is_finite() or delivery_fee < 0:
        return {"success": False, "error": "Minimum order and delivery fee must be finite non-negative amounts."}, 400
    zone_amounts = [zone["fee"] for zone in zones]
    amounts = [minimum_order, delivery_fee, *zone_amounts]
    if any(amount != amount.quantize(Decimal("0.01")) for amount in amounts):
        return {"success": False, "error": f"{currency_code} fulfilment amounts support at most two decimal places."}, 400
    if currency_code in {"XOF", "XAF"} and any(amount != amount.to_integral_value() for amount in amounts):
        return {"success": False, "error": f"{currency_code} fulfilment amounts must be whole numbers."}, 400
    if not 1 <= prep_time <= 1440:
        return {"success": False, "error": "Preparation time must be between 1 and 1440 minutes."}, 400
    if not candidate["delivery_enabled"] and not candidate["pickup_enabled"]:
        return {"success": False, "error": "At least one fulfilment method must remain enabled."}, 400
    if not timezone_name or len(timezone_name) > 64:
        return {"success": False, "error": "A valid IANA timezone is required."}, 400
    if not __import__("re").fullmatch(r"#[0-9A-Fa-f]{6}", color):
        return {"success": False, "error": "Brand color must be a valid six-digit hex color."}, 400
    logo_url = candidate.get("brand_logo_url", settings.brand_logo_url)
    if logo_url is not None and (not isinstance(logo_url, str) or len(logo_url) > 500):
        return {"success": False, "error": "Brand logo URL must be a string of at most 500 characters or null."}, 400
    if logo_url and not logo_url.startswith("https://"):
        return {"success": False, "error": "Brand logo URL must use HTTPS."}, 400
    business.name = name
    business.business_type = business_type
    business.address = candidate["address"].strip() or None
    business.phone = candidate["phone"].strip() or None
    business.opening_hours = candidate["opening_hours"].strip() or None
    business.delivery_policy = candidate["delivery_policy"].strip() or None
    settings.currency_code = currency_code
    settings.currency_symbol = currency_symbol
    settings.locale = locale
    settings.timezone = timezone_name
    settings.tax_enabled = candidate["tax_enabled"]
    settings.tax_rate = tax_rate
    settings.tax_inclusive = candidate["tax_inclusive"]
    settings.delivery_enabled = candidate["delivery_enabled"]
    settings.pickup_enabled = candidate["pickup_enabled"]
    settings.minimum_order_amount = minimum_order
    settings.base_delivery_fee = delivery_fee
    settings.delivery_fee_taxable = candidate["delivery_fee_taxable"]
    settings.delivery_zones_text = candidate["delivery_zones_text"].strip() or None
    settings.estimated_prep_time_minutes = prep_time
    settings.accepting_orders = candidate["accepting_orders"]
    settings.enforce_business_hours = candidate["enforce_business_hours"]
    settings.opening_schedule_text = candidate["opening_schedule_text"].strip() or None
    settings.brand_primary_color = color
    settings.brand_logo_url = logo_url.strip() if isinstance(logo_url, str) and logo_url.strip() else None
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return {"success": False, "error": "Business settings could not be saved."}, 500
    return get_business_settings_api(business.id)


@api_v1.get("/businesses/<int:business_id>/menu")
def list_business_menu(business_id):
    """List menu items for an owned tenant; no cross-tenant lookups."""
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401

    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404

    items = Menu.query.filter_by(business_id=business.id).order_by(
        Menu.category.asc(), Menu.name.asc(), Menu.id.asc()
    ).all()
    return {
        "success": True,
        "menu": [_serialize_menu_item(item) for item in items],
    }


@api_v1.post("/businesses/<int:business_id>/menu")
def create_business_menu_item(business_id):
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401
    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404
    payload, error = _json_body()
    if error:
        return error
    values, validation_error = _validate_menu_payload(payload)
    if validation_error:
        return {"success": False, "error": validation_error}, 400
    item = Menu(business_id=business.id, **values)
    db.session.add(item)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return {"success": False, "error": "Menu item could not be saved."}, 500
    return {"success": True, "menu_item": _serialize_menu_item(item)}, 201


@api_v1.patch("/businesses/<int:business_id>/menu/<int:menu_id>")
def update_business_menu_item(business_id, menu_id):
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401
    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404
    item = Menu.query.filter_by(id=menu_id, business_id=business.id).first()
    if item is None:
        return {"success": False, "error": "Menu item not found."}, 404
    payload, error = _json_body()
    if error:
        return error
    values, validation_error = _validate_menu_payload(payload, partial=True)
    if validation_error:
        return {"success": False, "error": validation_error}, 400
    for field, value in values.items():
        setattr(item, field, value)
    if "modifiers_json" in values:
        from services.allergen_safety import normalize_modifier_key, record_allergen_audit_event
        from models.allergen import MenuAllergenAssessment
        configured_keys = {normalize_modifier_key(option.get("name")) for option in get_menu_modifiers(item)}
        # Keep base-dish assessments; drop assessments for removed add-ons so stale safety data cannot be reused.
        for assessment in MenuAllergenAssessment.query.filter_by(business_id=business.id, menu_id=item.id).all():
            if assessment.modifier_key and normalize_modifier_key(assessment.modifier_key) not in configured_keys:
                record_allergen_audit_event(
                    business.id, user.id, "assessment_removed_addon", "menu_assessment",
                    assessment.id, f"{item.name} · {assessment.modifier_key}",
                    {"presence_status": assessment.presence_status, "cross_contact_status": assessment.cross_contact_status, "modifier_key": assessment.modifier_key},
                    {"removed": True, "reason": "configured_addon_removed"},
                )
                db.session.delete(assessment)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return {"success": False, "error": "Menu item could not be saved."}, 500
    return {"success": True, "menu_item": _serialize_menu_item(item)}


@api_v1.delete("/businesses/<int:business_id>/menu/<int:menu_id>")
def delete_business_menu_item(business_id, menu_id):
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401
    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404
    item = Menu.query.filter_by(id=menu_id, business_id=business.id).first()
    if item is None:
        return {"success": False, "error": "Menu item not found."}, 404
    db.session.delete(item)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return {"success": False, "error": "Menu item could not be deleted."}, 409
    return {"success": True, "deleted_id": menu_id}


@api_v1.get("/businesses/<int:business_id>/customers")
def list_business_customers(business_id):
    """Paginated customer CRM with tenant-scoped order/conversation stats."""
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401
    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404
    page = max(1, request.args.get("page", 1, type=int) or 1)
    per_page = min(100, max(1, request.args.get("per_page", 25, type=int) or 25))
    search = (request.args.get("search") or "").strip()[:100]
    query = Customer.query.filter_by(business_id=business.id)
    if search:
        query = query.filter(db.or_(Customer.name.ilike(f"%{search}%"), Customer.phone.ilike(f"%{search}%")))
    pagination = query.order_by(Customer.id.desc()).paginate(page=page, per_page=per_page, error_out=False)
    customers = pagination.items
    customer_ids = [item.id for item in customers]
    stats = {}
    if customer_ids:
        order_rows = db.session.query(
            Order.customer_id, func.count(Order.id),
            func.coalesce(func.sum(case((func.lower(func.coalesce(Order.payment_status, "Unpaid")) == "paid", Order.total_price), else_=0)), 0),
            func.max(Order.created_at),
        ).filter(Order.business_id == business.id, Order.customer_id.in_(customer_ids)).group_by(Order.customer_id).all()
        conversation_rows = db.session.query(Conversation.customer_id, func.count(Conversation.id), func.max(Conversation.created_at)).join(
            Customer, Customer.id == Conversation.customer_id
        ).filter(Customer.business_id == business.id, Conversation.customer_id.in_(customer_ids)).group_by(Conversation.customer_id).all()
        for customer_id, count, spent, latest_order_at in order_rows:
            stats.setdefault(customer_id, {})["orders"] = int(count or 0)
            stats[customer_id]["spent"] = float(spent or 0)
            stats[customer_id]["latest_order_at"] = latest_order_at
        for customer_id, count, latest_conversation_id in conversation_rows:
            stats.setdefault(customer_id, {})["conversations"] = int(count or 0)
            stats[customer_id]["latest_conversation_at"] = latest_conversation_id
    rows = []
    for customer in customers:
        customer_stats = stats.get(customer.id, {})
        latest_activity = None
        latest_order_at = customer_stats.get("latest_order_at")
        latest_conversation_at = customer_stats.get("latest_conversation_at")
        if latest_order_at and latest_conversation_at:
            latest_activity = {"type": "conversation" if latest_conversation_at >= latest_order_at else "order", "at": max(latest_order_at, latest_conversation_at).isoformat()}
        elif latest_conversation_at:
            latest_activity = {"type": "conversation", "at": latest_conversation_at.isoformat()}
        elif latest_order_at:
            latest_activity = {"type": "order", "at": latest_order_at.isoformat()}
        rows.append(_serialize_customer(
            customer, order_count=customer_stats.get("orders", 0),
            paid_spent=customer_stats.get("spent", 0),
            conversation_count=customer_stats.get("conversations", 0),
            latest_activity=latest_activity,
        ))
    return {"success": True, "page": page, "per_page": per_page, "total": pagination.total, "pages": pagination.pages, "customers": rows}


@api_v1.get("/businesses/<int:business_id>/customers/<int:customer_id>")
def get_business_customer_detail(business_id, customer_id):
    """Return customer CRM profile, preferences, orders and conversations."""
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401
    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404
    customer = Customer.query.filter_by(id=customer_id, business_id=business.id).first()
    if customer is None:
        return {"success": False, "error": "Customer not found."}, 404
    orders = Order.query.filter_by(customer_id=customer.id, business_id=business.id).order_by(Order.id.desc()).limit(20).all()
    order_count = Order.query.filter_by(customer_id=customer.id, business_id=business.id).count()
    paid_spent = db.session.query(func.coalesce(func.sum(Order.total_price), 0)).filter(
        Order.customer_id == customer.id, Order.business_id == business.id,
        func.lower(func.coalesce(Order.payment_status, "Unpaid")) == "paid",
        Order.status != "Cancelled",
    ).scalar() or 0
    conversations = Conversation.query.filter_by(customer_id=customer.id).order_by(Conversation.id.desc()).limit(50).all()
    conversation_count = Conversation.query.filter_by(customer_id=customer.id).count()
    preferences = CustomerPreference.query.filter_by(customer_id=customer.id, business_id=business.id).order_by(
        CustomerPreference.preference_type.asc(), CustomerPreference.strength.desc(), CustomerPreference.updated_at.desc()
    ).limit(100).all()
    return {
        "success": True,
        "customer": _serialize_customer(customer, order_count=order_count, paid_spent=paid_spent, conversation_count=conversation_count),
        "orders": [_serialize_order(order) for order in orders],
        "conversations": [_serialize_conversation(item) for item in conversations],
        "preferences": [{"id": item.id, "type": item.preference_type, "value": item.preference_value, "strength": item.strength, "source": item.source, "updated_at": item.updated_at.isoformat() if item.updated_at else None} for item in preferences],
    }


@api_v1.get("/businesses/<int:business_id>/inbox")
def list_business_human_inbox(business_id):
    """Return the same human_pending queue as the existing owner inbox."""
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401
    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404
    page = max(1, request.args.get("page", 1, type=int) or 1)
    per_page = min(100, max(1, request.args.get("per_page", 25, type=int) or 25))
    query = Conversation.query.join(Customer, Customer.id == Conversation.customer_id).filter(
        Customer.business_id == business.id, Conversation.response_source == "human_pending",
    )
    total = query.count()
    pending = query.order_by(Conversation.id.asc()).paginate(page=page, per_page=per_page, error_out=False).items
    return {
        "success": True, "page": page, "per_page": per_page, "total": total,
        "inbox": [{
            "conversation": _serialize_conversation(item),
            "customer": {"id": item.customer.id, "name": item.customer.name, "phone": item.customer.phone, "language": item.customer.language},
        } for item in pending],
    }


@api_v1.patch("/businesses/<int:business_id>/customers/<int:customer_id>/human-takeover")
def update_business_customer_takeover(business_id, customer_id):
    """Enable/disable staff takeover using existing tenant-owned Customer state."""
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401
    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404
    customer = Customer.query.filter_by(id=customer_id, business_id=business.id).first()
    if customer is None:
        return {"success": False, "error": "Customer not found."}, 404
    payload, error = _json_body()
    if error:
        return error
    if set(payload) != {"enabled"} or not isinstance(payload.get("enabled"), bool):
        return {"success": False, "error": "enabled must be a boolean."}, 400
    customer.human_takeover = payload["enabled"]
    customer.human_takeover_updated_at = datetime.now(timezone.utc)
    customer.human_takeover_updated_by = user.id
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return {"success": False, "error": "Conversation control could not be saved."}, 500
    return {"success": True, "customer": _serialize_customer(customer)}


@api_v1.post("/businesses/<int:business_id>/customers/<int:customer_id>/conversations/<int:conversation_id>/reply")
def reply_to_business_conversation(business_id, customer_id, conversation_id):
    """Queue a validated human reply through the existing WhatsApp durable outbox."""
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401
    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404
    customer = Customer.query.filter_by(id=customer_id, business_id=business.id).first()
    if customer is None:
        return {"success": False, "error": "Customer not found."}, 404
    conversation = Conversation.query.filter_by(id=conversation_id, customer_id=customer.id).first()
    if conversation is None:
        return {"success": False, "error": "Conversation not found."}, 404
    if conversation.response_source != "human_pending":
        return {"success": False, "error": "Message is no longer waiting for a staff reply."}, 409
    payload, error = _json_body()
    if error:
        return error
    if set(payload) != {"reply"} or not isinstance(payload.get("reply"), str):
        return {"success": False, "error": "reply must be a string."}, 400
    reply_text = payload["reply"].strip()
    if not reply_text or len(reply_text) > 4000:
        return {"success": False, "error": "Reply must contain 1–4,000 characters."}, 400
    if not conversation.whatsapp_message_id:
        return {"success": False, "error": "Original WhatsApp message reference is missing."}, 409
    from models.whatsapp_message import WhatsAppMessage
    record = WhatsAppMessage.query.filter_by(message_id=conversation.whatsapp_message_id, business_id=business.id).with_for_update().first()
    if record is None or record.status != "human_pending":
        return {"success": False, "error": "Original WhatsApp message is not available for reply."}, 409
    from services.whatsapp_lease import LEASE_DURATION_SECONDS, hold_message_lease
    human_reply_owner = uuid4().hex
    now = datetime.now(timezone.utc)
    conversation.response = reply_text
    conversation.response_source = "human_delivery_pending"
    record.response_text = reply_text
    record.status = "delivering"
    record.owner_token = human_reply_owner
    record.lease_expires_at = now + timedelta(seconds=LEASE_DURATION_SECONDS)
    record.last_error = None
    record.updated_at = now
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return {"success": False, "error": "Reply could not be queued safely."}, 500
    try:
        import app as app_module
        with hold_message_lease(record.message_id, human_reply_owner, app_module.app.app_context):
            result = app_module.deliver_whatsapp_response(record.message_id)
    except Exception:
        db.session.rollback()
        pending = WhatsAppMessage.query.filter_by(message_id=record.message_id, owner_token=human_reply_owner).with_for_update().first()
        if pending is not None and pending.status != "completed":
            pending.status = "delivery_pending"
            pending.owner_token = None
            pending.lease_expires_at = None
            pending.updated_at = datetime.now(timezone.utc)
            db.session.commit()
        return {"success": True, "queued": True, "delivery_status": "pending", "conversation": _serialize_conversation(conversation)}, 202
    return {"success": True, "queued": False, "delivery_status": "sent", "conversation": _serialize_conversation(conversation)}, 200


@api_v1.post("/businesses/<int:business_id>/agent/playground")
def business_agent_playground_api(business_id):
    """Expose the existing safe AI playground under the versioned API.

    The established playground disables order mutations in its request-local
    ContextVar and persists only its synthetic test customer conversation.
    """
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401
    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404
    payload, error = _json_body()
    if error:
        return error
    if set(payload) != {"message"} or not isinstance(payload.get("message"), str):
        return {"success": False, "error": "Only a string message field is supported."}, 400
    message = payload["message"].strip()
    if not message or len(message) > 2000:
        return {"success": False, "error": "Message must contain 1–2,000 characters."}, 400
    import app as app_module
    return app_module.agent_playground_chat(business_id_override=business.id)


@api_v1.get("/businesses/<int:business_id>/allergens")
def list_business_allergen_safety(business_id):
    """Read the tenant's active allergen catalogue, assessments and coverage."""
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401
    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404
    from models.allergen import Allergen, MenuAllergenAssessment
    from services.allergen_safety import build_allergen_coverage_report, normalize_modifier_key
    allergens = Allergen.query.filter_by(business_id=business.id).order_by(Allergen.active.desc(), Allergen.name.asc()).all()
    assessments = MenuAllergenAssessment.query.filter_by(business_id=business.id).order_by(MenuAllergenAssessment.menu_id.asc(), MenuAllergenAssessment.allergen_id.asc(), MenuAllergenAssessment.modifier_key.asc()).all()
    coverage = build_allergen_coverage_report(business.id)
    import json
    def _allergen_aliases(item):
        try:
            aliases = json.loads(item.aliases_json or "[]")
        except (TypeError, json.JSONDecodeError):
            aliases = []
        return aliases if isinstance(aliases, list) and all(isinstance(value, str) for value in aliases) else []
    return {
        "success": True,
        "allergens": [{"id": item.id, "code": item.code, "name": item.name, "name_fr": item.name_fr, "aliases": _allergen_aliases(item), "active": bool(item.active)} for item in allergens],
        "assessments": [{
            "id": item.id, "menu_id": item.menu_id, "allergen_id": item.allergen_id,
            "modifier_key": normalize_modifier_key(item.modifier_key),
            "presence_status": item.presence_status, "cross_contact_status": item.cross_contact_status,
            "verified_at": item.verified_at.isoformat() if item.verified_at else None,
            "verified_by_user_id": item.verified_by_user_id, "verification_source": item.verification_source,
            "verification_note": item.verification_note,
        } for item in assessments],
        "coverage": {
            "configured": coverage["configured"], "active_allergen_count": coverage["active_allergen_count"],
            "available_menu_count": coverage["available_menu_count"], "unavailable_menu_count": coverage["unavailable_menu_count"],
            "totals": coverage["totals"], "coverage_percent": coverage["coverage_percent"],
            "items": [{"menu_id": row["menu"].id, "menu_name": row["menu"].name, "status": row["status"], "counts": row["counts"], "details": row["details"]} for row in coverage["items"]],
        },
    }


@api_v1.get("/businesses/<int:business_id>/analytics")
def get_business_analytics(business_id):
    """Bounded tenant analytics using paid-only revenue and business-local dates."""
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401
    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404
    settings = _business_settings(business.id)
    business_tz = _business_timezone(settings)
    today = datetime.now(timezone.utc).astimezone(business_tz).date()
    requested_days = request.args.get("days", 30, type=int) or 30
    days = min(365, max(7, requested_days))
    start_date = today - timedelta(days=days - 1)
    local_start = datetime.combine(start_date, datetime.min.time(), tzinfo=business_tz)
    local_end = datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=business_tz)
    start_utc = local_start.astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = local_end.astimezone(timezone.utc).replace(tzinfo=None)
    paid_filter = func.lower(func.coalesce(Order.payment_status, "Unpaid")) == "paid"
    paid_orders = Order.query.filter(Order.business_id == business.id, paid_filter)
    period_paid_orders = paid_orders.filter(Order.created_at >= start_utc, Order.created_at < end_utc)
    revenue_total = db.session.query(func.coalesce(func.sum(Order.total_price), 0)).filter(
        Order.business_id == business.id, paid_filter, Order.created_at >= start_utc, Order.created_at < end_utc
    ).scalar() or 0
    paid_count = period_paid_orders.count()
    order_count = Order.query.filter(Order.business_id == business.id, Order.created_at >= start_utc, Order.created_at < end_utc).count()
    status_rows = db.session.query(Order.status, func.count(Order.id)).filter(
        Order.business_id == business.id, Order.created_at >= start_utc, Order.created_at < end_utc
    ).group_by(Order.status).all()
    status_breakdown = {str(status or "Unknown"): int(count or 0) for status, count in status_rows}
    # Bounded row set: convert paid order timestamps to business-local dates
    # before grouping. This avoids UTC DATE() boundary errors.
    revenue_rows = db.session.query(Order.created_at, Order.total_price).filter(
        Order.business_id == business.id, paid_filter, Order.created_at >= start_utc, Order.created_at < end_utc
    ).all()
    revenue_by_date = {}
    for created_at, amount in revenue_rows:
        if created_at is None:
            continue
        created_utc = created_at.replace(tzinfo=timezone.utc) if created_at.tzinfo is None else created_at.astimezone(timezone.utc)
        local_date = created_utc.astimezone(business_tz).date()
        revenue_by_date[local_date] = revenue_by_date.get(local_date, 0.0) + float(amount or 0)
    chart = [{"date": (start_date + timedelta(days=i)).isoformat(), "revenue": revenue_by_date.get(start_date + timedelta(days=i), 0.0)} for i in range(days)]
    top_items = db.session.query(
        OrderItem.name, func.coalesce(func.sum(OrderItem.quantity), 0), func.coalesce(func.sum(OrderItem.subtotal), 0),
    ).join(Order, Order.id == OrderItem.order_id).filter(
        Order.business_id == business.id, paid_filter, Order.created_at >= start_utc, Order.created_at < end_utc,
    ).group_by(OrderItem.name).order_by(func.sum(OrderItem.quantity).desc()).limit(10).all()
    return {
        "success": True,
        "business": {"id": business.id, "name": business.name, "currency_code": settings.currency_code if settings else "XOF", "currency_symbol": settings.currency_symbol if settings else "FCFA", "timezone": business_tz.key},
        "period": {"days": days, "start_date": start_date.isoformat(), "end_date": today.isoformat()},
        "metrics": {"orders": int(order_count), "paid_orders": int(paid_count), "paid_revenue": float(revenue_total), "average_paid_order_value": float(revenue_total) / paid_count if paid_count else 0},
        "order_status": status_breakdown,
        "revenue_chart": chart,
        "top_items": [{"name": name, "quantity": int(quantity or 0), "revenue": float(revenue or 0)} for name, quantity, revenue in top_items],
    }


@api_v1.get("/businesses/<int:business_id>/dashboard")
def get_dashboard_summary(business_id):
    """Expose existing dashboard metrics, respecting tenant and paid-status rules."""
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401

    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404

    settings = _business_settings(business.id)
    business_tz = _business_timezone(settings)
    today = datetime.now(timezone.utc).astimezone(business_tz).date()
    day_start = datetime.combine(today, datetime.min.time(), tzinfo=business_tz)
    next_day_start = datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=business_tz)
    today_start_utc = day_start.astimezone(timezone.utc).replace(tzinfo=None)
    next_day_start_utc = next_day_start.astimezone(timezone.utc).replace(tzinfo=None)

    paid_filter = func.lower(func.coalesce(Order.payment_status, "Unpaid")) == "paid"
    base = Order.query.filter(Order.business_id == business.id)
    total_orders = base.count()
    paid_orders = base.filter(paid_filter).count()
    total_revenue = db.session.query(func.coalesce(func.sum(Order.total_price), 0)).filter(
        Order.business_id == business.id, paid_filter
    ).scalar() or 0
    orders_today = base.filter(
        Order.created_at >= today_start_utc, Order.created_at < next_day_start_utc
    ).count()
    paid_revenue_today = db.session.query(func.coalesce(func.sum(Order.total_price), 0)).filter(
        Order.business_id == business.id, paid_filter,
        Order.created_at >= today_start_utc, Order.created_at < next_day_start_utc
    ).scalar() or 0

    status_rows = db.session.query(Order.status, func.count(Order.id)).filter(
        Order.business_id == business.id
    ).group_by(Order.status).all()
    order_status = {str(status or "Unknown"): int(count or 0) for status, count in status_rows}

    customer_count = Customer.query.filter_by(business_id=business.id).count()
    menu_count = Menu.query.filter_by(business_id=business.id).count()
    available_menu_count = Menu.query.filter_by(business_id=business.id, available=True).count()

    top_item_rows = db.session.query(
        OrderItem.name,
        func.coalesce(func.sum(OrderItem.quantity), 0),
        func.coalesce(func.sum(OrderItem.subtotal), 0),
    ).join(Order, Order.id == OrderItem.order_id).filter(
        Order.business_id == business.id, paid_filter
    ).group_by(OrderItem.name).order_by(func.sum(OrderItem.quantity).desc()).limit(5).all()

    recent_orders = Order.query.filter_by(business_id=business.id).order_by(
        Order.id.desc()
    ).limit(8).all()

    # Order.created_at is stored as a naive UTC datetime by the current model.
    # Convert each timestamp into the restaurant's configured timezone before
    # grouping by local calendar date; SQL DATE(created_at) would group UTC days
    # and misattribute orders around local midnight for non-UTC tenants.
    chart_start = today - timedelta(days=6)
    chart_start_local = datetime.combine(chart_start, datetime.min.time(), tzinfo=business_tz)
    chart_start_utc = chart_start_local.astimezone(timezone.utc).replace(tzinfo=None)
    revenue_rows = db.session.query(
        Order.created_at, Order.total_price
    ).filter(
        Order.business_id == business.id,
        paid_filter,
        Order.created_at >= chart_start_utc,
        Order.created_at < next_day_start_utc,
    ).all()
    revenue_by_date = {}
    for created_at, amount in revenue_rows:
        if created_at is None:
            continue
        # Normalize both naive (legacy DB) and aware (driver/model variation)
        # timestamps consistently to UTC before converting to tenant time.
        created_at_utc = (
            created_at.replace(tzinfo=timezone.utc)
            if created_at.tzinfo is None
            else created_at.astimezone(timezone.utc)
        )
        local_order_date = created_at_utc.astimezone(business_tz).date()
        revenue_by_date[local_order_date] = revenue_by_date.get(local_order_date, 0.0) + float(amount or 0)
    revenue_chart = [
        {
            "date": (today - timedelta(days=days_ago)).strftime("%a"),
            "full_date": (today - timedelta(days=days_ago)).strftime("%d %b"),
            "revenue": revenue_by_date.get(today - timedelta(days=days_ago), 0),
        }
        for days_ago in range(6, -1, -1)
    ]

    return {
        "success": True,
        "business": {
            "id": business.id,
            "name": business.name,
            "currency_code": settings.currency_code if settings else None,
            "currency_symbol": settings.currency_symbol if settings else None,
            "timezone": business_tz.key,
        },
        "metrics": {
            "total_orders": total_orders,
            "orders_today": orders_today,
            "paid_orders": paid_orders,
            "total_revenue": float(total_revenue),
            "paid_revenue_today": float(paid_revenue_today),
            "total_customers": customer_count,
            "menu_item_count": menu_count,
            "available_menu_items": available_menu_count,
            "average_paid_order_value": float(total_revenue) / paid_orders if paid_orders else 0,
            "active_orders": sum(order_status.get(status, 0) for status in (
                "Pending", "Accepted", "Preparing", "Ready", "Out for Delivery"
            )),
            "awaiting_acknowledgement": base.filter(
                Order.status == "Pending", Order.staff_acknowledged_at.is_(None)
            ).count(),
        },
        "order_status": order_status,
        "revenue_chart": revenue_chart,
        "top_items": [
            {"name": name, "quantity": int(quantity or 0), "revenue": float(revenue or 0)}
            for name, quantity, revenue in top_item_rows
        ],
        "recent_orders": [_serialize_order(order) for order in recent_orders],
    }


@api_v1.get("/businesses/<int:business_id>/orders/<int:order_id>")
def get_business_order_detail(business_id, order_id):
    """Return a safe detail snapshot for an order in the owned business."""
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401
    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404
    order = Order.query.filter_by(id=order_id, business_id=business.id).first()
    if order is None:
        return {"success": False, "error": "Order not found."}, 404
    return {"success": True, "order": _serialize_order(order)}


@api_v1.patch("/businesses/<int:business_id>/orders/<int:order_id>/status")
def update_business_order_status(business_id, order_id):
    """Use the authoritative lifecycle service for validated status changes."""
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401
    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404
    order = Order.query.filter_by(id=order_id, business_id=business.id).with_for_update().first()
    if order is None:
        return {"success": False, "error": "Order not found."}, 404
    payload, error = _json_body()
    if error:
        return error
    allowed_fields = {"status", "reason"}
    if set(payload) - allowed_fields:
        return {"success": False, "error": "Unsupported order status fields."}, 400
    new_status = payload.get("status")
    if not isinstance(new_status, str) or not new_status.strip():
        return {"success": False, "error": "Status is required."}, 400
    reason = payload.get("reason")
    if reason is not None and not isinstance(reason, str):
        return {"success": False, "error": "Reason must be a string or null."}, 400
    if reason and len(reason.strip()) > 500:
        return {"success": False, "error": "Reason must be at most 500 characters."}, 400
    try:
        from services.order_lifecycle import transition_order
        result = transition_order(order, new_status.strip(), reason=reason.strip() if reason else None)
        if result["changed"] and result["new_status"] == "Delivered":
            from services.customer_memory import learn_customer_preferences_from_order
            learn_customer_preferences_from_order(order)
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        return {"success": False, "error": str(exc)}, 400
    except RuntimeError:
        db.session.rollback()
        return {"success": False, "error": "Order status transition could not be completed safely."}, 409
    except Exception:
        db.session.rollback()
        return {"success": False, "error": "Order status could not be saved."}, 500
    return {"success": True, "transition": result, "order": _serialize_order(order)}


@api_v1.post("/businesses/<int:business_id>/orders/<int:order_id>/acknowledge")
def acknowledge_business_order(business_id, order_id):
    """Idempotent staff acknowledgement using the established Live Order Desk rules."""
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401
    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404
    order = Order.query.filter_by(id=order_id, business_id=business.id).first()
    if order is None:
        return {"success": False, "error": "Order not found."}, 404
    if order.status != "Pending":
        return {"success": False, "error": "Only pending orders can be acknowledged."}, 409
    if order.staff_acknowledged_at is not None:
        return {"success": True, "already_acknowledged": True, "order_id": order.id}, 200
    order.staff_acknowledged_at = datetime.now(timezone.utc)
    order.staff_acknowledged_by = user.id
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return {"success": False, "error": "Order acknowledgement could not be saved."}, 500
    return {
        "success": True,
        "already_acknowledged": False,
        "order_id": order.id,
        "acknowledged_at": order.staff_acknowledged_at.isoformat(),
    }, 200


@api_v1.get("/businesses/<int:business_id>/orders")
def list_business_orders(business_id):
    """Paginated read-only orders API for the owned restaurant."""
    user = _authenticated_user()
    if user is None:
        return {"success": False, "error": "Authentication required."}, 401

    business = _business_owned_by_user(business_id, user.id)
    if business is None:
        return {"success": False, "error": "Business not found."}, 404

    page = max(1, request.args.get("page", 1, type=int) or 1)
    per_page = min(100, max(1, request.args.get("per_page", 25, type=int) or 25))
    status_filter = (request.args.get("status") or "").strip()
    if status_filter and len(status_filter) > 50:
        return {"success": False, "error": "Status filter is too long."}, 400
    query = Order.query.filter_by(business_id=business.id)
    if status_filter:
        query = query.filter(Order.status == status_filter)
    pagination = query.order_by(Order.id.desc()).paginate(
        page=page, per_page=per_page, error_out=False
    )
    return {
        "success": True,
        "page": page,
        "per_page": per_page,
        "total": pagination.total,
        "pages": pagination.pages,
        "orders": [_serialize_order(order) for order in pagination.items],
    }
