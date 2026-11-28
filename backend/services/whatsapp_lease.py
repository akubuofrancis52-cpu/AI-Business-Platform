"""Heartbeat support for durable WhatsApp message ownership leases.

Claiming and reclaiming remain in app.py because they also implement this
application's response-outbox and manual-review state machine. This module
only owns the lease heartbeat and per-worker ownership context.
"""

import logging
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone

from sqlalchemy import update

from database.db import db
from models.whatsapp_message import WhatsAppMessage

logger = logging.getLogger(__name__)

LEASE_DURATION_SECONDS = 900
HEARTBEAT_INTERVAL_SECONDS = 60
_CURRENT_OWNER_TOKEN = ContextVar("whatsapp_owner_token", default=None)
_CURRENT_MESSAGE_ID = ContextVar("whatsapp_message_id", default=None)


def current_owner_token():
    return _CURRENT_OWNER_TOKEN.get()


def current_whatsapp_message_id():
    return _CURRENT_MESSAGE_ID.get()


def heartbeat_lease(message_id, owner_token):
    """Extend a lease only while this token still owns an active row."""
    if not message_id or not owner_token:
        return False
    now = datetime.now(timezone.utc)
    try:
        changed = db.session.execute(
            update(WhatsAppMessage)
            .where(
                WhatsAppMessage.message_id == str(message_id),
                WhatsAppMessage.owner_token == str(owner_token),
                WhatsAppMessage.status.in_(("processing", "delivering")),
            )
            .values(
                lease_expires_at=now + timedelta(seconds=LEASE_DURATION_SECONDS),
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        ).rowcount
        db.session.commit()
        return changed == 1
    except Exception:
        db.session.rollback()
        logger.exception("WhatsApp lease heartbeat failed (message_id=%s).", message_id)
        return False


class _Heartbeat:
    def __init__(self, message_id, owner_token, app_context_factory, interval_seconds):
        self.message_id = str(message_id)
        self.owner_token = str(owner_token)
        self.app_context_factory = app_context_factory
        self.interval_seconds = max(1, float(interval_seconds))
        self._stop = threading.Event()
        self._thread = None
        self.ownership_lost = False

    def start(self):
        self._thread = threading.Thread(
            target=self._run,
            name=f"wa-lease-{self.message_id[:16]}",
            daemon=True,
        )
        self._thread.start()

    def _run(self):
        while not self._stop.wait(self.interval_seconds):
            try:
                with self.app_context_factory():
                    refreshed = heartbeat_lease(self.message_id, self.owner_token)
            except Exception:
                logger.exception("WhatsApp lease heartbeat raised (message_id=%s).", self.message_id)
                refreshed = False
            if not refreshed:
                self.ownership_lost = True
                logger.warning("WhatsApp worker lost its lease (message_id=%s).", self.message_id)
                return

    def close(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(2, self.interval_seconds + 1))


@contextmanager
def hold_message_lease(
    message_id,
    owner_token,
    app_context_factory,
    interval_seconds=HEARTBEAT_INTERVAL_SECONDS,
):
    """Set worker ownership context and refresh the DB lease until exit."""
    if not message_id or not owner_token:
        yield None
        return

    token = _CURRENT_OWNER_TOKEN.set(str(owner_token))
    message_token = _CURRENT_MESSAGE_ID.set(str(message_id))
    heartbeat = _Heartbeat(
        message_id,
        owner_token,
        app_context_factory,
        interval_seconds,
    )
    heartbeat.start()
    try:
        yield heartbeat
    finally:
        heartbeat.close()
        _CURRENT_MESSAGE_ID.reset(message_token)
        _CURRENT_OWNER_TOKEN.reset(token)
