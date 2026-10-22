from sqlalchemy import func

from database.db import db
from services.inventory import (
    check_menu_item_stock,
    release_inventory_for_order,
)
from services.turn_idempotency import (
    build_add_item_effect_key,
    claim_turn_effect,
)
import traceback

from models.order import Order
from models.order_item import OrderItem
from models.menu import Menu
from models.customer import Customer



MAX_ITEM_QUANTITY = 99

# Canonical lifecycle vocabulary, imported so the modify guards read
# the same states the state machine defines. Imported at module scope
# because lifecycle.py imports nothing from this module.
from services.orders.lifecycle import (
    STATUS_ACCEPTED,
    STATUS_CANCELLED,
    STATUS_NEW,
    STATUS_PREPARING,
    normalize_status,
)


_ILIKE_SPECIALS = ("\\", "%", "_")


def escape_like(value):
    """
    Escape LIKE/ILIKE wildcards in untrusted text.

    Item names arrive from the LLM's JSON output and are interpolated
    straight into ILIKE patterns. Without escaping, a name like "%"
    or "_izza" is a wildcard that matches an arbitrary available menu
    item of the tenant and silently adds the wrong thing to the order.
    """

    if value is None:
        return None

    text = str(value)

    for special in _ILIKE_SPECIALS:
        text = text.replace(special, "\\" + special)

    return text


def find_available_menu_item(
    business_id,
    item_name
):
    """
    Resolve an untrusted item name to ONE available menu row of this
    tenant.

    Exact (case-insensitive) match wins. A wildcard-escaped ILIKE
    fallback is used only when it resolves to exactly one row, so an
    ambiguous or non-menu name can never be silently substituted with
    some other dish.

    business_id is always the caller's tenant context; it is never
    taken from the model.
    """

    if not item_name:
        return None

    target = str(item_name).strip()

    if not target:
        return None

    menu = (
        Menu.query
        .filter(
            Menu.business_id == business_id,
            Menu.available.is_(True),
            func.lower(Menu.name) == target.lower(),
        )
        .first()
    )

    if menu:
        return menu

    matches = (
        Menu.query
        .filter(
            Menu.business_id == business_id,
            Menu.available.is_(True),
            Menu.name.ilike(
                escape_like(target),
                escape="\\",
            ),
        )
        .limit(2)
        .all()
    )

    if len(matches) == 1:
        return matches[0]

    return None


def _find_item(
    order,
    item_name
):
    """
    Find an order item using case-insensitive matching.

    `item_name` originates from the LLM's JSON output, so it is
    untrusted free text. The partial fallback below therefore only
    accepts an UNAMBIGUOUS substring match. Silently taking the first
    line that happens to contain the string would remove, re-price or
    re-quantify a different item than the customer asked for, while
    still reporting the LLM's own name back to them.
    """

    if not item_name:
        return None

    target = item_name.strip().lower()

    if not target:
        return None

    for item in order.items:

        if item.name.strip().lower() == target:
            return item

    matches = [
        item
        for item in order.items
        if target in item.name.strip().lower()
    ]

    if len(matches) == 1:
        return matches[0]

    return None


def recalculate_order_total(
    order
):

    total = 0

    for item in order.items:

        item.quantity = int(
            item.quantity or 0
        )

        item.subtotal = (
            float(item.price)
            * item.quantity
        )

        total += item.subtotal

    order.total_price = total

    return total


def execute_order_action(
    business_id,
    order,
    command,
    turn_message_id=None
):
    """
    Execute a mutation on an active order with row-level locking.

    The order row is locked with SELECT FOR UPDATE for the duration
    of the transaction to prevent lost updates under concurrent
    modifications. This is the PostgreSQL-safe concurrency control.
    """

    # Lock the order row for this transaction (PostgreSQL SELECT FOR UPDATE).
    # This prevents concurrent modifications from overwriting each other.
    order = db.session.query(Order).filter(
        Order.id == order.id
    ).with_for_update().first()

    if not order:
        return {
            "success": False,
            "message": "Order not found."
        }

    action = command.get("action", "unknown")
    item_name = command.get("item_name")
    quantity = command.get("quantity")
    new_item_name = command.get("new_item_name")

    # --------------------------
    # CANCEL
    # --------------------------

    if action == "cancel":
        # Routed through the canonical lifecycle so the AI can never
        # write a status string the rest of the system does not
        # recognise, and so the inventory release happens in the same
        # transaction as the status write. The row is already locked by
        # the caller; the lifecycle re-reads under the same
        # transaction, which is a no-op re-read rather than a second
        # lock.
        from services.orders.lifecycle import (
            STATUS_CANCELLED,
            OrderLifecycleError,
        )
        from services.orders.state import (
            transition_order_status,
        )

        try:

            transition_order_status(
                order,
                STATUS_CANCELLED,
                actor="ai:order_executor",
            )

        except OrderLifecycleError as error:

            db.session.rollback()

            return {
                "success": False,
                "message": str(error)
            }

        return {
            "success": True,
            "action": "cancel",
            "message": f"Order #{order.id} has been cancelled.",
            "total": float(order.total_price or 0)
        }

    # --------------------------
    # MODIFY CHECK
    # --------------------------

    # An order may only be modified while the kitchen has not started
    # it. Read through the lifecycle so legacy rows ("Pending") and
    # canonical rows (NEW, ACCEPTED, PREPARING) behave identically.
    if (
        normalize_status(order.status)
        not in {
            STATUS_NEW,
            STATUS_ACCEPTED,
            STATUS_PREPARING,
        }
    ):
        return {
            "success": False,
            "message": "This order can no longer be modified."
        }

    # --------------------------
    # REMOVE ITEM
    # --------------------------

    if action == "remove_item":
        item = _find_item(order, item_name)
        if not item:
            return {
                "success": False,
                "message": f"I couldn't find '{item_name}' in this order."
            }
        db.session.delete(item)
        db.session.flush()
        remaining_items = OrderItem.query.filter_by(order_id=order.id).all()
        if not remaining_items:
            order.total_price = 0
        else:
            recalculate_order_total(order)
        db.session.commit()
        return {
            "success": True,
            "action": "remove_item",
            "message": f"{item_name} was removed from order #{order.id}.",
            "total": float(order.total_price or 0)
        }

    # --------------------------
    # SET QUANTITY
    # --------------------------

    if action == "set_quantity":
        item = _find_item(order, item_name)
        if not item:
            return {
                "success": False,
                "message": f"I couldn't find '{item_name}' in this order."
            }
        try:
            quantity = int(quantity)
        except (TypeError, ValueError):
            return {"success": False, "message": "The quantity was invalid."}
        if quantity < 1:
            return {"success": False, "message": "Quantity must be at least 1."}
        if quantity > MAX_ITEM_QUANTITY:
            return {
                "success": False,
                "message": (
                    f"The maximum quantity per item is "
                    f"{MAX_ITEM_QUANTITY}."
                ),
            }
        # Order lines snapshot the menu name, so resolve the current
        # menu row for this tenant before trusting a quantity change.
        # Without this check a customer could set a stock-limited item
        # to an arbitrary quantity and oversell it.
        menu_for_item = (
            Menu.query
            .filter(
                Menu.business_id == business_id,
                Menu.name == item.name,
            )
            .first()
        )
        if menu_for_item:
            stock_check = check_menu_item_stock(
                menu_id=menu_for_item.id,
                quantity=quantity,
            )
            if (
                not stock_check["available"]
                and stock_check.get("inventory_configured")
            ):
                return {
                    "success": False,
                    "message": (
                        f"{menu_for_item.name} cannot be set to "
                        f"{quantity} because the required ingredients "
                        f"are unavailable."
                    ),
                    "inventory": stock_check,
                }
        item.quantity = quantity
        recalculate_order_total(order)
        db.session.commit()
        return {
            "success": True,
            "action": "set_quantity",
            "message": f"{item.name} is now {quantity}.",
            "total": float(order.total_price or 0)
        }

    # --------------------------
    # ADD ITEM
    # --------------------------

    if action == "add_item":
        if not item_name:
            return {
                "success": False,
                "message": "I couldn't determine which item to add."
            }
        menu = find_available_menu_item(
            business_id,
            item_name,
        )
        if not menu:
            return {
                "success": False,
                "message": f"'{item_name}' is not available on the menu."
            }
        try:
            quantity = int(quantity or 1)
        except (TypeError, ValueError):
            quantity = 1
        if quantity < 1:
            quantity = 1

        existing = _find_item(order, menu.name)
        resulting_quantity = (existing.quantity or 0) + quantity if existing else quantity

        stock_check = check_menu_item_stock(menu_id=menu.id, quantity=resulting_quantity)
        if not stock_check["available"] and stock_check.get("inventory_configured"):
            return {
                "success": False,
                "message": (
                    f"{menu.name} cannot be added right now because the required "
                    "ingredients are unavailable."
                ),
                "inventory": stock_check,
            }

        # Turn-level idempotency claim.
        if not claim_turn_effect(
            turn_message_id,
            build_add_item_effect_key(order.id, menu.name),
        ):
            return {
                "success": True,
                "action": "add_item",
                "idempotent_replay": True,
                "message": f"{menu.name} was already added from this message.",
                "total": float(order.total_price or 0)
            }

        if existing:
            existing.quantity += quantity
        else:
            order_item = OrderItem(
                name=menu.name,
                quantity=quantity,
                price=float(menu.price),
                subtotal=float(menu.price) * quantity,
            )
            order.items.append(order_item)

        db.session.flush()
        recalculate_order_total(order)
        db.session.commit()
        return {
            "success": True,
            "action": "add_item",
            "message": f"{quantity} × {menu.name} added to the order.",
            "total": float(order.total_price or 0)
        }

    # --------------------------
    # REPLACE ITEM
    # --------------------------

    if action == "replace_item":
        old_item = _find_item(order, item_name)
        if not old_item:
            return {
                "success": False,
                "message": f"I couldn't find '{item_name}' in this order."
            }
        if not new_item_name:
            return {
                "success": False,
                "message": "I couldn't determine the replacement item."
            }
        menu = find_available_menu_item(
            business_id,
            new_item_name,
        )
        if not menu:
            return {
                "success": False,
                "message": f"'{new_item_name}' is not available."
            }
        old_quantity = old_item.quantity or 1
        stock_check = check_menu_item_stock(menu_id=menu.id, quantity=old_quantity)
        if not stock_check["available"] and stock_check.get("inventory_configured"):
            return {
                "success": False,
                "message": (
                    f"{menu.name} cannot be used as a replacement because the required "
                    "ingredients are unavailable."
                ),
                "inventory": stock_check,
            }
        old_item.name = menu.name
        old_item.price = float(menu.price)
        old_item.quantity = old_quantity
        old_item.subtotal = float(menu.price) * old_quantity
        recalculate_order_total(order)
        db.session.commit()
        return {
            "success": True,
            "action": "replace_item",
            "message": f"{item_name} was replaced with {menu.name}.",
            "total": float(order.total_price or 0)
        }

    return {
        "success": False,
        "message": "I couldn't understand that order request."
    }

# --------------------------
# CONFIRM PENDING ORDER
# --------------------------

def confirm_pending_order(business_id: int, customer_phone: str, draft_items: list):
    """
    Takes validated items from a draft order and creates permanent
    Order & OrderItem DB records.
    """
    try:
        # 1. Get or create customer record
        customer = Customer.query.filter_by(
            phone=customer_phone,
            business_id=business_id
        ).first()

        if not customer:
            customer = Customer(
                name="WhatsApp Customer",
                phone=customer_phone,
                language="English",
                business_id=business_id
            )
            db.session.add(customer)
            db.session.flush()

        # 2. Recalculate totals using live database prices
        final_items = []
        total_price = 0.0

        for item in draft_items:
            menu_item = Menu.query.filter(
                Menu.business_id == business_id,
                Menu.name.ilike(item["name"]),
                Menu.available == True
            ).first()

            if not menu_item:
                continue

            quantity = int(item.get("quantity", 1))

            if quantity <= 0:
                continue

            stock_check = check_menu_item_stock(
                menu_id=menu_item.id,
                quantity=quantity,
            )

            if (
                not stock_check["available"]
                and stock_check.get("inventory_configured")
            ):
                return {
                    "success": False,
                    "message": (
                        f"{menu_item.name} is not currently "
                        "available in the required quantity."
                    ),
                    "inventory": stock_check,
                }

            subtotal = float(menu_item.price) * quantity

            final_items.append({
                "name": menu_item.name,
                "quantity": quantity,
                "price": float(menu_item.price),
                "subtotal": subtotal
            })

            total_price += subtotal

        # 3. Make sure at least one valid item remains
        if not final_items:
            return {
                "success": False,
                "message": "Items are no longer available in the menu."
            }

        # 4. Create the primary Order
        order = Order(
            customer_name=customer.name,
            customer_phone=customer.phone,
            delivery_address="Pending pickup/delivery info",
            total_price=total_price,
            status="Pending",
            business_id=business_id,
            customer_id=customer.id
        )

        db.session.add(order)
        db.session.flush()

        # 5. Create OrderItem records
        for item in final_items:
            order_item = OrderItem(
                name=item["name"],
                quantity=item["quantity"],
                price=item["price"],
                subtotal=item["subtotal"],
                order_id=order.id
            )

            db.session.add(order_item)

        # 6. Save everything
        db.session.commit()

        return {
            "success": True,
            "order_id": order.id,
            "total_price": total_price,
            "items": final_items,
            "message": (
                f"Order #{order.id} confirmed successfully "
                f"for {total_price} FCFA."
            )
        }

    except Exception as e:
        db.session.rollback()

        import traceback
        traceback.print_exc()

        return {
            "success": False,
            "message": f"Database error during order confirmation: {str(e)}"
        }
            