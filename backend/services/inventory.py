import math

from sqlalchemy.exc import IntegrityError

from database.db import db
from models.menu import Menu
from models.ingredient import Ingredient
from models.menu_ingredient import MenuIngredient
from models.inventory_reservation import InventoryReservation


MAX_INVENTORY_ORDER_QUANTITY = 1000
ACTIVE_RESERVATION_STATUSES = {"reserved"}


def _parse_quantity(value):
    if isinstance(value, bool):
        return None
    try:
        quantity = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if quantity < 1 or quantity > MAX_INVENTORY_ORDER_QUANTITY:
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    return quantity


def get_reserved_quantity(ingredient_id, *, exclude_order_id=None):
    query = db.session.query(
        db.func.coalesce(
            db.func.sum(InventoryReservation.quantity_reserved),
            0,
        )
    ).filter(
        InventoryReservation.ingredient_id == ingredient_id,
        InventoryReservation.status.in_(ACTIVE_RESERVATION_STATUSES),
    )
    if exclude_order_id is not None:
        query = query.filter(InventoryReservation.order_id != exclude_order_id)
    return float(query.scalar() or 0)


def get_available_ingredient_quantity(ingredient, *, exclude_order_id=None):
    reserved = get_reserved_quantity(
        ingredient.id,
        exclude_order_id=exclude_order_id,
    )
    return max(float(ingredient.stock_quantity or 0) - reserved, 0.0)


def check_menu_item_stock(menu_id, quantity=1, *, exclude_order_id=None):
    menu = db.session.get(Menu, menu_id)
    if not menu:
        return {
            "available": False,
            "inventory_configured": False,
            "reason": "menu_item_not_found",
            "missing": [],
            "requirements": [],
        }
    if not menu.available:
        return {
            "available": False,
            "inventory_configured": False,
            "reason": "menu_item_unavailable",
            "missing": [],
            "requirements": [],
        }

    requested_quantity = _parse_quantity(quantity)
    if requested_quantity is None:
        return {
            "available": False,
            "inventory_configured": False,
            "reason": "invalid_quantity",
            "missing": [],
            "requirements": [],
        }

    recipe_rows = MenuIngredient.query.filter_by(menu_id=menu.id).all()
    if not recipe_rows:
        return {
            "available": True,
            "inventory_configured": False,
            "reason": None,
            "missing": [],
            "requirements": [],
        }

    requirements = []
    missing = []
    for recipe in recipe_rows:
        ingredient = recipe.ingredient
        try:
            recipe_quantity = float(recipe.quantity_required)
        except (TypeError, ValueError):
            recipe_quantity = 0.0

        if (
            ingredient is None
            or ingredient.business_id != menu.business_id
            or not math.isfinite(recipe_quantity)
            or recipe_quantity <= 0
        ):
            row = {
                "ingredient_id": recipe.ingredient_id,
                "ingredient_name": getattr(ingredient, "name", "Unknown ingredient"),
                "required": None,
                "available": 0,
                "unit": getattr(ingredient, "unit", ""),
                "reason": "invalid_or_cross_tenant_recipe",
            }
            requirements.append(row)
            missing.append(row)
            continue

        required = recipe_quantity * requested_quantity
        available_quantity = get_available_ingredient_quantity(
            ingredient,
            exclude_order_id=exclude_order_id,
        )
        row = {
            "ingredient_id": ingredient.id,
            "ingredient_name": ingredient.name,
            "required": required,
            "available": available_quantity,
            "unit": ingredient.unit,
        }
        requirements.append(row)
        if not ingredient.active or available_quantity < required:
            missing.append(row)

    return {
        "available": not missing,
        "inventory_configured": True,
        "reason": "insufficient_or_invalid_inventory" if missing else None,
        "missing": missing,
        "requirements": requirements,
    }


def filter_inventory_available_menu_items(menu_items, quantity=1):
    """Bulk inventory filter with tenant-bound recipe validation."""
    if not menu_items:
        return []

    requested_quantity = _parse_quantity(quantity)
    if requested_quantity is None:
        return []

    valid_items = [item for item in menu_items if item is not None]
    menu_by_id = {item.id: item for item in valid_items}
    menu_ids = list(menu_by_id)
    if not menu_ids:
        return []

    recipe_rows = MenuIngredient.query.filter(
        MenuIngredient.menu_id.in_(menu_ids)
    ).all()
    if not recipe_rows:
        return valid_items

    ingredient_ids = {recipe.ingredient_id for recipe in recipe_rows}
    ingredients = Ingredient.query.filter(
        Ingredient.id.in_(ingredient_ids)
    ).all()
    ingredients_by_id = {ingredient.id: ingredient for ingredient in ingredients}

    reservation_rows = (
        db.session.query(
            InventoryReservation.ingredient_id,
            db.func.coalesce(db.func.sum(InventoryReservation.quantity_reserved), 0),
        )
        .filter(
            InventoryReservation.ingredient_id.in_(ingredient_ids),
            InventoryReservation.status.in_(ACTIVE_RESERVATION_STATUSES),
        )
        .group_by(InventoryReservation.ingredient_id)
        .all()
    )
    reserved_by_ingredient = {
        ingredient_id: float(total or 0)
        for ingredient_id, total in reservation_rows
    }

    recipes_by_menu = {}
    for recipe in recipe_rows:
        recipes_by_menu.setdefault(recipe.menu_id, []).append(recipe)

    filtered = []
    for menu in valid_items:
        item_recipes = recipes_by_menu.get(menu.id, [])
        if not item_recipes:
            filtered.append(menu)
            continue

        item_available = True
        for recipe in item_recipes:
            ingredient = ingredients_by_id.get(recipe.ingredient_id)
            try:
                recipe_quantity = float(recipe.quantity_required)
            except (TypeError, ValueError):
                recipe_quantity = 0.0

            if (
                ingredient is None
                or ingredient.business_id != menu.business_id
                or not math.isfinite(recipe_quantity)
                or recipe_quantity <= 0
                or not ingredient.active
            ):
                item_available = False
                break

            required = recipe_quantity * requested_quantity
            available = max(
                float(ingredient.stock_quantity or 0)
                - reserved_by_ingredient.get(ingredient.id, 0.0),
                0.0,
            )
            if available < required:
                item_available = False
                break

        if item_available:
            filtered.append(menu)

    return filtered


def check_menu_items_stock(items):
    results = []
    for item in items:
        result = check_menu_item_stock(
            item["menu_id"],
            item.get("quantity", 1),
        )
        results.append({
            "menu_id": item["menu_id"],
            "quantity": item.get("quantity", 1),
            **result,
        })
    return results


def _collect_order_requirements(order, *, require_available):
    """Resolve order lines to tenant-owned menu recipes and aggregate ingredients."""
    requirements = {}
    business_id = order.business_id

    for item in list(order.items or []):
        item_name = str(item.name or "").strip()
        if not item_name:
            return None, {"reason": "invalid_order_item_name"}

        quantity = _parse_quantity(item.quantity)
        if quantity is None:
            return None, {
                "reason": "invalid_order_item_quantity",
                "item_name": item_name,
            }

        matches = Menu.query.filter(
            Menu.business_id == business_id,
            db.func.lower(Menu.name) == item_name.casefold(),
        ).all()
        if len(matches) != 1:
            return None, {
                "reason": "menu_item_missing_or_ambiguous",
                "item_name": item_name,
            }

        menu = matches[0]
        if require_available and not menu.available:
            return None, {
                "reason": "menu_item_unavailable",
                "item_name": item_name,
            }

        recipes = MenuIngredient.query.filter_by(menu_id=menu.id).all()
        for recipe in recipes:
            try:
                recipe_quantity = float(recipe.quantity_required)
            except (TypeError, ValueError):
                recipe_quantity = 0.0
            if not math.isfinite(recipe_quantity) or recipe_quantity <= 0:
                return None, {
                    "reason": "invalid_recipe_quantity",
                    "item_name": item_name,
                    "ingredient_id": recipe.ingredient_id,
                }
            requirements[recipe.ingredient_id] = (
                requirements.get(recipe.ingredient_id, 0.0)
                + recipe_quantity * quantity
            )

    return requirements, None


def _lock_order(order):
    from models.order import Order

    if not order or not getattr(order, "id", None):
        return None
    db.session.flush()
    return (
        Order.query
        .filter_by(id=order.id, business_id=order.business_id)
        .with_for_update()
        .populate_existing()
        .first()
    )


def _lock_tenant_ingredients(ingredient_ids, business_id):
    locked = {}
    for ingredient_id in sorted(set(ingredient_ids)):
        ingredient = (
            Ingredient.query
            .filter_by(id=ingredient_id, business_id=business_id)
            .with_for_update()
            .first()
        )
        if ingredient is None:
            return None, {
                "success": False,
                "reason": "ingredient_missing_or_wrong_tenant",
                "ingredient_id": ingredient_id,
            }
        if not ingredient.active:
            return None, {
                "success": False,
                "reason": "ingredient_unavailable",
                "ingredient_id": ingredient_id,
                "ingredient_name": ingredient.name,
            }
        locked[ingredient_id] = ingredient
    return locked, None


def reserve_inventory_for_order(order):
    """Atomically reserve all required ingredients for an order."""
    locked_order = _lock_order(order)
    if locked_order is None:
        return {"success": False, "reason": "order_not_found"}

    existing_rows = (
        InventoryReservation.query
        .filter_by(order_id=locked_order.id)
        .order_by(InventoryReservation.ingredient_id.asc())
        .with_for_update()
        .all()
    )
    if existing_rows:
        if all(row.status == "reserved" for row in existing_rows):
            return {
                "success": True,
                "already_reserved": True,
                "reservations": [],
            }
        return {
            "success": False,
            "reason": "reservation_already_finalized",
        }

    requirements, error = _collect_order_requirements(
        locked_order,
        require_available=True,
    )
    if error:
        return {"success": False, **error}
    if not requirements:
        return {
            "success": True,
            "already_reserved": False,
            "inventory_configured": False,
            "reservations": [],
        }

    ingredients, error = _lock_tenant_ingredients(
        requirements.keys(),
        locked_order.business_id,
    )
    if error:
        return error

    # A concurrent reservation for the same order may have committed while
    # this transaction waited for ingredient locks. Recheck after locking.
    existing_rows = (
        InventoryReservation.query
        .filter_by(order_id=locked_order.id)
        .order_by(InventoryReservation.ingredient_id.asc())
        .with_for_update()
        .all()
    )
    if existing_rows:
        if all(row.status == "reserved" for row in existing_rows):
            return {
                "success": True,
                "already_reserved": True,
                "reservations": [],
            }
        return {
            "success": False,
            "reason": "reservation_already_finalized",
        }

    planned = []
    for ingredient_id in sorted(requirements):
        ingredient = ingredients[ingredient_id]
        reserved = get_reserved_quantity(ingredient_id)
        available = max(
            float(ingredient.stock_quantity or 0) - reserved,
            0.0,
        )
        required = float(requirements[ingredient_id])
        if available < required:
            return {
                "success": False,
                "reason": "insufficient_inventory",
                "ingredient_id": ingredient.id,
                "ingredient_name": ingredient.name,
                "required": required,
                "available": available,
                "unit": ingredient.unit,
            }
        planned.append((ingredient, required))

    reservations = []
    try:
        # Savepoint keeps a unique-index race from rolling back the order
        # and order items in the caller's outer transaction.
        with db.session.begin_nested():
            for ingredient, required in planned:
                reservation = InventoryReservation(
                    order_id=locked_order.id,
                    ingredient_id=ingredient.id,
                    quantity_reserved=required,
                    status="reserved",
                )
                db.session.add(reservation)
                reservations.append(reservation)
            db.session.flush()
    except IntegrityError:
        existing_rows = InventoryReservation.query.filter_by(
            order_id=locked_order.id,
            status="reserved",
        ).all()
        if existing_rows:
            return {
                "success": True,
                "already_reserved": True,
                "reservations": [],
            }
        return {
            "success": False,
            "reason": "reservation_conflict",
        }

    return {
        "success": True,
        "already_reserved": False,
        "inventory_configured": True,
        "reservations": reservations,
    }


def reconcile_inventory_reservations_for_order(order):
    """Reconcile reservations after an unpaid order's line items change."""
    locked_order = _lock_order(order)
    if locked_order is None:
        return {"success": False, "reason": "order_not_found"}

    existing_rows = (
        InventoryReservation.query
        .filter_by(order_id=locked_order.id)
        .order_by(InventoryReservation.ingredient_id.asc())
        .with_for_update()
        .all()
    )
    if any(row.status != "reserved" for row in existing_rows):
        return {
            "success": False,
            "reason": "reservation_already_finalized",
        }

    existing_by_id = {}
    for row in existing_rows:
        if row.ingredient_id in existing_by_id:
            return {
                "success": False,
                "reason": "duplicate_reservation_rows",
                "ingredient_id": row.ingredient_id,
            }
        existing_by_id[row.ingredient_id] = row

    requirements, error = _collect_order_requirements(
        locked_order,
        require_available=False,
    )
    if error:
        return {"success": False, **error}

    ingredient_ids = set(requirements) | set(existing_by_id)
    if not ingredient_ids:
        return {
            "success": True,
            "inventory_configured": False,
            "reservations": [],
        }

    ingredients, error = _lock_tenant_ingredients(
        ingredient_ids,
        locked_order.business_id,
    )
    if error:
        return error

    planned = []
    for ingredient_id in sorted(ingredient_ids):
        ingredient = ingredients[ingredient_id]
        existing = existing_by_id.get(ingredient_id)
        current_reserved = (
            float(existing.quantity_reserved or 0)
            if existing is not None
            else 0.0
        )
        total_reserved = get_reserved_quantity(ingredient_id)
        other_reserved = max(total_reserved - current_reserved, 0.0)
        available_for_order = max(
            float(ingredient.stock_quantity or 0) - other_reserved,
            0.0,
        )
        required = float(requirements.get(ingredient_id, 0.0))
        if required > available_for_order:
            return {
                "success": False,
                "reason": "insufficient_inventory",
                "ingredient_id": ingredient.id,
                "ingredient_name": ingredient.name,
                "required": required,
                "available": available_for_order,
                "unit": ingredient.unit,
            }
        planned.append((ingredient, existing, required))

    try:
        with db.session.begin_nested():
            for ingredient, existing, required in planned:
                if existing is not None:
                    if required <= 0:
                        existing.status = "released"
                    else:
                        existing.quantity_reserved = required
                elif required > 0:
                    db.session.add(InventoryReservation(
                        order_id=locked_order.id,
                        ingredient_id=ingredient.id,
                        quantity_reserved=required,
                        status="reserved",
                    ))
            db.session.flush()
    except IntegrityError:
        return {
            "success": False,
            "reason": "reservation_conflict",
        }

    return {
        "success": True,
        "inventory_configured": bool(requirements),
        "reservations": [],
    }


def release_inventory_for_order(order_id):
    reservations = (
        InventoryReservation.query
        .filter_by(order_id=order_id, status="reserved")
        .order_by(InventoryReservation.ingredient_id.asc())
        .with_for_update()
        .all()
    )
    for reservation in reservations:
        reservation.status = "released"
    db.session.flush()
    return len(reservations)


def consume_inventory_for_order(order_id):
    """Consume a complete, matching reservation set exactly once."""
    from models.order import Order

    order = Order.query.filter_by(id=order_id).with_for_update().first()
    if order is None:
        raise RuntimeError(f"Order #{order_id} was not found for inventory consumption.")

    all_rows = (
        InventoryReservation.query
        .filter_by(order_id=order_id)
        .order_by(InventoryReservation.ingredient_id.asc())
        .with_for_update()
        .all()
    )
    reserved_rows = [row for row in all_rows if row.status == "reserved"]

    if not reserved_rows:
        if all_rows and all(row.status == "consumed" for row in all_rows):
            return 0
        if all_rows and all(row.status == "released" for row in all_rows):
            return 0
        if not all_rows:
            requirements, error = _collect_order_requirements(
                order,
                require_available=False,
            )
            if error:
                raise RuntimeError(f"Inventory recipe validation failed: {error}")
            if requirements:
                raise RuntimeError(
                    "Inventory was not reserved before this order was fulfilled."
                )
            return 0
        raise RuntimeError("Inventory reservation state is inconsistent.")

    if len(reserved_rows) != len(all_rows):
        raise RuntimeError("Inventory reservation set is partially finalized.")

    requirements, error = _collect_order_requirements(
        order,
        require_available=False,
    )
    if error:
        raise RuntimeError(f"Inventory recipe validation failed: {error}")

    reserved_by_id = {}
    for row in reserved_rows:
        if row.ingredient_id in reserved_by_id:
            raise RuntimeError("Duplicate inventory reservation rows were found.")
        reserved_by_id[row.ingredient_id] = row

    if set(reserved_by_id) != set(requirements):
        raise RuntimeError("Reserved ingredients do not match the order contents.")

    for ingredient_id, required in requirements.items():
        actual = float(reserved_by_id[ingredient_id].quantity_reserved or 0)
        if not math.isclose(actual, float(required), rel_tol=1e-9, abs_tol=1e-9):
            raise RuntimeError("Reserved ingredient quantities do not match the order contents.")

    ingredients, error = _lock_tenant_ingredients(
        requirements.keys(),
        order.business_id,
    )
    if error:
        raise RuntimeError(f"Inventory ingredient validation failed: {error}")

    # Preflight every ingredient before changing any stock quantity.
    for ingredient_id, required in requirements.items():
        ingredient = ingredients[ingredient_id]
        if float(ingredient.stock_quantity or 0) < float(required):
            raise RuntimeError(
                f"Physical stock for {ingredient.name} is below its reserved quantity."
            )

    for ingredient_id, required in requirements.items():
        ingredient = ingredients[ingredient_id]
        ingredient.stock_quantity = (
            float(ingredient.stock_quantity or 0) - float(required)
        )
        reserved_by_id[ingredient_id].status = "consumed"

    db.session.flush()
    return len(reserved_rows)
