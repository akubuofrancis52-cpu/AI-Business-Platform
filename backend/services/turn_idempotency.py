"""Database-enforced idempotency for side effects of one WhatsApp turn."""

import hashlib
import json
import logging

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from database.db import db
from models.conversation import Conversation
from models.turn_effect import TurnEffect

logger = logging.getLogger(__name__)


def _is_expected_conflict(exc, constraint, table, columns):
    original = getattr(exc, "orig", None)
    diagnostic = getattr(original, "diag", None)
    violated = getattr(diagnostic, "constraint_name", None) if diagnostic else None
    if violated:
        return violated == constraint
    message = str(original or exc)
    return "UNIQUE constraint failed" in message and all(
        f"{table}.{column}" in message for column in columns
    )


def claim_turn_effect(message_id, effect_key, session=None):
    """Reserve an effect in the caller's transaction; caller commits mutation."""
    active = session or db.session
    if not message_id or not effect_key:
        return True

    existing = active.query(TurnEffect.id).filter_by(
        message_id=str(message_id), effect_key=str(effect_key)
    ).first()
    if existing:
        return False

    # Force a real outer transaction on SQLite before creating a SAVEPOINT.
    active.execute(
        update(TurnEffect).where(TurnEffect.id < 0).values(created_at=TurnEffect.created_at)
    )
    try:
        with active.begin_nested():
            active.add(TurnEffect(message_id=str(message_id), effect_key=str(effect_key)))
            active.flush()
    except IntegrityError as exc:
        if _is_expected_conflict(
            exc, "uq_turn_effects_message_id_effect_key",
            "turn_effects", ("message_id", "effect_key"),
        ):
            return False
        raise
    return True


def add_conversation_once(conversation, message_id=None, session=None):
    """Persist a paired conversation at most once per inbound WhatsApp ID."""
    active = session or db.session
    if not message_id:
        active.add(conversation)
        return True

    conversation.whatsapp_message_id = str(message_id)
    try:
        with active.begin_nested():
            active.add(conversation)
            active.flush()
    except IntegrityError as exc:
        if _is_expected_conflict(
            exc, "uq_conversation_whatsapp_message_id",
            "conversation", ("whatsapp_message_id",),
        ):
            logger.info("WhatsApp conversation already saved; skipping duplicate.")
            return False
        raise
    return True


def build_add_item_effect_key(order_id, item_name, modifiers=None, special_instructions=None):
    normalized = " ".join(str(item_name or "").strip().lower().split())
    variant = json.dumps(
        {
            "modifiers": modifiers or [],
            "special_instructions": " ".join(
                str(special_instructions or "").strip().lower().split()
            ),
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    fingerprint = hashlib.sha256(variant.encode("utf-8")).hexdigest()[:24]
    return f"order_action.add_item:{int(order_id)}:{normalized}:{fingerprint}"


def build_order_action_effect_key(order_id, action, target=None, payload=None):
    """Stable identity for a non-additive mutation within one WhatsApp turn."""
    normalized = json.dumps(
        {
            "action": str(action or "").strip().lower(),
            "target": target,
            "payload": payload or {},
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    fingerprint = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]
    return f"order_action:{int(order_id)}:{fingerprint}"
