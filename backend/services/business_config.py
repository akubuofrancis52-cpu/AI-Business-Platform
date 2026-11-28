from models.business_settings import BusinessSettings
from database.db import db


def get_business_settings(business_id):
    """
    Retrieve configuration belonging to one business.

    Returns None if no settings record exists.
    Does not silently create or modify database records.
    """
    if not business_id:
        return None

    return BusinessSettings.query.filter_by(
        business_id=business_id
    ).first()


def ensure_business_settings(business_id):
    """
    Retrieve existing settings or create default settings.

    The caller controls the transaction and commit.
    """
    if not business_id:
        raise ValueError("business_id is required")

    settings = get_business_settings(business_id)

    if settings is not None:
        return settings

    settings = BusinessSettings(
        business_id=business_id,
    )

    db.session.add(settings)
    db.session.flush()

    return settings


def get_business_currency(business_id):
    """Return a tenant's configured currency without mutating settings."""
    settings = get_business_settings(business_id)
    if settings is None:
        # Preserve the legacy default for existing businesses without a
        # settings row. New tenant settings carry their own currency values.
        return {"code": "XOF", "symbol": "FCFA"}

    code = str(getattr(settings, "currency_code", "") or "").strip()
    symbol = str(getattr(settings, "currency_symbol", "") or code).strip()
    return {
        "code": code or None,
        "symbol": symbol or code or "FCFA",
    }


def get_business_currency_symbol(business_id):
    return get_business_currency(business_id)["symbol"]


def can_change_business_currency(business_id, new_currency_code):
    """Prevent changing currency units after order history exists.

    Historical orders retain their own currency snapshots; blocking a unit
    change keeps dashboard aggregates from mixing currencies without FX.
    """
    current_code = str(
        get_business_currency(business_id).get("code") or "XOF"
    ).strip().upper()
    requested_code = str(new_currency_code or "").strip().upper()

    if not requested_code or requested_code == current_code:
        return True, None

    from models.order import Order
    from models.pending_order import PendingOrder

    has_orders = Order.query.filter_by(
        business_id=business_id
    ).first() is not None
    has_pending_previews = PendingOrder.query.filter_by(
        business_id=business_id,
        status="pending",
    ).first() is not None

    if has_orders or has_pending_previews:
        return False, (
            "Currency cannot be changed after this restaurant has orders or "
            "pending order previews. Historical amounts are stored in the "
            "original currency; an explicit currency migration is required "
            "to change units safely."
        )

    return True, None
