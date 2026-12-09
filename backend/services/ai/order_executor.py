import json

from database.db import db
from services.business_config import get_business_currency_symbol
from services.inventory import check_menu_item_stock
from services.ai.menu_customizations import (
    MAX_ORDER_ITEM_QUANTITY,
    validate_requested_customizations,
)
from services.order_lifecycle import transition_order
import traceback

from models.order import Order
from models.order_item import OrderItem
from models.menu import Menu
from models.customer import Customer

from services.ai.execution_context import (
    order_mutations_enabled,
    order_mutations_blocked_result,
)




def _matching_items(order, item_name):
    if not item_name:
        return []
    target = item_name.strip().casefold()
    exact = [
        item for item in order.items
        if (item.name or "").strip().casefold() == target
    ]
    if exact:
        return exact
    return [
        item for item in order.items
        if target in (item.name or "").strip().casefold()
    ]


def _find_item(order, item_name):
    matches = _matching_items(order, item_name)
    return matches[0] if len(matches) == 1 else None


def _modifier_signature(modifiers):
    normalized = [
        {
            "name": str(item.get("name") or "").casefold(),
            "price": float(item.get("price") or 0),
            "quantity": int(item.get("quantity") or 1),
        }
        for item in (modifiers or [])
        if isinstance(item, dict)
    ]
    return json.dumps(sorted(normalized, key=lambda item: item["name"]), sort_keys=True)


def _find_requested_item_variant(
    order,
    item_name,
    target_modifiers=None,
    target_special_instructions=None,
):
    matches = _matching_items(order, item_name)
    if target_modifiers or target_special_instructions:
        expected_modifiers = _modifier_signature(target_modifiers)
        expected_instructions = str(target_special_instructions or "").strip().casefold()
        matches = [
            item for item in matches
            if _modifier_signature(getattr(item, "modifiers", [])) == expected_modifiers
            and str(getattr(item, "special_instructions", None) or "").strip().casefold() == expected_instructions
        ]

    if len(matches) == 1:
        return matches[0], False
    if len(matches) > 1:
        return None, True
    return None, False


def _find_customized_item(order, item_name, modifiers, special_instructions):
    expected = _modifier_signature(modifiers)
    expected_instructions = str(special_instructions or "").strip().casefold()
    for item in order.items:
        if (item.name or "").strip().casefold() != item_name.strip().casefold():
            continue
        if _modifier_signature(getattr(item, "modifiers", [])) != expected:
            continue
        if str(getattr(item, "special_instructions", None) or "").strip().casefold() != expected_instructions:
            continue
        return item
    return None


def _reconcile_inventory_or_fail(order):
    from services.inventory import reconcile_inventory_reservations_for_order

    result = reconcile_inventory_reservations_for_order(order)
    if result.get("success"):
        return None

    db.session.rollback()
    ingredient_name = result.get("ingredient_name")
    if ingredient_name:
        message = (
            f"The change cannot be saved because {ingredient_name} "
            "does not have enough available stock."
        )
    else:
        message = (
            "The change cannot be saved because inventory reservations "
            "could not be reconciled safely."
        )
    return {
        "success": False,
        "message": message,
        "inventory": result,
    }


def _allergen_safety_error(business_id, order):
    """Reject an active-order mutation when any final line is unsafe or unknown."""
    customer = Customer.query.filter_by(
        id=order.customer_id,
        business_id=business_id,
    ).first()
    if customer is None:
        db.session.rollback()
        return {
            "success": False,
            "safety_blocked": True,
            "message": "I can't verify the customer's saved allergy information. Please contact restaurant staff before changing this order.",
        }

    items = [
        {
            "name": item.name,
            "quantity": item.quantity,
            "modifiers": item.modifiers,
        }
        for item in order.items
    ]
    from services.allergen_safety import (
        evaluate_customer_allergen_safety,
        format_allergen_safety_message,
    )
    safety = evaluate_customer_allergen_safety(
        business_id,
        customer.id,
        items,
    )
    if safety.get("safe"):
        return None

    message = format_allergen_safety_message(
        safety,
        customer.language or "English",
    )
    db.session.rollback()
    return {
        "success": False,
        "safety_blocked": True,
        "message": message,
    }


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

    from services.order_pricing import recalculate_record_totals

    pricing = recalculate_record_totals(order, total)
    return pricing["total_price"]



def _claim_whatsapp_order_action(order, action, *, target=None, payload=None):
    """Fence a non-additive order mutation to one inbound WhatsApp turn."""
    from services.turn_idempotency import (
        build_order_action_effect_key,
        claim_turn_effect,
    )
    from services.whatsapp_lease import current_whatsapp_message_id

    return claim_turn_effect(
        current_whatsapp_message_id(),
        build_order_action_effect_key(
            order.id,
            action,
            target=target,
            payload=payload,
        ),
    )

def execute_order_action(
    business_id,
    order,
    command
):

    if not order_mutations_enabled():
        return order_mutations_blocked_result()
    action = command.get(
        "action",
        "unknown"
    )

    item_name = command.get(
        "item_name"
    )

    quantity = command.get(
        "quantity"
    )

    new_item_name = command.get("new_item_name")
    requested_modifiers = command.get("modifiers") or []
    special_instructions = command.get("special_instructions") or ""
    target_modifiers = command.get("target_modifiers") or []
    target_special_instructions = command.get("target_special_instructions") or ""

    # --------------------------
    # CANCEL
    # --------------------------

    if action == "cancel":

        if order.status in {
            "Completed",
            "Delivered",
            "Rejected",
            "Cancelled"
        }:

            return {
                "success": False,
                "message": (
                    "This order can no longer "
                    "be cancelled."
                )
            }

        if not _claim_whatsapp_order_action(order, "cancel"):
            return {
                "success": True,
                "action": "cancel",
                "idempotent_replay": True,
                "message": f"Order #{order.id} was already cancelled from this message.",
                "total": float(order.total_price or 0),
            }

        try:

            transition_order(
                order,
                "Cancelled",
                reason="Customer requested cancellation",
            )

            db.session.commit()

        except (ValueError, RuntimeError) as exc:

            db.session.rollback()

            return {
                "success": False,
                "action": "cancel",
                "message": str(exc),
                "total": float(
                    order.total_price or 0
                )
            }

        return {
            "success": True,
            "action": "cancel",
            "message": (
                f"Order #{order.id} has "
                "been cancelled."
            ),
            "total": float(
                order.total_price or 0
            )
        }

    # --------------------------
    # MODIFY CHECK
    # --------------------------

    if order.status not in {
        "Pending",
        "Preparing"
    }:

        return {
            "success": False,
            "message": (
                "This order can no longer "
                "be modified."
            )
        }

    # Payment integrity:
    # Never modify an order after it has been paid or while a
    # PayDunya invoice token exists. The invoice was created
    # from the current order contents and total, so changing
    # the order would make that invoice stale.
    if str(
        getattr(order, "payment_status", "") or ""
    ).strip().lower() == "paid":

        return {
            "success": False,
            "message": (
                "This order has already been paid "
                "and can no longer be modified."
            )
        }

    if getattr(order, "payment_token", None):

        return {
            "success": False,
            "message": (
                "This order already has an active "
                "payment invoice and can no longer "
                "be modified."
            )
        }

    # --------------------------
    # REMOVE ITEM
    # --------------------------

    if action == "remove_item":

        item, ambiguous_variant = _find_requested_item_variant(
            order,
            item_name,
            target_modifiers,
            target_special_instructions,
        )
        if ambiguous_variant:
            return {
                "success": False,
                "message": "This item has multiple customized versions. Specify the add-ons so I update the right one.",
            }

        if not item:

            return {
                "success": False,
                "message": (
                    f"I couldn't find "
                    f"'{item_name}' in "
                    "this order."
                )
            }

        if not _claim_whatsapp_order_action(
            order,
            "remove_item",
            target={
                "item_id": item.id,
                "name": item.name,
                "modifiers": getattr(item, "modifiers", []),
                "special_instructions": item.special_instructions,
            },
        ):
            return {
                "success": True,
                "action": "remove_item",
                "idempotent_replay": True,
                "message": f"{item_name} was already removed from this message.",
                "total": float(order.total_price or 0),
            }

        # Keep the in-memory relationship collection in sync before
        # recalculating totals; otherwise the deleted line can still be
        # included in order.items until the session is expired.
        if item in order.items:
            order.items.remove(item)

        db.session.delete(item)
        db.session.flush()

        inventory_error = _reconcile_inventory_or_fail(order)
        if inventory_error:
            return inventory_error

        remaining_items = OrderItem.query.filter_by(
            order_id=order.id
        ).all()

        if not remaining_items:

            order.total_price = 0

        else:

            recalculate_order_total(
                order
            )

        db.session.commit()

        return {
            "success": True,
            "action": "remove_item",
            "message": (
                f"{item_name} was removed "
                f"from order #{order.id}."
            ),
            "total": float(
                order.total_price or 0
            )
        }

    # --------------------------
    # SET QUANTITY
    # --------------------------

    if action == "set_quantity":

        item, ambiguous_variant = _find_requested_item_variant(
            order,
            item_name,
            target_modifiers,
            target_special_instructions,
        )
        if ambiguous_variant:
            return {
                "success": False,
                "message": "This item has multiple customized versions. Specify the add-ons so I update the right one.",
            }

        if not item:

            return {
                "success": False,
                "message": (
                    f"I couldn't find "
                    f"'{item_name}' in "
                    "this order."
                )
            }

        try:
            quantity = int(
                quantity
            )
        except (TypeError, ValueError):

            return {
                "success": False,
                "message": (
                    "The quantity was invalid."
                )
            }

        if quantity < 1 or quantity > MAX_ORDER_ITEM_QUANTITY:

            return {
                "success": False,
                "message": (
                    f"Quantity must be between 1 and {MAX_ORDER_ITEM_QUANTITY}."
                )
            }

        if not _claim_whatsapp_order_action(
            order,
            "set_quantity",
            target={
                "item_id": item.id,
                "name": item.name,
                "modifiers": getattr(item, "modifiers", []),
                "special_instructions": item.special_instructions,
            },
            payload={"quantity": quantity},
        ):
            return {
                "success": True,
                "action": "set_quantity",
                "idempotent_replay": True,
                "message": f"{item.name} quantity was already updated from this message.",
                "total": float(order.total_price or 0),
            }

        item.quantity = quantity

        safety_error = _allergen_safety_error(business_id, order)
        if safety_error:
            return safety_error

        inventory_error = _reconcile_inventory_or_fail(order)
        if inventory_error:
            return inventory_error

        recalculate_order_total(
            order
        )

        db.session.commit()

        return {
            "success": True,
            "action": "set_quantity",
            "message": (
                f"{item.name} is now "
                f"{quantity}."
            ),
            "total": float(
                order.total_price or 0
            )
        }

    # --------------------------
    # ADD ITEM
    # --------------------------

    if action == "add_item":

        if not item_name:

            return {
                "success": False,
                "message": (
                    "I couldn't determine "
                    "which item to add."
                )
            }

        menu = Menu.query.filter(
            Menu.business_id == business_id,
            Menu.available.is_(True),
            Menu.name.ilike(
                item_name
            )
        ).first()

        if not menu:

            return {
                "success": False,
                "message": (
                    f"'{item_name}' is not "
                    "available on the menu."
                )
            }

        try:
            quantity = int(1 if quantity is None else quantity)
        except (TypeError, ValueError):
            return {
                "success": False,
                "message": "The requested quantity is invalid.",
            }

        if quantity < 1 or quantity > MAX_ORDER_ITEM_QUANTITY:
            return {
                "success": False,
                "message": f"Quantity must be between 1 and {MAX_ORDER_ITEM_QUANTITY}.",
            }

        customization = validate_requested_customizations(
            menu,
            requested_modifiers=requested_modifiers,
            special_instructions=special_instructions,
        )
        if customization["unmatched"]:
            return {
                "success": False,
                "message": (
                    "These add-ons or instructions could not be validated: "
                    + ", ".join(customization["unmatched"])
                ),
            }

        existing = _find_customized_item(
            order,
            menu.name,
            customization["modifiers"],
            customization["special_instructions"],
        )

        resulting_quantity = (
            (existing.quantity or 0) + quantity
            if existing
            else quantity
        )

        stock_check = check_menu_item_stock(
            menu_id=menu.id,
            quantity=resulting_quantity,
            exclude_order_id=order.id,
        )

        if not stock_check["available"]:

            if not stock_check.get("inventory_configured"):
                pass

            else:
                return {
                    "success": False,
                    "message": (
                        f"{menu.name} cannot be added right now "
                        "because the required ingredients are unavailable."
                    ),
                    "inventory": stock_check,
                }

        from services.turn_idempotency import build_add_item_effect_key, claim_turn_effect
        from services.whatsapp_lease import current_whatsapp_message_id
        if not claim_turn_effect(
            current_whatsapp_message_id(),
            build_add_item_effect_key(
                order.id,
                menu.name,
                customization["modifiers"],
                customization["special_instructions"],
            ),
        ):
            return {
                "success": True,
                "action": "add_item",
                "idempotent_replay": True,
                "message": f"{menu.name} was already added from this message.",
                "total": float(order.total_price or 0),
            }

        if existing:

            existing.quantity += quantity
            existing.subtotal = float(existing.price or 0) * existing.quantity

        else:

            order_item = OrderItem(
                name=menu.name,
                quantity=quantity,
                price=float(customization["price"]),
                subtotal=float(customization["price"]) * quantity,
                base_price=float(customization["base_price"]),
                modifiers_json=json.dumps(
                    customization["modifiers"],
                    ensure_ascii=False,
                ),
                special_instructions=customization["special_instructions"] or None,
            )

            order.items.append(
                order_item
            )

        safety_error = _allergen_safety_error(business_id, order)
        if safety_error:
            return safety_error

        db.session.flush()

        inventory_error = _reconcile_inventory_or_fail(order)
        if inventory_error:
            return inventory_error

        recalculate_order_total(
            order
        )

        db.session.commit()

        return {
            "success": True,
            "action": "add_item",
            "message": (
                f"{quantity} × {menu.name} "
                "added to the order."
            ),
            "total": float(
                order.total_price or 0
            )
        }

    # --------------------------
    # REPLACE ITEM
    # --------------------------

    if action == "replace_item":

        old_item, ambiguous_variant = _find_requested_item_variant(
            order,
            item_name,
            target_modifiers,
            target_special_instructions,
        )
        if ambiguous_variant:
            return {
                "success": False,
                "message": "This item has multiple customized versions. Specify the add-ons so I replace the right one.",
            }

        if not old_item:

            return {
                "success": False,
                "message": (
                    f"I couldn't find "
                    f"'{item_name}' in "
                    "this order."
                )
            }

        if not new_item_name:

            return {
                "success": False,
                "message": (
                    "I couldn't determine "
                    "the replacement item."
                )
            }

        menu = Menu.query.filter(
            Menu.business_id == business_id,
            Menu.available.is_(True),
            Menu.name.ilike(
                new_item_name
            )
        ).first()

        if not menu:

            return {
                "success": False,
                "message": (
                    f"'{new_item_name}' is "
                    "not available."
                )
            }

        old_quantity = (
            old_item.quantity or 1
        )

        stock_check = check_menu_item_stock(
            menu_id=menu.id,
            quantity=old_quantity,
            exclude_order_id=order.id,
        )

        if (
            not stock_check["available"]
            and stock_check.get("inventory_configured")
        ):
            return {
                "success": False,
                "message": (
                    f"{menu.name} cannot be used as a replacement "
                    "because the required ingredients are unavailable."
                ),
                "inventory": stock_check,
            }

        customization = validate_requested_customizations(
            menu,
            requested_modifiers=requested_modifiers,
            special_instructions=special_instructions,
        )
        if customization["unmatched"]:
            return {
                "success": False,
                "message": (
                    "These add-ons or instructions could not be validated: "
                    + ", ".join(customization["unmatched"])
                ),
            }

        if not _claim_whatsapp_order_action(
            order,
            "replace_item",
            target={
                "item_id": old_item.id,
                "name": old_item.name,
                "modifiers": getattr(old_item, "modifiers", []),
                "special_instructions": old_item.special_instructions,
            },
            payload={
                "new_item": menu.name,
                "modifiers": customization["modifiers"],
                "special_instructions": customization["special_instructions"],
            },
        ):
            return {
                "success": True,
                "action": "replace_item",
                "idempotent_replay": True,
                "message": f"{menu.name} was already substituted from this message.",
                "total": float(order.total_price or 0),
            }

        old_item.name = menu.name
        old_item.price = float(customization["price"])
        old_item.base_price = float(customization["base_price"])
        old_item.modifiers_json = json.dumps(
            customization["modifiers"],
            ensure_ascii=False,
        )
        old_item.special_instructions = customization["special_instructions"] or None
        old_item.quantity = old_quantity
        old_item.subtotal = float(customization["price"]) * old_quantity

        safety_error = _allergen_safety_error(business_id, order)
        if safety_error:
            return safety_error

        inventory_error = _reconcile_inventory_or_fail(order)
        if inventory_error:
            return inventory_error

        recalculate_order_total(
            order
        )

        db.session.commit()

        return {
            "success": True,
            "action": "replace_item",
            "message": (
                f"{item_name} was replaced "
                f"with {menu.name}."
            ),
            "total": float(
                order.total_price or 0
            )
        }

    return {
        "success": False,
        "message": (
            "I couldn't understand "
            "that order request."
        )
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
        # 1. Get or create customer record within this restaurant.
        from services.customer_service import get_or_create_customer
        customer, _customer_created = get_or_create_customer(
            business_id=business_id,
            phone=customer_phone,
            name="WhatsApp Customer",
            language="English",
        )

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

            if quantity < 1 or quantity > MAX_ORDER_ITEM_QUANTITY:
                return {
                    "success": False,
                    "message": f"Quantity must be between 1 and {MAX_ORDER_ITEM_QUANTITY}.",
                }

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

            customization = validate_requested_customizations(
                menu_item,
                requested_modifiers=item.get("modifiers"),
                special_instructions=item.get("special_instructions"),
            )
            if customization["unmatched"]:
                return {
                    "success": False,
                    "message": (
                        "These add-ons or instructions could not be validated: "
                        + ", ".join(customization["unmatched"])
                    ),
                }

            unit_price = float(customization["price"])
            subtotal = unit_price * quantity

            final_items.append({
                "name": menu_item.name,
                "quantity": quantity,
                "price": unit_price,
                "base_price": float(customization["base_price"]),
                "modifiers": customization["modifiers"],
                "special_instructions": customization["special_instructions"],
                "subtotal": subtotal,
            })

            total_price += subtotal

        # 3. Make sure at least one valid item remains
        if not final_items:
            return {
                "success": False,
                "message": "Items are no longer available in the menu."
            }

        # 4. Create the primary Order with tenant-specific tax/currency.
        from services.order_pricing import apply_pricing_snapshot
        order = Order(
            customer_name=customer.name,
            customer_phone=customer.phone,
            delivery_address="Pending pickup/delivery info",
            total_price=total_price,
            status="Pending",
            business_id=business_id,
            customer_id=customer.id,
        )
        pricing = apply_pricing_snapshot(order, total_price)

        db.session.add(order)
        db.session.flush()

        # 5. Create OrderItem records
        for item in final_items:
            order_item = OrderItem(
                name=item["name"],
                quantity=item["quantity"],
                price=item["price"],
                subtotal=item["subtotal"],
                base_price=item.get("base_price", item["price"]),
                modifiers_json=json.dumps(item.get("modifiers") or [], ensure_ascii=False),
                special_instructions=item.get("special_instructions") or None,
                order_id=order.id,
            )

            db.session.add(order_item)

        # 6. Save everything
        db.session.commit()

        return {
            "success": True,
            "order_id": order.id,
            "total_price": pricing["total_price"],
            "items_subtotal": pricing["items_subtotal"],
            "tax_amount": pricing["tax_amount"],
            "tax_rate": pricing["tax_rate"],
            "currency": pricing["currency_symbol"],
            "items": final_items,
            "message": (
                f"Order #{order.id} confirmed successfully "
                f"for {pricing['total_price']} {pricing['currency_symbol']}."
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
            