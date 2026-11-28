"""Pure payment-state guards shared by dashboard and payment workflows."""


def requires_paydunya_confirmation(order, requested_payment_method=None):
    """Whether this order's payment must be finalized by PayDunya verification."""
    stored_method = str(getattr(order, "payment_method", "") or "").strip().lower()
    requested_method = str(requested_payment_method or "").strip().lower()
    return bool(
        getattr(order, "payment_token", None)
        or stored_method == "paydunya"
        or requested_method == "paydunya"
    )
