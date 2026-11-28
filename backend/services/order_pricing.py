from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from services.business_config import (
    get_business_currency,
    get_business_settings,
)


def _decimal(value):
    try:
        number = Decimal(str(value if value is not None else 0))
    except (InvalidOperation, TypeError, ValueError):
        number = Decimal("0")
    if not number.is_finite():
        return Decimal("0")
    return max(number, Decimal("0"))


def _money_quantum(currency_code):
    # XOF and XAF are zero-decimal currencies. The supported NGN, USD,
    # EUR and GBP options use two decimal places.
    code = str(currency_code or "").strip().upper()
    return Decimal("1") if code in {"XOF", "XAF"} else Decimal("0.01")


def _round_money(value, currency_code):
    return _decimal(value).quantize(
        _money_quantum(currency_code),
        rounding=ROUND_HALF_UP,
    )


def get_pricing_snapshot(business_id):
    """Capture the tenant's tax and currency settings for a new quote/order."""
    settings = get_business_settings(business_id)
    currency = get_business_currency(business_id)

    enabled = bool(settings and settings.tax_enabled)
    rate = _decimal(settings.tax_rate if settings else 0) if enabled else Decimal("0")

    return {
        "tax_enabled": enabled,
        "tax_rate": float(rate),
        "tax_inclusive": bool(settings.tax_inclusive) if settings else False,
        "currency_code": currency.get("code") or "XOF",
        "currency_symbol": currency.get("symbol") or "FCFA",
        "delivery_fee_taxable": bool(settings.delivery_fee_taxable) if settings else False,
    }


def calculate_totals(items_subtotal, snapshot, *, delivery_fee=0):
    """Calculate tax using an immutable tenant pricing snapshot.

    items_subtotal is the sum of menu line totals. For tax-inclusive pricing,
    tax_amount is extracted from that sum and is not added a second time.
    For tax-exclusive pricing, tax_amount is added to the line subtotal.
    """
    currency_code = snapshot.get("currency_code") or "XOF"
    subtotal = _round_money(items_subtotal, currency_code)
    enabled = bool(snapshot.get("tax_enabled"))
    rate = _decimal(snapshot.get("tax_rate")) if enabled else Decimal("0")
    inclusive = bool(snapshot.get("tax_inclusive"))

    fee = _round_money(delivery_fee, currency_code)
    tax_amount = Decimal("0")
    delivery_fee_tax_amount = Decimal("0")
    total = subtotal + fee

    if enabled and rate > 0:
        multiplier = Decimal("1") + (rate / Decimal("100"))
        if inclusive:
            tax_amount = _round_money(
                subtotal - (subtotal / multiplier),
                currency_code,
            )
        else:
            tax_amount = _round_money(
                subtotal * rate / Decimal("100"),
                currency_code,
            )
            total = _round_money(subtotal + fee + tax_amount, currency_code)

        if bool(snapshot.get("delivery_fee_taxable")) and fee > 0:
            delivery_fee_tax_amount = _round_money(
                fee * rate / Decimal("100"), currency_code
            )
            tax_amount = _round_money(
                tax_amount + delivery_fee_tax_amount, currency_code
            )
            total = _round_money(total + delivery_fee_tax_amount, currency_code)

    return {
        "items_subtotal": float(subtotal),
        "tax_amount": float(tax_amount),
        "delivery_fee_tax_amount": float(delivery_fee_tax_amount),
        "delivery_fee": float(fee),
        "delivery_fee_taxable": bool(snapshot.get("delivery_fee_taxable")),
        "tax_rate": float(rate),
        "tax_enabled": enabled,
        "tax_inclusive": inclusive,
        "currency_code": currency_code,
        "currency_symbol": snapshot.get("currency_symbol") or currency_code,
        "total_price": float(total),
    }


def pricing_snapshot_from_record(record):
    """Use stored quote/order settings, falling back for legacy records."""
    if getattr(record, "currency_code", None):
        return {
            "tax_enabled": bool(getattr(record, "tax_enabled", False)),
            "tax_rate": getattr(record, "tax_rate", 0) or 0,
            "tax_inclusive": bool(getattr(record, "tax_inclusive", False)),
            "currency_code": record.currency_code,
            "currency_symbol": (
                getattr(record, "currency_symbol", None)
                or record.currency_code
            ),
            "delivery_fee_taxable": bool(getattr(record, "delivery_fee_taxable", False)),
        }
    return get_pricing_snapshot(record.business_id)


def apply_pricing_snapshot(record, items_subtotal, snapshot=None):
    """Apply pricing and persist the exact tax/currency snapshot on a record."""
    snapshot = snapshot or get_pricing_snapshot(record.business_id)
    delivery_fee = _round_money(
        getattr(record, "delivery_fee", 0) or 0,
        snapshot.get("currency_code") or "XOF",
    )
    totals = calculate_totals(
        items_subtotal,
        snapshot,
        delivery_fee=delivery_fee,
    )

    for field in (
        "items_subtotal",
        "tax_amount",
        "tax_rate",
        "tax_enabled",
        "tax_inclusive",
        "currency_code",
        "currency_symbol",
        "delivery_fee_taxable",
        "delivery_fee_tax_amount",
    ):
        setattr(record, field, totals[field])

    # Delivery is a separate invoice line. Its taxability is part of the
    # tenant pricing snapshot and remains stable when order items are edited.
    record.total_price = float(totals["total_price"])
    return totals


def recalculate_record_totals(record, items_subtotal):
    """Recalculate a pending or active order without changing its tax rules."""
    return apply_pricing_snapshot(
        record,
        items_subtotal,
        snapshot=pricing_snapshot_from_record(record),
    )
