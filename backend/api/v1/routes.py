"""Initial session-authenticated API endpoints for the Lovable frontend.

Keep legacy HTML routes and /api endpoints unchanged during migration.
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Blueprint, request, session
from sqlalchemy import and_, case, func

from database.db import db
from models.business import Business
from models.business_settings import BusinessSettings
from models.customer import Customer
from models.menu import Menu
from models.order import Order
from models.order_item import OrderItem
from models.user import User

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
        "menu": [
            {
                "id": item.id,
                "name": item.name,
                "description": item.description,
                "category": item.category,
                "price": item.price,
                "available": item.available,
            }
            for item in items
        ],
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
