"""
Restaurant onboarding: steps, validation and the go-live checklist.

This module is deliberately deterministic. It reads the real
configuration (Business columns, menu rows, the onboarding pointer)
and answers two questions:

    * is this step actually configured?
    * may this restaurant go live?

No step is ever marked complete because a page was visited, and no
checklist item is ever decided by a value the browser sent: the
browser submits candidate input, this module validates it, the route
stores it on the tenant's own row, and completion is re-derived from
what is in the database.

Nothing here talks to WhatsApp, PayDunya or the AI provider. Those
decisions are injected by the route (provider configured? number
already linked? agent answered?) so this file stays testable without
network access and cannot accidentally duplicate an integration.
"""

import json
import re
from datetime import datetime

from database.db import db
from models.business import Business
from models.restaurant_onboarding import RestaurantOnboarding


# ============================================================
# STEP VOCABULARY
# ============================================================

STEP_ORDER = (
    "restaurant-info",
    "opening-hours",
    "service-modes",
    "payment",
    "menu",
    "whatsapp",
    "test-ai",
    "go-live",
)

STEP_LABELS = {
    "restaurant-info": "Restaurant information",
    "opening-hours": "Opening hours",
    "service-modes": "Pickup & delivery",
    "payment": "Payments",
    "menu": "Menu",
    "whatsapp": "WhatsApp",
    "test-ai": "Test AI",
    "go-live": "Go live",
}

#: Steps whose completion is a form the owner submits through this
#: wizard. `menu` is completed through the existing menu routes and
#: `test-ai`/`go-live` through their own endpoints.
FORM_STEPS = (
    "restaurant-info",
    "opening-hours",
    "service-modes",
    "payment",
    "whatsapp",
)

DAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

DAY_LABELS = {
    "mon": "Monday",
    "tue": "Tuesday",
    "wed": "Wednesday",
    "thu": "Thursday",
    "fri": "Friday",
    "sat": "Saturday",
    "sun": "Sunday",
}

TIME_PATTERN = re.compile(r"^[0-9]{2}:[0-9]{2}$")

WHATSAPP_NUMBER_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{3,100}$")

PAYMENT_MODE_PAYDUNYA = "PAYDUNYA"
PAYMENT_MODE_MANUAL = "MANUAL"

PAYMENT_MODES = (
    PAYMENT_MODE_PAYDUNYA,
    PAYMENT_MODE_MANUAL,
)


class OnboardingError(Exception):
    """One or more validation messages, shown to the owner verbatim."""

    def __init__(self, messages):
        if isinstance(messages, str):
            messages = [messages]

        self.messages = list(messages)
        super().__init__(" ".join(self.messages))


# ============================================================
# RECORD LIFECYCLE
# ============================================================

def get_or_create_onboarding(business):
    """
    The onboarding pointer for this restaurant, created on first
    visit. Creation is scoped by the caller already having resolved
    the business through the owner's session, so a foreign
    business_id never reaches this function.
    """

    onboarding = RestaurantOnboarding.query.filter_by(
        business_id=business.id
    ).first()

    if onboarding is None:

        onboarding = RestaurantOnboarding(
            business_id=business.id,
            current_step=STEP_ORDER[0],
        )
        db.session.add(onboarding)
        db.session.commit()

    return onboarding


def resolve_step(requested, onboarding, completion):
    """
    Which step to show.

    An explicit, valid request always wins so the owner can jump
    between steps. Otherwise resume where they left off; if that
    pointer vanished or became meaningless, fall back to the first
    incomplete step (or the go-live summary when everything passes).
    """

    if requested and requested in STEP_ORDER:
        return requested

    if (
        onboarding.current_step
        and onboarding.current_step in STEP_ORDER
    ):
        return onboarding.current_step

    for key in STEP_ORDER:
        if not completion.get(key):
            return key

    return "go-live"


def advance_pointer(onboarding, saved_step, completion):
    """
    After a successful save of `saved_step`, remember the next thing
    that actually needs doing so resuming lands there.
    """

    try:
        index = STEP_ORDER.index(saved_step)
    except ValueError:
        return onboarding.current_step

    for key in STEP_ORDER[index + 1:]:
        if not completion.get(key):
            onboarding.current_step = key
            return key

    onboarding.current_step = "go-live"
    return "go-live"


# ============================================================
# OPENING HOURS
# ============================================================

def parse_opening_hours(business):
    """
    Structured hours from the database, or None when the restaurant
    has never saved them (legacy free-text configuration counts as
    "not structured" on purpose: prose cannot be validated).
    """

    raw = getattr(business, "opening_hours_json", None)

    if not raw:
        return None

    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None

    if not isinstance(data, dict):
        return None

    parsed = {}

    for key in DAY_KEYS:
        day = data.get(key)

        if not isinstance(day, dict):
            continue

        if day.get("closed"):
            parsed[key] = {"closed": True}
            continue

        parsed[key] = {
            "closed": False,
            "from": str(day.get("from") or ""),
            "to": str(day.get("to") or ""),
        }

    if not parsed:
        return None

    return parsed


def _valid_time(value):
    if not TIME_PATTERN.match(value or ""):
        return False

    hour, minute = value.split(":")

    return (
        0 <= int(hour) <= 23
        and 0 <= int(minute) <= 59
    )


def validate_hours_payload(form):
    """
    Build the structured week from submitted fields.

    Days whose checkbox is absent are closed. An open day must carry
    two well-formed times and close strictly after it opens;
    overnight service (closing before opening) is not expressible and
    is rejected rather than silently reinterpreted.
    """

    structured = {}
    errors = []

    for key in DAY_KEYS:
        enabled = form.get(f"{key}-open")

        if not enabled:
            structured[key] = {"closed": True}
            continue

        start = (form.get(f"{key}-from") or "").strip()
        end = (form.get(f"{key}-to") or "").strip()

        if not _valid_time(start) or not _valid_time(end):
            errors.append(
                f"{DAY_LABELS[key]}: enter valid opening and "
                "closing times (HH:MM)."
            )
            continue

        if end <= start:
            errors.append(
                f"{DAY_LABELS[key]}: closing time must be after "
                "opening time."
            )
            continue

        structured[key] = {
            "closed": False,
            "from": start,
            "to": end,
        }

    if errors:
        raise OnboardingError(errors)

    if all(structured[key]["closed"] for key in DAY_KEYS):
        raise OnboardingError(
            "At least one day must be open."
        )

    return structured


def hours_rows(business, form_data=None):
    """
    The seven rows the hours editor renders.

    On a normal page load they come from the stored configuration.
    After a rejected submission they come from what the owner typed,
    so a validation error never silently discards the form: the
    presence of any `-from` field marks a real submission (time
    inputs are always rendered, even for closed days).
    """

    stored = parse_opening_hours(business)
    form_data = form_data or {}

    submitted = any(
        f"{key}-from" in form_data for key in DAY_KEYS
    )

    rows = []

    for key in DAY_KEYS:
        row = {
            "key": key,
            "label": DAY_LABELS[key],
            "closed": True,
            "from": "",
            "to": "",
        }

        if submitted:
            row["closed"] = not form_data.get(f"{key}-open")
            row["from"] = (
                form_data.get(f"{key}-from") or ""
            ).strip()
            row["to"] = (
                form_data.get(f"{key}-to") or ""
            ).strip()

        elif stored and key in stored:
            day = stored[key]
            row["closed"] = bool(day.get("closed"))
            row["from"] = day.get("from") or ""
            row["to"] = day.get("to") or ""

        rows.append(row)

    return rows


def hours_summary(structured):
    """
    The human-readable rendering stored in `business.opening_hours` —
    the field the AI prompt already reads — so the language model and
    the structured editor never disagree about the week.
    """

    parts = []

    for key in DAY_KEYS:
        day = structured.get(key) or {"closed": True}

        if day.get("closed"):
            parts.append(f"{DAY_LABELS[key]}: Closed")
        else:
            parts.append(
                f"{DAY_LABELS[key]}: {day.get('from')} - "
                f"{day.get('to')}"
            )

    return "; ".join(parts)


def open_now(business, now=None):
    """
    Availability answer from the restaurant's own stored schedule.

    Returns True (open), False (closed) or None when no structured
    hours exist and the answer therefore cannot be determined
    honestly. Callers must treat None as "unknown", never as open.
    """

    structured = parse_opening_hours(business)

    if structured is None:
        return None

    now = now or datetime.now()

    key = DAY_KEYS[now.weekday()]
    day = structured.get(key) or {"closed": True}

    if day.get("closed"):
        return False

    current = now.strftime("%H:%M")

    return day["from"] <= current < day["to"]


# ============================================================
# STEP VALIDATION
# ============================================================

def validate_restaurant_info(form):
    values = {
        "name": (form.get("name") or "").strip(),
        "business_type": (form.get("business_type") or "").strip(),
        "address": (form.get("address") or "").strip(),
        "phone": (form.get("phone") or "").strip(),
        "description": (form.get("description") or "").strip(),
    }

    errors = []

    if not values["name"]:
        errors.append("Restaurant name is required.")
    elif len(values["name"]) > 150:
        errors.append("Restaurant name is too long (max 150 characters).")

    if not values["business_type"]:
        errors.append("Business type is required.")
    elif len(values["business_type"]) > 50:
        errors.append("Business type is too long (max 50 characters).")

    if not values["address"]:
        errors.append("Address is required so customers can find you.")
    elif len(values["address"]) > 255:
        errors.append("Address is too long (max 255 characters).")

    if not values["phone"]:
        errors.append("Contact phone number is required.")
    elif len(values["phone"]) > 30:
        errors.append("Phone number is too long (max 30 characters).")

    if len(values["description"]) > 500:
        errors.append("Description is too long (max 500 characters).")

    if errors:
        raise OnboardingError(errors)

    return values


def validate_service_modes(form):
    pickup = bool(form.get("pickup"))
    delivery = bool(form.get("delivery"))

    if not pickup and not delivery:
        raise OnboardingError(
            "Enable pickup, delivery or both."
        )

    delivery_policy = (form.get("delivery_policy") or "").strip()

    if len(delivery_policy) > 2000:
        raise OnboardingError(
            "Delivery policy is too long."
        )

    prep_raw = (form.get("estimated_preparation_minutes") or "").strip()
    prep_minutes = None

    if prep_raw:
        try:
            prep_minutes = int(prep_raw)
        except ValueError:
            raise OnboardingError(
                "Estimated preparation time must be a whole number "
                "of minutes."
            )

        if not 1 <= prep_minutes <= 600:
            raise OnboardingError(
                "Estimated preparation time must be between 1 and "
                "600 minutes."
            )

    return {
        "pickup": pickup,
        "delivery": delivery,
        "delivery_policy": delivery_policy or None,
        "estimated_preparation_minutes": prep_minutes,
    }


def validate_payment_choice(form, payment_provider_configured):
    """
    The owner picks *how* customers pay; the deployment decides
    whether online payment is actually possible. Choosing PayDunya
    on a deployment whose provider keys are absent is refused here,
    so `payment_mode` can never claim a capability that does not
    exist — and the checklist never counts a form value as a
    configuration.
    """

    mode = (form.get("payment_mode") or "").strip().upper()

    if mode not in PAYMENT_MODES:
        raise OnboardingError(
            "Choose how customers pay: online payment or payment at "
            "fulfillment."
        )

    if (
        mode == PAYMENT_MODE_PAYDUNYA
        and not payment_provider_configured
    ):
        raise OnboardingError(
            "Online payment (PayDunya) is not connected on this "
            "deployment, so it cannot be selected yet. Choose "
            "payment at fulfillment, or ask the operator to "
            "configure the payment provider."
        )

    return mode


def validate_whatsapp_number(form, business):
    """
    The tenant's own WhatsApp phone number id, validated and
    uniqueness-checked against the whole deployment (the column is
    globally unique and decides which tenant inbound messages route
    to). The error never reveals which tenant holds a conflicting
    number.
    """

    value = (form.get("phone_number_id") or "").strip()

    if not value:
        return None

    if not WHATSAPP_NUMBER_ID_PATTERN.match(value):
        raise OnboardingError(
            "That does not look like a WhatsApp phone number ID. "
            "Copy the ID exactly as Meta shows it (letters, digits, "
            "dashes and underscores only)."
        )

    conflict = Business.query.filter(
        Business.whatsapp_phone_number_id == value,
        Business.id != business.id,
    ).first()

    if conflict is not None:
        raise OnboardingError(
            "This WhatsApp phone number is already linked to "
            "another restaurant."
        )

    return value


# ============================================================
# COMPLETION + CHECKLIST (REAL STATE ONLY)
# ============================================================

def _missing_business_fields(business):
    missing = []

    for label, value in (
        ("name", business.name),
        ("business type", business.business_type),
        ("address", business.address),
        ("phone", business.phone),
    ):
        if not (value or "").strip():
            missing.append(label)

    return missing


def step_completion(business, onboarding, menu_count,
                    payment_provider_configured):
    """
    Derived, never stored: what the database says right now.
    """

    hours = parse_opening_hours(business)
    hours_done = bool(
        hours
        and any(
            not hours[key].get("closed")
            for key in DAY_KEYS
            if key in hours
        )
    )

    payment_mode = onboarding.payment_mode
    payment_done = (
        payment_mode == PAYMENT_MODE_MANUAL
        or (
            payment_mode == PAYMENT_MODE_PAYDUNYA
            and payment_provider_configured
        )
    )

    return {
        "restaurant-info": not _missing_business_fields(business),
        "opening-hours": hours_done,
        "service-modes": bool(
            business.fulfillment_pickup_enabled
            or business.fulfillment_delivery_enabled
        ),
        "payment": payment_done,
        "menu": menu_count > 0,
        "whatsapp": bool(business.whatsapp_phone_number_id),
        "test-ai": onboarding.ai_test_passed_at is not None,
        "go-live": onboarding.went_live_at is not None,
    }


def build_checklist(business, onboarding, menu_count,
                    payment_provider_configured,
                    payment_provider_mode=None):
    """
    The go-live checklist. Every detail string reports a fact read
    from the database, so the owner is told *why* something is not
    ready rather than just seeing a cross.
    """

    missing_fields = _missing_business_fields(business)

    if missing_fields:
        info_ready = False
        info_detail = "Missing: " + ", ".join(missing_fields)
    else:
        info_ready = True
        info_detail = "Name, address and contact saved"

    hours = parse_opening_hours(business)

    if hours is None:
        hours_ready = False
        if (business.opening_hours or "").strip():
            hours_detail = (
                "Hours exist only as free text — save them in the "
                "structured editor"
            )
        else:
            hours_detail = "No opening hours saved"
    else:
        open_days = sum(
            1 for key in DAY_KEYS
            if key in hours and not hours[key].get("closed")
        )
        hours_ready = open_days > 0
        hours_detail = (
            f"Open {open_days} day(s) a week"
            if hours_ready
            else "Every day is marked closed"
        )

    pickup = bool(business.fulfillment_pickup_enabled)
    delivery = bool(business.fulfillment_delivery_enabled)

    if pickup and delivery:
        modes_ready, modes_detail = True, "Pickup and delivery enabled"
    elif pickup:
        modes_ready, modes_detail = True, "Pickup enabled"
    elif delivery:
        modes_ready, modes_detail = True, "Delivery enabled"
    else:
        modes_ready, modes_detail = False, "No service mode enabled"

    payment_mode = onboarding.payment_mode

    if payment_mode == PAYMENT_MODE_MANUAL:
        payment_ready = True
        payment_detail = "Customers pay at fulfillment"
    elif payment_mode == PAYMENT_MODE_PAYDUNYA:
        if payment_provider_configured:
            payment_ready = True
            mode_label = payment_provider_mode or "configured"
            payment_detail = (
                f"Online payment via PayDunya ({mode_label})"
            )
        else:
            payment_ready = False
            payment_detail = (
                "PayDunya is not connected on this deployment"
            )
    else:
        payment_ready = False
        payment_detail = "No payment method chosen"

    if menu_count > 0:
        menu_ready = True
        menu_detail = f"{menu_count} menu item(s) configured"
    else:
        menu_ready = False
        menu_detail = "No menu items yet"

    if not business.whatsapp_phone_number_id:
        whatsapp_ready = False
        whatsapp_detail = "No WhatsApp phone number linked"
    elif business.whatsapp_number_confirmed:
        whatsapp_ready = True
        whatsapp_detail = "Linked and operator-confirmed"
    else:
        whatsapp_ready = True
        whatsapp_detail = "Linked; operator confirmation pending"

    if onboarding.ai_test_passed_at is not None:
        test_ready = True
        test_detail = "AI test passed at " + _format_time(
            onboarding.ai_test_passed_at
        )
    else:
        test_ready = False
        test_detail = "AI test has not passed yet"

    return [
        {
            "key": "restaurant-info",
            "label": STEP_LABELS["restaurant-info"],
            "ready": info_ready,
            "detail": info_detail,
        },
        {
            "key": "opening-hours",
            "label": STEP_LABELS["opening-hours"],
            "ready": hours_ready,
            "detail": hours_detail,
        },
        {
            "key": "menu",
            "label": "Menu configured",
            "ready": menu_ready,
            "detail": menu_detail,
        },
        {
            "key": "service-modes",
            "label": "Service mode",
            "ready": modes_ready,
            "detail": modes_detail,
        },
        {
            "key": "payment",
            "label": "Payment",
            "ready": payment_ready,
            "detail": payment_detail,
        },
        {
            "key": "whatsapp",
            "label": "WhatsApp",
            "ready": whatsapp_ready,
            "detail": whatsapp_detail,
        },
        {
            "key": "test-ai",
            "label": "AI test",
            "ready": test_ready,
            "detail": test_detail,
        },
    ]


def validate_go_live(checklist):
    failed = [item for item in checklist if not item["ready"]]

    if failed:
        raise OnboardingError(
            "Not ready to go live — still incomplete: "
            + ", ".join(item["label"] for item in failed)
        )


# ============================================================
# WIZARD STATE FOR THE TEMPLATE
# ============================================================

def build_state(business, onboarding, menu_count,
                payment_provider_configured,
                payment_provider_mode=None, requested_step=None):
    """
    Everything the wizard needs, computed server-side in one place.
    """

    completion = step_completion(
        business,
        onboarding,
        menu_count,
        payment_provider_configured,
    )

    checklist = build_checklist(
        business,
        onboarding,
        menu_count,
        payment_provider_configured,
        payment_provider_mode,
    )

    steps = []

    for index, key in enumerate(STEP_ORDER, start=1):
        steps.append({
            "key": key,
            "label": STEP_LABELS[key],
            "number": index,
            "done": bool(completion.get(key)),
        })

    done_count = sum(1 for step in steps[:-1] if step["done"])

    return {
        "steps": steps,
        "completion": completion,
        "checklist": checklist,
        "ready_to_go_live": all(
            item["ready"] for item in checklist
        ),
        "current_step": resolve_step(
            requested_step, onboarding, completion
        ),
        "progress_percent": round(
            100 * done_count / (len(STEP_ORDER) - 1)
        ),
        "went_live": onboarding.went_live_at is not None,
        "open_now": open_now(business),
    }


def _format_time(value):
    if value is None:
        return ""

    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")

    return str(value)


# ============================================================
# AI TEST
# ============================================================

def run_ai_test(business):
    """
    Prove, without inventing anything, that this restaurant's AI
    configuration works.

    Two steps, both using the *existing* agent machinery:

      1. deterministically load the restaurant context (the same
         loader build_agent_prompt() relies on) and check that this
         restaurant's name actually came back;
      2. run one ordinary turn against the same agent a customer
         would hit and require a non-empty reply.

    The agent is imported inside the function so tests can replace
    it without touching app startup. No conversation, customer or
    pending order is created here: the agent is invoked directly,
    not through the customer wrapper.
    """

    from services.ai.agent import (
        get_restaurant_context,
        run_agent,
    )

    context = get_restaurant_context(business.id)
    business_data = context.get("business") or {}
    context_name = (business_data.get("name") or "").strip()

    if not context_name:
        return {
            "ok": False,
            "error": (
                "The restaurant context did not load. Save the "
                "restaurant information step first, then test again."
            ),
        }

    try:

        result = run_agent(
            business.id,
            "onboarding-test",
            "Hello! This is a setup test.",
            "English",
            None,
        )

    except Exception:  # noqa: BLE001
        db.session.rollback()
        log_exception("Onboarding AI test failed.")
        return {
            "ok": False,
            "error": (
                "The AI agent could not complete a test turn. It may "
                "be temporarily unavailable or the AI provider is not "
                "configured on this deployment."
            ),
        }

    reply = _agent_reply_text(result)

    if not reply:
        return {
            "ok": False,
            "error": (
                "The AI agent returned an empty response."
            ),
        }

    return {
        "ok": True,
        "reply": reply,
        "context_business": context_name,
        "menu_items_in_context": len(context.get("menu") or []),
    }


def _agent_reply_text(result):
    """
    Best-effort extraction of the reply text from any reasonable
    run_agent() return shape.
    """

    if isinstance(result, str):
        return result.strip()

    if not isinstance(result, dict):
        return ""

    message = result.get("message")

    if isinstance(message, str) and message.strip():
        return message.strip()

    if isinstance(message, dict):
        for key in ("text", "message", "content"):
            value = message.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()

    for key in ("text", "content", "reply"):
        value = result.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()

    return ""


def log_exception(message):
    """
    Log exactly like the rest of the codebase does, without importing
    the logger at module import time (the agent module owns it).
    """

    import logging

    logging.getLogger("onboarding").exception(message)
