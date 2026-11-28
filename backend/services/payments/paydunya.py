import hashlib
import hmac
import logging
import os

import requests

from services.payments.currency import ensure_paydunya_xof


logger = logging.getLogger(__name__)


# ============================================================
# CONFIGURATION
# ============================================================

PAYDUNYA_MASTER_KEY = os.getenv(
    "PAYDUNYA_MASTER_KEY",
    ""
)

PAYDUNYA_PRIVATE_KEY = os.getenv(
    "PAYDUNYA_PRIVATE_KEY",
    ""
)

PAYDUNYA_TOKEN = os.getenv(
    "PAYDUNYA_TOKEN",
    ""
)

PAYDUNYA_MODE = os.getenv(
    "PAYDUNYA_MODE",
    "sandbox"
).lower()

APP_ENV = os.getenv(
    "APP_ENV",
    "development"
).lower()

PAYDUNYA_TIMEOUT = 15


if PAYDUNYA_MODE in {"production", "live"} and APP_ENV == "production":

    PAYDUNYA_BASE_URL = (
        "https://app.paydunya.com/api/v1"
    )

else:

    PAYDUNYA_BASE_URL = (
        "https://app.paydunya.com/sandbox-api/v1"
    )


# ============================================================
# HEADERS
# ============================================================

def _headers():

    return {
        "Content-Type": "application/json",
        "PAYDUNYA-MASTER-KEY": PAYDUNYA_MASTER_KEY,
        "PAYDUNYA-PRIVATE-KEY": PAYDUNYA_PRIVATE_KEY,
        "PAYDUNYA-TOKEN": PAYDUNYA_TOKEN,
    }


# ============================================================
# CONFIG CHECK
# ============================================================

def is_configured():

    configured = all([
        PAYDUNYA_MASTER_KEY,
        PAYDUNYA_PRIVATE_KEY,
        PAYDUNYA_TOKEN,
    ])

    logger.warning(
        "PayDunya configuration check: %s",
        "configured" if configured else "NOT CONFIGURED"
    )

    return configured


def build_paydunya_invoice_items(items, order):
    """Build provider invoice lines whose sum reconciles with order.total_price."""
    from decimal import Decimal, ROUND_HALF_UP

    quantum = Decimal("1")  # PayDunya checkout is XOF-only.

    def money(value):
        return Decimal(str(value or 0)).quantize(
            quantum,
            rounding=ROUND_HALF_UP,
        )

    raw_order_total = Decimal(str(getattr(order, "total_price", 0) or 0))
    if not raw_order_total.is_finite() or raw_order_total != raw_order_total.to_integral_value():
        raise ValueError("PayDunya requires a whole-number XOF order total.")

    invoice_items = {}

    for index, item in enumerate(items or []):
        quantity = int(item.get("quantity", 1) or 1)
        if quantity < 1 or quantity > 1000:
            raise ValueError("Order item quantity must be between 1 and 1000.")

        base_price = money(item.get("base_price", item.get("price", 0)))
        if base_price < 0:
            raise ValueError("Order item price cannot be negative.")

        modifiers = item.get("modifiers") or []
        instructions = str(item.get("special_instructions") or "").strip()

        invoice_items[f"item_{index}"] = {
            "name": str(item.get("name", "")),
            "quantity": quantity,
            "unit_price": str(base_price),
            "total_price": str(base_price * quantity),
            "description": instructions,
        }

        for modifier_index, modifier in enumerate(modifiers):
            if not isinstance(modifier, dict):
                raise ValueError("Order contains an invalid add-on record.")
            modifier_quantity = int(modifier.get("quantity", 1) or 1)
            if modifier_quantity < 1 or modifier_quantity > 10:
                raise ValueError("Add-on quantity must be between 1 and 10.")
            modifier_price = money(modifier.get("price", 0))
            if modifier_price < 0:
                raise ValueError("Add-on price cannot be negative.")
            total_modifier_quantity = modifier_quantity * quantity
            invoice_items[f"item_{index}_addon_{modifier_index}"] = {
                "name": f"{modifier.get('name', 'Add-on')} ({item.get('name', 'item')})",
                "quantity": total_modifier_quantity,
                "unit_price": str(modifier_price),
                "total_price": str(modifier_price * total_modifier_quantity),
                "description": "Configured menu add-on",
            }

    delivery_fee = money(getattr(order, "delivery_fee", 0) or 0)
    if delivery_fee > 0:
        invoice_items["delivery_fee"] = {
            "name": "Delivery fee",
            "quantity": 1,
            "unit_price": str(delivery_fee),
            "total_price": str(delivery_fee),
            "description": "Restaurant-configured delivery charge",
        }

    # Tax-exclusive tax is a separate line; tax-inclusive tax is already in
    # the menu prices and must not be added again.
    tax_amount = money(getattr(order, "tax_amount", 0) or 0)
    tax_inclusive = bool(getattr(order, "tax_inclusive", False))
    delivery_fee_tax_amount = money(
        getattr(order, "delivery_fee_tax_amount", 0) or 0
    )
    invoice_tax_amount = (
        delivery_fee_tax_amount if tax_inclusive else tax_amount
    )
    if bool(getattr(order, "tax_enabled", False)) and invoice_tax_amount > 0:
        tax_rate = float(getattr(order, "tax_rate", 0) or 0)
        invoice_items["tax"] = {
            "name": f"Tax ({tax_rate:g}%)",
            "quantity": 1,
            "unit_price": str(invoice_tax_amount),
            "total_price": str(invoice_tax_amount),
            "description": "Configured restaurant tax",
        }

    line_total = sum(
        (money(line.get("total_price")) for line in invoice_items.values()),
        Decimal("0"),
    )
    order_total = money(getattr(order, "total_price", 0))
    if line_total != order_total:
        raise ValueError(
            "Invoice line items do not reconcile with the saved order total."
        )

    return invoice_items


# ============================================================
# CREATE CHECKOUT INVOICE
# ============================================================

def create_checkout_invoice(
    order,
    business,
    customer,
    items,
):

    # PayDunya's checkout currently supports XOF only. Never send an NGN,
    # USD, EUR, XAF, or other currency amount as though it were XOF.
    ensure_paydunya_xof(order)

    # Both legacy `live` and explicit `production` select the live API,
    # but neither may run outside a production application environment.
    if PAYDUNYA_MODE in {"production", "live"}:
        if APP_ENV != "production":
            raise RuntimeError(
                "PayDunya live payments require APP_ENV=production."
            )
    elif PAYDUNYA_MODE != "sandbox":
        raise RuntimeError(
            "PAYDUNYA_MODE must be 'sandbox', 'live', or 'production'."
        )

    if not is_configured():

        raise RuntimeError(
            "PayDunya credentials are not configured."
        )

    callback_url = os.getenv(
        "PAYDUNYA_CALLBACK_URL",
        ""
    )

    return_url = os.getenv(
        "PAYDUNYA_RETURN_URL",
        ""
    )

    cancel_url = os.getenv(
        "PAYDUNYA_CANCEL_URL",
        ""
    )

    invoice_items = build_paydunya_invoice_items(items, order)

    invoice = {
        "total_amount": int(Decimal(str(order.total_price))),
        "description": (
            f"Payment for Order #{order.id}"
        ),
        "items": invoice_items,
        "customer": {
            "name": (
                customer.name
                or "Customer"
            ),
        },
    }

    actions = {}

    if callback_url:
        actions["callback_url"] = callback_url

    if return_url:
        actions["return_url"] = return_url

    if cancel_url:
        actions["cancel_url"] = cancel_url

    payload = {
        "invoice": invoice,

        "store": {
            "name": (
                business.name
                or "Restaurant"
            ),
            "phone": (
                getattr(
                    business,
                    "phone",
                    ""
                )
                or ""
            ),
            "postal_address": (
                getattr(
                    business,
                    "address",
                    ""
                )
                or ""
            ),
        },

        "custom_data": {
            "order_id": str(
                order.id
            ),
            "business_id": str(
                business.id
            ),
            "customer_id": str(
                customer.id
            ),
        },
    }

    if actions:
        payload["actions"] = actions

    url = (
        PAYDUNYA_BASE_URL
        + "/checkout-invoice/create"
    )

    try:

        response = requests.post(
            url,
            json=payload,
            headers=_headers(),
            timeout=PAYDUNYA_TIMEOUT,
        )

    except requests.RequestException as exc:

        logger.exception(
            "PAYDUNYA HTTP REQUEST EXCEPTION: %s",
            str(exc)
        )

        raise RuntimeError(
            f"PayDunya connection failed: {str(exc)}"
        )

    # Provider responses may contain customer details, invoice URLs, and
    # payment identifiers. Keep logs to non-sensitive transport metadata.
    logger.info(
        "PayDunya invoice request completed: http_status=%s",
        response.status_code,
    )

    try:

        data = response.json()

    except ValueError:

        data = {}

        logger.error(
            "PayDunya returned non-JSON response."
        )

    if not response.ok:
        raise RuntimeError(
            f"PayDunya invoice request failed (HTTP {response.status_code})."
        )

    if data.get("response_code") != "00":
        logger.warning(
            "PayDunya rejected invoice creation: response_code=%s",
            str(data.get("response_code", ""))[:20],
        )
        raise RuntimeError("PayDunya invoice creation was not accepted.")

    checkout_url = data.get(
        "response_text"
    )

    token = data.get(
        "token"
    )

    if not checkout_url or not token:

        logger.error(
            "PayDunya response missing checkout URL or token."
        )

        raise RuntimeError(
            "PayDunya did not return a checkout URL or token."
        )

    logger.warning(
        "PayDunya invoice successfully created for order %s.",
        order.id
    )

    logger.warning(
        "PayDunya checkout URL received: %s",
        bool(checkout_url)
    )

    logger.warning(
        "PayDunya payment token received: %s",
        bool(token)
    )

    return {
        "success": True,
        "checkout_url": checkout_url,
        "token": token,
    }


# ============================================================
# CHECK PAYMENT STATUS
# ============================================================

def check_payment_status(token):

    logger.warning(
        "========== PAYDUNYA PAYMENT STATUS CHECK =========="
    )

    if not is_configured():

        raise RuntimeError(
            "PayDunya credentials are not configured."
        )

    if not token:

        raise ValueError(
            "PayDunya token is required."
        )

    url = (
        PAYDUNYA_BASE_URL
        + "/checkout-invoice/confirm/"
        + str(token)
    )

    logger.warning(
        "Checking PayDunya payment status."
    )

    response = requests.get(
        url,
        headers=_headers(),
        timeout=PAYDUNYA_TIMEOUT,
    )

    response.raise_for_status()

    data = response.json()

    return data


# ============================================================
# VERIFY CALLBACK HASH
# ============================================================

def verify_callback_hash(received_hash):

    if not received_hash:

        return False

    if not PAYDUNYA_MASTER_KEY:

        return False

    expected_hash = hashlib.sha512(
        PAYDUNYA_MASTER_KEY.encode(
            "utf-8"
        )
    ).hexdigest()

    return hmac.compare_digest(
        str(received_hash),
        expected_hash,
    )