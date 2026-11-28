from services.business_config import get_business_currency


def get_order_currency_code(order):
    """Return the currency snapshot, with a tenant-settings fallback for legacy orders."""
    code = str(getattr(order, "currency_code", None) or "").strip().upper()
    if code:
        return code

    business_id = getattr(order, "business_id", None)
    if business_id is None:
        return "XOF"

    return str(get_business_currency(business_id).get("code") or "XOF").strip().upper()


def ensure_paydunya_xof(order):
    """Fail closed rather than sending a non-XOF amount to PayDunya."""
    code = get_order_currency_code(order)
    if code != "XOF":
        raise ValueError(
            "PayDunya currently processes payments in XOF only. "
            f"This order is priced in {code}; configure this restaurant in XOF "
            "or connect a payment provider that supports its currency. "
            "No currency conversion has been applied."
        )
    return code
