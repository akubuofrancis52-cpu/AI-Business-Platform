"""
The only writer of `Order.status`.

Every order state change in the application goes through
`transition_order_status()`. That includes the AI cancel tool, the
order executor, the dashboard route and the restaurant station: they
call this, they do not assign to the column.

Why the side effects live here
------------------------------
Three business consequences are bound to specific transitions:

  * CANCELLED releases reserved ingredient stock,
  * COMPLETED consumes it,
  * READY_FOR_PICKUP issues the pickup code.

Binding them to the transition is the point. Previously each caller
had to remember to call `release_inventory_for_order()`, and one of
them did not, which permanently stranded stock. A state change that
can be reached without its side effect is not a state machine, it is
a convention.

Concurrency
-----------
The order row is locked with SELECT ... FOR UPDATE and re-read before
the transition is evaluated, so two staff members pressing "ready" on
the same tablet produce one transition and one rejection, not two
transitions and a double inventory side effect.
"""

import logging

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import object_session

from database.db import db

from models.order import Order
from services.orders.lifecycle import (
    ALL_FULFILLMENT_METHODS,
    FULFILLMENT_PICKUP,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_NEW,
    STATUS_PICKED_UP,
    STATUS_READY_FOR_PICKUP,
    can_cancel,
    can_transition,
    default_fulfillment_method,
    legal_transitions,
    normalize_fulfillment_method,
    normalize_status,
    requires_code_verification,
    status_timestamp_fields,
    utcnow,
    verification_recorded,
    OrderLifecycleError,
    validate_fulfillment,
)
from services.inventory import (
    consume_inventory_for_order,
    release_inventory_for_order,
)


logger = logging.getLogger(__name__)


class OrderTransitionResult:
    """
    Outcome of one state change.

    Deliberately a value object rather than a bare bool so a caller
    can render a truthful message ("this order is already
    PREPARING") instead of a generic failure, and so tests can assert
    on `changed` without depending on log output.
    """

    __slots__ = (
        "order",
        "changed",
        "previous_status",
        "status",
        "fulfillment_method",
        "pickup_code",
        "reason",
    )

    def __init__(
        self,
        order,
        changed,
        previous_status=None,
        status=None,
        fulfillment_method=None,
        pickup_code=None,
        reason=None,
    ):
        self.order = order
        self.changed = changed
        self.previous_status = previous_status
        self.status = status
        self.fulfillment_method = fulfillment_method
        # The ONLY place a plaintext pickup code ever exists. It is
        # returned to the caller so it can be delivered once, and it
        # is never written to the database.
        self.pickup_code = pickup_code
        self.reason = reason

    def __bool__(self):
        return bool(self.changed)

    def __repr__(self):
        return (
            f"<OrderTransitionResult "
            f"{self.previous_status}->{self.status} "
            f"changed={self.changed}>"
        )


def lock_order_for_update(order_id):
    """
    Re-read the order under a row lock, detached from any identity map
    entry the caller may already hold.

    `populate_existing` forces the refresh. Without it, SQLAlchemy can
    return the caller's already-loaded instance and the "locked" read
    would silently be a cache hit, which is the same lost-update bug
    with extra steps.
    """

    return (
        db.session.query(Order)
        .populate_existing()
        .filter(Order.id == order_id)
        .with_for_update()
        .first()
    )


def _stamp_status_time(order, status):
    field = status_timestamp_fields().get(status)

    if not field:
        return

    # Only stamp the first time a state is reached. Re-entering a
    # state through a legal cycle must not reset the operational
    # clock the kitchen is watching.
    if getattr(order, field, None) is None:
        setattr(order, field, utcnow())


def transition_order_status(
    order,
    new_status,
    fulfillment_method=None,
    actor=None,
    allow_no_change=True,
    code_verified=False,
    business_id=None,
):
    """
    Move an order to `new_status`, or refuse.

    `order` may be an Order instance or an id. `fulfillment_method`
    overrides the stored method for this order, which is how an order
    created before the column existed gets a sane value without a data
    migration guessing at business meaning.

    `business_id` is the tenant the caller believes it is acting for.
    When it is supplied it is enforced against the locked row, so a
    caller that forgets to scope its own lookup still cannot reach
    another restaurant's order. It is optional only for the
    authenticated system paths that already resolved the order under a
    tenant filter; every staff-facing caller must pass it.

    `actor` is a free-text staff identifier for the audit trail. It is
    never an LLM-provided string used for authorization; authorization
    happened before this was called.

    `code_verified` is asserted ONLY by services/pickup/otp.py, after a
    pickup code has matched, and it opens exactly one move:
    READY_FOR_PICKUP -> PICKED_UP. It is a claim, not a grant: the row
    must also already record a completed verification, so the flag
    cannot be used to authorise a handoff that never happened.

    Raises OrderLifecycleError when the move is illegal. The session is
    left clean: no partial write, no inventory side effect applied
    for a move that then failed.
    """

    order_id = (
        order.id
        if isinstance(order, Order)
        else int(order) if order is not None else None
    )

    try:
        session = object_session(order) if hasattr(order, '_sa_instance_state') else db.session
    except Exception:
        session = db.session

    locked = lock_order_for_update(order_id)

    if locked is None:
        raise OrderLifecycleError(
            f"Order {order_id} does not exist."
        )

    # Tenant check against the row that was actually locked, not
    # against whatever the caller happened to pass in. Checked after the
    # lock so a concurrent reassignment cannot slip between the read and
    # the write.
    #
    # The message is deliberately identical to "does not exist": telling
    # a caller that the order exists but belongs to someone else
    # confirms the id is real, which is the one thing the tenant filter
    # exists to withhold.
    if (
        business_id is not None
        and locked.business_id != business_id
    ):
        raise OrderLifecycleError(
            f"Order {order_id} does not exist."
        )

    current = normalize_status(locked.status)

    if current is None:
        raise OrderLifecycleError(
            f"Order {order_id} has an unreadable status "
            f"({locked.status!r}). Refusing to guess.",
            current_status=locked.status,
        )

    target = normalize_status(new_status)

    if target is None:
        raise OrderLifecycleError(
            f"Unknown order status: {new_status!r}.",
            current_status=current,
            requested_status=new_status,
        )

    effective_fulfillment = (
        normalize_fulfillment_method(fulfillment_method)
        or normalize_fulfillment_method(
            locked.fulfillment_method
        )
        or default_fulfillment_method(
            locked.delivery_address
        )
    )

    if effective_fulfillment not in ALL_FULFILLMENT_METHODS:
        raise OrderLifecycleError(
            f"Order {order_id} has no usable fulfillment method.",
            current_status=current,
            fulfillment_method=effective_fulfillment,
        )

    # A no-op request is not an error, but it is also not a change,
    # so no side effect may run. This matters for a station that
    # re-sends the last action on reconnect.
    if current == target:
        if not allow_no_change:
            raise OrderLifecycleError(
                f"Order {order_id} is already {target}.",
                current_status=current,
                requested_status=target,
                fulfillment_method=effective_fulfillment,
                allowed=legal_transitions(
                    current,
                    effective_fulfillment,
                ),
            )

        return OrderTransitionResult(
            order=locked,
            changed=False,
            previous_status=current,
            status=current,
            fulfillment_method=effective_fulfillment,
            reason="already_in_that_status",
        )

    # ==========================================================
    # CODE-GATED MOVES
    # ==========================================================
    #
    # READY_FOR_PICKUP -> PICKED_UP is the one transition a caller may
    # not perform on its own authority. It is checked before the
    # adjacency table so the refusal names the real reason: the code,
    # not the state machine, is what authorises handing food over.
    #
    # Two independent conditions, both required. The flag says "a code
    # matched"; the row says "and it has since been destroyed". A
    # caller that passes the flag for an order nobody verified still
    # gets refused, which is what stops a replayed or hand-crafted
    # request from marking an order collected.

    if requires_code_verification(
        current,
        target,
        effective_fulfillment,
    ):
        if not code_verified or not verification_recorded(
            verified_at=locked.pickup_verified_at,
            code_hash=locked.pickup_code_hash,
        ):
            raise OrderLifecycleError(
                f"Order {order_id} cannot move from {current} to "
                f"{target} without a verified pickup code.",
                current_status=current,
                requested_status=target,
                fulfillment_method=effective_fulfillment,
                allowed=legal_transitions(
                    current,
                    effective_fulfillment,
                ),
            )

    # CANCELLED is checked separately from the adjacency table
    # because it is legal from any non-terminal state but carries an
    # inventory release.
    if target == STATUS_CANCELLED:
        if not can_cancel(current):
            raise OrderLifecycleError(
                f"Order {order_id} cannot be cancelled from "
                f"{current}.",
                current_status=current,
                requested_status=target,
                fulfillment_method=effective_fulfillment,
                allowed=legal_transitions(
                    current,
                    effective_fulfillment,
                ),
            )
    elif requires_code_verification(
        current,
        target,
        effective_fulfillment,
    ):
        # Already authorised above. Deliberately not re-checked against
        # legal_transitions(): that table is exactly what this move is
        # absent from, on purpose.
        pass
    elif not can_transition(
        current,
        target,
        effective_fulfillment,
    ):
        raise OrderLifecycleError(
            f"Order {order_id} cannot move from {current} to "
            f"{target} ({effective_fulfillment}).",
            current_status=current,
            requested_status=target,
            fulfillment_method=effective_fulfillment,
            allowed=legal_transitions(
                current,
                effective_fulfillment,
            ),
        )

    # ==========================================================
    # SIDE EFFECTS
    # ==========================================================
    #
    # Each is rolled back into the same transaction as the status
    # write. If one raises, the status never changes, so an order can
    # never be CANCELLED while still holding a reservation.

    pickup_code = None

    if target == STATUS_CANCELLED:
        release_inventory_for_order(locked.id)

    elif target == STATUS_COMPLETED:
        consume_inventory_for_order(locked.id)

    elif (
        target == STATUS_READY_FOR_PICKUP
        and effective_fulfillment == FULFILLMENT_PICKUP
    ):
        # Imported here rather than at module scope: pickup imports
        # the lifecycle for its state predicates, and a module-level
        # import in both directions would be a cycle.
        from services.pickup.otp import issue_pickup_code

        pickup_code = issue_pickup_code(
            locked,
            commit=False,
        )

    # ==========================================================
    # WRITE
    # ==========================================================

    locked.status = target
    locked.fulfillment_method = effective_fulfillment

    _stamp_status_time(locked, target)

    if locked.revision is not None:
        locked.revision = locked.revision + 1

    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise

    logger.info(
        "[ORDER] order=%s %s -> %s fulfillment=%s actor=%s",
        locked.id,
        current,
        target,
        effective_fulfillment,
        actor or "system",
    )

    return OrderTransitionResult(
        order=locked,
        changed=True,
        previous_status=current,
        status=target,
        fulfillment_method=effective_fulfillment,
        pickup_code=pickup_code,
    )


def set_order_fulfillment(
    order,
    fulfillment_method,
    delivery_address=None,
    delivery_notes=None,
    requested_pickup_time=None,
):
    """
    Choose how this order leaves the restaurant.

    Validates the choice against the restaurant's own configuration,
    so an order can never be PICKUP at a restaurant that has turned
    pickup off. Called at order creation and by staff while the order
    is still NEW.
    """

    from models.business import Business

    order_id = (
        order.id
        if isinstance(order, Order)
        else order
    )

    session = object_session(order) or db.session

    locked = lock_order_for_update(order_id)

    if locked is None:
        raise OrderLifecycleError(
            f"Order {order_id} does not exist."
        )

    status = normalize_status(locked.status)

    # Fulfillment is settled when the restaurant accepts. Changing it
    # afterwards would invalidate what the kitchen was told and what
    # the customer was told.
    if status not in {STATUS_NEW}:
        raise OrderLifecycleError(
            "The fulfillment method can only be changed while the "
            f"order is {STATUS_NEW} (this one is {status}).",
            current_status=status,
            fulfillment_method=fulfillment_method,
        )

    address = (
        delivery_address
        if delivery_address is not None
        else locked.delivery_address
    )

    method = validate_fulfillment(
        fulfillment_method,
        delivery_address=address,
    )

    business = (
        session.query(Business)
        .filter(Business.id == locked.business_id)
        .first()
    )

    if business is not None and not business.fulfillment_enabled(
        method
    ):
        raise OrderLifecycleError(
            f"This restaurant is not currently offering "
            f"{method}.",
            current_status=status,
            fulfillment_method=method,
        )

    locked.fulfillment_method = method

    if delivery_address is not None:
        locked.delivery_address = delivery_address or None

    if delivery_notes is not None:
        locked.delivery_notes = delivery_notes or None

    if requested_pickup_time is not None:
        locked.requested_pickup_time = (
            requested_pickup_time
        )

    session.commit()

    logger.info(
        "[ORDER] order=%s fulfillment=%s address=%r",
        locked.id,
        method,
        locked.delivery_address,
    )

    return locked


def create_order(
    business,
    customer_name,
    customer_phone,
    items,
    fulfillment_method,
    delivery_address=None,
    delivery_notes=None,
    requested_pickup_time=None,
    customer_id=None,
    payment_status=None,
    payment_method=None,
):
    """
    Create an order in the canonical NEW state.

    Prices are recomputed here from the database, never accepted from
    the caller. `items` is a list of dicts with `menu_id`/`name` and
    `quantity`; the authoritative price is `Menu.price` at this
    moment. A caller that computed its own total is describing an
    intention, not a price.

    Inventory is reserved here rather than at acceptance, so a
    confirmed order cannot oversell stock between the two.
    """

    from models.menu import Menu
    from models.order_item import OrderItem
    from services.inventory import reserve_inventory_for_order

    method = validate_fulfillment(
        fulfillment_method,
        delivery_address=delivery_address,
    )

    if not business.fulfillment_enabled(method):
        raise OrderLifecycleError(
            f"This restaurant is not currently offering {method}.",
            fulfillment_method=method,
        )

    resolved = []
    total = 0.0

    for entry in items:
        quantity = entry.get("quantity", 1)

        try:
            quantity = int(quantity)
        except (TypeError, ValueError):
            raise OrderLifecycleError(
                f"Invalid quantity: {quantity!r}."
            )

        if quantity < 1 or quantity > 99:
            raise OrderLifecycleError(
                f"Quantity {quantity} is out of range (1-99)."
            )

        menu = None

        if entry.get("menu_id") is not None:
            menu = (
                db.session.query(Menu)
                .filter(
                    Menu.id == entry["menu_id"],
                    Menu.business_id == business.id,
                )
                .first()
            )

        if menu is None and entry.get("name"):
            menu = (
                db.session.query(Menu)
                .filter(
                    Menu.business_id == business.id,
                    db.func.lower(Menu.name)
                    == str(entry["name"]).strip().lower(),
                )
                .first()
            )

        if menu is None:
            raise OrderLifecycleError(
                "That item is not on this restaurant's menu."
            )

        if not menu.available:
            raise OrderLifecycleError(
                f"{menu.name} is currently unavailable."
            )

        # The database price is the only price. Whatever the caller or
        # the language model believed the price was is discarded here.
        unit_price = float(menu.price or 0.0)
        subtotal = unit_price * quantity

        resolved.append((menu, quantity, unit_price))
        total += subtotal

    if not resolved:
        raise OrderLifecycleError(
            "An order must contain at least one item."
        )

    order = Order(
        customer_name=customer_name,
        customer_phone=customer_phone,
        delivery_address=delivery_address or None,
        delivery_notes=delivery_notes or None,
        total_price=total,
        status=STATUS_NEW,
        fulfillment_method=method,
        requested_pickup_time=requested_pickup_time,
        customer_id=customer_id,
        business_id=business.id,
        # Payment is independent of fulfillment. A default is set here
        # for convenience, never for policy.
        payment_status=(
            payment_status
            or "Unpaid"
        ),
        payment_method=payment_method,
    )

    db.session.add(order)
    db.session.flush()

    for menu, quantity, unit_price in resolved:
        db.session.add(
            OrderItem(
                name=menu.name,
                quantity=quantity,
                price=unit_price,
                subtotal=unit_price * quantity,
                order_id=order.id,
            )
        )

    db.session.flush()

    # Reserve before committing. If stock is not there, the order does
    # not exist rather than existing without stock behind it.
    reserve_inventory_for_order(order)

    db.session.commit()

    logger.info(
        "[ORDER] created order=%s business=%s "
        "fulfillment=%s total=%.2f",
        order.id,
        business.id,
        method,
        total,
    )

    return order
