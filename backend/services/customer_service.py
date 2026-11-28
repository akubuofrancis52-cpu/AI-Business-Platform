from sqlalchemy.exc import IntegrityError

from database.db import db
from models.customer import Customer


def get_or_create_customer(
    business_id,
    phone,
    name=None,
    language="English",
):
    """Get or create a customer within one restaurant's tenant boundary.

    The database unique index on (business_id, phone) is the final race
    protection. A savepoint lets a losing concurrent creator recover the
    winning row without invalidating the caller's outer transaction.
    This function never commits the caller's transaction.
    """
    if business_id is None:
        raise ValueError("business_id is required")

    phone = str(phone or "").strip()
    if not phone:
        raise ValueError("customer phone is required")

    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=phone,
    ).first()

    if customer:
        _update_customer_profile(customer, name, language)
        return customer, False

    customer = Customer(
        name=name or "New Customer",
        phone=phone,
        language=language or "English",
        business_id=business_id,
    )

    try:
        with db.session.begin_nested():
            db.session.add(customer)
            db.session.flush()
        return customer, True
    except IntegrityError:
        # Another request may have inserted the same tenant/phone pair.
        # Re-read only within this tenant; never fall back to phone alone.
        existing = Customer.query.filter_by(
            business_id=business_id,
            phone=phone,
        ).first()
        if existing is None:
            raise
        _update_customer_profile(existing, name, language)
        return existing, False


def _update_customer_profile(customer, name=None, language=None):
    if name and name not in {"New Customer", "WhatsApp Customer"} and (
        not customer.name
        or customer.name in {"New Customer", "WhatsApp Customer"}
    ):
        customer.name = name

    if language and not customer.language:
        customer.language = language
