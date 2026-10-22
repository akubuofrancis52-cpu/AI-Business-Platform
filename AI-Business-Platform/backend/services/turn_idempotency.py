"""
Turn-level effect ledger for inbound WhatsApp turns.

A Meta message id (wamid) may be delivered more than once. The
durable claim on `whatsapp_messages` decides whether a turn may be
dispatched, but it cannot stop a second turn from re-applying
additive business effects that the first turn already committed.

This module provides the missing per-turn effect boundary:

    UNIQUE(message_id, effect_key) on `turn_effects`

A caller reserves an effect with claim_turn_effect() BEFORE applying
it, inside the transaction that the caller is already going to
commit. The reservation and the mutation are therefore committed
together, or neither is.

Concurrency
-----------
The database unique constraint is the final authority. The
pre-INSERT read in claim_turn_effect() is only a fast path, so two
competing workers can both read "not present" and both attempt the
INSERT. Exactly one INSERT can win the unique index; the loser gets
an IntegrityError which is contained with a SAVEPOINT, so the
surrounding transaction and the SQLAlchemy session stay usable and
the loser simply does not apply the effect.

Nothing here relies on WHATSAPP_IN_FLIGHT, Python globals or any
process-local state, so the guarantee holds across worker processes,
restarts and deployments.
"""

import logging

from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError

from database.db import db
from models.conversation import (
    CONVERSATION_UNIQUE_CONSTRAINT,
    Conversation,
)
from models.turn_effect import (
    TURN_EFFECT_UNIQUE_CONSTRAINT,
    TurnEffect,
)


logger = logging.getLogger(__name__)


# ============================================================
# STABLE EFFECT KEYS
# ============================================================
#
# An effect key names the business action that was applied. It must
# be identical for every delivery of the same inbound message, and
# different for genuinely different business actions.
#
# It is never a per-execution UUID: a random value would differ on
# every replay and would therefore never collide.

EFFECT_CREATE_ORDER_PREVIEW_ITEM = (
    "create_order_preview.item"
)

EFFECT_ORDER_ACTION_ADD_ITEM = (
    "order_action.add_item"
)

EFFECT_ORDER_PREVIEW_REMOVE_ITEM = (
    "modify_order_preview.remove_item"
)

EFFECT_CUSTOMER_INTERACTION = (
    "customer_interaction"
)

EFFECT_EXPLICIT_PREFERENCE = (
    "learn_explicit_preference"
)


def build_order_preview_item_effect_key(
    item_name
):
    """
    Effect key for the contribution one inbound message makes to
    one pending-preview line item.

    Stable across replays of the same message (same wamid, same
    item) and different for a different message, so a second real
    customer message can still add quantity.
    """

    normalized = " ".join(
        str(item_name or "")
        .strip()
        .lower()
        .split()
    )

    return (
        f"{EFFECT_CREATE_ORDER_PREVIEW_ITEM}:"
        f"{normalized}"
    )


def build_remove_item_from_preview_effect_key(
    item_name,
    quantity
):
    """
    Effect key for the contribution one inbound message makes when
    it removes units of one line from a pending order preview.

    Removing units from a preview is subtractive, not absolute, so
    replaying the same inbound message would otherwise remove a
    second time. The key is stable across replays of one message
    (same wamid, same item, same requested quantity) and different
    for a genuinely new customer request to remove more.
    """

    normalized = " ".join(
        str(item_name or "")
        .strip()
        .lower()
        .split()
    )

    try:
        normalized_quantity = max(
            1,
            int(quantity or 1),
        )
    except (TypeError, ValueError):
        normalized_quantity = 1

    return (
        f"{EFFECT_ORDER_PREVIEW_REMOVE_ITEM}:"
        f"{normalized}:{normalized_quantity}"
    )


def build_customer_interaction_effect_key(
    interaction_type
):
    """
    Effect key for appending one row to the customer's interaction
    history.

    One inbound turn records at most one interaction of a given
    type, so the type alone is the whole key. A redelivered message
    must not append the same line twice, because that history feeds
    the relationship stage and the recommendation prompts.
    """

    normalized = " ".join(
        str(interaction_type or "")
        .strip()
        .lower()
        .split()
    )

    return (
        f"{EFFECT_CUSTOMER_INTERACTION}:"
        f"{normalized}"
    )


def build_explicit_preference_effect_key(
    preference_type,
    preference_value
):
    """
    Effect key for learning one explicit preference from one inbound
    message.

    Learning an already-known preference increments its strength, so
    a redelivered message would inflate that strength without the
    customer having said anything new. The value is part of the key so
    a genuinely new preference in a later message is still learned.
    """

    normalized_type = " ".join(
        str(preference_type or "")
        .strip()
        .lower()
        .split()
    )

    normalized_value = " ".join(
        str(preference_value or "")
        .strip()
        .lower()
        .split()
    )

    return (
        f"{EFFECT_EXPLICIT_PREFERENCE}:"
        f"{normalized_type}:{normalized_value}"
    )


def build_add_item_effect_key(
    order_id,
    item_name
):
    """
    Effect key for adding one item to one order.

    order_id is included because the effect is applied to a specific
    order row.
    """

    normalized = " ".join(
        str(item_name or "")
        .strip()
        .lower()
        .split()
    )

    return (
        f"{EFFECT_ORDER_ACTION_ADD_ITEM}:"
        f"{order_id}:{normalized}"
    )


# ============================================================
# LEDGER
# ============================================================

def _normalize_identity(
    message_id,
    effect_key
):
    """
    Return (message_id, effect_key) or (None, None) when there is no
    turn identity to protect.

    A caller with no turn identity is not a WhatsApp turn (a plain
    HTTP route, the demo page, a background job, a test). Those
    callers keep their previous behavior.
    """

    if not message_id or not effect_key:
        return None, None

    return (
        str(message_id),
        str(effect_key),
    )


def turn_effect_exists(
    message_id,
    effect_key,
    session=None
):
    """
    Report whether the effect is already recorded.

    Informational only. Never use this as the guard: a read cannot
    be made atomic with the write that follows it.
    """

    active_session = (
        session
        if session is not None
        else db.session
    )

    normalized_message_id, normalized_effect_key = (
        _normalize_identity(
            message_id,
            effect_key,
        )
    )

    if normalized_message_id is None:
        return False

    existing = active_session.query(
        TurnEffect
    ).filter_by(
        message_id=normalized_message_id,
        effect_key=normalized_effect_key,
    ).first()

    return existing is not None


def _is_expected_unique_conflict(
    integrity_error,
    constraint_name,
    table_name,
    column_names
):
    """
    Decide whether an IntegrityError is the expected idempotency
    conflict on one specific constraint, or something unrelated that
    must not be swallowed.

    The INSERT attempt is wrapped in its own SAVEPOINT, so any
    IntegrityError raised there is expected to be a unique
    violation. This narrows that expectation to the actual
    constraint instead of trusting it blindly: an unrelated
    constraint violation is re-raised so it is never mistaken for
    "already applied".
    """

    original = getattr(
        integrity_error,
        "orig",
        None
    )

    if original is None:
        return False

    # PostgreSQL (psycopg 3) exposes the violated constraint.
    diagnostic = getattr(
        original,
        "diag",
        None
    )

    if diagnostic is not None:
        violated_constraint = getattr(
            diagnostic,
            "constraint_name",
            None
        )

        if violated_constraint:
            return (
                violated_constraint
                == constraint_name
            )

    # SQLite reports the offending columns in the message.
    message = str(original)

    if "UNIQUE constraint failed" in message:
        return all(
            f"{table_name}.{column_name}" in message
            for column_name in column_names
        )

    return False


def _is_turn_effect_conflict(
    integrity_error
):
    return _is_expected_unique_conflict(
        integrity_error,
        TURN_EFFECT_UNIQUE_CONSTRAINT,
        TurnEffect.__tablename__,
        ("message_id", "effect_key"),
    )


def claim_turn_effect(
    message_id,
    effect_key,
    session=None
):
    """
    Reserve a turn effect in the CURRENT transaction.

    Returns True when the caller owns the effect and must apply it,
    and False when the effect is already recorded, which means the
    caller must NOT apply it.

    The caller is responsible for committing. Because this function
    only flushes, the reservation commits together with the
    mutation that follows it, so an effect can never be applied
    without its ledger row, nor recorded without its effect.

    Re-raising an unexpected IntegrityError leaves the savepoint
    rolled back and the outer transaction usable.
    """

    active_session = (
        session
        if session is not None
        else db.session
    )

    normalized_message_id, normalized_effect_key = (
        _normalize_identity(
            message_id,
            effect_key,
        )
    )

    if normalized_message_id is None:
        # No turn identity. Preserve the previous behavior for
        # callers that are not driven by an inbound WhatsApp turn.
        return True

    existing = active_session.query(
        TurnEffect
    ).filter_by(
        message_id=normalized_message_id,
        effect_key=normalized_effect_key,
    ).first()

    if existing is not None:
        logger.info(
            "Turn effect already applied; skipping. "
            "message_id=%s effect_key=%s",
            normalized_message_id,
            normalized_effect_key,
        )
        return False

    # A SAVEPOINT can only be RELEASED, rather than committed, when it
    # is genuinely nested inside a real transaction. Some drivers
    # (pysqlite) do not open a transaction for a SELECT, so on a
    # driver like that this SAVEPOINT would be the outermost
    # transaction and releasing it would COMMIT, making the ledger row
    # durable before the mutation it belongs to. A turn that then
    # failed and was retried would find its own ledger row and skip
    # the mutation, losing the customer's request.
    #
    # One no-op UPDATE forces the driver to emit BEGIN. It matches no
    # rows, takes no row lock and changes nothing.
    active_session.execute(
        sa_update(TurnEffect)
        .where(TurnEffect.id < 0)
        .values(created_at=TurnEffect.created_at)
    )

    ledger_row = TurnEffect(
        message_id=normalized_message_id,
        effect_key=normalized_effect_key,
    )

    try:

        # A SAVEPOINT keeps the losing INSERT from poisoning the
        # transaction that carries the business mutation.
        with active_session.begin_nested():

            active_session.add(ledger_row)

            active_session.flush()

    except IntegrityError as integrity_error:

        if not _is_turn_effect_conflict(
            integrity_error
        ):
            logger.exception(
                "Unexpected IntegrityError while recording a "
                "turn effect. message_id=%s effect_key=%s",
                normalized_message_id,
                normalized_effect_key,
            )
            raise

        logger.info(
            "Concurrent execution already applied this turn "
            "effect; skipping. message_id=%s effect_key=%s",
            normalized_message_id,
            normalized_effect_key,
        )

        return False

    logger.info(
        "Turn effect claimed. message_id=%s effect_key=%s",
        normalized_message_id,
        normalized_effect_key,
    )

    return True


# ============================================================
# CONVERSATION IDENTITY
# ============================================================

def add_conversation_once(
    conversation,
    turn_message_id=None,
    session=None
):
    """
    Persist a Conversation row at most once per inbound turn.

    The row itself is the idempotency record: it stores the inbound
    wamid in a UNIQUE column, so the database rejects a second row
    for the same turn. There is deliberately no separate ledger row
    here, so a record can never exist without its effect.

    Returns True when the row was inserted and False when this turn
    already has one. A caller with no turn identity is always
    inserted, which keeps every non-WhatsApp conversation path
    working exactly as before.
    """

    active_session = (
        session
        if session is not None
        else db.session
    )

    normalized_message_id, _ = _normalize_identity(
        turn_message_id,
        "conversation",
    )

    if normalized_message_id is None:
        active_session.add(conversation)
        return True

    conversation.whatsapp_message_id = (
        normalized_message_id
    )

    try:

        with active_session.begin_nested():

            active_session.add(conversation)

            active_session.flush()

    except IntegrityError as integrity_error:

        if not _is_expected_unique_conflict(
            integrity_error,
            CONVERSATION_UNIQUE_CONSTRAINT,
            Conversation.__tablename__,
            ("whatsapp_message_id",),
        ):
            logger.exception(
                "Unexpected IntegrityError while recording a "
                "conversation for WhatsApp message %s",
                normalized_message_id,
            )
            raise

        logger.info(
            "Conversation already recorded for this inbound "
            "WhatsApp message; skipping. message_id=%s",
            normalized_message_id,
        )

        return False

    return True
