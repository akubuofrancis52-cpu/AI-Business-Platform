import os
import re
import json
import time
import hashlib
import hmac
import gzip
from uuid import uuid4
from pathlib import Path
from contextlib import contextmanager

import requests
from dotenv import load_dotenv

# Resolve the backend environment file independently of the caller's cwd.
# Existing process/deployment environment variables always take precedence.
load_dotenv(
    dotenv_path=Path(__file__).resolve().parent / ".env",
    override=False,
)

from sqlalchemy import func, case, and_, or_, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import selectinload
from services.ai.agent import detect_customer_language
from services.order_lifecycle import allowed_next_statuses, transition_order

from langdetect import detect, DetectorFactory

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from sqlalchemy.orm import load_only

from flask import (
    Flask,
    g,
    render_template,
    request,
    redirect,
    session,
    flash,
    url_for
)

from flask_wtf.csrf import CSRFError, CSRFProtect

from werkzeug.security import (
    generate_password_hash,
    check_password_hash
)

from database.db import db
from services.ai.execution_context import ORDER_MUTATIONS_ALLOWED

from models.user import User
from models.auth_otp import AuthOTP
from models.login_throttle import LoginThrottle
from models.rate_limit_bucket import RateLimitBucket
from models.business import Business
from models.business_settings import BusinessSettings
from services.customer_service import get_or_create_customer
from services.business_config import (
    ensure_business_settings,
    get_business_currency_symbol,
)
from services.payments.payment_integrity import requires_paydunya_confirmation
from models.menu import Menu
from models.order import Order
from models.payment import Payment
from models.order_item import OrderItem
from models.customer import Customer
from models.ingredient import Ingredient
from models.menu_ingredient import MenuIngredient
from models.customer_preference import CustomerPreference
from services.customer_memory import (learn_customer_preferences_from_order, learn_explicit_customer_preference)
from models.conversation import Conversation
from models.pending_order import PendingOrder
from models.support_ticket import SupportTicket
from models.customer_interaction import CustomerInteraction
from models.inventory_reservation import InventoryReservation
from models.whatsapp_message import WhatsAppMessage
from models.turn_effect import TurnEffect
from models.allergen import Allergen, MenuAllergenAssessment
from services.inventory import reserve_inventory_for_order, consume_inventory_for_order, release_inventory_for_order
from threading import Thread

from services.ai.prompt_builder import build_restaurant_prompt
from services.ai.openai_provider import OpenAIProvider

from services.ai.order_modifier import (
    interpret_order_request
)

from services.ai.order_executor import (
    execute_order_action
)

from services.ai.order_extractor import (
    extract_order
)

from services.ai.agent import (
    run_agent
)

from services.ai.agent import (
    run_agent
)

# ============================================================
# WHATSAPP BACKGROUND PROCESSING
# ============================================================

WHATSAPP_EXECUTOR = ThreadPoolExecutor(
    max_workers=2
)

def send_n8n_webhook_async(
    n8n_webhook_url,
    message_id,
    business_id,
    from_phone,
    message_type,
    text_body,
):

    try:

        app.logger.info(
            "[n8n] Optional webhook delivery started (message_id=%s).",
            message_id,
        )

        response = requests.post(
            n8n_webhook_url,
            json={
                "event": "whatsapp_message",
                "message_id": message_id,
                "business_id": business_id,
                "from_phone": from_phone,
                "message_type": message_type,
                "text": text_body,
            },
            timeout=3
        )

        if response.ok:
            app.logger.info(
                "[n8n] Webhook delivered: %s",
                response.status_code,
            )
        else:
            app.logger.warning(
                "[n8n] Webhook returned HTTP %s.",
                response.status_code,
            )

    except Exception as exc:
        app.logger.warning(
            "[n8n] Optional webhook unavailable (%s).",
            type(exc).__name__,
        )

WHATSAPP_IN_FLIGHT = set()

WHATSAPP_IN_FLIGHT_LOCK = Lock()


# ============================================================
# CUSTOMER LANGUAGE DETECTION
# ============================================================

from langdetect import detect, DetectorFactory

DetectorFactory.seed = 0


LANGUAGE_MAP = {
    "en": "English",
    "fr": "French",
    "es": "Spanish",
    "pt": "Portuguese",
    "de": "German",
    "it": "Italian",
    "nl": "Dutch",
    "ar": "Arabic",
    "hi": "Hindi",
    "ja": "Japanese",
    "ko": "Korean",
    "zh-cn": "Chinese",
    "zh-tw": "Chinese",
    "ru": "Russian",
    "tr": "Turkish",
    "sw": "Swahili",
}




app = Flask(__name__)

# ============================================================
# APPLICATION CONFIG
# ============================================================

from security_config import (
    load_required_secret_key,
    resolve_session_cookie_secure,
    resolve_csrf_enabled,
    resolve_rate_limits_enabled,
)

app.config["SECRET_KEY"] = load_required_secret_key()


APP_ENV = os.environ.get("APP_ENV", "development").strip().lower()
database_url = os.environ.get("DATABASE_URL", "").strip()
from database_safety import validate_development_database_target

validate_development_database_target(
    APP_ENV,
    database_url,
    os.environ.get("DEVELOPMENT_DATABASE_ALLOWED_HOSTS", ""),
)
if not database_url:
    if APP_ENV in {"production", "prod"}:
        raise RuntimeError("DATABASE_URL is required in production; refusing SQLite fallback.")
    database_url = "sqlite:///business.db"

if APP_ENV in {"production", "prod"} and not database_url.startswith(
    ("postgres://", "postgresql://", "postgresql+psycopg://")
):
    raise RuntimeError("Production requires PostgreSQL via psycopg; SQLite and other database dialects are not accepted.")

# Render/PostgreSQL may provide a plain postgres URL.
# Explicitly use Psycopg 3 when PostgreSQL is detected.
if database_url.startswith(
    "postgres://"
):
    database_url = database_url.replace(
        "postgres://",
        "postgresql+psycopg://",
        1,
    )

elif database_url.startswith(
    "postgresql://"
):
    database_url = database_url.replace(
        "postgresql://",
        "postgresql+psycopg://",
        1,
    )

app.config[
    "SQLALCHEMY_DATABASE_URI"
] = database_url

app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

# ============================================================
# POSTGRES CONNECTION POOL
# ============================================================
#
# Keep database connections warm between WhatsApp requests.
# This avoids repeatedly establishing a new PostgreSQL connection
# and detects stale connections before using them.

if database_url.startswith("sqlite:"):
    # SQLite does not support the PostgreSQL QueuePool sizing options.
    # check_same_thread=False permits isolated test sessions in worker threads.
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "connect_args": {"check_same_thread": False},
    }
else:
    def _bounded_env_int(name, default, minimum, maximum):
        raw = os.environ.get(name, str(default))
        try:
            value = int(raw)
        except ValueError as exc:
            raise RuntimeError(f"{name} must be an integer.") from exc
        if value < minimum or value > maximum:
            raise RuntimeError(f"{name} must be between {minimum} and {maximum}.")
        return value

    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "pool_size": _bounded_env_int("DB_POOL_SIZE", 3, 1, 20),
        "max_overflow": _bounded_env_int("DB_MAX_OVERFLOW", 1, 0, 20),
        "pool_timeout": _bounded_env_int("DB_POOL_TIMEOUT", 5, 1, 60),
        "pool_recycle": _bounded_env_int("DB_POOL_RECYCLE", 1800, 60, 86400),
        "pool_pre_ping": True,
        "connect_args": {
            "connect_timeout": _bounded_env_int("DB_CONNECT_TIMEOUT", 10, 1, 60),
            # Detect broken idle TCP paths sooner on networks that drop idle sockets.
            "keepalives": 1,
            "keepalives_idle": _bounded_env_int("DB_KEEPALIVES_IDLE", 30, 5, 300),
            "keepalives_interval": _bounded_env_int("DB_KEEPALIVES_INTERVAL", 10, 1, 60),
            "keepalives_count": _bounded_env_int("DB_KEEPALIVES_COUNT", 3, 1, 10),
        },
    }

app.config["SESSION_COOKIE_HTTPONLY"] = True
# Authenticated browser sessions are persistent only for a bounded period.
# Flask refreshes the signed session expiry on activity; the 12-hour lifetime
# prevents indefinitely valid browser sessions after inactivity.
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=12)
app.config["SESSION_REFRESH_EACH_REQUEST"] = True

app.config["SESSION_COOKIE_SAMESITE"] = os.environ.get(
    "SESSION_COOKIE_SAMESITE",
    "Lax"
)

app.config["SESSION_COOKIE_SECURE"] = resolve_session_cookie_secure()
app.config["WTF_CSRF_ENABLED"] = resolve_csrf_enabled()
app.config["PREFERRED_URL_SCHEME"] = "https" if APP_ENV in {"production", "prod", "staging"} else "http"
trusted_hosts = [
    host.strip()
    for host in os.environ.get("TRUSTED_HOSTS", "").split(",")
    if host.strip()
]
if APP_ENV in {"production", "prod"} and not trusted_hosts:
    raise RuntimeError("TRUSTED_HOSTS must list the public production hostnames.")
if trusted_hosts:
    app.config["TRUSTED_HOSTS"] = trusted_hosts
rate_limits_enabled = resolve_rate_limits_enabled()
app.config["RATE_LIMITS_ENABLED"] = rate_limits_enabled and APP_ENV not in {"test"}
app.config["WTF_CSRF_TIME_LIMIT"] = 3600
app.config["WTF_CSRF_HEADERS"] = ["X-CSRFToken", "X-CSRF-Token"]

csrf = CSRFProtect(app)


@app.before_request
def assign_request_id():
    """Attach a safe correlation ID and start request timing."""
    supplied = (request.headers.get("X-Request-ID") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{8,64}", supplied):
        supplied = uuid4().hex
    g.request_id = supplied
    g.request_started_at = time.perf_counter()


API_V1_RATE_LIMITS = {
    # Authenticated dashboard writes are separately bounded from public auth
    # routes; these limits are endpoint + client-IP scoped and DB/Redis shared.
    "api_v1.business_agent_playground_api": (20, 60),
    "api_v1.reply_to_business_conversation": (20, 60),
    "api_v1.update_business_settings_api": (60, 60),
    "api_v1.create_business_menu_item": (60, 60),
    "api_v1.update_business_menu_item": (60, 60),
    "api_v1.delete_business_menu_item": (30, 60),
    "api_v1.update_business_order_status": (60, 60),
    "api_v1.acknowledge_business_order": (60, 60),
    "api_v1.update_business_customer_takeover": (60, 60),
}


PUBLIC_RATE_LIMITS = {
    # The login handler also has its own stricter email+IP failure bucket.
    "login": (30, 900),
    "register": (5, 3600),
    "forgot_password": (5, 900),
    "reset_password": (10, 900),
    "verify_phone": (5, 900),
    "demo": (30, 600),
    "demo_trial": (60, 600),
    "demo_chat": (10, 60),
    "demo_reset": (5, 600),
}


@app.before_request
def enforce_public_rate_limits():
    if not app.config.get("RATE_LIMITS_ENABLED", True):
        return None
    rule = PUBLIC_RATE_LIMITS.get(request.endpoint) or API_V1_RATE_LIMITS.get(request.endpoint)
    if rule is None:
        return None
    remote_addr = request.remote_addr or ""
    if not remote_addr:
        return {"success": False, "error": "Request could not be safely rate limited."}, 503
    limit, window_seconds = rule
    try:
        from services.rate_limiter import consume_rate_limit
        allowed, retry_after, count = consume_rate_limit(
            secret_key=app.config["SECRET_KEY"],
            endpoint=request.endpoint,
            remote_addr=remote_addr,
            limit=limit,
            window_seconds=window_seconds,
        )
    except Exception as exc:
        db.session.rollback()
        app.logger.error(
            "Persistent request rate limiter unavailable (endpoint=%s, request_id=%s, error_type=%s).",
            request.endpoint,
            getattr(g, "request_id", "unknown"),
            type(exc).__name__,
        )
        return {"success": False, "error": "Request protection is temporarily unavailable."}, 503
    if not allowed:
        app.logger.warning(
            "Request rate limit exceeded (endpoint=%s, request_id=%s).",
            request.endpoint,
            getattr(g, "request_id", "unknown"),
        )
        response = app.make_response((
            {"success": False, "error": "Too many requests. Please try again later."}
            if request.path.startswith("/api/") or request.is_json
            else "Too many requests. Please try again later.",
            429,
        ))
        response.headers["Retry-After"] = str(retry_after)
        return response
    return None


@app.after_request
def expose_request_id(response):
    """Return the correlation ID and emit a privacy-safe request event."""
    request_id = getattr(g, "request_id", None)
    if request_id:
        response.headers["X-Request-ID"] = request_id

    # Static files contain no user or tenant data: keep them cacheable even
    # during authenticated sessions. Otherwise every dashboard navigation
    # forces the browser to download the full Tabler/Pico CSS again.
    if request.endpoint == "static":
        if ".20261201." in request.path:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=604800"
        response.headers.pop("Pragma", None)
        response.headers.pop("Expires", None)
        response.headers.pop("Vary", None)
        response.vary.add("Accept-Encoding")

        # Compress text assets at the edge of Flask's response pipeline.
        # Images, fonts, downloads and authenticated HTML are left untouched.
        accepted_encodings = request.headers.get("Accept-Encoding", "").lower()
        compressible_types = (
            "text/css", "text/javascript", "application/javascript",
            "image/svg+xml", "application/json",
        )
        if (
            "gzip" in accepted_encodings
            and response.mimetype in compressible_types
            and response.content_length is not None
            and response.content_length >= 1024
            and not response.headers.get("Content-Encoding")
        ):
            response.direct_passthrough = False
            original_body = response.get_data()
            compressed_body = gzip.compress(original_body, compresslevel=6, mtime=0)
            if len(compressed_body) < len(original_body):
                response.set_data(compressed_body)
                response.headers["Content-Encoding"] = "gzip"
                response.vary.add("Accept-Encoding")
                # ETag must distinguish the compressed representation.
                response.headers.pop("ETag", None)
                response.add_etag()
    else:
        # Authentication and tenant data must never be restored from browser
        # or intermediary caches after logout or when switching accounts.
        sensitive_endpoints = {
            "login", "logout", "register", "forgot_password", "reset_password",
            "verify_phone", "dashboard", "business_dashboard", "business_orders",
            "business_customers", "business_settings", "business_menu",
        }
        if session.get("user_id") or request.endpoint in sensitive_endpoints or request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
            response.headers["Vary"] = "Cookie"

    started_at = getattr(g, "request_started_at", None)
    duration_ms = (
        round((time.perf_counter() - started_at) * 1000, 2)
        if started_at is not None else None
    )
    event = {
        "event": "http_request_completed",
        "request_id": request_id,
        "method": request.method,
        "endpoint": request.endpoint,
        # Use the route template, never a concrete path that may contain
        # signed demo tokens or other bearer-like path parameters.
        "path": request.url_rule.rule if request.url_rule else "unmatched",
        "status_code": response.status_code,
        "duration_ms": duration_ms,
        # Static asset responses are public and must not vary on session
        # cookies; avoid touching the session object for those requests.
        "authenticated": (
            False if request.endpoint == "static" else bool(session.get("user_id"))
        ),
    }
    business_id = (request.view_args or {}).get("business_id")
    if business_id is not None:
        event["business_id"] = business_id
    app.logger.info(json.dumps(event, sort_keys=True, separators=(",", ":")))
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if APP_ENV in {"production", "prod", "staging"}:
        if request.is_secure:
            response.headers.setdefault(
                "Strict-Transport-Security",
                "max-age=31536000",
            )
    return response



db.init_app(app)

# Register the additive, versioned JSON API. Legacy HTML and /api routes
# remain intact while the Lovable frontend is migrated incrementally.
from api.v1.routes import api_v1
app.register_blueprint(api_v1)


# ============================================================
# WHATSAPP CONFIG
# ============================================================

WHATSAPP_VERIFY_TOKEN = os.environ.get(
    "WHATSAPP_VERIFY_TOKEN",
    ""
)

WHATSAPP_APP_SECRET = os.environ.get(
    "WHATSAPP_APP_SECRET",
    ""
)

WHATSAPP_TOKEN = os.environ.get(
    "WHATSAPP_TOKEN",
    ""
)

WHATSAPP_PHONE_NUMBER_ID = os.environ.get(
    "WHATSAPP_PHONE_NUMBER_ID",
    ""
)


# ============================================================
# SUPPORT / EMAIL CONFIG
# ============================================================

SUPPORT_EMAIL = os.environ.get(
    "SUPPORT_EMAIL",
    ""
)

SMTP_HOST = os.environ.get(
    "SMTP_HOST",
    ""
)

try:

    SMTP_PORT = int(
        os.environ.get(
            "SMTP_PORT",
            "587"
        )
    )

except (
    TypeError,
    ValueError
):

    SMTP_PORT = 587


SMTP_USERNAME = os.environ.get(
    "SMTP_USERNAME",
    ""
)

SMTP_PASSWORD = os.environ.get(
    "SMTP_PASSWORD",
    ""
)

SMTP_USE_TLS = (
    os.environ.get(
        "SMTP_USE_TLS",
        "true"
    ).lower() == "true"
)

ADMIN_EMAIL = os.environ.get(
    "ADMIN_EMAIL",
    SUPPORT_EMAIL
)


# ============================================================
# PAYMENT CONSTANTS
# ============================================================

PAYMENT_UNPAID = "Unpaid"
PAYMENT_PAID = "Paid"


# ============================================================
# WHATSAPP MESSAGE
# ============================================================

def send_whatsapp_message(
    business_id,
    to_phone,
    message_text,
    inbound_message_id=None,
):
    """Send a text reply using the restaurant's own WhatsApp number."""

    if not WHATSAPP_TOKEN:
        app.logger.warning(
            "WhatsApp access token is not configured."
        )
        return False

    try:
        business = Business.query.filter_by(
            id=business_id
        ).first()

        if business is None:
            app.logger.error(
                "[WHATSAPP SEND] Business %s does not exist.",
                business_id,
            )
            return False

        phone_number_id = getattr(
            business,
            "whatsapp_phone_number_id",
            None,
        )

        if not phone_number_id:
            app.logger.error(
                "[WHATSAPP SEND] Business %s has no "
                "WhatsApp phone number ID configured.",
                business_id,
            )
            return False

        import requests

        url = (
            f"https://graph.facebook.com/v23.0/"
            f"{phone_number_id}/messages"
        )

        _wa_start = time.perf_counter()

        response = requests.post(

            url,

            headers={
                "Authorization": (
                    f"Bearer {WHATSAPP_TOKEN}"
                ),
                "Content-Type": (
                    "application/json"
                )
            },

            json={
                "messaging_product": "whatsapp",
                "to": to_phone,
                "type": "text",
                "text": {
                    "body": message_text
                },
                **(
                    {"biz_opaque_callback_data": str(inbound_message_id)[:512]}
                    if inbound_message_id
                    else {}
                ),
            },

            timeout=10
        )

        app.logger.warning(
            "[PERF WA] Graph API request: %.3fs status=%s",
            time.perf_counter() - _wa_start,
            response.status_code,
        )

        if response.ok:
            try:
                response_payload = response.json()
            except (TypeError, ValueError):
                response_payload = {}
            messages = response_payload.get("messages") if isinstance(response_payload, dict) else None
            provider_message_id = (
                messages[0].get("id")
                if isinstance(messages, list) and messages and isinstance(messages[0], dict)
                else None
            )
            return {
                "success": True,
                "provider_message_id": provider_message_id,
            }

        app.logger.error(
            "WhatsApp API returned HTTP %s.",
            response.status_code,
        )

        return False

    except Exception:

        app.logger.exception(
            "WhatsApp message delivery failed."
        )

        return False

# ============================================================
# WHATSAPP AUDIO TRANSCRIPTION
# ============================================================

WHATSAPP_AUDIO_MAX_BYTES = 16 * 1024 * 1024
WHATSAPP_IMAGE_MAX_BYTES = 5 * 1024 * 1024


def _download_whatsapp_media(media_id, allowed_mime_prefix, max_bytes):
    """Fetch a Meta media object with URL, MIME and size validation."""
    from urllib.parse import urlparse

    if not WHATSAPP_TOKEN or not media_id:
        raise RuntimeError("WhatsApp credentials or media ID are missing.")

    metadata_response = requests.get(
        f"https://graph.facebook.com/v23.0/{media_id}",
        headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"},
        timeout=10,
    )
    if not metadata_response.ok:
        raise RuntimeError(
            f"WhatsApp media metadata request failed ({metadata_response.status_code})."
        )

    metadata = metadata_response.json()
    download_url = metadata.get("url")
    mime_type = (metadata.get("mime_type") or "").split(";")[0].strip().lower()
    if not download_url or not mime_type.startswith(allowed_mime_prefix):
        raise RuntimeError("WhatsApp media URL or MIME type is invalid.")

    parsed_url = urlparse(download_url)
    host = (parsed_url.hostname or "").lower()
    trusted_host = (
        host == "fbsbx.com"
        or host.endswith(".fbsbx.com")
        or host == "fbcdn.net"
        or host.endswith(".fbcdn.net")
    )
    if parsed_url.scheme != "https" or not trusted_host:
        raise RuntimeError("WhatsApp returned an untrusted media download URL.")

    response = requests.get(
        download_url,
        headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"},
        timeout=30,
        stream=True,
        allow_redirects=False,
    )
    if not response.ok:
        response.close()
        raise RuntimeError(
            f"WhatsApp media download failed ({response.status_code})."
        )

    content_length = response.headers.get("Content-Length")
    if content_length:
        try:
            if int(content_length) > max_bytes:
                response.close()
                raise RuntimeError("WhatsApp media exceeds the allowed size.")
        except ValueError:
            response.close()
            raise RuntimeError("WhatsApp media has an invalid content length.")

    content = bytearray()
    try:
        for chunk in response.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            content.extend(chunk)
            if len(content) > max_bytes:
                raise RuntimeError("WhatsApp media exceeds the allowed size.")
    finally:
        response.close()

    if not content:
        raise RuntimeError("WhatsApp returned an empty media file.")

    return bytes(content), mime_type


def download_whatsapp_audio(media_id):
    """Download a validated WhatsApp audio file to a private temp file."""
    import tempfile

    audio_bytes, mime_type = _download_whatsapp_media(
        media_id,
        "audio/",
        WHATSAPP_AUDIO_MAX_BYTES,
    )
    suffix = ".ogg" if mime_type in {"audio/ogg", "audio/opus"} else ".audio"
    temp_file = tempfile.NamedTemporaryFile(
        mode="wb",
        delete=False,
        suffix=suffix,
    )
    try:
        temp_file.write(audio_bytes)
        return temp_file.name
    finally:
        temp_file.close()


def download_whatsapp_image(media_id):
    """Download a validated WhatsApp image and return bytes plus MIME type."""
    image_bytes, mime_type = _download_whatsapp_media(
        media_id,
        "image/",
        WHATSAPP_IMAGE_MAX_BYTES,
    )
    if mime_type not in {"image/jpeg", "image/png", "image/webp"}:
        raise RuntimeError("WhatsApp image format is not supported.")
    return image_bytes, mime_type


def process_whatsapp_audio(
    media_id
):
    """
    Download and transcribe a WhatsApp voice message.

    Returns the transcribed text.
    """

    import os

    audio_path = None

    try:

        audio_path = download_whatsapp_audio(
            media_id
        )

        transcript = transcribe_audio(
            audio_path
        )

        return transcript.strip()


    finally:

        if audio_path:

            try:
                os.remove(audio_path)

            except OSError:
                pass

def transcribe_audio(
    audio_path
):
    """
    Transcribe WhatsApp audio using Groq Whisper.
    """

    import os

    from groq import Groq

    if not audio_path:
        raise RuntimeError(
            "Audio file path is missing."
        )

    api_key = os.getenv(
        "GROQ_API_KEY"
    )

    if not api_key:
        raise RuntimeError(
            "GROQ_API_KEY is not configured."
        )

    try:

        client = Groq(
            api_key=api_key
        )

        app.logger.info(
            "[VOICE] Starting Groq transcription: %s",
            audio_path
        )

        with open(
            audio_path,
            "rb"
        ) as audio_file:

            transcription = (
                client.audio.transcriptions.create(
                    file=audio_file,
                    model="whisper-large-v3-turbo",
                    response_format="json",
                )
            )

        text = (
            getattr(
                transcription,
                "text",
                ""
            )
            or ""
        ).strip()

        if not text:

            raise RuntimeError(
                "Groq returned an empty transcription."
            )

        return text

    except Exception as exc:

        app.logger.exception(
            "[VOICE] Groq transcription failed: %s",
            exc
        )

        raise

# ============================================================
# SUPPORT EMAIL
# ============================================================

def send_support_email(
    recipient,
    subject,
    body,
    reply_to=None
):

    """
    Sends support email when SMTP credentials are configured.
    Email failure never removes an already-saved ticket.
    """

    if (
        not SMTP_HOST
        or not SMTP_USERNAME
        or not SMTP_PASSWORD
    ):

        app.logger.warning(
            "Support email skipped: SMTP is not configured."
        )

        return False

    try:

        import smtplib

        from email.message import EmailMessage

        msg = EmailMessage()

        msg["Subject"] = subject
        msg["From"] = SMTP_USERNAME
        msg["To"] = recipient

        if reply_to:

            msg["Reply-To"] = reply_to

        msg.set_content(body)

        with smtplib.SMTP(
            SMTP_HOST,
            SMTP_PORT,
            timeout=15
        ) as smtp:

            if SMTP_USE_TLS:

                smtp.starttls()

            smtp.login(
                SMTP_USERNAME,
                SMTP_PASSWORD
            )

            smtp.send_message(msg)

        return True

    except Exception:

        app.logger.exception(
            "Support email delivery failed."
        )

        return False


# ============================================================
# PAYMENT HELPERS
# ============================================================

def is_order_paid(order):

    """
    Returns True only when the order has actually been paid.
    """

    return (
        getattr(
            order,
            "payment_status",
            PAYMENT_UNPAID
        ) == PAYMENT_PAID
    )


def is_order_revenue_eligible(order):

    """
    An order contributes to revenue only when:

    1. Payment status is Paid
    2. Order has not been cancelled
    """

    return (
        is_order_paid(order)
        and order.status != "Cancelled"
    )


def paid_orders_for_business(orders):

    """
    Filter a collection of orders down to orders that
    should contribute to revenue.
    """

    return [
        order
        for order in orders
        if is_order_revenue_eligible(order)
    ]


def mark_order_as_paid(
    order,
    payment_method=None,
    transaction_id=None
):

    """
    Mark an order as paid.

    This is the central payment state transition.
    """

    order.payment_status = PAYMENT_PAID

    order.paid_at = datetime.now(timezone.utc)

    if payment_method:

        order.payment_method = (
            payment_method.strip()
        )

    if transaction_id:

        order.payment_transaction_id = (
            transaction_id.strip()
        )

    return order


def mark_order_as_unpaid(order):

    """
    Revert an order to unpaid.

    Normally this should only be used for payment corrections.
    """

    order.payment_status = PAYMENT_UNPAID
    order.paid_at = None
    order.payment_method = None
    order.payment_transaction_id = None

    return order


# ============================================================
# CENTRAL AI AGENT HELPER
# ============================================================

def _log_agent_observability_event(event_name, business_id, **fields):
    """Emit structured, privacy-safe agent lifecycle telemetry."""
    payload = {
        "event": event_name,
        "business_id": int(business_id),
        "request_id": getattr(g, "request_id", None),
    }
    allowed_fields = {
        "stage", "outcome", "duration_ms", "error_type", "provider", "tool_name"
    }
    payload.update({key: value for key, value in fields.items() if key in allowed_fields})
    app.logger.info(json.dumps(payload, sort_keys=True, separators=(",", ":")))


def run_customer_agent(
    business,
    phone,
    message,
    customer_name=None,
    image_context=None,
):

    """
    Find/create customer, load recent memory, run central
    AI agent and save conversation.
    """

    _rca_start = time.perf_counter()

    customer, _customer_created = get_or_create_customer(
        business_id=business.id,
        phone=phone,
        name=customer_name or "New Customer",
        language="English",
    )

    app.logger.warning(
        "[PERF RCA] customer lookup/create: %.3fs",
        time.perf_counter() - _rca_start,
    )


    # ========================================================
    # DETECT CURRENT CUSTOMER LANGUAGE
    # ========================================================

    _rca_stage = time.perf_counter()

    detected_language = detect_customer_language(
        message,
        fallback=customer.language or "English"
    )

    app.logger.warning(
        "[PERF RCA] language detection: %.3fs",
        time.perf_counter() - _rca_stage,
    )

    if detected_language != customer.language:

        customer.language = detected_language
        
    # ========================================================
    # FAST GREETING / CONVERSATION HISTORY BYPASS
    # ========================================================
    #
    # Deterministic greetings and simple conversational replies
    # are handled locally by run_agent(). They do not need the
    # customer's previous conversation history.
    #
    # This saves an unnecessary database query for messages such
    # as "Hello", "Bonjour", "Je vais bien", and "I am fine".

    normalized_message = " ".join(
        str(message or "").strip().lower().split()
    )

    fast_greetings = {
        "hi",
        "hello",
        "hey",
        "good morning",
        "good afternoon",
        "good evening",
        "bonjour",
        "bonsoir",
        "salut",
        "hola",
        "olá",
        "ciao",
        "hallo",
    }

    fast_conversational = {
        # English
        "im fine",
        "i am fine",
        "im fine thank you",
        "i am fine thank you",
        "i'm fine thank you",
        "im fine thanks",
        "i am fine thanks",
        "i'm fine thanks",
        "im good",
        "i am good",
        "im doing fine",
        "i am doing fine",
        "im doing fine thank you",
        "i am doing fine thank you",
        "i'm doing fine thank you",
        "im doing well",
        "i am doing well",
        "im okay",
        "i am okay",
        "im alright",
        "i am alright",

        # French
        "je vais bien",
        "je vais bien merci",
        "je vais bien merci beaucoup",
        "je vais tres bien",
        "je vais très bien",
        "je vais tres bien merci",
        "je vais très bien merci",
        "ca va",
        "ça va",
        "ca va bien",
        "ça va bien",
        "ca va tres bien",
        "ça va très bien",
        "ca va tres bien merci",
        "ça va très bien merci",
        "je me porte bien",
        "je me porte tres bien",
        "je me porte très bien",
        "je me porte tres bien merci",
        "je me porte très bien merci",

        # Spanish
        "estoy bien",
        "estoy bien gracias",

        # Portuguese
        "estou bem",
        "estou bem obrigado",
        "estou bem obrigada",

        # Italian
        "sto bene",

        # German
        "mir geht es gut",
    }

    fast_greeting_variants = {
        "bonjour comment puis-je vous aider",
        "bonjour, comment puis-je vous aider",
        "bonsoir comment puis-je vous aider",
        "bonsoir, comment puis-je vous aider",
        "salut comment puis-je vous aider",
        "salut, comment puis-je vous aider",

        "hello how can i help you",
        "hello, how can i help you",
        "hi how can i help you",
        "hi, how can i help you",

        "hola como puedo ayudarte",
        "hola, como puedo ayudarte",

        "ola como posso ajudar",
        "olá, como posso ajudar",
    }

    fast_history_bypass = (
        normalized_message in fast_greetings
        or normalized_message in fast_conversational
        or normalized_message in fast_greeting_variants
    )

    if fast_history_bypass:
        history = []

        if normalized_message in fast_greetings:
            reason = "fast greeting"
        elif normalized_message in fast_greeting_variants:
            reason = "fast greeting variant"
        else:
            reason = "deterministic conversation"

        app.logger.warning(
            "[PERF RCA] conversation history: SKIPPED (%s)",
            reason,
        )

    else:
        _rca_stage = time.perf_counter()

        previous_conversations = (
            Conversation.query
            .options(
                load_only(
                    Conversation.message,
                    Conversation.response,
                )
            )
            .filter_by(
                customer_id=customer.id
            )
            .order_by(
                Conversation.id.desc()
            )
            .limit(10)
            .all()
        )

        app.logger.warning(
            "[PERF RCA] conversation history: %.3fs",
            time.perf_counter() - _rca_stage,
        )

        history = [
            {
                "message": chat.message,
                "response": chat.response
            }
            for chat in reversed(
                previous_conversations
            )
        ]

    _rca_stage = time.perf_counter()
    _log_agent_observability_event(
        "agent_execution_started",
        business.id,
        stage="run_agent",
    )
    try:
        result = run_agent(
            business.id,
            customer.phone,
            message,
            detected_language,
            history,
            image_context,
            customer=customer,
        )
    except Exception as exc:
        _log_agent_observability_event(
            "agent_execution_failed",
            business.id,
            stage="run_agent",
            outcome="error",
            duration_ms=round((time.perf_counter() - _rca_stage) * 1000, 2),
            error_type=type(exc).__name__,
        )
        raise

    _agent_duration_ms = round((time.perf_counter() - _rca_stage) * 1000, 2)
    _log_agent_observability_event(
        "agent_execution_completed",
        business.id,
        stage="run_agent",
        outcome="success",
        duration_ms=_agent_duration_ms,
    )
    app.logger.warning(
        "[PERF RCA] run_agent: %.3fs",
        _agent_duration_ms / 1000,
    )

    if not isinstance(
        result,
        dict
    ):

        result = {
            "type": "response",
            "message": str(result)
        }

    response_message = (

        result.get("message")

        or result.get("response")

        or "I couldn't process that request right now."
    )

    conversation = Conversation(
        customer_id=customer.id,
        message=message,
        response=response_message
    )

    from services.turn_idempotency import add_conversation_once
    from services.whatsapp_lease import current_whatsapp_message_id
    add_conversation_once(conversation, current_whatsapp_message_id())

    _rca_stage = time.perf_counter()

    db.session.commit()

    app.logger.warning(
        "[PERF RCA] conversation commit: %.3fs",
        time.perf_counter() - _rca_stage,
    )

    app.logger.warning(
        "[PERF RCA] TOTAL run_customer_agent: %.3fs",
        time.perf_counter() - _rca_start,
    )

    return (
        result,
        response_message,
        customer
    )


# ============================================================
# FIND WHATSAPP BUSINESS
# ============================================================

def find_whatsapp_business(value):
    """
    Resolve a restaurant strictly by Meta phone_number_id.

    Unknown or missing IDs must never be assigned to another
    restaurant in a multi-tenant environment.
    """

    metadata = (
        value.get("metadata", {})
        if isinstance(value, dict)
        else {}
    )

    phone_number_id = metadata.get("phone_number_id")

    if not phone_number_id:
        app.logger.warning(
            "[WHATSAPP ROUTING] Missing phone_number_id; "
            "message ignored."
        )
        return None

    column = getattr(Business, "whatsapp_phone_number_id", None)

    if column is None:
        app.logger.error(
            "[WHATSAPP ROUTING] Business model has no "
            "whatsapp_phone_number_id column."
        )
        return None

    business = Business.query.filter(
        column == str(phone_number_id)
    ).first()

    if business is None:
        app.logger.warning(
            "[WHATSAPP ROUTING] No restaurant registered for "
            "phone_number_id=%s; message ignored.",
            phone_number_id,
        )
        return None

    return business


# ============================================================
# HOME
# ============================================================

@app.route("/health", methods=["GET"])
@app.route("/health/live", methods=["GET"])
def health_live():
    return {"status": "ok"}, 200


@app.route("/health/ready", methods=["GET"])
def health_ready():
    try:
        db.session.execute(text("SELECT 1"))
        return {"status": "ready"}, 200
    except Exception as exc:
        db.session.rollback()
        app.logger.warning(
            "Readiness probe failed (request_id=%s, error_type=%s).",
            getattr(g, "request_id", "unknown"),
            type(exc).__name__,
        )
        return {"status": "not_ready"}, 503


@app.route("/")
def home():
    """Send visitors straight to authentication; signed-in users go to work."""
    if session.get("user_id"):
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))

# ============================================================
# RESTAURANT AI DEMO
# ============================================================

from itsdangerous import (
    URLSafeTimedSerializer,
    BadSignature,
    SignatureExpired,
)


DEMO_TRIAL_SECONDS = (
    4 * 24 * 60 * 60
)


def get_demo_business():
    """Resolve only the explicitly configured, separately flagged demo tenant."""
    raw_business_id = str(os.environ.get("DEMO_BUSINESS_ID", "")).strip()
    if not raw_business_id or not raw_business_id.isdecimal():
        return None

    return Business.query.filter_by(
        id=int(raw_business_id),
        is_demo=True,
    ).first()


def get_demo_serializer():

    return URLSafeTimedSerializer(
        app.secret_key,
        salt="botify-demo-trial",
    )


def create_demo_trial_token(
    business_id
):

    serializer = get_demo_serializer()

    return serializer.dumps(
        {
            "business_id": business_id
        }
    )


def validate_demo_trial_token(
    token
):

    serializer = get_demo_serializer()

    try:

        data = serializer.loads(
            token,
            max_age=DEMO_TRIAL_SECONDS,
        )

    except SignatureExpired:

        return None

    except BadSignature:

        return None

    if not isinstance(
        data,
        dict
    ):
        return None

    return data


def demo_trial_expired():

    expires_at = session.get(
        "demo_trial_expires_at"
    )

    if not expires_at:

        return False

    import time

    return (
        time.time()
        >= float(expires_at)
    )


@app.route("/demo")
def demo():

    business = get_demo_business()

    if not business:

        return (
            "Demo restaurant not found.",
            404
        )

    token = create_demo_trial_token(
        business.id
    )

    return redirect(
        url_for(
            "demo_trial",
            token=token
        )
    )


@app.route(
    "/demo/trial/<token>"
)
def demo_trial(
    token
):

    trial_data = (
        validate_demo_trial_token(
            token
        )
    )

    if not trial_data:

        return render_template(
            "demo_expired.html"
        ), 410

    business = db.session.get(
        Business,
        int(
            trial_data[
                "business_id"
            ]
        )
    )

    if not business:

        return (
            "Demo restaurant not found.",
            404
        )

    import time

    issued_at = time.time()

    session["demo_business_id"] = (
        business.id
    )

    session["demo_trial_expires_at"] = (
        issued_at
        + DEMO_TRIAL_SECONDS
    )

    return render_template(
        "demo.html",
        business=business
    )


@app.route(
    "/demo/chat",
    methods=["POST"]
)
def demo_chat():

    if demo_trial_expired():

        session.pop(
            "demo_phone",
            None
        )

        return {
            "success": False,
            "expired": True,
            "message": (
                "This demo trial has expired."
            ),
        }, 410

    data = request.get_json(
        silent=True
    ) or {}

    message = str(
        data.get(
            "message",
            ""
        )
    ).strip()

    if not message:

        return {
            "success": False,
            "message": (
                "Please enter a message."
            ),
        }, 400

    business_id = session.get(
        "demo_business_id"
    )

    if not business_id:

        return {
            "success": False,
            "message": (
                "Demo session expired. "
                "Please reopen the demo link."
            ),
        }, 410

    business = db.session.get(
        Business,
        int(
            business_id
        )
    )

    if not business:

        return {
            "success": False,
            "message": (
                "Demo restaurant not found."
            ),
        }, 404

    demo_phone = session.get(
        "demo_phone"
    )

    if not demo_phone:

        import uuid

        demo_phone = (
            "DEMO-"
            + uuid.uuid4().hex[:12]
        )

        session["demo_phone"] = (
            demo_phone
        )

    try:

        (
            agent_result,
            reply_text,
            customer,
        ) = run_customer_agent(
            business,
            demo_phone,
            message,
            "Demo Customer",
        )

        return {
            "success": True,
            "message": reply_text,
        }

    except Exception:

        db.session.rollback()

        app.logger.exception(
            "Demo AI request failed."
        )

        return {
            "success": False,
            "message": (
                "The demo assistant could not "
                "process that message."
            ),
        }, 500


@app.route(
    "/demo/reset",
    methods=["POST"]
)
def demo_reset():

    demo_phone = session.get(
        "demo_phone"
    )

    business_id = session.get(
        "demo_business_id"
    )

    if (
        demo_phone
        and business_id
    ):

        try:

            customer = (
                Customer.query
                .filter_by(
                    phone=demo_phone,
                    business_id=business_id,
                )
                .first()
            )

            if customer:

                PendingOrder.query.filter_by(
                    customer_id=customer.id,
                    business_id=business_id,
                ).delete(
                    synchronize_session=False
                )

                Conversation.query.filter_by(
                    customer_id=customer.id
                ).delete(
                    synchronize_session=False
                )

                demo_orders = (
                    Order.query
                    .filter_by(
                        customer_id=customer.id,
                        business_id=business_id,
                    )
                    .all()
                )

                for order in demo_orders:

                    # Demo reset intentionally bypasses inventory
                    # management because these are historical/demo
                    # orders being reset as a group.
                    transition_order(
                        order,
                        "Cancelled",
                        reason="Demo session reset",
                        manage_inventory=False,
                    )

                    order.payment_status = (
                        "Unpaid"
                    )

                    order.payment_token = None

                    order.payment_transaction_id = (
                        None
                    )

                    order.paid_at = None

                db.session.commit()

        except Exception:

            db.session.rollback()

            app.logger.exception(
                "Demo state reset failed."
            )

            return {
                "success": False,
                "message": (
                    "Could not reset the demo."
                ),
            }, 500

    session.pop(
        "demo_phone",
        None
    )

    return {
        "success": True,
        "message": (
            "Demo reset successfully."
        ),
    }

# ============================================================
# LOGIN RATE LIMITING
# ============================================================

LOGIN_FAILURE_LIMIT = 5
LOGIN_FAILURE_WINDOW = timedelta(minutes=15)
LOGIN_FAILURE_BLOCK = timedelta(minutes=15)
# Perform the same expensive password-hash verification for unknown accounts
# so response timing does not trivially reveal whether an email is registered.
_DUMMY_LOGIN_PASSWORD_HASH = generate_password_hash(
    "botify-invalid-account-password-never-use-for-authentication"
)


def _login_throttle_bucket(email, remote_addr):
    """Hash the normalized email/IP pair; never persist either raw value."""
    email = (email or "").strip().lower()
    remote_addr = (remote_addr or "").strip()
    if not email or not remote_addr:
        return None
    material = f"login:{email}:{remote_addr}".encode("utf-8")
    secret = str(app.config["SECRET_KEY"]).encode("utf-8")
    return hmac.new(secret, material, hashlib.sha256).hexdigest()


def _login_throttle_remaining(bucket_key):
    if not bucket_key:
        return 0
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    bucket = db.session.get(LoginThrottle, bucket_key)
    if not bucket or not bucket.blocked_until or bucket.blocked_until <= now:
        return 0
    return max(1, int((bucket.blocked_until - now).total_seconds() + 0.999))


def _record_login_failure(bucket_key):
    if not bucket_key:
        return
    from sqlalchemy.dialects.postgresql import insert as postgres_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    cutoff = now - LOGIN_FAILURE_WINDOW
    block_until = now + LOGIN_FAILURE_BLOCK
    dialect = db.engine.dialect.name
    insert_factory = (
        postgres_insert if dialect == "postgresql"
        else sqlite_insert if dialect == "sqlite"
        else None
    )
    if insert_factory is None:
        raise RuntimeError(
            f"Persistent login throttling is unsupported for database dialect {dialect}."
        )

    reset_window = LoginThrottle.window_started_at <= cutoff
    next_attempts = case(
        (reset_window, 1),
        else_=LoginThrottle.attempts + 1,
    )
    next_blocked_until = case(
        (reset_window, None),
        (LoginThrottle.attempts + 1 >= LOGIN_FAILURE_LIMIT, block_until),
        else_=LoginThrottle.blocked_until,
    )
    statement = insert_factory(LoginThrottle).values(
        bucket_key=bucket_key,
        attempts=1,
        window_started_at=now,
        blocked_until=None,
        updated_at=now,
    ).on_conflict_do_update(
        index_elements=[LoginThrottle.bucket_key],
        set_={
            "attempts": next_attempts,
            "window_started_at": case(
                (reset_window, now),
                else_=LoginThrottle.window_started_at,
            ),
            "blocked_until": next_blocked_until,
            "updated_at": now,
        },
    )
    # Return the blocked-until value directly from the atomic upsert instead
    # of performing an extra SELECT round trip on every failed login.
    db.session.execute(statement.returning(LoginThrottle.blocked_until)).scalar_one()
    # Keep bounded storage; prune expired buckets in the same transaction.
    db.session.query(LoginThrottle).filter(
        LoginThrottle.updated_at < now - timedelta(days=1)
    ).delete(synchronize_session=False)
    db.session.commit()


def _clear_login_failure_bucket(bucket_key):
    if not bucket_key:
        return
    db.session.query(LoginThrottle).filter_by(
        bucket_key=bucket_key
    ).delete(synchronize_session=False)
    db.session.commit()


# ============================================================
# ACCOUNT RECOVERY AND PHONE VERIFICATION
# ============================================================

OTP_TTL_MINUTES = 10
OTP_MAX_ATTEMPTS = 5
OTP_RESEND_COOLDOWN_SECONDS = 60


def _otp_digest(code):
    return hmac.new(
        app.config["SECRET_KEY"].encode("utf-8"),
        code.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()


def _mask_email(value):
    local, _, domain = value.partition("@")
    return (local[:1] + "***@" + domain) if domain else "your email address"


def _mask_phone(value):
    return ("*" * max(0, len(value) - 4)) + value[-4:]


def _send_auth_sms(destination, body):
    """Deliver through Twilio Messaging. Missing credentials fail closed."""
    account_sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
    api_key_sid = os.environ.get("TWILIO_API_KEY_SID", "").strip()
    api_key_secret = os.environ.get("TWILIO_API_KEY_SECRET", "").strip()
    auth_token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    messaging_service_sid = os.environ.get("TWILIO_MESSAGING_SERVICE_SID", "").strip()
    from_number = os.environ.get("TWILIO_FROM_NUMBER", "").strip()

    # Prefer a dedicated API key for this application. The account Auth Token
    # remains a backwards-compatible fallback for existing local setups.
    api_credentials_ready = bool(api_key_sid and api_key_secret)
    legacy_credentials_ready = bool(auth_token)
    if not account_sid or not (api_credentials_ready or legacy_credentials_ready) or not (messaging_service_sid or from_number):
        app.logger.error("Authentication SMS is unavailable: Twilio credentials or sender configuration are missing.")
        return False
    api_auth = (api_key_sid, api_key_secret) if api_credentials_ready else (account_sid, auth_token)
    payload = {"To": destination, "Body": body}
    if messaging_service_sid:
        payload["MessagingServiceSid"] = messaging_service_sid
    else:
        payload["From"] = from_number
    try:
        response = requests.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json",
            data=payload,
            auth=api_auth,
            timeout=12,
        )
        if response.status_code != 201:
            app.logger.error("Authentication SMS provider rejected delivery (HTTP %s).", response.status_code)
            return False
        try:
            provider_message = response.json()
        except ValueError:
            provider_message = {}
        if not provider_message.get("sid"):
            app.logger.error("Authentication SMS provider returned no message identifier.")
            return False
        return True
    except requests.RequestException as exc:
        app.logger.error("Authentication SMS delivery failed (%s).", type(exc).__name__)
        return False


def _issue_auth_otp(user, purpose, channel, destination):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    recent = AuthOTP.query.filter_by(
        user_id=user.id, purpose=purpose, channel=channel
    ).filter(AuthOTP.created_at > now - timedelta(seconds=OTP_RESEND_COOLDOWN_SECONDS)).first()
    if recent:
        return False, "Please wait a minute before requesting another code."

    AuthOTP.query.filter_by(user_id=user.id, purpose=purpose).filter(
        AuthOTP.consumed_at.is_(None)
    ).update({"consumed_at": now}, synchronize_session=False)

    code = f"{__import__('secrets').randbelow(1_000_000):06d}"
    record = AuthOTP(
        user_id=user.id,
        purpose=purpose,
        channel=channel,
        destination=destination,
        code_digest=_otp_digest(code),
        expires_at=now + timedelta(minutes=OTP_TTL_MINUTES),
        created_at=now,
    )
    db.session.add(record)
    db.session.commit()

    if channel == "email":
        delivered = send_support_email(
            destination,
            "Your Serva verification code",
            f"Your Serva verification code is {code}. It expires in {OTP_TTL_MINUTES} minutes. If you did not request this, you can ignore this email.",
        )
    else:
        delivered = _send_auth_sms(
            destination,
            f"Your Serva verification code is {code}. It expires in {OTP_TTL_MINUTES} minutes. Do not share this code.",
        )

    if not delivered:
        record.consumed_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.session.commit()
        return False, "That delivery method is temporarily unavailable. Please try again later."
    return True, None


def _check_auth_otp(user, purpose, channel, code):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    record = AuthOTP.query.filter_by(
        user_id=user.id, purpose=purpose, channel=channel
    ).filter(
        AuthOTP.consumed_at.is_(None),
        AuthOTP.expires_at > now,
    ).order_by(AuthOTP.created_at.desc()).with_for_update().first()
    if not record:
        return False
    if record.attempts >= OTP_MAX_ATTEMPTS:
        record.consumed_at = now
        db.session.commit()
        return False
    if not hmac.compare_digest(record.code_digest, _otp_digest(code)):
        record.attempts += 1
        if record.attempts >= OTP_MAX_ATTEMPTS:
            record.consumed_at = now
        db.session.commit()
        return False
    # Keep a valid code's consume operation in the caller's transaction.
    # Password/phone updates then commit atomically with OTP consumption, and
    # SELECT FOR UPDATE serializes concurrent PostgreSQL verification attempts.
    record.consumed_at = now
    return True


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "GET":
        return render_template("forgot_password.html")

    email = request.form.get("email", "").strip().lower()
    channel = request.form.get("channel", "email").strip().lower()
    # Only load the columns needed to select the OTP delivery destination.
    user_row = db.session.query(
        User.id, User.email, User.phone_number, User.phone_verified_at
    ).filter_by(email=email).first() if email else None
    generic = "If the account and delivery method are eligible, a verification code will be sent."

    if user_row and channel in {"email", "sms"}:
        destination = user_row.email if channel == "email" else (
            user_row.phone_number if user_row.phone_verified_at else None
        )
        if destination:
            user = db.session.get(User, user_row.id)
            if not user:
                flash(generic, "success")
                return redirect(url_for("reset_password", channel=channel))
            ok, error = _issue_auth_otp(user, "password_reset", channel, destination)
            # Keep the response identical for existing and unknown accounts,
            # including resend-cooldown cases, to avoid account enumeration.
            flash(generic, "success")
        else:
            flash(generic, "success")
    else:
        flash(generic, "success")

    # Always show the same next screen regardless of account existence.
    return redirect(url_for("reset_password", channel=channel if channel in {"email", "sms"} else "email"))


@app.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    channel = request.args.get("channel", request.form.get("channel", "email")).strip().lower()
    if channel not in {"email", "sms"}:
        channel = "email"
    if request.method == "GET":
        return render_template("reset_password.html", channel=channel)

    email = request.form.get("email", "").strip().lower()
    code = request.form.get("code", "").strip()
    password = request.form.get("password", "")
    confirmation = request.form.get("confirm_password", "")
    if len(password) < 12 or len(password) > 128:
        flash("Password must be between 12 and 128 characters.", "error")
        return render_template("reset_password.html", channel=channel)
    if password != confirmation:
        flash("The passwords do not match.", "error")
        return render_template("reset_password.html", channel=channel)
    user = User.query.filter_by(email=email).first() if email else None
    if not user or not re.fullmatch(r"\d{6}", code) or not _check_auth_otp(user, "password_reset", channel, code):
        flash("That code is invalid or expired. Request a new one and try again.", "error")
        return render_template("reset_password.html", channel=channel), 400

    user.set_password(password)
    AuthOTP.query.filter_by(user_id=user.id, purpose="password_reset").filter(
        AuthOTP.consumed_at.is_(None)
    ).update({"consumed_at": datetime.now(timezone.utc).replace(tzinfo=None)}, synchronize_session=False)
    db.session.commit()
    flash("Your password has been reset. You can now log in.", "success")
    return redirect(url_for("login"))


def _pending_phone_verification(user):
    """Return the most recent active phone-verification OTP, if one exists."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return AuthOTP.query.filter_by(
        user_id=user.id,
        purpose="phone_verification",
        channel="sms",
    ).filter(
        AuthOTP.consumed_at.is_(None),
        AuthOTP.expires_at > now,
    ).order_by(AuthOTP.created_at.desc()).first()


@app.route("/account/phone", methods=["GET", "POST"])
def verify_phone():
    if "user_id" not in session:
        return redirect(url_for("login"))
    user = db.session.get(User, session["user_id"])
    if not user:
        session.clear()
        return redirect(url_for("login"))

    if request.method == "POST":
        action = request.form.get("action", "send").strip().lower()
        if action == "send":
            phone = re.sub(r"[\s().-]", "", request.form.get("phone_number", ""))
            if not re.fullmatch(r"\+[1-9]\d{7,14}", phone):
                flash("Enter a valid international phone number in E.164 format, including its country code.", "error")
            elif phone.startswith("+229") and not re.fullmatch(r"\+22901\d{8}", phone):
                flash("For Benin numbers, use the current 10-digit format after +229, for example +22901XXXXXXXX.", "error")
            elif phone == user.phone_number and user.phone_verified_at:
                flash("That phone number is already verified.", "success")
            elif User.query.filter(User.phone_number == phone, User.id != user.id).first():
                flash("That phone number is already linked to another account.", "error")
            else:
                # Keep the existing verified number intact until the new number
                # has proved possession of the phone by completing its OTP.
                ok, error = _issue_auth_otp(
                    user, "phone_verification", "sms", phone
                )
                flash(
                    "A verification code has been sent." if ok else (
                        error or "Could not send the code. Please try again later."
                    ),
                    "success" if ok else "error",
                )
        elif action == "verify":
            code = request.form.get("code", "").strip()
            pending_otp = _pending_phone_verification(user)
            if pending_otp and re.fullmatch(r"\d{6}", code) and _check_auth_otp(
                user, "phone_verification", "sms", code
            ):
                verified_destination = pending_otp.destination
                duplicate = User.query.filter(
                    User.phone_number == verified_destination,
                    User.id != user.id,
                ).first()
                if duplicate:
                    # The valid OTP is consumed even though the number cannot
                    # be assigned due to a uniqueness conflict.
                    db.session.commit()
                    flash("That phone number is already linked to another account. Request a new code for a different number.", "error")
                else:
                    user.phone_number = verified_destination
                    user.phone_verified_at = datetime.now(timezone.utc).replace(tzinfo=None)
                    try:
                        db.session.commit()
                    except IntegrityError:
                        db.session.rollback()
                        flash("That phone number was linked to another account. Please use a different number.", "error")
                    else:
                        flash("Your phone number is verified and can be used for account recovery.", "success")
            else:
                flash("That code is invalid or expired. Request a new one.", "error")
        else:
            flash("That verification action is not supported.", "error")

    pending_otp = _pending_phone_verification(user)
    pending_phone = pending_otp.destination if pending_otp else None
    return render_template(
        "account_phone.html",
        user=user,
        pending_phone=pending_phone,
        masked_pending_phone=_mask_phone(pending_phone) if pending_phone else None,
        otp_ttl_minutes=OTP_TTL_MINUTES,
    )


# ============================================================
# LOGIN
# ============================================================

@app.route(
    "/login",
    methods=["GET", "POST"]
)
def login():

    if request.method == "POST":

        email = request.form.get(
            "email",
            ""
        ).strip().lower()

        password = request.form.get(
            "password",
            ""
        )

        if not email or not password:

            flash(
                "Enter your email address and password.",
                "error"
            )

            return render_template(
                "login.html"
            )

        throttle_bucket = _login_throttle_bucket(
            email,
            request.remote_addr,
        )
        retry_after = _login_throttle_remaining(throttle_bucket)
        if retry_after:
            flash(
                "Too many failed sign-in attempts. Try again in 15 minutes.",
                "error",
            )
            return render_template("login.html"), 429, {
                "Retry-After": str(retry_after),
            }

        # One narrow projection is enough for password verification and the
        # authenticated session; avoid ORM-loading unrelated user fields.
        user_row = db.session.query(User.id, User.username, User.password).filter_by(
            email=email
        ).first()

        user_id, username, stored_password_hash = user_row if user_row else (None, None, None)
        password_hash = stored_password_hash if user_row else _DUMMY_LOGIN_PASSWORD_HASH
        password_matches = check_password_hash(password_hash, password)
        if user_id is not None and password_matches:

            _clear_login_failure_bucket(throttle_bucket)
            # Clear pre-authentication state, then issue a fresh bounded
            # authenticated session. Flask's signed-cookie sessions do not
            # have a server-side session ID to rotate.
            session.clear()
            session.permanent = True
            session["user_id"] = user_id

            flash(
                f"Welcome back, {username}.",
                "success"
            )

            return redirect(
                "/dashboard"
            )

        _record_login_failure(throttle_bucket)
        flash(
            "Invalid email or password.",
            "error"
        )

    return render_template(
        "login.html"
    )


# ============================================================
# REGISTER
# ============================================================

@app.route(
    "/register",
    methods=["GET", "POST"]
)
def register():

    if request.method == "POST":

        username = request.form.get(
            "username",
            ""
        ).strip()

        email = request.form.get(
            "email",
            ""
        ).strip().lower()

        password = request.form.get(
            "password",
            ""
        )

        language = request.form.get(
            "language",
            "English"
        ).strip() or "English"

        restaurant_name = request.form.get("restaurant_name", "").strip()
        phone_number = request.form.get("phone_number", "").strip()
        # Avatar choice is optional and intentionally happens after signup.

        if len(restaurant_name) < 2 or len(restaurant_name) > 150:
            flash("Enter your restaurant name (2–150 characters).", "error")
            return render_template("register.html")

        if not phone_number or len(phone_number) > 32 or not re.fullmatch(r"[+0-9() .\-]{7,32}", phone_number):
            flash("Enter a valid contact phone number.", "error")
            return render_template("register.html")

        if len(username) < 2:

            flash(
                "Username must be at least 2 characters.",
                "error"
            )

            return render_template(
                "register.html"
            )

        if not email or "@" not in email:

            flash(
                "Enter a valid email address.",
                "error"
            )

            return render_template(
                "register.html"
            )

        if len(password) < 12:

            flash(
                "Password must be at least 12 characters.",
                "error"
            )

            return render_template(
                "register.html"
            )

        if User.query.filter_by(
            username=username
        ).first():

            flash(
                "That username is already in use.",
                "error"
            )

            return render_template(
                "register.html"
            )

        if User.query.filter_by(
            email=email
        ).first():

            flash(
                "An account with that email already exists.",
                "error"
            )

            return render_template(
                "register.html"
            )

        user = User(
            username=username,
            email=email,
            password=generate_password_hash(
                password
            ),
            language=language,
            restaurant_name=restaurant_name,
            phone_number=phone_number,
            avatar_id="avatar_01"
        )

        try:

            db.session.add(user)

            db.session.commit()

        except Exception:

            db.session.rollback()

            flash(
                "We couldn't create your account. Please try again.",
                "error"
            )

            return render_template(
                "register.html"
            )

        # Keep the new user signed in and make avatar personalization an optional
        # first-run step. Skipping never blocks access to the workspace.
        session.clear()
        session["user_id"] = user.id
        session["username"] = user.username
        session["language"] = user.language or "English"
        flash("Account created. Personalize your Serva profile whenever you're ready.", "success")
        return redirect(url_for("profile_onboarding"))

    return render_template(
        "register.html"
    )


# ============================================================
# DASHBOARD
# ============================================================

def _load_dashboard_businesses(owner_id):
    """Retry this read-only dashboard lookup once after a DB connection failure."""
    for attempt in range(2):
        try:
            return Business.query.filter_by(owner_id=owner_id).all()
        except OperationalError:
            db.session.rollback()
            if attempt == 1:
                raise
            app.logger.warning(
                "Dashboard database read failed; disposing stale pool and retrying once."
            )
            db.engine.dispose()
            time.sleep(0.35)


@app.route("/welcome/profile", methods=["GET", "POST"])
def profile_onboarding():
    if "user_id" not in session:
        return redirect(url_for("login"))
    account_user = db.session.get(User, session["user_id"])
    if account_user is None:
        session.clear()
        return redirect(url_for("login"))
    allowed_avatar_ids = {f"avatar_{index:02d}" for index in range(1, 13)}
    if request.method == "POST":
        action = request.form.get("action", "save_avatar")
        if action == "skip":
            flash("No problem — you can choose an avatar later in My Profile.", "success")
            return redirect(url_for("dashboard"))
        avatar_id = request.form.get("avatar_id", "").strip()
        if avatar_id not in allowed_avatar_ids:
            flash("Choose one of the available profile avatars, or skip for now.", "error")
            return render_template("profile_onboarding.html", account_user=account_user, avatar_ids=sorted(allowed_avatar_ids))
        account_user.avatar_id = avatar_id
        db.session.commit()
        flash("Your profile avatar is ready. Welcome to Serva!", "success")
        return redirect(url_for("dashboard"))
    return render_template("profile_onboarding.html", account_user=account_user, avatar_ids=sorted(allowed_avatar_ids))


@app.route("/account/profile", methods=["GET", "POST"])
def account_profile():
    if "user_id" not in session:
        return redirect(url_for("login"))

    account_user = db.session.get(User, session["user_id"])
    if account_user is None:
        session.clear()
        return redirect(url_for("login"))

    allowed_avatar_ids = {f"avatar_{index:02d}" for index in range(1, 13)}
    if request.method == "POST":
        action = request.form.get("action", "save_profile")
        if action == "save_avatar":
            avatar_id = request.form.get("avatar_id", "").strip()
            if avatar_id not in allowed_avatar_ids:
                flash("Choose one of the available profile avatars.", "error")
                return render_template("account_profile.html", account_user=account_user, avatar_ids=sorted(allowed_avatar_ids))
            account_user.avatar_id = avatar_id
            db.session.commit()
            flash("Your profile avatar has been updated.", "success")
            return redirect(url_for("account_profile"))

        username = request.form.get("username", "").strip()
        restaurant_name = request.form.get("restaurant_name", "").strip()
        phone_number = request.form.get("phone_number", "").strip()
        language = request.form.get("language", account_user.language or "English").strip()
        if len(username) < 2 or len(username) > 100:
            flash("Your name must be between 2 and 100 characters.", "error")
            return render_template("account_profile.html", account_user=account_user, avatar_ids=sorted(allowed_avatar_ids))
        if len(restaurant_name) < 2 or len(restaurant_name) > 150:
            flash("Restaurant name must be between 2 and 150 characters.", "error")
            return render_template("account_profile.html", account_user=account_user, avatar_ids=sorted(allowed_avatar_ids))
        if not phone_number or len(phone_number) > 32 or not re.fullmatch(r"[+0-9() .\-]{7,32}", phone_number):
            flash("Enter a valid contact phone number.", "error")
            return render_template("account_profile.html", account_user=account_user, avatar_ids=sorted(allowed_avatar_ids))
        duplicate_username = User.query.filter(User.username == username, User.id != account_user.id).first()
        if duplicate_username:
            flash("That name is already in use.", "error")
            return render_template("account_profile.html", account_user=account_user, avatar_ids=sorted(allowed_avatar_ids))
        account_user.username = username
        account_user.restaurant_name = restaurant_name
        account_user.phone_number = phone_number
        account_user.language = language if language in ("English", "French") else "English"
        db.session.commit()
        flash("Your account profile has been saved.", "success")
        return redirect(url_for("account_profile"))

    return render_template("account_profile.html", account_user=account_user, avatar_ids=sorted(allowed_avatar_ids))


@app.route("/dashboard")
def dashboard():

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    businesses = _load_dashboard_businesses(session["user_id"])

    account_user = db.session.get(User, session["user_id"])
    return render_template(
        "dashboard.html",
        businesses=businesses,
        account_user=account_user,
    )


# ============================================================
# CREATE BUSINESS
# ============================================================

@app.route(
    "/create-business",
    methods=["GET", "POST"]
)
def create_business():

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    if request.method == "POST":

        business = Business(

            name=request.form.get(
                "name"
            ),

            business_type=request.form.get(
                "business_type"
            ),

            address=request.form.get(
                "address"
            ),

            phone=request.form.get(
                "phone"
            ),

            owner_id=session["user_id"]
        )

        db.session.add(
            business
        )

        # Create default configuration for this restaurant.
        db.session.flush()
        ensure_business_settings(business.id)

        db.session.commit()

        return redirect(
            "/dashboard"
        )

    return render_template(
        "create_business.html"
    )


# ============================================================
# ORDER MANAGEMENT HELPERS
# ============================================================

def recalculate_order_total(order):

    total = 0

    for item in order.items:

        quantity = int(
            item.quantity or 0
        )

        price = float(
            item.price or 0
        )

        item.subtotal = (
            price * quantity
        )

        total += item.subtotal

    from services.order_pricing import recalculate_record_totals

    pricing = recalculate_record_totals(order, total)
    return pricing["total_price"]


def order_can_be_modified(order):

    # Never allow changes after payment has been completed.
    if str(
        getattr(order, "payment_status", "") or ""
    ).strip().lower() == "paid":
        return False

    # A PayDunya token means an invoice has already been
    # issued using the current order contents and total.
    # Do not mutate the order underneath that invoice.
    if getattr(order, "payment_token", None):
        return False

    return order.status in {
        "Pending",
        "Preparing"
    }


def order_can_be_cancelled(order):

    return order.status not in {
        "Completed",
        "Cancelled"
    }


# ============================================================
# BUSINESS DASHBOARD
# ============================================================

@app.route(
    "/business/<int:business_id>"
)
def business_dashboard(
    business_id
):

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    # Fetch the tenant-owned business and its one-to-one settings together;
    # this avoids another remote PostgreSQL round trip on every overview load.
    business_row = (
        db.session.query(Business, BusinessSettings)
        .outerjoin(
            BusinessSettings,
            BusinessSettings.business_id == Business.id,
        )
        .filter(
            Business.id == business_id,
            Business.owner_id == session["user_id"],
        )
        .first()
    )
    business, dashboard_settings = business_row if business_row else (None, None)

    if not business:
        return "Business not found", 404

    # --------------------------------------------------------
    # MENU
    #
    # The dashboard still receives the menu collection because
    # the template uses it for the menu section.
    # --------------------------------------------------------

    # Keep the overview lightweight: menu management is paginated instead of
    # serializing every menu row (and its long description) into one page.
    menu_page = max(1, request.args.get("menu_page", 1, type=int) or 1)
    menu_page_size = 20
    menu_items = (
        Menu.query
        .filter_by(business_id=business.id)
        .order_by(Menu.id.desc())
        .offset((menu_page - 1) * menu_page_size)
        .limit(menu_page_size)
        .all()
    )

    # Resolve the restaurant-local day before the metrics query so lifetime
    # and today-only metrics can be calculated in one PostgreSQL round trip.
    business_timezone_name = (
        dashboard_settings.timezone
        if dashboard_settings and dashboard_settings.timezone
        else "Africa/Porto-Novo"
    )
    try:
        business_timezone = ZoneInfo(business_timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        app.logger.warning(
            "Invalid restaurant timezone on dashboard (business_id=%s, timezone=%s); using Africa/Porto-Novo.",
            business.id,
            business_timezone_name,
        )
        business_timezone = ZoneInfo("Africa/Porto-Novo")

    today = datetime.now(timezone.utc).astimezone(business_timezone).date()
    local_day_start = datetime.combine(
        today, datetime.min.time(), tzinfo=business_timezone,
    )
    local_next_day_start = datetime.combine(
        today + timedelta(days=1), datetime.min.time(), tzinfo=business_timezone,
    )
    # Order.created_at is stored as UTC-naive in the database.
    today_start_utc = local_day_start.astimezone(timezone.utc).replace(tzinfo=None)
    tomorrow_start_utc = local_next_day_start.astimezone(timezone.utc).replace(tzinfo=None)

    # --------------------------------------------------------
    # DASHBOARD AGGREGATES
    #
    # Lifetime and restaurant-local today metrics share one SQL
    # aggregate to avoid a second remote database round trip.
    # --------------------------------------------------------

    paid_order_filter = (
        func.lower(
            func.coalesce(
                Order.payment_status,
                "Unpaid"
            )
        ) == "paid"
    )

    aggregate_row = (
        db.session.query(
            func.count(Order.id).label(
                "total_orders"
            ),

            (
                db.session.query(
                    func.count(Customer.id)
                )
                .filter(
                    Customer.business_id == business.id
                )
                .scalar_subquery()
            ).label(
                "total_customers"
            ),

            db.session.query(func.count(Menu.id))
            .filter(Menu.business_id == business.id)
            .scalar_subquery()
            .label("menu_item_count"),

            db.session.query(func.count(Menu.id))
            .filter(
                Menu.business_id == business.id,
                Menu.available.is_(True),
            )
            .scalar_subquery()
            .label("available_menu_items"),

            func.coalesce(
                func.sum(
                    case(
                        (
                            paid_order_filter,
                            Order.total_price
                        ),
                        else_=0
                    )
                ),
                0
            ).label(
                "total_revenue"
            ),

            func.coalesce(
                func.sum(
                    case(
                        (
                            paid_order_filter,
                            1
                        ),
                        else_=0
                    )
                ),
                0
            ).label(
                "paid_order_count"
            ),

            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(
                                ~paid_order_filter,
                                Order.status != "Cancelled"
                            ),
                            1
                        ),
                        else_=0
                    )
                ),
                0
            ).label(
                "unpaid_orders"
            ),

            func.coalesce(
                func.sum(
                    case(
                        (
                            Order.status == "Pending",
                            1
                        ),
                        else_=0
                    )
                ),
                0
            ).label(
                "pending_orders"
            ),

            func.coalesce(
                func.sum(
                    case(
                        (
                            Order.status == "Accepted",
                            1
                        ),
                        else_=0
                    )
                ),
                0
            ).label(
                "accepted_orders"
            ),

            func.coalesce(
                func.sum(
                    case(
                        (
                            Order.status == "Preparing",
                            1
                        ),
                        else_=0
                    )
                ),
                0
            ).label(
                "preparing_orders"
            ),

            func.coalesce(
                func.sum(
                    case(
                        (
                            Order.status == "Ready",
                            1
                        ),
                        else_=0
                    )
                ),
                0
            ).label(
                "ready_orders"
            ),

            func.coalesce(
                func.sum(
                    case(
                        (
                            Order.status == "Out for Delivery",
                            1
                        ),
                        else_=0
                    )
                ),
                0
            ).label(
                "out_for_delivery_orders"
            ),

            func.coalesce(
                func.sum(
                    case(
                        (
                            Order.status == "Delivered",
                            1
                        ),
                        else_=0
                    )
                ),
                0
            ).label(
                "delivered_orders"
            ),

            func.coalesce(
                func.sum(
                    case(
                        (
                            Order.status == "Completed",
                            1
                        ),
                        else_=0
                    )
                ),
                0
            ).label(
                "completed_orders"
            ),

            func.coalesce(
                func.sum(
                    case(
                        (
                            Order.status == "Rejected",
                            1
                        ),
                        else_=0
                    )
                ),
                0
            ).label(
                "rejected_orders"
            ),

            func.coalesce(
                func.sum(
                    case(
                        (
                            Order.status == "Cancelled",
                            1
                        ),
                        else_=0
                    )
                ),
                0
            ).label(
                "cancelled_orders"
            ),

            func.coalesce(
                func.sum(case((
                    and_(
                        Order.created_at >= today_start_utc,
                        Order.created_at < tomorrow_start_utc,
                    ), 1
                ), else_=0)), 0
            ).label("orders_today"),

            func.coalesce(
                func.sum(case((
                    and_(
                        paid_order_filter,
                        Order.created_at >= today_start_utc,
                        Order.created_at < tomorrow_start_utc,
                    ), Order.total_price
                ), else_=0)), 0
            ).label("paid_revenue_today"),

            func.coalesce(
                func.sum(case((
                    and_(
                        paid_order_filter,
                        Order.created_at >= today_start_utc,
                        Order.created_at < tomorrow_start_utc,
                    ), 1
                ), else_=0)), 0
            ).label("paid_orders_today"),

            func.coalesce(
                func.sum(case((
                    and_(
                        Order.created_at >= today_start_utc,
                        Order.created_at < tomorrow_start_utc,
                        Order.status == "Pending",
                        Order.staff_acknowledged_at.is_(None),
                    ), 1
                ), else_=0)), 0
            ).label("awaiting_acknowledgement"),
        )
        .filter(
            Order.business_id == business.id
        )
        .one()
    )

    total_orders = int(
        aggregate_row.total_orders or 0
    )

    # Values for today's restaurant-local snapshot are included in the
    # combined aggregate above; this keeps its existing template contract.
    orders_today = int(aggregate_row.orders_today or 0)
    paid_revenue_today = float(aggregate_row.paid_revenue_today or 0)
    paid_orders_today = int(aggregate_row.paid_orders_today or 0)
    awaiting_acknowledgement = int(aggregate_row.awaiting_acknowledgement or 0)
    menu_item_count = int(aggregate_row.menu_item_count or 0)
    available_menu_items = int(aggregate_row.available_menu_items or 0)
    menu_page_count = max(1, (menu_item_count + menu_page_size - 1) // menu_page_size)

    total_revenue = float(
        aggregate_row.total_revenue or 0
    )

    paid_order_count = int(
        aggregate_row.paid_order_count or 0
    )

    unpaid_orders = int(
        aggregate_row.unpaid_orders or 0
    )

    pending_orders = int(
        aggregate_row.pending_orders or 0
    )

    accepted_orders = int(
        aggregate_row.accepted_orders or 0
    )

    preparing_orders = int(
        aggregate_row.preparing_orders or 0
    )

    ready_orders = int(
        aggregate_row.ready_orders or 0
    )

    out_for_delivery_orders = int(
        aggregate_row.out_for_delivery_orders or 0
    )

    delivered_orders = int(
        aggregate_row.delivered_orders or 0
    )

    completed_orders = int(
        aggregate_row.completed_orders or 0
    )

    rejected_orders = int(
        aggregate_row.rejected_orders or 0
    )

    cancelled_orders = int(
        aggregate_row.cancelled_orders or 0
    )

    total_customers = int(
        aggregate_row.total_customers or 0
    )

    average_order_value = (
        total_revenue / paid_order_count
        if paid_order_count
        else 0
    )

    # Active means the order is currently in the operational
    # lifecycle and has not reached a terminal state.
    active_orders = (
        pending_orders
        + accepted_orders
        + preparing_orders
        + ready_orders
        + out_for_delivery_orders
    )

    # --------------------------------------------------------
    # ORDER STATUS
    # --------------------------------------------------------

    order_status = {
        "Pending":
            pending_orders,

        "Accepted":
            accepted_orders,

        "Preparing":
            preparing_orders,

        "Ready":
            ready_orders,

        "Out for Delivery":
            out_for_delivery_orders,

        "Delivered":
            delivered_orders,

        "Completed":
            completed_orders,

        "Rejected":
            rejected_orders,

        "Cancelled":
            cancelled_orders,
    }

    # --------------------------------------------------------
    # TOP SELLING ITEMS
    #
    # Aggregate directly from OrderItem rather than loading
    # every paid order and every order.items collection.
    # --------------------------------------------------------

    top_item_rows = (
        db.session.query(
            OrderItem.name,
            func.coalesce(
                func.sum(
                    OrderItem.quantity
                ),
                0
            ).label("quantity"),
            func.coalesce(
                func.sum(
                    OrderItem.subtotal
                ),
                0
            ).label("revenue"),
        )
        .join(
            Order,
            Order.id == OrderItem.order_id
        )
        .filter(
            Order.business_id == business.id,
            paid_order_filter,
        )
        .group_by(
            OrderItem.name
        )
        .order_by(
            func.sum(
                OrderItem.quantity
            ).desc()
        )
        .limit(5)
        .all()
    )

    top_items = [
        {
            "name": name,
            "quantity": int(quantity or 0),
            "revenue": float(revenue or 0),
        }
        for name, quantity, revenue in top_item_rows
    ]

    # --------------------------------------------------------
    # ORDER STATUS
    # --------------------------------------------------------

    order_status = {
        "Pending":
            pending_orders,

        "Accepted":
            accepted_orders,

        "Preparing":
            preparing_orders,

        "Ready":
            ready_orders,

        "Out for Delivery":
            out_for_delivery_orders,

        "Delivered":
            delivered_orders,

        "Completed":
            completed_orders,

        "Rejected":
            rejected_orders,

        "Cancelled":
            cancelled_orders,
    }

    # --------------------------------------------------------
    # 7-DAY REVENUE
    #
    # One grouped SQL query replaces the previous Python loop
    # that scanned every paid order seven separate times.
    # --------------------------------------------------------

    chart_start = (
        today
        - timedelta(days=6)
    )

    chart_start_datetime = datetime.combine(
        chart_start,
        datetime.min.time()
    )

    revenue_rows = (
        db.session.query(
            func.date(
                Order.created_at
            ).label("revenue_date"),
            func.coalesce(
                func.sum(
                    Order.total_price
                ),
                0
            ).label("revenue"),
        )
        .filter(
            Order.business_id == business.id,
            paid_order_filter,
            Order.created_at >= chart_start_datetime,
        )
        .group_by(
            func.date(
                Order.created_at
            )
        )
        .all()
    )

    revenue_by_date = {
        row.revenue_date: float(
            row.revenue or 0
        )
        for row in revenue_rows
    }

    revenue_chart = []

    for days_ago in range(
        6,
        -1,
        -1
    ):

        chart_date = (
            today
            - timedelta(
                days=days_ago
            )
        )

        revenue_chart.append({
            "date":
                chart_date.strftime("%a"),

            "full_date":
                chart_date.strftime("%d %b"),

            "revenue":
                revenue_by_date.get(
                    chart_date,
                    0
                ),
        })

    # --------------------------------------------------------
    # RECENT ORDERS
    #
    # Only the records actually displayed on the dashboard
    # are loaded.
    # --------------------------------------------------------

    recent_orders = (
        Order.query
        .filter(
            Order.business_id == business.id
        )
        .order_by(
            Order.id.desc()
        )
        .limit(8)
        .all()
    )

    # Preserve the existing template variable.
    orders = recent_orders

    # --------------------------------------------------------
    # DASHBOARD
    # --------------------------------------------------------

    return render_template(
        "business_dashboard.html",

        business=business,

        menu_items=menu_items,
        menu_item_count=menu_item_count,
        menu_page=menu_page,
        menu_page_count=menu_page_count,

        orders=orders,

        recent_orders=recent_orders,

        # Keep the existing variable for template compatibility.
        # The complete customer collection is no longer required
        # by the dashboard.
        customers=[],

        total_orders=total_orders,

        orders_today=orders_today,
        paid_revenue_today=paid_revenue_today,
        paid_orders_today=paid_orders_today,
        awaiting_acknowledgement=awaiting_acknowledgement,
        available_menu_items=available_menu_items,

        total_customers=total_customers,

        total_revenue=total_revenue,

        pending_orders=pending_orders,

        accepted_orders=accepted_orders,

        preparing_orders=preparing_orders,

        ready_orders=ready_orders,

        completed_orders=completed_orders,

        cancelled_orders=cancelled_orders,

        unpaid_orders=unpaid_orders,

        paid_order_count=paid_order_count,

        active_orders=active_orders,

        average_order_value=average_order_value,

        top_items=top_items,

        revenue_chart=revenue_chart,

        order_status=order_status,

        revenue=total_revenue,
    )

# ============================================================
# MENU INTELLIGENCE API
# ============================================================

@app.route(
    "/business/<int:business_id>/menu/search"
)
def menu_search_api(
    business_id
):

    if "user_id" not in session:

        return {
            "error": "Unauthorized"
        }, 401

    business = Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"]
    ).first()

    if not business:

        return {
            "error": "Business not found"
        }, 404

    from services.ai.menu_intelligence import (
        search_menu,
        recommend_menu
    )

    query = request.args.get(
        "q",
        ""
    ).strip()

    if query:

        results = search_menu(
            business.id,
            query,
            limit=5
        )

    else:

        results = recommend_menu(
            business.id,
            limit=5
        )

    return {
        "business_id": business.id,
        "query": query,
        "results": results,
        "count": len(results)
    }


# ============================================================
# MODIFY ORDER
# ============================================================

@app.route(
    "/business/<int:business_id>/orders/<int:order_id>/modify",
    methods=["POST"]
)
def modify_order(
    business_id,
    order_id
):

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    business = Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"]
    ).first()

    if not business:

        return "Business not found", 404

    order = (
        Order.query
        .filter_by(
            id=order_id,
            business_id=business.id,
        )
        .with_for_update()
        .populate_existing()
        .first()
    )

    if not order:

        return "Order not found", 404

    if not order_can_be_modified(
        order
    ):

        return (
            "This order can no longer be modified.",
            400
        )

    item_id = request.form.get(
        "item_id"
    )

    action = request.form.get(
        "action",
        "update"
    )

    try:

        item_id = int(
            item_id
        )

    except (
        TypeError,
        ValueError
    ):

        return "Invalid order item.", 400

    item = (
        OrderItem.query
        .filter_by(id=item_id, order_id=order.id)
        .with_for_update()
        .first()
    )

    if not item:

        return "Order item not found.", 404

    if action == "remove":

        db.session.delete(
            item
        )

        db.session.flush()

        remaining_items = (
            OrderItem.query
            .filter_by(
                order_id=order.id
            )
            .all()
        )

        if remaining_items:

            recalculate_order_total(
                order
            )

        else:

            order.total_price = 0

    elif action == "update":

        quantity_raw = request.form.get(
            "quantity",
            ""
        ).strip()

        try:

            quantity = int(
                quantity_raw
            )

        except ValueError:

            return (
                "Quantity must be a whole number.",
                400
            )

        from services.ai.menu_customizations import MAX_ORDER_ITEM_QUANTITY
        if quantity < 1 or quantity > MAX_ORDER_ITEM_QUANTITY:
            return (
                f"Quantity must be between 1 and {MAX_ORDER_ITEM_QUANTITY}.",
                400,
            )

        item.quantity = quantity

        recalculate_order_total(
            order
        )

    else:

        return (
            "Invalid modification action.",
            400
        )

    # Dashboard edits must preserve the same ingredient reservations as
    # WhatsApp edits. Locking the order/item above serializes concurrent edits;
    # this reconciliation commits atomically with the line-item change.
    from services.inventory import reconcile_inventory_reservations_for_order
    inventory_result = reconcile_inventory_reservations_for_order(order)
    if not inventory_result.get("success"):
        db.session.rollback()
        reason = inventory_result.get("ingredient_name") or inventory_result.get("reason") or "inventory unavailable"
        return f"Order change was not saved: {reason}.", 409

    db.session.commit()

    return redirect(
        f"/business/{business.id}/orders"
    )


# ============================================================
# CANCEL ORDER
# ============================================================

@app.route(
    "/business/<int:business_id>/orders/<int:order_id>/cancel",
    methods=["POST"]
)
def cancel_order(
    business_id,
    order_id
):

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    business = Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"]
    ).first()

    if not business:

        return "Business not found", 404

    order = Order.query.filter_by(
        id=order_id,
        business_id=business.id
    ).first()

    if not order:

        return "Order not found", 404

    if not order_can_be_cancelled(
        order
    ):

        return (
            "This order cannot be cancelled.",
            400
        )

    reason = (
        request.form.get(
            "reason",
            ""
        ).strip()
        or None
    )

    try:

        from services.order_lifecycle import (
            transition_order
        )

        transition_order(
            order,
            "Cancelled",
            reason=reason,
        )

    except ValueError as exc:

        db.session.rollback()

        return str(exc), 400

    except RuntimeError as exc:

        db.session.rollback()

        logger.exception(
            "Order cancellation failed for order %s.",
            order.id,
        )

        return str(exc), 500

    db.session.commit()

    return redirect(
        f"/business/{business.id}/orders"
    )


# ============================================================
# VIEW ORDERS
# ============================================================

@app.route(
    "/business/<int:business_id>/orders"
)
def view_orders(
    business_id
):

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    business = Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"]
    ).first()

    if not business:

        return "Business not found", 404

    # --------------------------------------------------------
    # PAGINATION
    # --------------------------------------------------------
    #
    # The old implementation loaded every order belonging to
    # the business. That becomes progressively slower as the
    # restaurant grows.
    #
    # Keep the page intentionally small and database-driven.
    # --------------------------------------------------------

    try:
        page = int(
            request.args.get(
                "page",
                1
            )
        )
    except (TypeError, ValueError):
        page = 1

    page = max(
        page,
        1
    )

    per_page = 20

    # --------------------------------------------------------
    # SQL-BASED COUNTS
    # --------------------------------------------------------

    status_rows = (
        db.session.query(
            Order.status,
            func.count(Order.id)
        )
        .filter(
            Order.business_id == business.id
        )
        .group_by(
            Order.status
        )
        .all()
    )

    status_counts = {
        status: count
        for status, count in status_rows
    }

    total_orders = sum(
        status_counts.values()
    )

    pending_orders = status_counts.get(
        "Pending",
        0
    )

    accepted_orders = status_counts.get(
        "Accepted",
        0
    )

    preparing_orders = status_counts.get(
        "Preparing",
        0
    )

    ready_orders = status_counts.get(
        "Ready",
        0
    )

    out_for_delivery_orders = status_counts.get(
        "Out for Delivery",
        0
    )

    delivered_orders = status_counts.get(
        "Delivered",
        0
    )

    rejected_orders = status_counts.get(
        "Rejected",
        0
    )

    cancelled_orders = status_counts.get(
        "Cancelled",
        0
    )

    completed_orders = status_counts.get(
        "Completed",
        0
    )

    active_orders = sum(
        status_counts.get(status, 0)
        for status in (
            "Pending",
            "Accepted",
            "Preparing",
            "Ready",
            "Out for Delivery",
        )
    )

    # --------------------------------------------------------
    # PAYMENT COUNTS
    # --------------------------------------------------------

    # Reuse one SQL expression object in SELECT and GROUP BY. Building
    # two separate coalesce() expressions creates distinct bind params;
    # PostgreSQL then rejects the GROUP BY as not matching the SELECT.
    normalized_payment_status = func.lower(
        func.coalesce(Order.payment_status, "Unpaid")
    )
    payment_rows = (
        db.session.query(
            normalized_payment_status,
            func.count(Order.id)
        )
        .filter(
            Order.business_id == business.id
        )
        .group_by(normalized_payment_status)
        .all()
    )

    payment_counts = {
        status: count
        for status, count in payment_rows
    }

    paid_count = payment_counts.get(
        "paid",
        0
    )

    unpaid_count = sum(
        count
        for status, count in payment_counts.items()
        if status != "paid"
    )

    # --------------------------------------------------------
    # PAGINATED ORDER QUERY
    # --------------------------------------------------------
    #
    # selectinload(Order.items) prevents the template from
    # issuing one extra query for every order card.
    # --------------------------------------------------------

    offset = (
        page - 1
    ) * per_page

    orders = (
        Order.query
        .options(
            selectinload(
                Order.items
            )
        )
        .filter(
            Order.business_id == business.id
        )
        .order_by(
            Order.id.desc()
        )
        .offset(
            offset
        )
        .limit(
            per_page
        )
        .all()
    )

    total_pages = max(
        1,
        (
            total_orders
            + per_page
            - 1
        ) // per_page
    )

    if page > total_pages and total_orders:
        return redirect(
            f"/business/{business.id}/orders?page={total_pages}"
        )

    return render_template(

        "orders.html",

        business=business,

        orders=orders,

        # Pagination
        page=page,
        per_page=per_page,
        total_orders=total_orders,
        total_pages=total_pages,

        # Status counts
        pending_count=pending_orders,
        accepted_count=accepted_orders,
        preparing_count=preparing_orders,
        ready_count=ready_orders,
        out_for_delivery_count=out_for_delivery_orders,
        delivered_count=delivered_orders,
        rejected_count=rejected_orders,
        cancelled_count=cancelled_orders,
        completed_count=completed_orders,
        active_orders=active_orders,

        # Payment counts
        paid_count=paid_count,
        unpaid_count=unpaid_count,

        # Lifecycle helper used by the template.
        allowed_next_statuses=allowed_next_statuses,
    )


# ============================================================
# LIVE ORDER DESK API
# ============================================================

@app.route(
    "/api/business/<int:business_id>/live-order-alerts",
    methods=["GET"],
)
def live_order_alerts(business_id):
    """Return pending orders that staff have not acknowledged yet."""
    user_id = session.get("user_id")
    if not user_id:
        return {"success": False, "error": "Authentication required."}, 401

    business = Business.query.filter_by(
        id=business_id,
        owner_id=user_id,
    ).first()
    if business is None:
        return {"success": False, "error": "Business not found."}, 404

    orders = (
        Order.query
        .filter(
            Order.business_id == business.id,
            Order.status == "Pending",
            Order.staff_acknowledged_at.is_(None),
        )
        .order_by(Order.created_at.asc(), Order.id.asc())
        .limit(50)
        .all()
    )

    currency_fallback = get_business_currency_symbol(business.id)
    return {
        "success": True,
        "orders": [
            {
                "id": order.id,
                "customer_name": order.customer_name or "Customer",
                "customer_phone": order.customer_phone or "",
                "total_price": float(order.total_price or 0),
                "currency": order.currency_symbol or currency_fallback,
                "fulfillment_type": order.fulfillment_type or "",
                "delivery_zone": order.delivery_zone or "",
                "delivery_fee": float(order.delivery_fee or 0),
                "estimated_prep_time_minutes": order.estimated_prep_time_minutes,
                "created_at": (
                    order.created_at.isoformat()
                    if order.created_at else None
                ),
            }
            for order in orders
        ],
        "server_time": datetime.now(timezone.utc).isoformat(),
    }


@app.route(
    "/api/business/<int:business_id>/orders/<int:order_id>/acknowledge",
    methods=["POST"],
)
def acknowledge_live_order_alert(business_id, order_id):
    """Acknowledge one pending order; the operation is idempotent."""
    user_id = session.get("user_id")
    if not user_id:
        return {"success": False, "error": "Authentication required."}, 401

    business = Business.query.filter_by(
        id=business_id,
        owner_id=user_id,
    ).first()
    if business is None:
        return {"success": False, "error": "Business not found."}, 404

    order = Order.query.filter_by(
        id=order_id,
        business_id=business.id,
    ).first()
    if order is None:
        return {"success": False, "error": "Order not found."}, 404

    if order.status != "Pending":
        return {
            "success": False,
            "error": "Only pending orders can be acknowledged from the Live Order Desk.",
        }, 409

    if order.staff_acknowledged_at is not None:
        return {
            "success": True,
            "already_acknowledged": True,
            "order_id": order.id,
        }, 200

    order.staff_acknowledged_at = datetime.now(timezone.utc)
    order.staff_acknowledged_by = user_id
    db.session.commit()

    return {
        "success": True,
        "already_acknowledged": False,
        "order_id": order.id,
        "acknowledged_at": order.staff_acknowledged_at.isoformat(),
    }, 200


# ============================================================
# UPDATE ORDER STATUS
# ============================================================

@app.route(
    "/business/<int:business_id>/orders/<int:order_id>/status",
    methods=["POST"]
)
def update_order_status(
    business_id,
    order_id
):

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    business = Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"]
    ).first()

    if not business:

        return "Business not found.", 404

    order = Order.query.filter_by(
        id=order_id,
        business_id=business.id
    ).first()

    if not order:

        return "Order not found.", 404

    new_status = request.form.get(
        "status",
        ""
    ).strip()

    reason = (
        request.form.get(
            "reason",
            ""
        ).strip()
        or None
    )

    try:

        from services.order_lifecycle import (
            transition_order
        )

        result = transition_order(
            order,
            new_status,
            reason=reason,
        )

    except ValueError as exc:

        db.session.rollback()

        return str(exc), 400

    except RuntimeError as exc:

        db.session.rollback()

        logger.exception(
            "Order status transition failed for order %s.",
            order.id,
        )

        return str(exc), 500

    # Learn from successfully fulfilled orders. New operational orders use
    # Delivered; Completed remains supported for legacy records.
    if (
        result["changed"]
        and new_status in {"Delivered", "Completed"}
    ):

        try:

            learn_customer_preferences_from_order(
                order
            )

        except Exception:

            logger.exception(
                "Customer preference learning failed "
                "for order %s.",
                order.id,
            )

    db.session.commit()

    return redirect(
        f"/business/{business.id}/orders"
    )


# ============================================================
# MARK ORDER AS PAID
# ============================================================

@app.route(
    "/business/<int:business_id>/orders/<int:order_id>/pay",
    methods=["POST"]
)
def mark_order_paid(
    business_id,
    order_id
):

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    business = Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"]
    ).first()

    if not business:

        return "Business not found.", 404

    order = (
        Order.query
        .filter_by(
            id=order_id,
            business_id=business.id,
        )
        .with_for_update()
        .first()
    )

    if not order:
        return "Order not found.", 404

    payment_record = (
        Payment.query
        .filter_by(
            order_id=order.id,
            business_id=business.id,
        )
        .with_for_update()
        .first()
    )

    if _order_is_cancelled_or_rejected(order):

        return (
            "A cancelled or rejected order cannot be marked as paid.",
            400
        )

    payment_method = request.form.get(
        "payment_method",
        "Manual"
    ).strip()

    transaction_id = request.form.get(
        "payment_transaction_id",
        ""
    ).strip()

    # A PayDunya invoice must be finalized by verified provider confirmation,
    # never by the dashboard's manual-payment control.
    if (
        requires_paydunya_confirmation(order, payment_method)
        or str(getattr(payment_record, "method", "") or "").strip().lower() == "paydunya"
    ):
        return (
            "This order has a PayDunya invoice. Its payment status can only "
            "be updated after PayDunya confirms the transaction.",
            400,
        )

    payment_method = payment_method or "Manual"
    transaction_id = transaction_id or None

    mark_order_as_paid(
        order,
        payment_method=payment_method,
        transaction_id=transaction_id,
    )

    if payment_record is None:
        payment_record = Payment(
            order_id=order.id,
            business_id=business.id,
            amount=float(order.total_price or 0),
            status="Paid",
            method=payment_method,
            transaction_id=transaction_id,
            paid_at=order.paid_at,
        )
        db.session.add(payment_record)
    else:
        payment_record.amount = float(order.total_price or 0)
        payment_record.status = "Paid"
        payment_record.method = payment_method
        payment_record.transaction_id = transaction_id
        payment_record.paid_at = order.paid_at

    try:
        db.session.commit()
    except Exception as exc:
        from sqlalchemy.exc import IntegrityError
        db.session.rollback()
        if isinstance(exc, IntegrityError) and transaction_id:
            return "This transaction ID is already associated with another payment.", 409
        raise

    flash(
        f"Order #{order.id} marked as paid.",
        "success"
    )

    return redirect(
        f"/business/{business.id}/orders"
    )


# ============================================================
# MARK ORDER AS UNPAID
# ============================================================

@app.route(
    "/business/<int:business_id>/orders/<int:order_id>/unpay",
    methods=["POST"]
)
def mark_order_unpaid(
    business_id,
    order_id
):

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    business = Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"]
    ).first()

    if not business:

        return "Business not found.", 404

    order = (
        Order.query
        .filter_by(
            id=order_id,
            business_id=business.id,
        )
        .with_for_update()
        .first()
    )

    if not order:
        return "Order not found.", 404

    payment_record = (
        Payment.query
        .filter_by(
            order_id=order.id,
            business_id=business.id,
        )
        .with_for_update()
        .first()
    )

    payment_record_method = str(
        getattr(payment_record, "method", "") or ""
    ).strip().lower()
    if (
        requires_paydunya_confirmation(order)
        or payment_record_method == "paydunya"
    ):
        return (
            "This order is linked to PayDunya. Its payment state can only "
            "be changed through verified PayDunya reconciliation.",
            400,
        )

    mark_order_as_unpaid(order)

    # Keep the payment ledger consistent with a manual cash/card correction.
    # PayDunya-backed records were rejected above and remain provider-owned.
    if payment_record:
        payment_record.status = "Pending"
        payment_record.method = None
        payment_record.transaction_id = None
        payment_record.paid_at = None

    db.session.commit()

    flash(
        f"Order #{order.id} marked as unpaid.",
        "success"
    )

    return redirect(
        f"/business/{business.id}/orders"
    )


# ============================================================
# CREATE MANUAL ORDER
# ============================================================

@app.route(
    "/business/<int:business_id>/orders/create",
    methods=["GET", "POST"]
)
def create_order(business_id):
    if "user_id" not in session:
        return redirect("/login")

    business = Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"],
    ).first()
    if not business:
        return "Business not found", 404

    settings = BusinessSettings.query.filter_by(business_id=business.id).first()
    settings_created = settings is None
    if settings_created:
        settings = ensure_business_settings(business.id)

    # Render only the columns the order form needs. Keeping this as a scalar
    # projection avoids ORM instance refreshes while Jinja iterates large
    # restaurant menus (some tenants have hundreds of items).
    menu_query_started = time.perf_counter()
    menu_items = (
        db.session.query(Menu.id, Menu.name, Menu.price, Menu.category)
        .filter_by(business_id=business.id, available=True)
        .order_by(Menu.category.asc(), Menu.name.asc())
        .all()
    )
    app.logger.info(
        "Create-order menu query complete (business_id=%s, item_count=%s, duration_ms=%s).",
        business.id,
        len(menu_items),
        round((time.perf_counter() - menu_query_started) * 1000, 2),
    )

    if request.method == "POST":
        customer_name = str(request.form.get("customer_name") or "").strip()
        customer_phone = str(request.form.get("customer_phone") or "").strip()
        fulfillment_type = str(request.form.get("fulfillment_type") or "").strip().lower()
        delivery_address = str(request.form.get("delivery_address") or "").strip()
        item_ids = request.form.getlist("menu_item_id")
        quantities = request.form.getlist("quantity")

        if not customer_name or len(customer_name) > 100 or not customer_phone or len(customer_phone) > 50:
            return "Customer name and phone are required.", 400
        if len(item_ids) != len(quantities) or not item_ids or len(item_ids) > 50:
            return "Add between 1 and 50 valid menu items.", 400

        final_items = []
        items_subtotal = 0.0
        try:
            for raw_id, raw_quantity in zip(item_ids, quantities):
                menu_id = int(raw_id)
                quantity = int(raw_quantity)
                if quantity < 1 or quantity > 1000:
                    raise ValueError("Item quantity must be between 1 and 1000.")
                menu = Menu.query.filter_by(
                    id=menu_id, business_id=business.id, available=True,
                ).with_for_update().first()
                if menu is None:
                    raise ValueError("One of the selected menu items is unavailable.")
                from services.inventory import check_menu_item_stock
                stock = check_menu_item_stock(menu.id, quantity)
                if not stock["available"] and stock.get("inventory_configured"):
                    raise ValueError(f"Insufficient inventory for {menu.name}.")
                line_total = float(menu.price) * quantity
                items_subtotal += line_total
                final_items.append((menu, quantity, line_total))
        except (TypeError, ValueError) as exc:
            db.session.rollback()
            return str(exc) or "Order items are invalid.", 400

        from services.fulfillment_config import validate_fulfillment
        fulfilment = validate_fulfillment(
            business.id, fulfillment_type,
            address=delivery_address, items_subtotal=items_subtotal,
        )
        if not fulfilment["success"]:
            reason = fulfilment.get("reason")
            if reason == "minimum_order_not_met":
                return f"The minimum order is {fulfilment['minimum_order_amount']}.", 400
            if reason == "outside_delivery_zones":
                return "The delivery address is outside configured delivery zones.", 400
            if reason in {"delivery_unavailable", "pickup_unavailable"}:
                return "The selected fulfilment method is unavailable.", 400
            return "Select a valid fulfilment method and address.", 400

        customer, _created = get_or_create_customer(
            business_id=business.id, phone=customer_phone,
            name=customer_name, language="English",
        )
        from services.order_pricing import apply_pricing_snapshot
        pricing = apply_pricing_snapshot
        order = Order(
            customer_name=customer_name,
            customer_phone=customer_phone,
            customer_id=customer.id,
            delivery_address=delivery_address if fulfillment_type == "delivery" else None,
            fulfillment_type=fulfillment_type,
            delivery_zone=fulfilment.get("zone"),
            delivery_fee=float(fulfilment.get("fee") or 0),
            delivery_fee_taxable=bool(fulfilment.get("delivery_fee_taxable")),
            estimated_prep_time_minutes=fulfilment.get("estimated_prep_time_minutes"),
            total_price=items_subtotal + float(fulfilment.get("fee") or 0),
            status="Pending",
            payment_status=PAYMENT_UNPAID,
            business_id=business.id,
        )
        totals = pricing(order, items_subtotal)
        order.delivery_fee = float(fulfilment.get("fee") or 0)
        order.total_price = float(totals["total_price"])
        db.session.add(order)
        db.session.flush()

        for menu, quantity, line_total in final_items:
            db.session.add(OrderItem(
                name=menu.name, quantity=quantity, price=float(menu.price),
                base_price=float(menu.price), subtotal=line_total,
                order_id=order.id,
            ))
        db.session.flush()

        inventory_result = reserve_inventory_for_order(order)
        if not inventory_result.get("success"):
            db.session.rollback()
            return "Inventory could not be reserved for this order. Please review stock and try again.", 409

        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            app.logger.exception("Manual dashboard order commit failed for business_id=%s", business.id)
            return "The order could not be saved. Please try again.", 500

        n8n_webhook_url = os.environ.get("N8N_WEBHOOK_URL")
        if n8n_webhook_url:
            try:
                requests.post(
                    n8n_webhook_url,
                    json={
                        "event": "order_created", "order_id": order.id,
                        "business_id": business.id, "customer_name": order.customer_name,
                        "customer_phone": order.customer_phone,
                        "delivery_address": order.delivery_address,
                        "delivery_fee": order.delivery_fee,
                        "total_price": order.total_price,
                        "status": order.status, "payment_status": order.payment_status,
                    },
                    timeout=5,
                )
            except Exception:
                app.logger.warning("Optional n8n order-created webhook failed for order_id=%s", order.id)

        flash(f"Order #{order.id} created with {len(final_items)} item(s).", "success")
        return redirect(f"/business/{business.id}/orders")

    # ensure_business_settings() only flushes when it creates a missing row.
    # Persist that first-time default, but avoid committing a read-only GET on
    # every visit; the unnecessary commit adds a DB round-trip and can prolong
    # a pooled transaction while the order form is being rendered.
    if settings_created:
        db.session.commit()

    return render_template(
        "create_order.html", business=business, menu_items=menu_items,
        settings=settings, currency=get_business_currency_symbol(business.id),
    )


# ============================================================
# RESTAURANT ALLERGEN MANAGEMENT
# ============================================================

@app.route(
    "/business/<int:business_id>/allergens",
    methods=["GET", "POST"],
)
def manage_business_allergens(business_id):
    """Manage this restaurant's allergen catalogue and verified menu assessments."""
    if "user_id" not in session:
        return redirect("/login")

    business = Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"],
    ).first()
    if business is None:
        return "Business not found", 404

    if request.method == "POST":
        action = str(request.form.get("action") or "").strip()
        try:
            from services.allergen_safety import (
                create_or_update_allergen,
                set_menu_allergen_assessment,
            )

            if action == "create_allergen":
                name = str(request.form.get("name") or "").strip()
                name_fr = str(request.form.get("name_fr") or "").strip() or None
                code = str(request.form.get("code") or "").strip()
                aliases_raw = str(request.form.get("aliases") or "")
                aliases = [
                    value.strip()
                    for value in re.split(r"[,;\n]+", aliases_raw)
                    if value.strip()
                ]
                create_or_update_allergen(
                    business.id,
                    code,
                    name,
                    name_fr=name_fr,
                    aliases=aliases,
                    active=True,
                    actor_user_id=session["user_id"],
                )
                db.session.commit()
                flash("Allergen saved to this restaurant's catalogue.", "success")

            elif action == "save_assessment":
                try:
                    menu_id = int(request.form.get("menu_id", ""))
                    allergen_id = int(request.form.get("allergen_id", ""))
                except (TypeError, ValueError):
                    return "Select a valid menu item and allergen.", 400

                modifier_name = str(request.form.get("modifier_name") or "").strip() or None
                presence_status = str(request.form.get("presence_status") or "unknown").strip()
                cross_contact_status = str(request.form.get("cross_contact_status") or "unknown").strip()
                verification_source = str(request.form.get("verification_source") or "").strip()
                verification_note = str(request.form.get("verification_note") or "").strip()

                set_menu_allergen_assessment(
                    business.id,
                    menu_id,
                    allergen_id,
                    presence_status=presence_status,
                    cross_contact_status=cross_contact_status,
                    modifier_name=modifier_name,
                    verified_by_user_id=session["user_id"],
                    verification_source=verification_source,
                    verification_note=verification_note,
                    actor_user_id=session["user_id"],
                )
                db.session.commit()
                flash("Allergen assessment saved. The ordering safety checks will use this record.", "success")

            elif action == "toggle_allergen":
                try:
                    allergen_id = int(request.form.get("allergen_id", ""))
                except (TypeError, ValueError):
                    return "Select a valid allergen.", 400
                allergen = Allergen.query.filter_by(
                    id=allergen_id,
                    business_id=business.id,
                ).first()
                if allergen is None:
                    return "Allergen not found.", 404
                before_active = bool(allergen.active)
                allergen.active = not before_active
                from services.allergen_safety import record_allergen_audit_event
                record_allergen_audit_event(
                    business.id,
                    session["user_id"],
                    "allergen_reactivated" if allergen.active else "allergen_archived",
                    "allergen",
                    allergen.id,
                    allergen.name,
                    {"active": before_active},
                    {"active": bool(allergen.active)},
                )
                db.session.commit()
                flash(
                    "Allergen activated." if allergen.active else "Allergen archived. Existing assessments were retained.",
                    "success",
                )
            else:
                return "Unsupported allergen management action.", 400

        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "error")
        except Exception:
            db.session.rollback()
            app.logger.exception(
                "Allergen management action failed (business_id=%s, action=%s).",
                business.id,
                action,
            )
            flash("Could not save allergen information. Please review the fields and try again.", "error")

        return redirect(url_for("manage_business_allergens", business_id=business.id))

    allergens = Allergen.query.filter_by(
        business_id=business.id,
    ).order_by(Allergen.active.desc(), Allergen.name.asc()).all()
    menu_items = Menu.query.filter_by(
        business_id=business.id,
    ).order_by(Menu.category.asc(), Menu.name.asc()).all()
    assessments = MenuAllergenAssessment.query.filter_by(
        business_id=business.id,
    ).all()
    from services.allergen_safety import normalize_modifier_key
    assessment_lookup = {
        (row.menu_id, row.allergen_id, normalize_modifier_key(row.modifier_key)): row
        for row in assessments
    }
    from services.ai.menu_customizations import get_menu_modifiers
    menu_modifiers = {
        menu.id: get_menu_modifiers(menu)
        for menu in menu_items
    }
    from services.allergen_safety import build_allergen_coverage_report
    coverage_report = build_allergen_coverage_report(business.id)
    from models.allergen import AllergenSafetyAuditEvent
    audit_history = AllergenSafetyAuditEvent.query.filter_by(
        business_id=business.id,
    ).order_by(AllergenSafetyAuditEvent.created_at.desc(), AllergenSafetyAuditEvent.id.desc()).limit(50).all()

    return render_template(
        "business_allergens.html",
        business=business,
        allergens=allergens,
        menu_items=menu_items,
        menu_modifiers=menu_modifiers,
        assessment_lookup=assessment_lookup,
        normalize_modifier_key=normalize_modifier_key,
        coverage_report=coverage_report,
        audit_history=audit_history,
    )


# ============================================================
# CREATE MENU ITEM
# ============================================================

@app.route(
    "/business/<int:business_id>/menu/create",
    methods=["GET", "POST"]
)
def create_menu(
    business_id
):

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    business = Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"]
    ).first()

    if not business:

        return "Business not found", 404

    if request.method == "POST":

        from services.ai.menu_customizations import normalize_menu_modifiers_json
        try:
            modifiers_json = normalize_menu_modifiers_json(
                request.form.get("modifiers_json")
            )
        except ValueError as exc:
            return str(exc), 400

        import math
        try:
            menu_price = float(request.form.get("price", ""))
        except (TypeError, ValueError):
            return "Enter a valid menu price.", 400
        if not math.isfinite(menu_price) or menu_price < 0:
            return "Menu price must be a finite, non-negative amount.", 400

        menu = Menu(

            name=request.form.get(
                "name"
            ),

            description=request.form.get(
                "description"
            ),

            price=menu_price,

            category=request.form.get(
                "category"
            ),

            available=True,

            modifiers_json=modifiers_json,

            business_id=business.id
        )

        db.session.add(
            menu
        )

        db.session.commit()

        return redirect(
            f"/business/{business.id}"
        )

    return render_template(
        "create_menu.html",
        business=business
    )


# ============================================================
# EDIT MENU
# ============================================================

@app.route(
    "/menu/<int:menu_id>/edit",
    methods=["GET", "POST"]
)
def edit_menu(
    menu_id
):

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    menu = Menu.query.filter_by(id=menu_id).first_or_404()

    business = Business.query.filter_by(
        id=menu.business_id,
        owner_id=session["user_id"]
    ).first()

    if not business:

        return "Unauthorized", 403

    if request.method == "POST":

        from services.ai.menu_customizations import normalize_menu_modifiers_json
        try:
            menu.modifiers_json = normalize_menu_modifiers_json(
                request.form.get("modifiers_json")
            )
        except ValueError as exc:
            return str(exc), 400

        import math
        try:
            menu_price = float(request.form.get("price", ""))
        except (TypeError, ValueError):
            return "Enter a valid menu price.", 400
        if not math.isfinite(menu_price) or menu_price < 0:
            return "Menu price must be a finite, non-negative amount.", 400

        menu.name = request.form.get(
            "name"
        )

        menu.description = request.form.get(
            "description"
        )

        menu.price = menu_price

        menu.category = request.form.get(
            "category"
        )

        db.session.commit()

        return redirect(
            f"/business/{business.id}"
        )

    return render_template(
        "edit_menu.html",
        menu=menu,
        business=business,
    )


# ============================================================
# DELETE MENU
# ============================================================

@app.route(
    "/menu/<int:menu_id>/delete",
    methods=["POST"],
)
def delete_menu(
    menu_id
):

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    menu = Menu.query.filter_by(id=menu_id).first_or_404()

    business = Business.query.filter_by(
        id=menu.business_id,
        owner_id=session["user_id"]
    ).first()

    if not business:

        return "Unauthorized", 403

    db.session.delete(
        menu
    )

    db.session.commit()

    return redirect(
        f"/business/{business.id}"
    )


# ============================================================
# CUSTOMERS CRM
# ============================================================

@app.route(
    "/business/<int:business_id>/customers",
    methods=["GET", "POST"]
)
def customers(
    business_id
):

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    business = Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"]
    ).first()

    if not business:

        return "Business not found", 404

    if request.method == "POST":

        name = request.form.get(
            "name",
            ""
        ).strip()

        phone = request.form.get(
            "phone",
            ""
        ).strip()

        language = request.form.get(
            "language",
            "English"
        ).strip()

        if not phone:

            return (
                "Phone number is required.",
                400
            )

        customer, created = get_or_create_customer(
            business_id=business.id,
            phone=phone,
            name=name or None,
            language=language,
        )

        db.session.commit()

        if not created:
            return redirect(
                f"/business/{business.id}/customer/{customer.id}"
            )

        return redirect(
            f"/business/{business.id}/customers"
        )

    search = request.args.get(
        "search",
        ""
    ).strip()

    query = Customer.query.filter_by(
        business_id=business.id
    )

    if search:

        query = query.filter(

            db.or_(

                Customer.name.ilike(
                    f"%{search}%"
                ),

                Customer.phone.ilike(
                    f"%{search}%"
                )
            )
        )

    customers_list = (
        query
        .order_by(
            Customer.id.desc()
        )
        .all()
    )

    from sqlalchemy import func, case, and_

    order_stats = db.session.query(

        Order.customer_id,

        func.count(
            Order.id
        ).label(
            "order_count"
        ),

        func.coalesce(
            func.sum(
                db.case(
                    (
                        db.and_(
                            Order.payment_status == PAYMENT_PAID,
                            Order.status != "Cancelled"
                        ),
                        Order.total_price
                    ),
                    else_=0
                )
            ),
            0
        ).label(
            "total_spent"
        ),

        func.max(
            Order.id
        ).label(
            "last_order_id"
        )

    ).filter(

        Order.business_id == business.id

    ).group_by(

        Order.customer_id

    ).all()

    customer_stats = {

        row.customer_id: {

            "orders":
                row.order_count,

            "spent":
                float(
                    row.total_spent or 0
                ),

            "last_order_id":
                row.last_order_id
        }

        for row in order_stats
    }

    total_customers = (
        Customer.query
        .filter_by(
            business_id=business.id
        )
        .count()
    )

    customers_with_orders = len(
        customer_stats
    )

    total_revenue = sum(

        stats["spent"]

        for stats in customer_stats.values()
    )

    return render_template(

        "customers.html",

        business=business,

        customers=customers_list,

        search=search,

        total_customers=total_customers,

        customers_with_orders=customers_with_orders,

        total_revenue=total_revenue,

        customer_stats=customer_stats
    )


# ============================================================
# RESTAURANT SETTINGS
# ============================================================

@app.route(
    "/business/<int:business_id>/settings",
    methods=["GET", "POST"]
)
def business_settings(
    business_id
):
    if "user_id" not in session:
        return redirect("/login")

    business = Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"]
    ).first()

    if not business:
        return "Business not found", 404

    settings = ensure_business_settings(business.id)

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        business_type = request.form.get("business_type", "").strip()

        address = request.form.get("address", "").strip()
        phone = request.form.get("phone", "").strip()
        opening_hours = request.form.get("opening_hours", "").strip()
        delivery_policy = request.form.get("delivery_policy", "").strip()

        currency_code = request.form.get(
            "currency_code", settings.currency_code
        ).strip().upper()

        currency_symbol = request.form.get(
            "currency_symbol", settings.currency_symbol
        ).strip()

        locale = request.form.get(
            "locale", settings.locale
        ).strip().lower()

        tax_rate_raw = request.form.get(
            "tax_rate", str(settings.tax_rate)
        ).strip()

        brand_primary_color = request.form.get(
            "brand_primary_color", settings.brand_primary_color
        ).strip()

        delivery_enabled = request.form.get("delivery_enabled") == "on"
        pickup_enabled = request.form.get("pickup_enabled") == "on"
        minimum_order_raw = request.form.get("minimum_order_amount", "0").strip()
        base_delivery_fee_raw = request.form.get("base_delivery_fee", "0").strip()
        delivery_fee_taxable = request.form.get("delivery_fee_taxable") == "on"
        delivery_zones_text = request.form.get("delivery_zones_text", "").strip()
        prep_time_raw = request.form.get("estimated_prep_time_minutes", "30").strip()
        accepting_orders = request.form.get("accepting_orders") == "on"
        enforce_business_hours = request.form.get("enforce_business_hours") == "on"
        opening_schedule_text = request.form.get("opening_schedule_text", "").strip()
        timezone_name = request.form.get("timezone", settings.timezone or "Africa/Porto-Novo").strip()

        try:
            tax_rate = float(tax_rate_raw or 0)
        except (TypeError, ValueError):
            db.session.rollback()
            return "Tax rate must be a valid number.", 400

        if not name or not business_type:
            db.session.rollback()
            return "Business name and type are required.", 400

        if len(currency_code) != 3 or not currency_code.isalpha():
            db.session.rollback()
            return "Currency code must contain three letters.", 400

        from services.business_config import can_change_business_currency
        currency_change_allowed, currency_change_error = can_change_business_currency(
            business.id,
            currency_code,
        )
        if not currency_change_allowed:
            db.session.rollback()
            return currency_change_error, 409

        if not currency_symbol or len(currency_symbol) > 10:
            db.session.rollback()
            return "Currency symbol is invalid.", 400

        if locale not in {"en", "fr"}:
            db.session.rollback()
            return "Supported locales are English and French.", 400

        if not 0 <= tax_rate <= 100:
            db.session.rollback()
            return "Tax rate must be between 0 and 100.", 400

        from decimal import Decimal, InvalidOperation
        from services.fulfillment_config import parse_delivery_zones
        try:
            minimum_order_amount = Decimal(minimum_order_raw or "0")
            base_delivery_fee = Decimal(base_delivery_fee_raw or "0")
            estimated_prep_time_minutes = int(prep_time_raw or "30")
            parse_delivery_zones(delivery_zones_text)
            from services.fulfillment_config import parse_opening_schedule
            parse_opening_schedule(opening_schedule_text, require_all_days=enforce_business_hours)
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
            ZoneInfo(timezone_name)
        except Exception as exc:
            db.session.rollback()
            return str(exc) or "Fulfilment settings are invalid.", 400

        if (
            not minimum_order_amount.is_finite()
            or minimum_order_amount < 0
            or not base_delivery_fee.is_finite()
            or base_delivery_fee < 0
        ):
            db.session.rollback()
            return "Minimum order and delivery fee must be finite non-negative amounts.", 400

        zone_amounts = [zone["fee"] for zone in parse_delivery_zones(delivery_zones_text)]
        fulfilment_amounts = [minimum_order_amount, base_delivery_fee, *zone_amounts]
        if any(amount != amount.quantize(Decimal("0.01")) for amount in fulfilment_amounts):
            db.session.rollback()
            return f"{currency_code} fulfilment amounts support at most two decimal places.", 400
        if currency_code in {"XOF", "XAF"} and any(
            amount != amount.to_integral_value() for amount in fulfilment_amounts
        ):
            db.session.rollback()
            return f"{currency_code} fulfilment amounts must be whole numbers.", 400

        if not 1 <= estimated_prep_time_minutes <= 1440:
            db.session.rollback()
            return "Preparation time must be between 1 and 1440 minutes.", 400

        if not delivery_enabled and not pickup_enabled:
            db.session.rollback()
            return "At least one fulfilment method must remain enabled.", 400

        if not timezone_name or len(timezone_name) > 64:
            db.session.rollback()
            return "A valid IANA timezone is required.", 400

        if not re.fullmatch(r"#[0-9A-Fa-f]{6}", brand_primary_color):
            db.session.rollback()
            return "Brand color must be a valid six-digit hex color.", 400

        business.name = name
        business.business_type = business_type
        business.address = address or None
        business.phone = phone or None
        business.opening_hours = opening_hours or None
        business.delivery_policy = delivery_policy or None

        settings.currency_code = currency_code
        settings.currency_symbol = currency_symbol
        settings.locale = locale
        settings.tax_enabled = request.form.get("tax_enabled") == "on"
        settings.tax_rate = tax_rate
        settings.tax_inclusive = request.form.get("tax_inclusive") == "on"
        settings.brand_primary_color = brand_primary_color
        settings.delivery_enabled = delivery_enabled
        settings.pickup_enabled = pickup_enabled
        settings.minimum_order_amount = minimum_order_amount
        settings.base_delivery_fee = base_delivery_fee
        settings.delivery_fee_taxable = delivery_fee_taxable
        settings.delivery_zones_text = delivery_zones_text or None
        settings.estimated_prep_time_minutes = estimated_prep_time_minutes
        settings.accepting_orders = accepting_orders
        settings.enforce_business_hours = enforce_business_hours
        settings.opening_schedule_text = opening_schedule_text or None
        settings.timezone = timezone_name

        db.session.commit()

        return redirect(
            f"/business/{business.id}/settings"
        )

    # Persist defaults for businesses created before this feature.
    db.session.commit()

    return render_template(
        "business_settings.html",
        business=business,
        settings=settings
    )


# ============================================================
# CUSTOMER PROFILE
# ============================================================

@app.route(
    "/business/<int:business_id>/customer/<int:customer_id>"
)
def customer_profile(
    business_id,
    customer_id
):

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    business = Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"]
    ).first()

    if not business:

        return "Business not found", 404

    customer = Customer.query.filter_by(
        id=customer_id,
        business_id=business.id
    ).first()

    if not customer:

        return "Customer not found", 404

    orders = (

        Order.query
        .filter_by(
            customer_id=customer.id,
            business_id=business.id
        )
        .order_by(
            Order.id.desc()
        )
        .limit(20)
        .all()
    )

    total_orders = (
        Order.query
        .filter_by(
            customer_id=customer.id,
            business_id=business.id
        )
        .count()
    )

    from sqlalchemy import func

    total_spent = db.session.query(

        func.coalesce(

            func.sum(

                db.case(
                    (
                        db.and_(
                            Order.payment_status == PAYMENT_PAID,
                            Order.status != "Cancelled"
                        ),
                        Order.total_price
                    ),
                    else_=0
                )
            ),

            0
        )

    ).filter(

        Order.customer_id == customer.id,

        Order.business_id == business.id

    ).scalar()

    conversations = (

        Conversation.query
        .filter_by(
            customer_id=customer.id
        )
        .order_by(
            Conversation.id.desc()
        )
        .limit(20)
        .all()
    )

    total_conversations = (
        Conversation.query
        .filter_by(
            customer_id=customer.id
        )
        .count()
    )

    latest_order = (
        orders[0]
        if orders
        else None
    )

    latest_conversation = (

        conversations[0]

        if conversations

        else None
    )

    return render_template(

        "customer_profile.html",

        business=business,

        customer=customer,

        orders=orders,

        conversations=conversations,

        total_orders=total_orders,

        total_spent=float(
            total_spent or 0
        ),

        total_conversations=total_conversations,

        latest_order=latest_order,

        latest_conversation=latest_conversation
    )


# ============================================================
# AI PLAYGROUND
# ============================================================

@app.route(
    "/business/<int:business_id>/ai",
    methods=["GET"]
)
def ai_playground(business_id):
    if "user_id" not in session:
        return redirect("/login")

    business = Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"]
    ).first()

    if not business:
        return "Business not found", 404

    # Use the same private test identity as the playground API.
    customer_phone = (
        f"BOTIFY-PLAYGROUND-{session['user_id']}-{business.id}"
    )

    customer = Customer.query.filter_by(
        phone=customer_phone,
        business_id=business.id
    ).first()

    conversations = []

    if customer:
        latest_conversations = (
            Conversation.query
            .filter_by(customer_id=customer.id)
            .order_by(Conversation.id.desc())
            .limit(12)
            .all()
        )

        # Display oldest first so the conversation reads naturally.
        conversations = list(reversed(latest_conversations))

    return render_template(
        "ai_playground.html",
        business=business,
        customer=customer,
        conversations=conversations
    )



# ============================================================
# AI ORDER CREATOR
# ============================================================

@app.route(
    "/business/<int:business_id>/ai-order",
    methods=["GET", "POST"]
)
def ai_order(
    business_id
):

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    business = Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"]
    ).first()

    if not business:

        return "Business not found.", 404

    result = None

    phone = ""

    message = ""

    if request.method == "POST":

        action = request.form.get(
            "action",
            "generate"
        )

        # ====================================================
        # GENERATE ORDER
        # ====================================================

        if action == "generate":

            phone = request.form.get(
                "phone",
                ""
            ).strip()

            message = request.form.get(
                "message",
                ""
            ).strip()

            if not phone or not message:

                result = {
                    "error":
                        "Please enter the customer phone and message."
                }

            else:

                try:

                    extracted = extract_order(

                        business.id,

                        message
                    )

                    if not extracted.get(
                        "items"
                    ):

                        result = {

                            "error": (
                                "I couldn't find any available "
                                "menu items in that request."
                            )
                        }

                    else:

                        from services.order_pricing import (
                            calculate_totals,
                            get_pricing_snapshot,
                        )
                        pricing_snapshot = get_pricing_snapshot(business.id)
                        preview_pricing = calculate_totals(
                            extracted["total"],
                            pricing_snapshot,
                        )

                        result = {
                            "order": extracted,
                            "total": preview_pricing["total_price"],
                            "items_subtotal": preview_pricing["items_subtotal"],
                            "tax_amount": preview_pricing["tax_amount"],
                            "tax_rate": preview_pricing["tax_rate"],
                            "tax_enabled": preview_pricing["tax_enabled"],
                            "tax_inclusive": preview_pricing["tax_inclusive"],
                            "currency": preview_pricing["currency_symbol"],
                            "currency_code": preview_pricing["currency_code"],
                            "restaurant": business.name,

                            "phone":
                                phone,

                            "message":
                                message,

                            "confirmed":
                                False
                        }

                        session[
                            "pending_ai_order"
                        ] = {

                            "business_id":
                                business.id,

                            "phone":
                                phone,

                            "message":
                                message,

                            "items":
                                extracted["items"],

                            "total": preview_pricing["total_price"],
                            "items_subtotal": preview_pricing["items_subtotal"],
                            "pricing_snapshot": pricing_snapshot,
                            "pricing": preview_pricing,
                        }

                        session.modified = True

                except Exception as e:

                    result = {

                        "error":
                            f"Unable to generate order: {str(e)}"
                    }

        # ====================================================
        # CONFIRM ORDER
        # ====================================================

        elif action == "confirm":

            pending = session.get(
                "pending_ai_order"
            )

            if not pending:

                result = {

                    "error":
                        "No pending order to confirm."
                }

            elif (
                pending.get(
                    "business_id"
                )
                != business.id
            ):

                result = {

                    "error":
                        "This order does not belong to this business."
                }

            else:

                try:

                    phone = pending[
                        "phone"
                    ]

                    customer, _customer_created = get_or_create_customer(
                        business_id=business.id,
                        phone=phone,
                        name="New Customer",
                        language="English",
                    )

                    # ========================================
                    # RE-CALCULATE FROM REAL MENU
                    # ========================================

                    final_items = []

                    final_total = 0

                    for item in pending[
                        "items"
                    ]:

                        menu = Menu.query.filter(

                            Menu.business_id
                            == business.id,

                            Menu.name
                            == item["name"],

                            Menu.available
                            == True

                        ).first()

                        if not menu:

                            continue

                        quantity = int(
                            item["quantity"]
                        )

                        from services.ai.menu_customizations import validate_requested_customizations
                        customization = validate_requested_customizations(
                            menu,
                            requested_modifiers=item.get("modifiers"),
                            special_instructions=item.get("special_instructions"),
                        )
                        if customization["unmatched"]:
                            raise ValueError(
                                "One or more requested add-ons are no longer available: "
                                + ", ".join(customization["unmatched"])
                            )

                        unit_price = float(customization["price"])
                        subtotal = unit_price * quantity

                        final_items.append({
                            "name": menu.name,
                            "quantity": quantity,
                            "price": unit_price,
                            "base_price": float(customization["base_price"]),
                            "modifiers": customization["modifiers"],
                            "special_instructions": customization["special_instructions"],
                            "subtotal": subtotal,
                        })

                        final_total += subtotal

                    if not final_items:

                        db.session.rollback()

                        result = {

                            "error": (
                                "The menu items in this order "
                                "are no longer available."
                            )
                        }

                    else:

                        # ====================================
                        # CREATE ORDER
                        # ====================================

                        from services.order_pricing import (
                            apply_pricing_snapshot,
                            calculate_totals,
                            get_pricing_snapshot,
                        )
                        pricing_snapshot = pending.get("pricing_snapshot") or get_pricing_snapshot(business.id)
                        pricing = calculate_totals(final_total, pricing_snapshot)

                        order = Order(
                            customer_name=customer.name,
                            customer_phone=customer.phone,
                            delivery_address="Unknown",
                            total_price=pricing["total_price"],

                            status=
                                "Pending",

                            # IMPORTANT:
                            # Customer confirmation is NOT
                            # payment.
                            payment_status=
                                PAYMENT_UNPAID,

                            paid_at=
                                None,

                            payment_method=
                                None,

                            payment_transaction_id=
                                None,

                            business_id=
                                business.id,

                            customer_id=customer.id
                        )
                        apply_pricing_snapshot(
                            order,
                            final_total,
                            snapshot=pricing_snapshot,
                        )

                        db.session.add(
                            order
                        )

                        db.session.flush()

                        # ====================================
                        # CREATE ORDER ITEMS
                        # ====================================

                        for item in final_items:

                            order_item = OrderItem(
                                name=item["name"],
                                quantity=item["quantity"],
                                price=item["price"],
                                subtotal=item["subtotal"],
                                base_price=item.get("base_price", item["price"]),
                                modifiers_json=json.dumps(
                                    item.get("modifiers") or [],
                                    ensure_ascii=False,
                                ),
                                special_instructions=item.get("special_instructions") or None,
                                order_id=order.id,
                            )

                            db.session.add(
                                order_item
                            )

                        # ====================================
                        # RESERVE INVENTORY
                        # ====================================

                        inventory_result = (
                            reserve_inventory_for_order(order)
                        )

                        if not inventory_result["success"]:

                            db.session.rollback()

                            result = {
                                "error": (
                                    "This order cannot be confirmed "
                                    "because one or more ingredients "
                                    "are no longer available."
                                )
                            }

                        else:

                            db.session.commit()

                            session.pop(
                                "pending_ai_order",
                            None
                            )

                            result = {

                                "confirmed":
                                    True,

                                "order_id":
                                    order.id,

                                "restaurant":
                                    business.name,

                                "phone":
                                    customer.phone,

                                "items":
                                    final_items,

                                "total": pricing["total_price"],
                                "items_subtotal": pricing["items_subtotal"],
                                "tax_amount": pricing["tax_amount"],
                                "tax_rate": pricing["tax_rate"],
                                "tax_inclusive": pricing["tax_inclusive"],
                                "currency": pricing["currency_symbol"],
                                "currency_code": pricing["currency_code"],

                                "payment_status":
                                    PAYMENT_UNPAID
                            }

                except Exception as e:

                    db.session.rollback()

                    result = {

                        "error":
                            (
                                "Unable to confirm order: "
                                f"{str(e)}"
                            )
                    }

    pending = session.get(
        "pending_ai_order"
    )

    if pending and not result:

        result = {

            "order": {

                "items":
                    pending["items"],

                "total":
                    pending["total"]
            },

            "total": pending["total"],
            "items_subtotal": pending.get("items_subtotal", pending["total"]),
            "tax_amount": (pending.get("pricing") or {}).get("tax_amount", 0),
            "tax_rate": (pending.get("pricing") or {}).get("tax_rate", 0),
            "tax_enabled": (pending.get("pricing") or {}).get("tax_enabled", False),
            "tax_inclusive": (pending.get("pricing") or {}).get("tax_inclusive", False),
            "currency": (pending.get("pricing") or {}).get("currency_symbol", get_business_currency_symbol(business.id)),
            "currency_code": (pending.get("pricing") or {}).get("currency_code"),

            "restaurant":
                business.name,

            "phone":
                pending["phone"],

            "message":
                pending["message"],

            "confirmed":
                False
        }

        phone = pending[
            "phone"
        ]

        message = pending[
            "message"
        ]

    return render_template(

        "ai_order.html",

        business=business,

        result=result,

        phone=phone,

        message=message
    )


# ============================================================
# AI ORDER MODIFICATION
# ============================================================

@app.route(
    "/business/<int:business_id>/ai-order/modify",
    methods=["POST"]
)
def ai_order_modify(
    business_id
):

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    business = Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"]
    ).first()

    if not business:

        return "Business not found", 404

    phone = request.form.get(
        "phone",
        ""
    ).strip()

    message = request.form.get(
        "message",
        ""
    ).strip()

    if not phone or not message:

        return {

            "success": False,

            "message": (
                "Customer phone and message "
                "are required."
            )

        }, 400

    customer = Customer.query.filter_by(

        phone=phone,

        business_id=business.id

    ).first()

    if not customer:

        return {

            "success": False,

            "message":
                "Customer not found."

        }, 404

    order = (

        Order.query

        .filter(

            Order.customer_id
            == customer.id,

            Order.business_id
            == business.id,

            Order.status.in_([
                "Pending",
                "Preparing"
            ])
        )

        .order_by(
            Order.id.desc()
        )

        .first()
    )

    if not order:

        return {

            "success": False,

            "message": (
                "No active order was found "
                "for this customer."
            )

        }, 404

    try:

        command = interpret_order_request(
            message,
            order
        )

    except Exception as e:

        return {

            "success": False,

            "message": (
                f"AI interpretation failed: {str(e)}"
            )

        }, 500

    if command.get(
        "action"
    ) == "unknown":

        return {

            "success": False,

            "message": (
                "I couldn't understand the "
                "requested order change."
            ),

            "command":
                command

        }, 400

    try:

        result = execute_order_action(

            business.id,

            order,

            command
        )

        result[
            "order_id"
        ] = order.id

        return result

    except Exception as e:

        db.session.rollback()

        return {

            "success": False,

            "message": (
                f"Unable to modify order: {str(e)}"
            )

        }, 500


# ============================================================
# UNIFIED AI AGENT API
# ============================================================

@app.route(
    "/api/agent/chat",
    methods=["POST"]
)
def agent_chat():

    if "user_id" not in session:

        return {

            "success": False,

            "error":
                "Unauthorized"

        }, 401

    data = request.get_json(
        silent=True
    )

    if not isinstance(
        data,
        dict
    ):

        return {

            "success": False,

            "error":
                "Invalid JSON request."

        }, 400

    business_id = data.get(
        "business_id"
    )

    phone = str(
        data.get(
            "phone",
            ""
        )
    ).strip()

    message = str(
        data.get(
            "message",
            ""
        )
    ).strip()

    if not business_id:

        return {

            "success": False,

            "error":
                "business_id is required."

        }, 400

    if not phone:

        return {

            "success": False,

            "error":
                "phone is required."

        }, 400

    if not message:

        return {

            "success": False,

            "error":
                "message is required."

        }, 400

    try:

        business_id = int(
            business_id
        )

    except (
        TypeError,
        ValueError
    ):

        return {

            "success": False,

            "error":
                "Invalid business_id."

        }, 400

    business = Business.query.filter_by(

        id=business_id,

        owner_id=session["user_id"]

    ).first()

    if not business:

        return {

            "success": False,

            "error":
                "Business not found."

        }, 404

    customer, created = get_or_create_customer(
        business_id=business.id,
        phone=phone,
        name="New Customer",
        language="English",
    )

    if created:
        db.session.commit()

    # ========================================================
    # DETECT CUSTOMER LANGUAGE FROM CURRENT MESSAGE
    # ========================================================

    detected_language = detect_customer_language(
        message,
        fallback=customer.language or "English"
    )

    language = detected_language

    if customer.language != detected_language:

        customer.language = detected_language

        db.session.commit()

    previous_conversations = (

        Conversation.query
        .filter_by(
            customer_id=customer.id
        )
        .order_by(
            Conversation.id.desc()
        )
        .limit(12)
        .all()
    )

    history = [

        {
            "message":
                chat.message,

            "response":
                chat.response
        }

        for chat in reversed(
            previous_conversations
        )
    ]

    try:

        result = run_agent(

            business.id,

            customer.phone,

            message,

            language,

            history,

            customer=customer,
        )

    except Exception:

        db.session.rollback()

        app.logger.exception(
            "Unified AI agent failed."
        )

        return {

            "success": False,

            "error": (
                "The AI agent could not "
                "process the request."
            )

        }, 500

    if not isinstance(
        result,
        dict
    ):

        return {

            "success": False,

            "error":
                "Invalid agent response."

        }, 500

    response_message = result.get(
        "message"
    )

    if response_message:

        conversation = Conversation(

            customer_id=customer.id,

            message=message,

            response=response_message
        )

        db.session.add(
            conversation
        )

        db.session.commit()

        return {
            "success": True,
            "type": result.get(
                "type",
                "response"
            ),
            "message": response_message,
            "action": result.get("action"),
            "business_id": business.id,
            "customer": {
                "id": customer.id,
                "name": customer.name,
                "phone": customer.phone,
                "language": customer.language
            }
        }



# ============================================================
# DEVELOPER AI PLAYGROUND API
# ============================================================

@app.route(
    "/api/agent/playground",
    methods=["POST"]
)
def agent_playground_chat(business_id_override=None):

    if "user_id" not in session:
        return {
            "success": False,
            "error": "Unauthorized",
        }, 401

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return {
            "success": False,
            "error": "Invalid JSON request.",
        }, 400

    if business_id_override is not None:
        business_id = int(business_id_override)
    else:
        try:
            business_id = int(data.get("business_id"))
        except (TypeError, ValueError):
            return {
                "success": False,
                "error": "Invalid business_id.",
            }, 400

    message = str(data.get("message") or "").strip()

    if not message:
        return {
            "success": False,
            "error": "Message is required.",
        }, 400

    if len(message) > 2000:
        return {
            "success": False,
            "error": "Message is too long. Maximum: 2000 characters.",
        }, 400

    business = Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"],
    ).first()

    if not business:
        return {
            "success": False,
            "error": "Business not found.",
        }, 404

    # A stable, internal-only identity for this owner's playground.
    # It is deliberately not a real WhatsApp phone number.
    playground_phone = (
        f"BOTIFY-PLAYGROUND-{session['user_id']}-{business.id}"
    )

    try:
        customer, _customer_created = get_or_create_customer(
            business_id=business.id,
            phone=playground_phone,
            name="Botify Playground Test Customer",
            language="English",
        )

        language = detect_customer_language(
            message,
            fallback=customer.language or "English",
        )

        customer.language = language

        previous_conversations = (
            Conversation.query
            .filter_by(customer_id=customer.id)
            .order_by(Conversation.id.desc())
            .limit(12)
            .all()
        )

        history = [
            {
                "message": chat.message,
                "response": chat.response,
            }
            for chat in reversed(previous_conversations)
        ]

        # Disable every guarded order mutation only for this
        # synchronous playground request. Always restore the
        # previous context, including when the agent raises.
        permission_token = ORDER_MUTATIONS_ALLOWED.set(False)

        try:
            result = run_agent(
                business.id,
                customer.phone,
                message,
                language,
                history,
                customer=customer,
            )
        finally:
            ORDER_MUTATIONS_ALLOWED.reset(permission_token)

        if not isinstance(result, dict):
            db.session.rollback()
            return {
                "success": False,
                "error": "Invalid agent response.",
            }, 500

        response_message = (
            result.get("message")
            or result.get("response")
        )

        if not response_message:
            if result.get("type") == "frontend_action":
                response_message = "The assistant requested a navigation action."
            else:
                response_message = (
                    "The agent completed the request without a text response."
                )

        conversation = Conversation(
            customer_id=customer.id,
            message=message,
            response=response_message,
        )

        db.session.add(conversation)
        db.session.commit()

        return {
            "success": True,
            "mode": "playground",
            "type": result.get("type", "response"),
            "message": response_message,
            "action": result.get("action"),
            "order_actions_enabled": False,
            "customer": {
                "name": "Botify Playground Test Customer",
                "language": customer.language,
                "is_test": True,
            },
        }

    except Exception:
        db.session.rollback()

        app.logger.exception(
            "Developer AI playground request failed."
        )

        return {
            "success": False,
            "error": "The AI playground could not process this request.",
        }, 500


WHATSAPP_HUMAN_PENDING = object()


def customer_has_human_takeover(business_id, phone):
    """Return whether this exact tenant/customer pair is in staff mode."""
    customer = Customer.query.filter_by(
        business_id=business_id,
        phone=str(phone or "").strip(),
    ).first()
    return bool(customer and customer.human_takeover)


def queue_whatsapp_message_for_human(
    business_id,
    from_phone,
    message_text,
    contact_name,
    message_id,
):
    """Persist an inbound message for staff without invoking the AI agent."""
    customer, _created = get_or_create_customer(
        business_id=business_id,
        phone=from_phone,
        name=contact_name or "New Customer",
        language="English",
    )
    record = (
        WhatsAppMessage.query
        .filter_by(message_id=str(message_id), business_id=business_id)
        .with_for_update()
        .first()
    )
    if record is None:
        raise RuntimeError("WhatsApp message claim is missing for human handoff.")

    existing = Conversation.query.filter_by(
        whatsapp_message_id=str(message_id),
        customer_id=customer.id,
    ).first()
    if existing is None:
        db.session.add(Conversation(
            customer_id=customer.id,
            message=(message_text or "[Message received]").strip(),
            response="",
            response_source="human_pending",
            whatsapp_message_id=str(message_id),
        ))

    from services.whatsapp_lease import current_owner_token
    owner_token = current_owner_token()
    if owner_token and record.owner_token != owner_token:
        raise RuntimeError("WhatsApp message lease was lost before human handoff.")
    record.status = "human_pending"
    record.response_text = None
    record.last_error = None
    record.owner_token = None
    record.lease_expires_at = None
    record.updated_at = datetime.now(timezone.utc)
    db.session.commit()
    app.logger.info(
        "WhatsApp message queued for human supervision (business_id=%s message_id=%s).",
        business_id,
        message_id,
    )
    return WHATSAPP_HUMAN_PENDING


def process_whatsapp_image_async(
    business_id,
    from_phone,
    media_id,
    caption,
    contact_name,
    message_id,
):
    """
    Download and analyze a WhatsApp image, then pass the
    result into the central restaurant agent.
    """

    with app.app_context():

        try:
            if customer_has_human_takeover(business_id, from_phone):
                human_message = "[Photo received]"
                if caption and caption.strip():
                    human_message += " " + caption.strip()
                return queue_whatsapp_message_for_human(
                    business_id, from_phone, human_message, contact_name, message_id
                )

            app.logger.info(
                "[ASYNC IMAGE] Starting image processing (message_id=%s).",
                message_id,
            )

            image_bytes, mime_type = (
                download_whatsapp_image(
                    media_id
                )
            )

            import base64

            image_data_url = (
                "data:"
                f"{mime_type};base64,"
                f"{base64.b64encode(image_bytes).decode('utf-8')}"
            )

            vision_prompt = """
You are analyzing a photo sent to a restaurant AI assistant.

Return concise visual context that can help the restaurant assistant
understand why the customer may have sent the image.

Focus only on clearly visible information:
- Is this food or a meal?
- Is it a restaurant dish, packaged order, drink, or another
  restaurant-related image?
- Describe broad visible characteristics only.
- Mention an obvious visible quality/problem only when it is
  genuinely visible.

Do NOT:
- guess the exact dish name unless it is clearly identifiable;
- guess ingredients that cannot be clearly seen;
- guess taste, freshness, temperature, or safety;
- guess prices;
- guess the customer's feelings;
- claim something is wrong unless it is visually evident.

Return only concise visual context.
"""

            from services.ai.provider import get_provider
            provider = get_provider()

            image_context = provider.analyze_image(
                image_data_url,
                vision_prompt,
                max_tokens=180,
            )

            customer_message = (
                caption.strip()
                if caption
                and caption.strip()
                else "Customer sent a photo."
            )

            process_whatsapp_message_async(
                business_id,
                from_phone,
                customer_message,
                contact_name,
                message_id,
                image_context=image_context,
            )

        except Exception:
            db.session.rollback()
            app.logger.exception(
                "[ASYNC IMAGE] Processing failed (message_id=%s).",
                message_id,
            )
            raise


def process_whatsapp_audio_async(
    business_id,
    from_phone,
    media_id,
    contact_name,
    message_id,
):

    with app.app_context():

        try:
            if customer_has_human_takeover(business_id, from_phone):
                return queue_whatsapp_message_for_human(
                    business_id, from_phone, "[Voice note received]", contact_name, message_id
                )

            app.logger.info(
                "[ASYNC AUDIO] Starting transcription (message_id=%s).",
                message_id,
            )

            text_body = process_whatsapp_audio(
                media_id
            )

            if not text_body:

                raise RuntimeError(
                    "WhatsApp audio transcription returned empty text."
                )

            process_whatsapp_message_async(
                business_id,
                from_phone,
                text_body,
                contact_name,
                message_id
            )

        except Exception:
            db.session.rollback()
            app.logger.exception(
                "[ASYNC AUDIO] Processing failed (message_id=%s).",
                message_id,
            )
            raise

# ============================================================
# FAST WHATSAPP RESPONSE PATH
# ============================================================

def fast_whatsapp_response(
    business_id,
    phone,
    message,
):
    """
    Handle deterministic, high-frequency WhatsApp messages without
    loading conversation history or running the full AI agent.

    Returns:
        dict | None
    """

    from services.ai.agent import (
        CUSTOMER_LANGUAGE,
        clean_text,
        normalize_text,
        detect_customer_language,
        customer_response,
        classify_message_fast,
        update_pending_order_quantity,
        modify_pending_order,
    )

    message = clean_text(message)

    if not message:
        return None

    normalized = normalize_text(message)

    # --------------------------------------------------------
    # FAST LANGUAGE DETECTION
    # --------------------------------------------------------

    language = detect_customer_language(
        message,
        fallback="English",
    )

    CUSTOMER_LANGUAGE.set(language)

    # --------------------------------------------------------
    # FAST GREETINGS
    # --------------------------------------------------------

    greeting_responses = {
        "English": {
            "hi": "Hi! How can I help you today?",
            "hello": "Hello! How can I help you today?",
            "hey": "Hey! How can I help you today?",
            "good morning": "Good morning! How can I help you today?",
            "good afternoon": "Good afternoon! How can I help you today?",
            "good evening": "Good evening! How can I help you today?",
        },
        "French": {
            "bonjour": "Bonjour ! Comment puis-je vous aider ?",
            "bonsoir": "Bonsoir ! Comment puis-je vous aider ?",
            "salut": "Salut ! Comment puis-je vous aider ?",
        },
        "Spanish": {
            "hola": "¡Hola! ¿Cómo puedo ayudarte?",
        },
        "Portuguese": {
            "olá": "Olá! Como posso ajudá-lo?",
        },
        "Italian": {
            "ciao": "Ciao! Come posso aiutarti?",
        },
        "German": {
            "hallo": "Hallo! Wie kann ich Ihnen helfen?",
        },
    }

    response = (
        greeting_responses
        .get(language, greeting_responses["English"])
        .get(normalized)
    )

    if response:
        return {
            "type": "response",
            "message": customer_response(
                response,
                message,
            ),
        }

    # --------------------------------------------------------
    # FAST QUANTITY-CHANGE DETECTION
    # --------------------------------------------------------
    #
    # Only call the database-backed quantity handler when the
    # message actually looks like a quantity update.

    quantity_pattern = re.compile(
        r"^(?:"
        r"make(?:\s+it|\s+that|\s+the)?|"
        r"change(?:\s+it|\s+the)?(?:\s+to)?|"
        r"set(?:\s+the)?|"
        r"actually\s+make(?:\s+it|\s+that|\s+the)?|"
        r"actually\s+change(?:\s+it|\s+the)?(?:\s+to)?|"
        r"actually\s+set(?:\s+the)?|"
        r"mets(?:\s+en)?|"
        r"met"
        r")\s+.+\s+"
        r"(?:\d+|one|two|three|four|five)"
        r"(?:\s+please)?$"
    )

    quantity_only_pattern = re.compile(
        r"^(?:"
        r"make\s+(?:it|that)|"
        r"change\s+it(?:\s+to)?|"
        r"set"
        r")\s+"
        r"(?:\d+|one|two|three|four|five)"
        r"(?:\s+please)?$"
    )

    looks_like_quantity_update = (
        bool(quantity_pattern.fullmatch(normalized))
        or bool(quantity_only_pattern.fullmatch(normalized))
    )

    if looks_like_quantity_update:

        result = update_pending_order_quantity(
            business_id,
            phone,
            message,
        )

        if result:
            return result

    # --------------------------------------------------------
    # FAST PENDING-ORDER MODIFICATION
    # --------------------------------------------------------
    #
    # "add", "remove", and similar modifications are already
    # classified locally. Try the existing pending-order handler
    # without invoking Groq.

    classification = classify_message_fast(
        message
    )

    if classification == "modify_order":

        result = modify_pending_order(
            business_id,
            phone,
            message,
            language,
        )

        if result is not None:
            return result

    return None


def save_fast_whatsapp_conversation(
    business_id,
    phone,
    message,
    response_message,
    customer_name=None,
    message_id=None,
):
    """
    Persist the fast-path conversation before attempting delivery.
    The durable WhatsApp message record stores the exact reply separately.
    """

    try:

        customer, _customer_created = get_or_create_customer(
            business_id=business_id,
            phone=phone,
            name=customer_name or "New Customer",
            language="English",
        )

        conversation = Conversation(
            customer_id=customer.id,
            message=message,
            response=response_message,
        )

        from services.turn_idempotency import add_conversation_once
        from services.whatsapp_lease import current_whatsapp_message_id
        add_conversation_once(
            conversation, message_id or current_whatsapp_message_id()
        )
        db.session.commit()

    except Exception:

        db.session.rollback()

        app.logger.exception(
            "[FAST] Conversation persistence failed."
        )
        raise


# ============================================================
# WHATSAPP MESSAGE RESPONSE OUTBOX
# ============================================================

class WhatsAppDeliveryError(RuntimeError):
    """Raised when a persisted WhatsApp reply cannot be delivered."""


def store_whatsapp_response(message_id, response_text):
    """Persist a customer-facing reply before making the external API call."""
    response_text = (response_text or "").strip()
    if not response_text:
        raise ValueError("WhatsApp response is empty.")

    record = (
        WhatsAppMessage.query
        .filter_by(message_id=str(message_id))
        .with_for_update()
        .first()
    )
    if record is None:
        raise RuntimeError("WhatsApp message claim is missing.")

    if record.status == "completed":
        return record

    from services.whatsapp_lease import current_owner_token
    owner_token = current_owner_token()
    if record.owner_token or owner_token:
        if not owner_token or record.owner_token != owner_token:
            raise RuntimeError("WhatsApp message lease was lost before response persistence.")

    record.response_text = response_text
    record.status = "delivery_pending"
    record.updated_at = datetime.now(timezone.utc)
    record.last_error = None
    db.session.commit()
    return record


def deliver_whatsapp_response(message_id, max_attempts=3):
    """
    Deliver the previously persisted reply.

    This function never runs the AI agent. It is safe to call again after
    a timeout or a provider webhook retry because the response is durable.
    """
    with app.app_context():
        record = (
            WhatsAppMessage.query
            .filter_by(message_id=str(message_id))
            .with_for_update()
            .first()
        )
        if record is None or not record.response_text:
            raise RuntimeError("No persisted WhatsApp response is available.")

        if record.status == "completed":
            return True

        from services.whatsapp_lease import current_owner_token
        owner_token = current_owner_token()
        if record.owner_token or owner_token:
            if not owner_token or record.owner_token != owner_token:
                raise RuntimeError("WhatsApp message lease was lost before delivery.")

        if not record.from_phone or not record.business_id:
            raise RuntimeError("WhatsApp delivery destination is incomplete.")

        # A short database-backed lease prevents two app instances from
        # sending the same pending reply concurrently.
        record.status = "delivering"
        record.updated_at = datetime.now(timezone.utc)
        db.session.commit()

        for attempt in range(max(1, int(max_attempts))):
            record.delivery_attempts = int(record.delivery_attempts or 0) + 1
            record.updated_at = datetime.now(timezone.utc)
            db.session.commit()

            send_result = send_whatsapp_message(
                record.business_id,
                record.from_phone,
                record.response_text,
                str(message_id),
            )
            if send_result:
                from services.whatsapp_lease import current_owner_token
                owner_token = current_owner_token()
                if record.owner_token or owner_token:
                    if not owner_token or record.owner_token != owner_token:
                        raise RuntimeError("WhatsApp message lease was lost before delivery finalization.")
                provider_message_id = (
                    send_result.get("provider_message_id")
                    if isinstance(send_result, dict)
                    else None
                )
                if provider_message_id:
                    if (
                        record.provider_message_id
                        and record.provider_message_id != str(provider_message_id)
                    ):
                        raise RuntimeError(
                            "WhatsApp provider message ID conflicts with its delivery callback."
                        )
                    record.provider_message_id = str(provider_message_id)
                if not record.delivery_status:
                    record.delivery_status = "sent"
                    record.delivery_status_at = datetime.now(timezone.utc)
                record.status = "completed"
                record.completed_at = datetime.now(timezone.utc)
                record.updated_at = record.completed_at
                record.last_error = None
                record.owner_token = None
                record.lease_expires_at = None
                Conversation.query.filter_by(
                    whatsapp_message_id=str(message_id),
                    response_source="human_delivery_pending",
                ).update(
                    {"response_source": "human"},
                    synchronize_session=False,
                )
                db.session.commit()
                return True

            record.status = "delivery_pending"
            record.last_error = "Meta WhatsApp delivery attempt failed."
            record.updated_at = datetime.now(timezone.utc)
            db.session.commit()

            if attempt + 1 < max_attempts:
                time.sleep(min(2 ** attempt, 4))

        raise WhatsAppDeliveryError(
            f"WhatsApp delivery remains pending for message {message_id}."
        )


def retry_pending_whatsapp_deliveries(limit=25):
    """
    Retry persisted replies without invoking the AI agent.

    Safe to call from a scheduled worker. The database-backed delivery
    lease prevents multiple app instances from retrying the same row.
    """
    limit = max(1, min(int(limit), 200))
    with app.app_context():
        stale_cutoff = datetime.now(timezone.utc) - timedelta(
            seconds=WHATSAPP_MESSAGE_STALE_SECONDS
        )
        candidates = (
            WhatsAppMessage.query
            .filter(
                WhatsAppMessage.response_text.isnot(None),
                or_(
                    WhatsAppMessage.status == "delivery_pending",
                    and_(
                        WhatsAppMessage.status == "delivering",
                        WhatsAppMessage.updated_at <= stale_cutoff,
                    ),
                ),
            )
            .order_by(WhatsAppMessage.updated_at.asc())
            .limit(limit)
            .all()
        )
        message_rows = [
            (row.message_id, row.business_id, row.from_phone)
            for row in candidates
        ]

        delivered = 0
        skipped = 0
        failed = 0

        for message_id, business_id, from_phone in message_rows:
            if claim_whatsapp_message(
                message_id,
                business_id,
                from_phone,
            ) is not True:
                skipped += 1
                continue

            try:
                result = run_whatsapp_idempotent_worker(
                    lambda: True,
                    message_id,
                )
                if result is not None:
                    delivered += 1
                else:
                    failed += 1
            except Exception:
                failed += 1
                app.logger.exception(
                    "Scheduled WhatsApp delivery retry failed (message_id=%s).",
                    message_id,
                )

        return {
            "checked": len(message_rows),
            "delivered": delivered,
            "skipped": skipped,
            "failed": failed,
        }


# ============================================================
# WHATSAPP WEBHOOK
# ============================================================

def process_whatsapp_message_async(
    business_id,
    from_phone,
    text_body,
    contact_name,
    message_id,
    image_context=None,
):
    with app.app_context():
        try:
            existing = (
                WhatsAppMessage.query
                .filter_by(message_id=str(message_id))
                .first()
            )
            if existing and existing.response_text:
                return deliver_whatsapp_response(message_id)

            from services.ai.human_escalation import detect_human_escalation

            escalation_reason = detect_human_escalation(text_body)
            if escalation_reason:
                escalation_customer, _created = get_or_create_customer(
                    business_id=business_id,
                    phone=from_phone,
                    name=contact_name or "New Customer",
                    language="English",
                )
                escalation_customer.human_takeover = True
                escalation_customer.human_takeover_updated_at = datetime.now(timezone.utc)
                escalation_customer.human_takeover_updated_by = None
                db.session.commit()
                app.logger.warning(
                    "WhatsApp message automatically escalated to staff (business_id=%s reason=%s).",
                    business_id,
                    escalation_reason,
                )
                return queue_whatsapp_message_for_human(
                    business_id,
                    from_phone,
                    text_body,
                    contact_name,
                    message_id,
                )

            if customer_has_human_takeover(business_id, from_phone):
                return queue_whatsapp_message_for_human(
                    business_id,
                    from_phone,
                    text_body,
                    contact_name,
                    message_id,
                )

            business = type(
                "WhatsAppBusinessRef",
                (),
                {"id": business_id},
            )()

            fast_start = time.perf_counter()
            fast_result = fast_whatsapp_response(
                business_id,
                from_phone,
                text_body,
            )
            fast_elapsed = time.perf_counter() - fast_start

            if fast_result is not None:
                reply_text = (
                    fast_result.get("message")
                    or fast_result.get("response")
                    or ""
                )
                if not reply_text:
                    raise RuntimeError("Fast WhatsApp handler returned no response.")

                save_start = time.perf_counter()
                save_fast_whatsapp_conversation(
                    business_id=business_id,
                    phone=from_phone,
                    message=text_body,
                    response_message=reply_text,
                    customer_name=contact_name,
                    message_id=message_id,
                )
                app.logger.info(
                    "[PERF FAST] handler=%.3fs conversation_save=%.3fs",
                    fast_elapsed,
                    time.perf_counter() - save_start,
                )
                store_whatsapp_response(message_id, reply_text)
                return deliver_whatsapp_response(message_id)

            ai_start = time.perf_counter()
            _agent_result, reply_text, _customer = run_customer_agent(
                business,
                from_phone,
                text_body,
                contact_name,
                image_context=image_context,
            )
            app.logger.info(
                "[PERF] AI processing: %.2fs",
                time.perf_counter() - ai_start,
            )

            store_whatsapp_response(message_id, reply_text)
            return deliver_whatsapp_response(message_id)

        except Exception:
            db.session.rollback()
            app.logger.exception(
                "WhatsApp message processing failed (message_id=%s).",
                message_id,
            )
            raise


def apply_whatsapp_delivery_status(status_event, business_id):
    """Persist Meta sent/delivered/read/failed receipts for one outbound reply."""
    if not isinstance(status_event, dict):
        return False
    provider_id = str(status_event.get("id") or "").strip()
    status = str(status_event.get("status") or "").strip().lower()
    if not provider_id or status not in {"sent", "delivered", "read", "failed"}:
        return False

    inbound_id = str(status_event.get("biz_opaque_callback_data") or "").strip()
    query = WhatsAppMessage.query.filter_by(business_id=business_id)
    record = None
    if inbound_id:
        record = query.filter_by(message_id=inbound_id).with_for_update().first()
    if record is None:
        record = query.filter_by(provider_message_id=provider_id).with_for_update().first()
    if record is None:
        app.logger.info(
            "WhatsApp delivery receipt has no matching outbox row (provider_message_id=%s).",
            provider_id,
        )
        return False

    if record.provider_message_id and record.provider_message_id != provider_id:
        app.logger.warning(
            "WhatsApp delivery receipt ID mismatch (inbound_message_id=%s).",
            record.message_id,
        )
        return False

    raw_timestamp = status_event.get("timestamp")
    try:
        event_at = datetime.fromtimestamp(float(raw_timestamp), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        event_at = datetime.now(timezone.utc)

    current = str(record.delivery_status or "").lower()
    ranks = {"sent": 1, "delivered": 2, "read": 3}
    if current == "failed" and status != "failed":
        return False
    if status == "failed" and current in {"delivered", "read"}:
        return False
    if status != "failed" and current in ranks and ranks[status] < ranks[current]:
        return False

    existing_at = record.delivery_status_at
    if existing_at is not None and existing_at.tzinfo is None:
        existing_at = existing_at.replace(tzinfo=timezone.utc)
    if existing_at is not None and event_at < existing_at:
        return False

    record.provider_message_id = provider_id
    record.delivery_status = status
    record.delivery_status_at = event_at
    errors = status_event.get("errors") or []
    error = errors[0] if status == "failed" and isinstance(errors, list) and errors else {}
    if isinstance(error, dict):
        code = error.get("code")
        record.delivery_error_code = str(code)[:32] if code is not None else None
        record.delivery_error_title = str(
            error.get("title") or error.get("message") or ""
        )[:255] or None
    else:
        record.delivery_error_code = None
        record.delivery_error_title = None
    db.session.commit()
    return True

@app.route(
    "/webhook/whatsapp",
    methods=["GET", "POST"]
)
@csrf.exempt
def whatsapp_webhook():

    import time
    webhook_start = time.perf_counter()

    if request.method == "GET":

        mode = request.args.get("hub.mode")
        token = request.args.get("hub.verify_token")
        challenge = request.args.get("hub.challenge")

        if not WHATSAPP_VERIFY_TOKEN:
            app.logger.error(
                "WhatsApp webhook verification is not configured."
            )
            return "Webhook verification is not configured", 503

        if (
            mode == "subscribe"
            and token
            and hmac.compare_digest(token, WHATSAPP_VERIFY_TOKEN)
            and challenge
        ):
            return challenge, 200

        return "Verification failed", 403

    # Authenticate the exact raw body Meta signed. Never parse or process
    # an unauthenticated webhook payload.
    signature = request.headers.get("X-Hub-Signature-256", "")
    if not WHATSAPP_APP_SECRET or not signature.startswith("sha256="):
        app.logger.warning(
            "Rejected WhatsApp webhook: missing signature configuration/header."
        )
        return "Unauthorized", 401

    expected_signature = "sha256=" + hmac.new(
        WHATSAPP_APP_SECRET.encode("utf-8"),
        request.get_data(cache=True),
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(signature, expected_signature):
        app.logger.warning(
            "Rejected WhatsApp webhook: signature verification failed."
        )
        return "Unauthorized", 401

    data = request.get_json(silent=True)

    if not isinstance(
        data,
        dict
    ):

        return "OK", 200

    webhook_retry_required = False

    try:

        entries = data.get(
            "entry",
            []
        )

        if not isinstance(
            entries,
            list
        ):

            entries = []

        for entry in entries:

            if not isinstance(
                entry,
                dict
            ):

                continue

            changes = entry.get(
                "changes",
                []
            )

            if not isinstance(
                changes,
                list
            ):

                continue

            for change in changes:

                if not isinstance(
                    change,
                    dict
                ):

                    continue

                value = change.get(
                    "value",
                    {}
                )

                if not isinstance(
                    value,
                    dict
                ):

                    continue

                messages = value.get("messages", [])
                if not isinstance(messages, list):
                    messages = []
                statuses = value.get("statuses", [])
                if not isinstance(statuses, list):
                    statuses = []
                if not messages and not statuses:
                    continue

                business = find_whatsapp_business(value)
                if not business:
                    if messages:
                        app.logger.error(
                            "No restaurant is mapped to the signed WhatsApp webhook."
                        )
                        return "Business mapping unavailable", 503
                    continue

                for status_event in statuses:
                    try:
                        apply_whatsapp_delivery_status(status_event, business.id)
                    except Exception:
                        db.session.rollback()
                        app.logger.exception(
                            "WhatsApp delivery receipt processing failed."
                        )

                if not messages:
                    continue

                contacts = value.get(
                    "contacts",
                    []
                )

                if not isinstance(
                    contacts,
                    list
                ):

                    contacts = []

                for wa_message in messages:
                    if not isinstance(wa_message, dict):
                        continue

                    message_id = wa_message.get("id")
                    if not message_id:
                        app.logger.warning("WhatsApp message has no message ID.")
                        continue
                    message_id = str(message_id)

                    from_phone = wa_message.get("from")
                    message_type = wa_message.get("type")

                    with WHATSAPP_IN_FLIGHT_LOCK:
                        if message_id in WHATSAPP_IN_FLIGHT:
                            continue
                        WHATSAPP_IN_FLIGHT.add(message_id)

                    claim_result = claim_whatsapp_message(
                        message_id,
                        business.id,
                        from_phone,
                    )
                    if claim_result is not True:
                        with WHATSAPP_IN_FLIGHT_LOCK:
                            WHATSAPP_IN_FLIGHT.discard(message_id)
                        if claim_result is None:
                            webhook_retry_required = True
                        continue

                    if not from_phone:
                        fail_claimed_whatsapp_message(
                            message_id,
                            ValueError("WhatsApp sender phone is missing."),
                        )
                        with WHATSAPP_IN_FLIGHT_LOCK:
                            WHATSAPP_IN_FLIGHT.discard(message_id)
                        continue

                    # Resolve the contact for this message only. Never reuse
                    # a name left in local variables by a previous message.
                    contact_name = "New Customer"
                    for contact in contacts:
                        if not isinstance(contact, dict):
                            continue
                        if str(contact.get("wa_id") or "") != str(from_phone):
                            continue
                        profile = contact.get("profile") or {}
                        if isinstance(profile, dict):
                            contact_name = (
                                profile.get("name") or "New Customer"
                            ).strip() or "New Customer"
                        break

                    try:
                        if message_type == "audio":
                            audio_data = wa_message.get("audio") or {}
                            media_id = (
                                audio_data.get("id")
                                if isinstance(audio_data, dict)
                                else None
                            )
                            if not media_id:
                                fail_claimed_whatsapp_message(
                                    message_id,
                                    ValueError("WhatsApp audio media ID is missing."),
                                )
                                with WHATSAPP_IN_FLIGHT_LOCK:
                                    WHATSAPP_IN_FLIGHT.discard(message_id)
                                continue

                            WHATSAPP_EXECUTOR.submit(
                                run_whatsapp_idempotent_worker,
                                process_whatsapp_audio_async,
                                message_id,
                                business.id,
                                from_phone,
                                media_id,
                                contact_name,
                                message_id,
                            )
                            continue

                        if message_type == "image":
                            image_data = wa_message.get("image") or {}
                            if not isinstance(image_data, dict):
                                image_data = {}
                            media_id = image_data.get("id")
                            caption = (image_data.get("caption") or "").strip()
                            if not media_id:
                                fail_claimed_whatsapp_message(
                                    message_id,
                                    ValueError("WhatsApp image media ID is missing."),
                                )
                                with WHATSAPP_IN_FLIGHT_LOCK:
                                    WHATSAPP_IN_FLIGHT.discard(message_id)
                                continue

                            WHATSAPP_EXECUTOR.submit(
                                run_whatsapp_idempotent_worker,
                                process_whatsapp_image_async,
                                message_id,
                                business.id,
                                from_phone,
                                media_id,
                                caption,
                                contact_name,
                                message_id,
                            )
                            continue

                        if message_type != "text":
                            record = WhatsAppMessage.query.filter_by(
                                message_id=message_id
                            ).first()
                            if record:
                                record.status = "ignored"
                                record.owner_token = None
                                record.lease_expires_at = None
                                record.updated_at = datetime.now(timezone.utc)
                                db.session.commit()
                            with WHATSAPP_IN_FLIGHT_LOCK:
                                WHATSAPP_IN_FLIGHT.discard(message_id)
                            continue

                        text_data = wa_message.get("text") or {}
                        text_body = (
                            text_data.get("body", "")
                            if isinstance(text_data, dict)
                            else ""
                        )
                        text_body = (text_body or "").strip()
                        if not text_body:
                            fail_claimed_whatsapp_message(
                                message_id,
                                ValueError("WhatsApp text body is empty."),
                            )
                            with WHATSAPP_IN_FLIGHT_LOCK:
                                WHATSAPP_IN_FLIGHT.discard(message_id)
                            continue

                        # n8n is optional and must never block the core agent.
                        n8n_webhook_url = os.environ.get("N8N_WEBHOOK_URL", "")
                        if (
                            n8n_webhook_url
                            and not n8n_webhook_url.startswith(
                                ("http://localhost:", "http://127.0.0.1:")
                            )
                        ):
                            try:
                                WHATSAPP_EXECUTOR.submit(
                                    send_n8n_webhook_async,
                                    n8n_webhook_url,
                                    message_id,
                                    business.id,
                                    from_phone,
                                    message_type,
                                    text_body,
                                )
                            except Exception:
                                app.logger.warning(
                                    "Optional n8n task could not be queued."
                                )

                        WHATSAPP_EXECUTOR.submit(
                            run_whatsapp_idempotent_worker,
                            process_whatsapp_message_async,
                            message_id,
                            business.id,
                            from_phone,
                            text_body,
                            contact_name,
                            message_id,
                        )

                    except Exception as submit_error:
                        fail_claimed_whatsapp_message(
                            message_id,
                            submit_error,
                            retryable=True,
                        )
                        webhook_retry_required = True
                        with WHATSAPP_IN_FLIGHT_LOCK:
                            WHATSAPP_IN_FLIGHT.discard(message_id)
                        app.logger.exception(
                            "WhatsApp message could not be queued (message_id=%s).",
                            message_id,
                        )

    except Exception:
        db.session.rollback()
        app.logger.exception("WhatsApp webhook processing failed.")
        return "Temporary processing error", 500

    if webhook_retry_required:
        return "Temporary queue failure", 503

    return "OK", 200



# ============================================================
# DURABLE WHATSAPP MESSAGE IDEMPOTENCY
# ============================================================

WHATSAPP_MESSAGE_STALE_SECONDS = int(
    os.environ.get(
        "WHATSAPP_MESSAGE_STALE_SECONDS",
        "900"
    )
)


def claim_whatsapp_message(
    message_id,
    business_id,
    from_phone=None
):
    """Atomically claim or safely reclaim one durable WhatsApp turn.

    The public bool/None contract is retained for existing webhook callers.
    A unique owner token and expiring lease are stored on the existing
    whatsapp_message row; a saved response is always delivery-only.
    Legacy processing rows without a lease are sent to manual review rather
    than replayed, until turn-effect idempotency is fully deployed.
    """
    if not message_id:
        return False

    from sqlalchemy import update as sa_update
    from sqlalchemy.exc import IntegrityError
    from services.whatsapp_lease import LEASE_DURATION_SECONDS
    from uuid import uuid4

    message_id = str(message_id)
    now = datetime.now(timezone.utc)
    stale_cutoff = now - timedelta(seconds=WHATSAPP_MESSAGE_STALE_SECONDS)
    owner_token = uuid4().hex
    lease_expires_at = now + timedelta(seconds=LEASE_DURATION_SECONDS)

    try:
        record = (
            WhatsAppMessage.query
            .filter_by(message_id=message_id)
            .with_for_update()
            .first()
        )

        if record is None:
            db.session.add(WhatsAppMessage(
                message_id=message_id,
                business_id=int(business_id),
                from_phone=str(from_phone) if from_phone else None,
                status="processing",
                attempts=1,
                processing_started_at=now,
                created_at=now,
                updated_at=now,
                owner_token=owner_token,
                lease_expires_at=lease_expires_at,
            ))
            db.session.commit()
            app.logger.info("Claimed WhatsApp message with durable lease (message_id=%s).", message_id)
            return True

        if record.status in {"completed", "ignored", "needs_review", "human_pending"}:
            db.session.commit()
            return False

        has_saved_response = bool(record.response_text)
        target_status = None
        reclaim_predicate = None

        # A provider status receipt proves Meta accepted the persisted reply.
        # If the sender crashed before finalizing the outbox row, do not resend
        # an already accepted message after its delivery lease becomes free.
        if (
            record.status in {"delivery_pending", "delivering"}
            and has_saved_response
            and record.delivery_status in {"sent", "delivered", "read"}
        ):
            expiry = record.lease_expires_at
            if expiry is not None and expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            lease_is_active = bool(
                record.owner_token
                and expiry is not None
                and expiry > now
            )
            if not lease_is_active:
                record.status = "completed"
                record.completed_at = record.completed_at or now
                record.updated_at = now
                record.owner_token = None
                record.lease_expires_at = None
                record.last_error = None
                db.session.commit()
                return False

        if record.status == "delivery_pending" and has_saved_response:
            target_status = "delivering"
            reclaim_predicate = "delivery_pending"
        elif record.status == "failed":
            if (record.last_error or "").startswith("Retryable:"):
                target_status = "processing"
                reclaim_predicate = sa_update  # marker; predicate below
            else:
                record.status = "needs_review"
                record.last_error = record.last_error or "Failed message requires manual review."
                record.updated_at = now
                db.session.commit()
                return False
        elif record.status in {"processing", "delivering"}:
            if has_saved_response:
                target_status = "delivering"
            else:
                target_status = "processing"

            current_owner = record.owner_token
            expiry = record.lease_expires_at
            if expiry is not None and expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)

            if current_owner:
                # Only the database predicate below can reclaim an owned row.
                reclaim_predicate = "owned_expired"
            else:
                updated_at = record.updated_at or record.created_at or now
                if updated_at.tzinfo is None:
                    updated_at = updated_at.replace(tzinfo=timezone.utc)
                if updated_at <= stale_cutoff:
                    if has_saved_response:
                        target_status = "delivering"
                        reclaim_predicate = "legacy_delivery_stale"
                    else:
                        record.status = "needs_review"
                        record.last_error = (
                            "Legacy worker expired without a durable lease; "
                            "automatic replay was blocked pending idempotency migration."
                        )
                        record.updated_at = now
                        db.session.commit()
                        return False
                else:
                    db.session.commit()
                    return False

            if current_owner and (expiry is None or expiry <= now):
                reclaim_predicate = "owned_expired"
            elif current_owner:
                db.session.commit()
                return False
        else:
            db.session.commit()
            return False

        query = sa_update(WhatsAppMessage).where(
            WhatsAppMessage.id == record.id,
            WhatsAppMessage.status == record.status,
        )

        if reclaim_predicate == "owned_expired":
            query = query.where(
                WhatsAppMessage.owner_token == record.owner_token,
                or_(
                    WhatsAppMessage.lease_expires_at.is_(None),
                    WhatsAppMessage.lease_expires_at <= now,
                ),
            )
        elif reclaim_predicate == "legacy_delivery_stale":
            query = query.where(
                WhatsAppMessage.owner_token.is_(None),
                WhatsAppMessage.updated_at <= stale_cutoff,
            )
        elif record.status == "failed":
            query = query.where(
                WhatsAppMessage.last_error.like("Retryable:%")
            )
        elif record.status == "delivery_pending":
            query = query.where(WhatsAppMessage.response_text.isnot(None))

        values = {
            "status": target_status,
            "owner_token": owner_token,
            "lease_expires_at": lease_expires_at,
            "attempts": WhatsAppMessage.attempts + 1,
            "updated_at": now,
            "last_error": None,
        }
        if target_status == "processing":
            values["processing_started_at"] = now

        changed = db.session.execute(
            query.values(**values).execution_options(synchronize_session=False)
        ).rowcount
        if changed != 1:
            db.session.rollback()
            return False

        db.session.commit()
        app.logger.info(
            "Reclaimed WhatsApp message with durable lease (message_id=%s status=%s).",
            message_id,
            target_status,
        )
        return True

    except IntegrityError:
        db.session.rollback()
        # A competing first-delivery insert won the unique message_id race.
        return False
    except Exception:
        db.session.rollback()
        app.logger.exception("Failed claiming WhatsApp message (message_id=%s).", message_id)
        return None


def complete_whatsapp_message(message_id):
    """Finalize a message only when the current worker still owns it."""
    if not message_id:
        return False

    try:
        with app.app_context():
            from services.whatsapp_lease import current_owner_token
            owner_token = current_owner_token()
            query = WhatsAppMessage.query.filter_by(message_id=str(message_id))
            record = query.with_for_update().first()
            if not record:
                return False
            if record.status in {"completed", "human_pending", "ignored"}:
                return True
            if record.owner_token or owner_token:
                if not owner_token or record.owner_token != owner_token:
                    return False
            if record.response_text and record.status == "delivery_pending":
                deliver_whatsapp_response(message_id)
                return False
            record.status = "needs_review"
            record.last_error = "Worker returned without persisting and delivering a reply."
            record.owner_token = None
            record.lease_expires_at = None
            record.updated_at = datetime.now(timezone.utc)
            db.session.commit()
            return True
    except Exception:
        with app.app_context():
            db.session.rollback()
        app.logger.exception("Failed finalizing WhatsApp message (message_id=%s).", message_id)
        return False


def fail_whatsapp_message(
    message_id,
    error=None,
    retryable=False,
    owner_token_override=None,
):
    """Preserve saved replies for delivery-only retry; never replay uncertain effects."""
    if not message_id:
        return False

    try:
        with app.app_context():
            from services.whatsapp_lease import current_owner_token
            owner_token = current_owner_token() or owner_token_override
            query = WhatsAppMessage.query.filter_by(message_id=str(message_id))
            if owner_token:
                query = query.filter_by(owner_token=owner_token)
            record = query.with_for_update().first()
            if not record:
                return False
            if record.owner_token or owner_token:
                if not owner_token or record.owner_token != owner_token:
                    return False

            record.status = (
                "delivery_pending"
                if record.response_text
                else ("failed" if retryable else "needs_review")
            )
            error_type = type(error).__name__ if error is not None else "UnknownError"
            record.last_error = (
                f"Retryable: {error_type}"
                if retryable and not record.response_text
                else f"Worker failed: {error_type}"
            )
            record.owner_token = None
            record.lease_expires_at = None
            record.updated_at = datetime.now(timezone.utc)
            db.session.commit()
            return True
    except Exception:
        with app.app_context():
            db.session.rollback()
        app.logger.exception("Failed recording WhatsApp worker failure (message_id=%s).", message_id)
        return False



def fail_claimed_whatsapp_message(message_id, error=None, retryable=False):
    """Fail a just-claimed webhook message using its exact DB owner token."""
    record = WhatsAppMessage.query.filter_by(
        message_id=str(message_id)
    ).first()
    if record is None or not record.owner_token:
        return False
    return fail_whatsapp_message(
        message_id,
        error,
        retryable=retryable,
        owner_token_override=record.owner_token,
    )

def run_whatsapp_idempotent_worker(worker, message_id, *args):
    """Run a turn under its DB lease; saved responses remain delivery-only."""
    from services.whatsapp_lease import hold_message_lease

    try:
        with app.app_context():
            record = WhatsAppMessage.query.filter_by(
                message_id=str(message_id)
            ).first()
            owner_token = record.owner_token if record else None
            has_saved_response = bool(
                record
                and record.response_text
                and record.status in {"delivery_pending", "delivering", "processing"}
            )
            if owner_token:
                # Validate/fence ownership synchronously before invoking any
                # AI or order mutation. The background heartbeat alone would
                # otherwise leave a window before its first 60-second tick.
                from services.whatsapp_lease import heartbeat_lease
                if not heartbeat_lease(message_id, owner_token):
                    raise RuntimeError(
                        "WhatsApp worker could not validate its message lease before execution."
                    )

        with hold_message_lease(
            message_id,
            owner_token,
            app.app_context,
        ) as heartbeat:
            if has_saved_response:
                result = deliver_whatsapp_response(message_id)
            else:
                result = worker(*args)

            if heartbeat is not None and heartbeat.ownership_lost:
                raise RuntimeError("WhatsApp worker no longer owns this message lease.")

            if result is WHATSAPP_HUMAN_PENDING:
                return "human_pending"
            if result is False:
                raise RuntimeError("WhatsApp worker reported an unsuccessful result.")

            complete_whatsapp_message(message_id)
            return result

    except Exception as exc:
        fail_whatsapp_message(message_id, exc)
        app.logger.exception("WhatsApp worker failed (message_id=%s).", message_id)
        return None

    finally:
        with WHATSAPP_IN_FLIGHT_LOCK:
            WHATSAPP_IN_FLIGHT.discard(message_id)


# ============================================================
# HUMAN SUPERVISION / CUSTOMER TAKEOVER
# ============================================================

@app.route(
    "/business/<int:business_id>/customer/<int:customer_id>/human-takeover",
    methods=["POST"],
)
def update_customer_human_takeover(business_id, customer_id):
    user_id = session.get("user_id")
    if not user_id:
        return redirect("/login")

    business = Business.query.filter_by(id=business_id, owner_id=user_id).first()
    if business is None:
        return "Business not found", 404

    customer = Customer.query.filter_by(
        id=customer_id, business_id=business.id
    ).first()
    if customer is None:
        return "Customer not found", 404

    enabled = request.form.get("enabled", "false").strip().lower() in {"1", "true", "yes", "on"}
    customer.human_takeover = enabled
    customer.human_takeover_updated_at = datetime.now(timezone.utc)
    customer.human_takeover_updated_by = user_id
    db.session.commit()

    flash(
        "Human takeover enabled. New WhatsApp messages will wait for the team."
        if enabled else
        "AI assistant resumed for new WhatsApp messages. Existing staff replies remain available.",
        "success",
    )
    return redirect(f"/business/{business.id}/customer/{customer.id}")


@app.route(
    "/business/<int:business_id>/customer/<int:customer_id>/conversation/<int:conversation_id>/reply",
    methods=["POST"],
)
def reply_to_human_conversation(business_id, customer_id, conversation_id):
    user_id = session.get("user_id")
    if not user_id:
        return redirect("/login")

    business = Business.query.filter_by(id=business_id, owner_id=user_id).first()
    if business is None:
        return "Business not found", 404

    customer = Customer.query.filter_by(
        id=customer_id, business_id=business.id
    ).first()
    if customer is None:
        return "Customer not found", 404

    conversation = Conversation.query.filter_by(
        id=conversation_id, customer_id=customer.id
    ).first()
    if conversation is None:
        return "Conversation not found", 404
    if conversation.response_source != "human_pending":
        return "This message is no longer waiting for a staff reply.", 409

    reply_text = (request.form.get("reply") or "").strip()
    if not reply_text or len(reply_text) > 4000:
        flash("Enter a reply between 1 and 4,000 characters.", "error")
        return redirect(f"/business/{business.id}/customer/{customer.id}")

    if not conversation.whatsapp_message_id:
        return "The original WhatsApp message reference is missing.", 409

    record = (
        WhatsAppMessage.query
        .filter_by(
            message_id=conversation.whatsapp_message_id,
            business_id=business.id,
        )
        .with_for_update()
        .first()
    )
    if record is None or record.status != "human_pending":
        return "The original WhatsApp message is not available for reply.", 409

    # Persist the exact human reply into the durable outbox before delivery.
    from services.whatsapp_lease import LEASE_DURATION_SECONDS, hold_message_lease
    human_reply_owner = uuid4().hex
    now = datetime.now(timezone.utc)
    conversation.response = reply_text
    conversation.response_source = "human_delivery_pending"
    record.response_text = reply_text
    record.status = "delivering"
    record.owner_token = human_reply_owner
    record.lease_expires_at = now + timedelta(seconds=LEASE_DURATION_SECONDS)
    record.last_error = None
    record.updated_at = now
    db.session.commit()

    try:
        with hold_message_lease(
            record.message_id,
            human_reply_owner,
            app.app_context,
        ):
            deliver_whatsapp_response(record.message_id)
    except Exception:
        db.session.rollback()
        pending = WhatsAppMessage.query.filter_by(
            message_id=record.message_id,
            owner_token=human_reply_owner,
        ).with_for_update().first()
        if pending is not None and pending.status != "completed":
            pending.status = "delivery_pending"
            pending.owner_token = None
            pending.lease_expires_at = None
            pending.updated_at = datetime.now(timezone.utc)
            db.session.commit()
        app.logger.exception(
            "Human WhatsApp reply saved but delivery remains pending (message_id=%s).",
            record.message_id,
        )
        flash("Reply saved. WhatsApp delivery is pending an automatic retry.", "warning")
    else:
        flash("Reply sent to the customer.", "success")

    return redirect(f"/business/{business.id}/customer/{customer.id}")


@app.route("/business/<int:business_id>/inbox", methods=["GET"])
def human_supervision_inbox(business_id):
    """Central owner inbox for inbound WhatsApp messages awaiting staff."""
    user_id = session.get("user_id")
    if not user_id:
        return redirect("/login")

    business = Business.query.filter_by(
        id=business_id,
        owner_id=user_id,
    ).first()
    if business is None:
        return "Business not found", 404

    pending_rows = (
        db.session.query(Conversation, Customer)
        .join(Customer, Conversation.customer_id == Customer.id)
        .filter(
            Customer.business_id == business.id,
            Conversation.response_source == "human_pending",
        )
        .order_by(Conversation.id.asc())
        .limit(100)
        .all()
    )
    from services.ai.human_escalation import detect_human_escalation
    pending = [
        (conversation, customer, detect_human_escalation(conversation.message))
        for conversation, customer in pending_rows
    ]

    return render_template(
        "human_supervision_inbox.html",
        business=business,
        pending=pending,
        pending_count=len(pending),
    )


# ============================================================
# CONTACT SUPPORT
# ============================================================

@app.route(
    "/support",
    methods=["GET", "POST"]
)
def support():

    if request.method == "POST":

        name = request.form.get(
            "name",
            ""
        ).strip()

        email = request.form.get(
            "email",
            ""
        ).strip().lower()

        subject = request.form.get(
            "subject",
            ""
        ).strip()

        message = request.form.get(
            "message",
            ""
        ).strip()

        if (
            not name
            or not email
            or not subject
            or not message
        ):

            flash(
                "Please complete every support field.",
                "error"
            )

            return render_template(
                "support.html"
            )

        if (
            "@"
            not in email
            or "."
            not in email.rsplit(
                "@",
                1
            )[-1]
        ):

            flash(
                "Please enter a valid email address.",
                "error"
            )

            return render_template(
                "support.html"
            )

        if len(subject) > 200:

            flash(
                "Subject is too long.",
                "error"
            )

            return render_template(
                "support.html"
            )

        ticket = SupportTicket(

            user_id=session.get(
                "user_id"
            ),

            name=name,

            email=email,

            subject=subject,

            message=message,

            status="Open",

            priority="Normal"
        )

        try:

            db.session.add(
                ticket
            )

            db.session.commit()

        except Exception:

            db.session.rollback()

            app.logger.exception(
                "Could not save support ticket."
            )

            flash(
                "We couldn't save your support request. Please try again.",
                "error"
            )

            return render_template(
                "support.html"
            )

        email_sent = False

        if SUPPORT_EMAIL:

            email_sent = send_support_email(

                SUPPORT_EMAIL,

                f"[Serva Support #{ticket.id}] "
                f"{ticket.subject}",

                (
                    f"New Serva support ticket "
                    f"#{ticket.id}\n\n"

                    f"Name: {ticket.name}\n"

                    f"Email: {ticket.email}\n"

                    f"Priority: {ticket.priority}\n"

                    f"Status: {ticket.status}\n\n"

                    f"Message:\n{ticket.message}\n"
                ),

                reply_to=ticket.email
            )

        if email_sent:

            send_support_email(

                ticket.email,

                f"Serva support request "
                f"#{ticket.id}",

                (
                    f"Hi {ticket.name},\n\n"

                    f"We received your support request: "
                    f"“{ticket.subject}”.\n\n"

                    f"Your ticket number is "
                    f"#{ticket.id}. "
                    f"Our team will review it and "
                    f"get back to you.\n\n"

                    f"Serva Support"
                )
            )

        if email_sent:

            flash(

                f"Ticket #{ticket.id} created. "
                f"A confirmation was sent to your email.",

                "success"
            )

        else:

            flash(

                f"Ticket #{ticket.id} created successfully. "
                f"Email notifications are not configured yet.",

                "success"
            )

        return redirect(
            url_for("support")
        )

    return render_template(
        "support.html"
    )


# ============================================================
# MY SUPPORT TICKETS
# ============================================================

@app.route(
    "/support/tickets"
)
def my_support_tickets():

    if "user_id" not in session:

        return redirect(
            url_for("login")
        )

    tickets = (

        SupportTicket.query
        .filter_by(
            user_id=session["user_id"]
        )
        .order_by(
            SupportTicket.created_at.desc()
        )
        .all()
    )

    return render_template(

        "support_tickets.html",

        tickets=tickets
    )


# ============================================================
# ADMIN SUPPORT
# ============================================================

def support_admin_required():

    user_id = session.get(
        "user_id"
    )

    if not user_id:

        return None, redirect(
            url_for("login")
        )

    user = db.session.get(
        User,
        user_id
    )

    if (
        not user
        or not ADMIN_EMAIL
        or user.email.lower()
        != ADMIN_EMAIL.lower()
    ):

        return None, (
            "Unauthorized",
            403
        )

    return user, None


@app.route(
    "/admin/support"
)
def admin_support():

    user, error = support_admin_required()

    if error:

        return error

    status = request.args.get(
        "status",
        ""
    ).strip()

    query = SupportTicket.query

    if status:

        query = query.filter_by(
            status=status
        )

    tickets = (

        query
        .order_by(
            SupportTicket.created_at.desc()
        )
        .all()
    )

    return render_template(

        "admin_support.html",

        tickets=tickets,

        current_status=status
    )


@app.route(
    "/admin/support/<int:ticket_id>/status",
    methods=["POST"]
)
def update_support_ticket_status(
    ticket_id
):

    user, error = support_admin_required()

    if error:

        return error

    ticket = db.session.get(
        SupportTicket,
        ticket_id
    )

    if not ticket:

        return (
            "Support ticket not found.",
            404
        )

    allowed_statuses = {

        "Open",

        "In Progress",

        "Resolved"
    }

    new_status = request.form.get(
        "status",
        ""
    ).strip()

    if new_status not in allowed_statuses:

        flash(
            "Invalid support ticket status.",
            "error"
        )

        return redirect(
            url_for(
                "admin_support"
            )
        )

    ticket.status = new_status

    try:

        db.session.commit()

    except Exception:

        db.session.rollback()

        flash(
            "Could not update the ticket.",
            "error"
        )

        return redirect(
            url_for(
                "admin_support"
            )
        )

    if new_status in {
        "In Progress",
        "Resolved"
    }:

        send_support_email(

            ticket.email,

            f"Botify support ticket "
            f"#{ticket.id} updated",

            (
                f"Hi {ticket.name},\n\n"

                f"Your Botify support ticket "
                f"#{ticket.id} is now marked as: "
                f"{new_status}.\n\n"

                f"Subject: {ticket.subject}\n\n"

                f"Serva Support"
            )
        )

    flash(
        f"Ticket #{ticket.id} marked as {new_status}.",
        "success"
    )

    return redirect(
        url_for("admin_support")
    )

# ============================================================
# PAYDUNYA PAYMENT CONFIG
# ============================================================

PAYDUNYA_MASTER_KEY = os.environ.get(
    "PAYDUNYA_MASTER_KEY",
    ""
)

PAYDUNYA_PRIVATE_KEY = os.environ.get(
    "PAYDUNYA_PRIVATE_KEY",
    ""
)

PAYDUNYA_TOKEN = os.environ.get(
    "PAYDUNYA_TOKEN",
    ""
)

PAYDUNYA_MODE = os.environ.get(
    "PAYDUNYA_MODE",
    "sandbox"
).lower()


if PAYDUNYA_MODE in {"live", "production"}:

    PAYDUNYA_BASE_URL = (
        "https://app.paydunya.com/api/v1"
    )

else:

    PAYDUNYA_BASE_URL = (
        "https://app.paydunya.com/sandbox-api/v1"
    )


PAYDUNYA_CREATE_URL = (
    f"{PAYDUNYA_BASE_URL}/checkout-invoice/create"
)

PAYDUNYA_CONFIRM_URL = (
    f"{PAYDUNYA_BASE_URL}/checkout-invoice/confirm"
)

PAYDUNYA_RETURN_URL = os.environ.get(
    "PAYDUNYA_RETURN_URL",
    ""
)

PAYDUNYA_CALLBACK_URL = os.environ.get(
    "PAYDUNYA_CALLBACK_URL",
    ""
)


# ============================================================
# PAYDUNYA HELPERS
# ============================================================

def paydunya_configured():

    return bool(
        PAYDUNYA_MASTER_KEY
        and PAYDUNYA_PRIVATE_KEY
        and PAYDUNYA_TOKEN
    )


def paydunya_headers():

    return {
        "Content-Type":
            "application/json",

        "PAYDUNYA-MASTER-KEY":
            PAYDUNYA_MASTER_KEY,

        "PAYDUNYA-PRIVATE-KEY":
            PAYDUNYA_PRIVATE_KEY,

        "PAYDUNYA-TOKEN":
            PAYDUNYA_TOKEN
    }


_PAYDUNYA_INVOICE_LOCKS = {}
_PAYDUNYA_INVOICE_LOCKS_GUARD = Lock()


@contextmanager
def _paydunya_invoice_lock(order_id):
    """Serialize invoice creation per order inside this worker process.

    PostgreSQL row locking below remains the cross-process protection.
    The keyed process lock also makes the same behavior deterministic on
    SQLite, whose FOR UPDATE clause is ignored.
    """
    key = int(order_id)

    with _PAYDUNYA_INVOICE_LOCKS_GUARD:
        entry = _PAYDUNYA_INVOICE_LOCKS.get(key)
        if entry is None:
            entry = [Lock(), 0]
        entry[1] += 1
        _PAYDUNYA_INVOICE_LOCKS[key] = entry

    lock = entry[0]
    lock.acquire()
    try:
        yield
    finally:
        lock.release()
        with _PAYDUNYA_INVOICE_LOCKS_GUARD:
            current = _PAYDUNYA_INVOICE_LOCKS.get(key)
            if current is not None and current[0] is lock:
                current[1] -= 1
                if current[1] <= 0:
                    _PAYDUNYA_INVOICE_LOCKS.pop(key, None)


def create_paydunya_invoice(order):
    """Create or reuse exactly one checkout invoice for a persisted order."""
    if not order:
        return {
            "success": False,
            "error": "Order not found."
        }

    order_id = getattr(order, "id", None)
    if not order_id:
        return {
            "success": False,
            "error": "Order must be persisted before payment."
        }

    with _paydunya_invoice_lock(order_id):
        return _create_paydunya_invoice_locked(order)


def _create_paydunya_invoice_locked(order):

    """
    Create a PayDunya checkout invoice.

    The order remains unpaid until PayDunya
    confirms that the payment was completed.
    """

    from services.payments.currency import ensure_paydunya_xof
    try:
        ensure_paydunya_xof(order)
    except ValueError as exc:
        return {
            "success": False,
            "error": str(exc),
        }

    if not paydunya_configured():
        return {
            "success": False,
            "error": "PayDunya credentials are not configured."
        }

    app_env = str(os.environ.get("APP_ENV", "development")).strip().lower()
    if PAYDUNYA_MODE in {"live", "production"} and app_env != "production":
        return {
            "success": False,
            "error": "PayDunya live payments require APP_ENV=production.",
        }
    if PAYDUNYA_MODE not in {"sandbox", "live", "production"}:
        return {
            "success": False,
            "error": "PAYDUNYA_MODE must be sandbox, live, or production.",
        }

    if not order:
        return {
            "success": False,
            "error": "Order not found."
        }

    if _order_is_cancelled_or_rejected(order):
        return {
            "success": False,
            "error": "Cancelled or rejected orders cannot be paid."
        }

    if is_order_paid(order):
        return {
            "success": False,
            "error": "This order has already been paid."
        }

    try:

        # Serialize PayDunya invoice creation for this order.
        #
        # Without this lock, two simultaneous requests can both
        # observe payment_token=NULL and both create separate
        # PayDunya invoices before either request saves its token.
        #
        # The lock is intentionally acquired before the external
        # PayDunya request so another worker cannot create a second
        # invoice for the same order while the first request is
        # waiting on PayDunya.
        locked_order = (
            Order.query
            .filter_by(id=order.id)
            .with_for_update()
            .populate_existing()
            .first()
        )

        if not locked_order:
            db.session.rollback()
            return {
                "success": False,
                "error": "Order not found."
            }

        order = locked_order

        # Re-check the authoritative order state after acquiring
        # the row lock. The original request may have waited while
        # another worker changed the order.
        if order.payment_status == "Paid":
            payment_record = Payment.query.filter_by(
                order_id=order.id
            ).first()

            return {
                "success": False,
                "error": "This order has already been paid.",
                "already_paid": True,
                "order_id": order.id,
                "payment_token": order.payment_token,
                "checkout_url": (
                    payment_record.checkout_url
                    if payment_record
                    else None
                )
            }

        if order.status in {
            "Cancelled",
            "Rejected",
            "Delivered",
            "Completed"
        }:
            return {
                "success": False,
                "error": (
                    f"This order cannot receive a new payment "
                    f"because its status is {order.status}."
                ),
                "order_id": order.id,
                "status": order.status
            }

        # Another request may have completed invoice creation
        # while this request was waiting for the row lock.
        if getattr(order, "payment_token", None):

            payment_record = Payment.query.filter_by(
                order_id=order.id
            ).first()

            if (
                payment_record
                and payment_record.status != "Paid"
            ):
                return {
                    "success": True,
                    "token": str(order.payment_token),
                    "checkout_url": getattr(
                        payment_record,
                        "checkout_url",
                        None
                    )
                }

            if payment_record and payment_record.status == "Paid":
                return {
                    "success": False,
                    "error": "This order has already been paid."
                }

            return {
                "success": False,
                "error": (
                    "A payment invoice already exists "
                    "for this order."
                )
            }

        app.logger.warning(
            "========== PAYDUNYA CREATE FUNCTION REACHED =========="
        )

        import requests
        from decimal import Decimal, InvalidOperation

        try:
            xof_total = Decimal(str(order.total_price or 0))
            if not xof_total.is_finite() or xof_total != xof_total.to_integral_value():
                raise InvalidOperation
        except (InvalidOperation, TypeError, ValueError):
            db.session.rollback()
            return {
                "success": False,
                "error": "PayDunya requires a valid whole-number XOF order total.",
            }

        items = {}

        for index, item in enumerate(order.items):

            items[f"item_{index}"] = {
                "name": item.name,
                "quantity": int(item.quantity or 1),
                "unit_price": str(
                    int(float(item.price or 0))
                ),
                "total_price": str(
                    int(float(item.subtotal or 0))
                ),
                "description": ""
            }

        # The PayDunya invoice store label belongs to the restaurant
        # fulfilling this order, not to the Serva SaaS platform.
        merchant_business = Business.query.filter_by(
            id=order.business_id
        ).first()
        store_display_name = (
            (merchant_business.name or "Restaurant").strip()
            if merchant_business else "Restaurant"
        )[:120]

        actions = {}

        if PAYDUNYA_RETURN_URL:
            actions["return_url"] = PAYDUNYA_RETURN_URL

        if PAYDUNYA_CALLBACK_URL:
            actions["callback_url"] = PAYDUNYA_CALLBACK_URL

        payload = {
            "invoice": {
                "items": items,
                "total_amount": int(xof_total),
                "description": (
                    f"Order #{order.id} - "
                    f"{order.customer_name}"
                ),
                "customer": {
                    "name": (
                        order.customer_name
                        or "Customer"
                    ),
                    "phone": (
                        order.customer_phone
                        or ""
                    )
                }
            },

            "store": {
                "name": store_display_name
            },

            "custom_data": {
                "order_id": str(order.id),
                "business_id": str(order.business_id)
            }
        }

        if actions:
            payload["actions"] = actions

        app.logger.warning(
            "========== SENDING PAYDUNYA REQUEST =========="
        )

        app.logger.warning(
            "PayDunya URL: %s",
            PAYDUNYA_CREATE_URL
        )

        response = requests.post(
            PAYDUNYA_CREATE_URL,
            headers=paydunya_headers(),
            json=payload,
            timeout=20
        )

        # Do not log raw provider bodies: they may contain customer details,
        # invoice URLs, or transaction identifiers.
        app.logger.info(
            "PayDunya invoice request completed: http_status=%s",
            response.status_code,
        )

        try:
            data = response.json()
        except ValueError:
            data = {}

        if not response.ok:

            app.logger.error(
                "PayDunya invoice request failed: http_status=%s",
                response.status_code,
            )

            return {
                "success": False,
                "error": "PayDunya request failed.",
            }

        response_code = str(
            data.get("response_code", "")
        )

        if response_code != "00":

            app.logger.warning(
                "PayDunya rejected invoice creation: response_code=%s",
                response_code[:20],
            )
            return {
                "success": False,
                "error": "PayDunya could not create the payment.",
            }

        token = data.get("token")

        checkout_url = (
            data.get("response_text")
            or data.get("checkout_url")
            or data.get("response_url")
        )

        if not token:

            return {
                "success": False,
                "error": (
                    "PayDunya did not return "
                    "a payment token."
                )
            }

        if not checkout_url:

            return {
                "success": False,
                "error": (
                    "PayDunya did not return "
                    "a checkout URL."
                )
            }

        if not hasattr(order, "payment_token"):

            return {
                "success": False,
                "error": (
                    "Order model is missing "
                    "payment_token."
                )
            }

        order.payment_token = str(token)

        payment_record = Payment.query.filter_by(
            order_id=order.id
        ).first()

        if not payment_record:

            payment_record = Payment(
                order_id=order.id,
                business_id=order.business_id,
                amount=float(
                    order.total_price or 0
                ),
                status="Pending",
                method="PayDunya"
            )

            db.session.add(payment_record)

        else:

            payment_record.amount = float(
                order.total_price or 0
            )

            payment_record.business_id = (
                order.business_id
            )

            if payment_record.status != "Paid":
                payment_record.status = "Pending"

            payment_record.method = "PayDunya"

        payment_record.checkout_url = str(checkout_url)
        db.session.commit()

        return {
            "success": True,
            "token": str(token),
            "checkout_url": checkout_url
        }

    except Exception as e:

        db.session.rollback()

        app.logger.exception(
            "PAYDUNYA INVOICE CREATION EXCEPTION: %s",
            str(e)
        )

        return {
            "success": False,
            "error": f"PayDunya error: {str(e)}"
        }
      
def confirm_paydunya_payment(token):

    """
    Ask PayDunya for the authoritative status
    of a payment.
    """

    if not paydunya_configured():

        return {

            "success":
                False,

            "error":
                (
                    "PayDunya credentials are not configured."
                )
        }


    if not token:

        return {

            "success":
                False,

            "error":
                "Payment token is missing."
        }


    try:

        import requests


        response = requests.get(

            f"{PAYDUNYA_CONFIRM_URL}/{token}",

            headers=
                paydunya_headers(),

            timeout=20
        )


        try:

            data = response.json()

        except ValueError:

            data = {}


        if not response.ok:

            return {

                "success":
                    False,

                "error":
                    "PayDunya status request failed."
            }


        response_code = str(
            data.get(
                "response_code",
                ""
            )
        )

        from services.payments.paydunya import verify_callback_hash
        if not verify_callback_hash(data.get("hash")):
            app.logger.error("PayDunya confirmation response hash verification failed.")
            return {
                "success": False,
                "error": "PayDunya confirmation could not be authenticated.",
            }

        if response_code != "00":

            return {

                "success":
                    False,

                "error":
                    "Unable to verify payment with PayDunya."
            }


        invoice = data.get(
            "invoice",
            {}
        )


        if not isinstance(
            invoice,
            dict
        ):

            invoice = {}


        status = str(

            invoice.get(
                "status"
            )

            or data.get(
                "status"
            )

            or ""
        ).lower().strip()


        total_amount = (

            invoice.get(
                "total_amount"
            )

            or data.get(
                "total_amount"
            )
        )


        transaction_id = (

            invoice.get(
                "transaction_id"
            )

            or data.get(
                "transaction_id"
            )
        )


        payment_method = (

            invoice.get(
                "channel"
            )

            or invoice.get(
                "payment_method"
            )

            or data.get(
                "channel"
            )
        )

        invoice_token = (
            invoice.get("token")
            or data.get("token")
        )
        custom_data = data.get("custom_data")
        if not isinstance(custom_data, dict):
            custom_data = None


        return {

            "success":
                True,

            "status":
                status,

            "total_amount":
                total_amount,

            "transaction_id":
                transaction_id,

            "payment_method":
                payment_method,

            "invoice_token":
                invoice_token,

            "custom_data":
                custom_data,

            "data":
                data
        }


    except Exception:

        app.logger.exception(

            "PayDunya payment verification failed."
        )

        return {

            "success":
                False,

            "error":
                (
                    "Could not verify payment "
                    "with PayDunya."
                )
        }


def _order_is_cancelled_or_rejected(order):
    status = str(getattr(order, "status", "") or "").strip().casefold()
    return status in {"cancelled", "rejected"}


def process_paydunya_payment(token):

    """
    Verify a PayDunya payment and update the
    corresponding order.
    """

    if not token:
        return {
            "success": False,
            "error": "Missing payment token."
        }

    # Verify with PayDunya BEFORE acquiring any database row lock.
    # External network requests must not hold database locks.
    payment = confirm_paydunya_payment(
        str(token)
    )

    if not payment.get("success"):
        return payment

    # Lock the order only for the local state transition.
    # Concurrent callbacks for the same token serialize here.
    order = Order.query.filter_by(
        payment_token=str(token)
    ).with_for_update().first()

    if not order:
        app.logger.warning("PayDunya callback has no active order association.")
        return {
            "success": True,
            "paid": False,
            "status": "unmatched",
            "error": "No active order is associated with this PayDunya invoice.",
        }

    # The provider confirmation response must identify the exact invoice
    # token requested. A successful HTTP response alone is not enough.
    confirmed_token = str(payment.get("invoice_token") or "").strip()
    if not confirmed_token or not hmac.compare_digest(confirmed_token, str(token)):
        db.session.rollback()
        app.logger.error(
            "PayDunya invoice token mismatch: order_id=%s",
            order.id,
        )
        return {
            "success": False,
            "paid": False,
            "order_id": order.id,
            "error": "PayDunya invoice confirmation did not match this order.",
        }

    status = (
        payment.get("status", "")
        or ""
    ).lower().strip()

    # ========================================================
    # SUCCESSFUL PAYMENT
    # ========================================================

    # PayDunya documents `completed` as the successful terminal status.
    # Do not accept undocumented aliases such as `success` or `paid`.
    if status == "completed":

        # Keep the ledger provider identity stable; the channel (MTN, Moov,
        # card, etc.) is not the payment provider and is not stored here.
        payment_method = "PayDunya"

        raw_transaction_id = payment.get("transaction_id")
        transaction_id = (
            str(raw_transaction_id).strip()
            if raw_transaction_id is not None
            else None
        )
        if transaction_id == "":
            transaction_id = None
        if transaction_id and len(transaction_id) > 150:
            db.session.rollback()
            app.logger.error(
                "PayDunya transaction identifier exceeds the supported length: order_id=%s",
                order.id,
            )
            return {
                "success": False,
                "paid": False,
                "order_id": order.id,
                "error": "PayDunya returned an invalid transaction identifier.",
            }
        confirmed_amount = payment.get("total_amount")

        # This application creates PayDunya invoices only for XOF orders.
        # Re-check the immutable order currency before applying the result.
        try:
            from services.payments.currency import ensure_paydunya_xof
            ensure_paydunya_xof(order)
        except ValueError as exc:
            db.session.rollback()
            app.logger.error(
                "PayDunya currency guard rejected order_id=%s: %s",
                order.id,
                exc,
            )
            return {
                "success": False,
                "paid": False,
                "order_id": order.id,
                "error": "The order currency is not supported for this PayDunya invoice.",
            }

        # The invoice custom_data is provider-persisted metadata, not an
        # IPN-supplied assertion. It binds the confirmed invoice to both
        # the local order and its tenant.
        custom_data = payment.get("custom_data")
        if not isinstance(custom_data, dict):
            db.session.rollback()
            app.logger.error(
                "PayDunya completed invoice missing custom_data: order_id=%s",
                order.id,
            )
            return {
                "success": False,
                "paid": False,
                "order_id": order.id,
                "error": "PayDunya invoice metadata could not be verified.",
            }

        if (
            str(custom_data.get("order_id", "")) != str(order.id)
            or str(custom_data.get("business_id", "")) != str(order.business_id)
        ):
            db.session.rollback()
            app.logger.error(
                "PayDunya invoice tenant/order metadata mismatch: order_id=%s business_id=%s",
                order.id,
                order.business_id,
            )
            return {
                "success": False,
                "paid": False,
                "order_id": order.id,
                "error": "PayDunya invoice metadata does not match this order.",
            }

        # XOF is an integer currency. Decimal avoids float-rounding errors
        # and rejects missing, NaN, infinite, or malformed provider amounts.
        from decimal import Decimal, InvalidOperation
        try:
            confirmed_amount_decimal = Decimal(str(confirmed_amount))
            expected_amount_decimal = Decimal(str(order.total_price or 0))
            if not confirmed_amount_decimal.is_finite():
                raise InvalidOperation
        except (InvalidOperation, TypeError, ValueError):
            db.session.rollback()
            app.logger.error(
                "PayDunya payment amount missing or invalid: order_id=%s",
                order.id,
            )
            return {
                "success": False,
                "paid": False,
                "order_id": order.id,
                "error": "PayDunya did not return a valid payment amount.",
            }

        if confirmed_amount_decimal != expected_amount_decimal:
            db.session.rollback()
            app.logger.error(
                "PayDunya payment amount mismatch: order_id=%s expected=%s confirmed=%s",
                order.id,
                expected_amount_decimal,
                confirmed_amount_decimal,
            )
            return {
                "success": False,
                "paid": False,
                "order_id": order.id,
                "error": "The payment amount does not match the order total.",
            }

        # Lock and validate the tenant-scoped ledger row before changing
        # either order or payment state.
        payment_record = Payment.query.filter_by(
            order_id=order.id
        ).with_for_update().first()
        if payment_record and payment_record.business_id != order.business_id:
            db.session.rollback()
            app.logger.error(
                "PayDunya payment ledger tenant mismatch: order_id=%s",
                order.id,
            )
            return {
                "success": False,
                "paid": False,
                "order_id": order.id,
                "error": "The payment record does not belong to this restaurant.",
            }

        # A provider-confirmed payment for an already-cancelled/rejected
        # order must never reactivate or mark the order paid. Persist an
        # explicit reconciliation state so the captured funds are visible.
        if _order_is_cancelled_or_rejected(order):
            if order.payment_status == "Paid" and payment_record and payment_record.status == "Paid":
                return {
                    "success": True,
                    "paid": True,
                    "already_processed": True,
                    "order_id": order.id,
                    "status": "completed",
                }

            if transaction_id:
                reused_transaction = Payment.query.filter(
                    Payment.transaction_id == str(transaction_id),
                    Payment.order_id != order.id,
                ).with_for_update().first()
                if reused_transaction:
                    db.session.rollback()
                    app.logger.error(
                        "PayDunya review transaction collision: order_id=%s",
                        order.id,
                    )
                    return {
                        "success": False,
                        "paid": False,
                        "order_id": order.id,
                        "error": "This payment transaction is already associated with another order.",
                    }

            if not payment_record:
                payment_record = Payment(
                    order_id=order.id,
                    business_id=order.business_id,
                    amount=float(expected_amount_decimal),
                    status="NeedsReview",
                    method="PayDunya",
                )
                db.session.add(payment_record)

            payment_record.status = "NeedsReview"
            payment_record.method = "PayDunya"
            payment_record.amount = float(expected_amount_decimal)
            payment_record.checkout_url = None
            if transaction_id:
                payment_record.transaction_id = str(transaction_id)

            db.session.commit()
            app.logger.error(
                "PayDunya completed payment requires reconciliation: cancelled_order_id=%s business_id=%s",
                order.id,
                order.business_id,
            )
            return {
                "success": True,
                "paid": False,
                "order_id": order.id,
                "status": "review_required",
                "error": "Payment was received for a cancelled order and requires manual reconciliation.",
            }

        # ----------------------------------------------------
        # MARK ORDER AS PAID
        # ----------------------------------------------------

        mark_order_as_paid(
            order,
            payment_method=payment_method,
            transaction_id=transaction_id
        )

        # ----------------------------------------------------
        # MARK PAYMENT RECORD AS PAID
        # ----------------------------------------------------

        if not payment_record:
            payment_record = Payment(
                order_id=order.id,
                business_id=order.business_id,
                amount=float(
                    order.total_price or 0
                ),
                status="Pending"
            )

            db.session.add(payment_record)
            db.session.flush()

        # Idempotency guard: the order may already have been
        # finalized by an earlier PayDunya callback.
        if (
            order.payment_status == "Paid"
            and payment_record.status == "Paid"
        ):
            return {
                "success": True,
                "paid": True,
                "already_processed": True,
                "order_id": order.id,
                "status": "Completed"
            }

        # A PayDunya transaction must never be attached
        # to a different order.
        if transaction_id:
            existing_transaction = (
                Payment.query
                .filter(
                    Payment.transaction_id == str(transaction_id),
                    Payment.order_id != order.id,
                )
                .with_for_update()
                .first()
            )

            if existing_transaction:
                db.session.rollback()
                app.logger.error(
                    "Payment transaction reuse detected: order_id=%s existing_order_id=%s",
                    order.id,
                    existing_transaction.order_id,
                )
                return {
                    "success": False,
                    "paid": False,
                    "error": (
                        "This payment transaction is already "
                        "associated with another order."
                    ),
                }

        payment_record.mark_paid(
            method=payment_method,
            transaction_id=transaction_id
        )

        try:
            db.session.commit()

        except Exception as exc:
            from sqlalchemy.exc import IntegrityError

            if not isinstance(exc, IntegrityError):
                db.session.rollback()
                raise

            # The UNIQUE(transaction_id) constraint protects against
            # two concurrent callbacks passing the application-level
            # lookup at the same time.
            db.session.rollback()

            if transaction_id:
                committed_transaction = (
                    Payment.query
                    .filter(
                        Payment.transaction_id == str(transaction_id)
                    )
                    .first()
                )

                if committed_transaction:
                    if committed_transaction.order_id == order.id:
                        # Another callback already finalized this same
                        # order with this transaction.
                        return {
                            "success": True,
                            "paid": True,
                            "already_processed": True,
                            "order_id": order.id,
                            "status": "Completed"
                        }

                    app.logger.error(
                        "Payment transaction collision: order_id=%s existing_order_id=%s",
                        order.id,
                        committed_transaction.order_id,
                    )

                    return {
                        "success": False,
                        "paid": False,
                        "error": (
                            "This payment transaction is already "
                            "associated with another order."
                        ),
                    }

            app.logger.exception(
                "Payment database integrity error for order %s.",
                order.id,
            )

            return {
                "success": False,
                "paid": False,
                "error": (
                    "Payment could not be finalized safely."
                ),
            }

        return {
            "success": True,
            "paid": True,
            "order_id": order.id,
            "status": "Completed"
        }

    # ========================================================
    # FAILED / CANCELLED
    # ========================================================

    if status in {
        "cancelled",
        "canceled",
        "failed",
        "declined"
    }:
        payment_record = Payment.query.filter_by(
            order_id=order.id
        ).with_for_update().first()

        if payment_record and payment_record.business_id != order.business_id:
            db.session.rollback()
            app.logger.error(
                "PayDunya terminal callback ledger tenant mismatch: order_id=%s",
                order.id,
            )
            return {
                "success": False,
                "paid": False,
                "order_id": order.id,
                "error": "The payment record does not belong to this restaurant.",
            }

        if order.payment_status == "Paid" or (
            payment_record and payment_record.status == "Paid"
        ):
            db.session.rollback()
            app.logger.error(
                "PayDunya terminal status conflicts with locally paid order_id=%s",
                order.id,
            )
            return {
                "success": False,
                "paid": False,
                "order_id": order.id,
                "error": "Provider payment status conflicts with the recorded payment; manual review is required.",
            }

        if not payment_record:
            payment_record = Payment(
                order_id=order.id,
                business_id=order.business_id,
                amount=float(order.total_price or 0),
                method="PayDunya",
            )
            db.session.add(payment_record)

        payment_record.status = (
            "Cancelled" if status in {"cancelled", "canceled"} else "Failed"
        )
        payment_record.method = "PayDunya"
        payment_record.checkout_url = None
        # A provider-confirmed terminal invoice can be retried. The old token
        # is no longer an active order association; late callbacks are safely
        # acknowledged as unmatched and can never mark a different order paid.
        order.payment_token = None
        db.session.commit()

        return {
            "success": True,
            "paid": False,
            "order_id": order.id,
            "status": status,
        }

    # ========================================================
    # PENDING / UNKNOWN
    # ========================================================

    return {
        "success": True,
        "paid": False,
        "order_id": order.id,
        "status": status or "pending"
    }


# ============================================================
# PAYDUNYA: START PAYMENT
# ============================================================

@app.route(
    "/business/<int:business_id>/orders/<int:order_id>/paydunya",
    methods=["GET", "POST"]
)
def start_paydunya_payment(
    business_id,
    order_id
):

    if "user_id" not in session:

        return redirect(
            "/login"
        )


    business = Business.query.filter_by(

        id=business_id,

        owner_id=session["user_id"]

    ).first()


    if not business:

        return (
            "Business not found.",
            404
        )


    order = Order.query.filter_by(

        id=order_id,

        business_id=business.id

    ).first()


    if not order:

        return (
            "Order not found.",
            404
        )


    result = create_paydunya_invoice(
        order
    )


    if not result.get(
        "success"
    ):

        flash(

            result.get(
                "error",
                "Could not start payment."
            ),

            "error"
        )

        return redirect(

            f"/business/"
            f"{business.id}/orders"
        )


    checkout_url = result.get(
        "checkout_url"
    )


    if not checkout_url:

        flash(

            "PayDunya did not return a checkout URL.",

            "error"
        )

        return redirect(

            f"/business/"
            f"{business.id}/orders"
        )


    return redirect(
        checkout_url
    )


# ============================================================
# PAYDUNYA: RETURN
# ============================================================

@app.route(
    "/payment/paydunya/return",
    methods=["GET"]
)
def paydunya_return():

    token = (
        request.args.get("token", "")
        or request.args.get("invoice_token", "")
    ).strip()

    if not token:
        return (
            "Payment token is missing.",
            400
        )

    order = Order.query.filter_by(
        payment_token=token
    ).first()

    if not order:
        return (
            "Order not found.",
            404
        )

    result = process_paydunya_payment(token)

    if result.get("status") == "review_required":
        return f"""
<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Payment Needs Review</title>
</head>
<body style="font-family:Arial,sans-serif;max-width:560px;margin:70px auto;padding:24px;line-height:1.6;color:#1f2937">
    <h1>Payment received — order needs review</h1>
    <p>PayDunya confirmed a payment, but this order was already cancelled. The order has not been reactivated.</p>
    <p>Please contact the restaurant to reconcile the payment.</p>
    <strong>Order #{order.id}</strong>
</body>
</html>
""", 200

    if result.get("paid"):
        return f"""
<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Payment Successful</title>
    <style>
        body {{
            margin: 0;
            padding: 40px 20px;
            font-family: Arial, sans-serif;
            background: #f5f7fb;
            color: #1f2937;
            text-align: center;
        }}
        .card {{
            max-width: 480px;
            margin: 60px auto;
            padding: 40px 25px;
            background: white;
            border-radius: 20px;
            box-shadow: 0 10px 35px rgba(0,0,0,0.08);
        }}
        .success {{
            font-size: 56px;
            margin-bottom: 20px;
        }}
        h1 {{
            margin-bottom: 10px;
        }}
        p {{
            color: #6b7280;
            line-height: 1.6;
        }}
        .order {{
            margin: 25px 0;
            padding: 15px;
            background: #f3f4f6;
            border-radius: 12px;
        }}
    </style>
</head>
<body>
    <div class="card">
        <div class="success">✓</div>
        <h1>Payment Successful</h1>
        <p>Your payment has been confirmed.</p>
        <div class="order">
            <strong>Order #{order.id}</strong>
        </div>
        <p>
            You can now return to WhatsApp.
            Your order is being processed.
        </p>
    </div>
</body>
</html>
"""

    return """
<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Payment Pending</title>
    <style>
        body {
            margin: 0;
            padding: 40px 20px;
            font-family: Arial, sans-serif;
            background: #f5f7fb;
            color: #1f2937;
            text-align: center;
        }
        .card {
            max-width: 480px;
            margin: 60px auto;
            padding: 40px 25px;
            background: white;
            border-radius: 20px;
            box-shadow: 0 10px 35px rgba(0,0,0,0.08);
        }
        p {
            color: #6b7280;
            line-height: 1.6;
        }
    </style>
</head>
<body>
    <div class="card">
        <h1>Payment Pending</h1>
        <p>Your payment has not been confirmed yet.</p>
        <p>Please return to WhatsApp and check your order status.</p>
    </div>
</body>
</html>
"""


# ============================================================
# PAYDUNYA: IPN / CALLBACK
# ============================================================

def _parse_paydunya_callback_data():
    """Parse JSON and application/x-www-form-urlencoded PayDunya payloads."""
    import json
    import re

    payload = request.get_json(silent=True)
    if isinstance(payload, dict):
        nested = payload.get("data", payload)
        if isinstance(nested, str):
            try:
                nested = json.loads(nested)
            except (TypeError, ValueError):
                return None, payload
        if isinstance(nested, dict):
            return nested, payload
        return payload, payload

    form_payload = request.form.to_dict(flat=True)
    raw_data = request.form.get("data")
    if raw_data:
        try:
            nested = json.loads(raw_data)
        except (TypeError, ValueError):
            nested = None
        if isinstance(nested, dict):
            return nested, form_payload

    # Flask exposes PHP-style form fields such as data[token] as flat keys.
    nested_data = {}
    for key, value in request.form.items():
        if not key.startswith("data["):
            continue
        path = re.findall(r"\[([^\]]+)\]", key)
        if not path:
            continue
        current = nested_data
        for segment in path[:-1]:
            current = current.setdefault(segment, {})
        current[path[-1]] = value

    if nested_data:
        return nested_data, form_payload
    return form_payload, form_payload


@app.route(
    "/payment/paydunya/ipn",
    methods=["POST"]
)
@app.route(
    "/payment/paydunya/callback",
    methods=["POST"]
)
@csrf.exempt
def paydunya_ipn():
    callback_data, outer_payload = _parse_paydunya_callback_data()
    if not isinstance(callback_data, dict):
        return {"success": False, "error": "Invalid callback payload."}, 400

    received_hash = (
        callback_data.get("hash")
        or (outer_payload.get("hash") if isinstance(outer_payload, dict) else None)
    )
    from services.payments.paydunya import verify_callback_hash
    if not verify_callback_hash(received_hash):
        app.logger.warning("Rejected PayDunya IPN with missing or invalid callback hash.")
        return {
            "success": False,
            "error": "Invalid callback signature.",
        }, 401

    token = (
        callback_data.get("token")
        or callback_data.get("invoice_token")
        or (outer_payload.get("token") if isinstance(outer_payload, dict) else None)
        or (outer_payload.get("invoice_token") if isinstance(outer_payload, dict) else None)
    )
    token = str(token or "").strip()
    if not token:
        return {"success": False, "error": "Missing payment token."}, 400

    # The callback hash authenticates the notification. The actual payment
    # state is still verified against PayDunya's invoice confirmation API.
    result = process_paydunya_payment(token)
    if not result.get("success"):
        app.logger.warning(
            "PayDunya IPN processing failed: order_id=%s error=%s",
            result.get("order_id"),
            result.get("error", "Payment processing failed."),
        )
        return {
            "success": False,
            "error": result.get("error", "Payment processing failed."),
        }, 400

    return {
        "success": True,
        "paid": result.get("paid", False),
        "status": result.get("status"),
        "order_id": result.get("order_id"),
    }, 200


# ============================================================
# PAYDUNYA: PAYMENT STATUS
# ============================================================

@app.route(
    "/business/<int:business_id>/orders/<int:order_id>/paydunya/status",
    methods=["GET"]
)
def paydunya_payment_status(
    business_id,
    order_id
):

    if "user_id" not in session:

        return {

            "success":
                False,

            "error":
                "Unauthorized"
        }, 401


    business = Business.query.filter_by(

        id=business_id,

        owner_id=session["user_id"]

    ).first()


    if not business:

        return {

            "success":
                False,

            "error":
                "Business not found."
        }, 404


    order = Order.query.filter_by(

        id=order_id,

        business_id=business.id

    ).first()


    if not order:

        return {

            "success":
                False,

            "error":
                "Order not found."
        }, 404


    token = getattr(

        order,

        "payment_token",

        None
    )


    if not token:

        return {

            "success":
                False,

            "error":
                (
                    "This order does not have "
                    "a PayDunya payment."
                )
        }, 400


    result = process_paydunya_payment(
        token
    )




    return {
        "success": result.get(
            "success",
            False
        ),
        "paid": result.get(
            "paid",
            False
        ),
        "status": result.get(
            "status"
        ),
        "payment_status": getattr(
            order,
            "payment_status",
            PAYMENT_UNPAID
        ),
        "order_id": order.id
    }

# ============================================================
# LOGOUT
# ============================================================

@app.route(
    "/logout",
    methods=["POST"],
)
def logout():

    # Clear the complete signed session, not only the authentication key.
    # This removes stale demo/business context and any future auth state too.
    session.clear()

    response = redirect(url_for("login"))
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    response.headers["Clear-Site-Data"] = '"cache"'
    return response


# ============================================================
# ABOUT
# ============================================================

@app.route(
    "/about"
)
def about():

    return render_template(
        "about.html"
    )


# ============================================================
# ERROR HANDLERS
# ============================================================

@app.errorhandler(CSRFError)
def handle_csrf_error(error):
    if request.path.startswith("/api/"):
        return {
            "success": False,
            "error": "CSRF token missing or invalid. Reload the page and retry.",
            "request_id": getattr(g, "request_id", None),
        }, 400
    return "Your form session expired. Reload the page and try again.", 400


@app.errorhandler(OperationalError)
def handle_database_unavailable(error):
    request_id = getattr(g, "request_id", "unknown")
    try:
        db.session.rollback()
    except Exception:
        pass
    try:
        db.engine.dispose()
    except Exception:
        app.logger.warning("Could not dispose database pool after a connection error.")

    app.logger.warning(
        "Database temporarily unavailable (request_id=%s).",
        request_id,
    )
    if request.path.startswith("/api/"):
        return {
            "success": False,
            "error": "The database is temporarily unavailable. Please retry shortly.",
            "request_id": request_id,
        }, 503

    return render_template("503.html", request_id=request_id), 503


@app.errorhandler(404)
def page_not_found(error):

    return render_template(
        "404.html"
    ), 404


@app.errorhandler(500)
def server_error(error):
    request_id = getattr(g, "request_id", "unknown")
    app.logger.error(
        "Unhandled request error (request_id=%s): %s",
        request_id,
        type(error).__name__,
    )
    return render_template(
        "500.html"
    ), 500


# ============================================================
# CONTEXT PROCESSOR
# ============================================================

@app.context_processor
def inject_globals():

    business_id = None
    view_args = request.view_args or {}

    if view_args.get("business_id") is not None:
        business_id = view_args["business_id"]
    elif view_args.get("menu_id") is not None:
        menu = db.session.get(Menu, view_args["menu_id"])
        business_id = menu.business_id if menu else None
    else:
        business_id = session.get("demo_business_id")

    try:
        currency = (
            get_business_currency_symbol(business_id)
            if business_id is not None
            else "FCFA"
        )
    except Exception:
        app.logger.exception("Could not resolve request tenant currency.")
        currency = "FCFA"

    return {
        "app_name": "Serva",
        "currency": currency,
        "payment_paid": PAYMENT_PAID,
        "payment_unpaid": PAYMENT_UNPAID
    }

# ============================================================
# START APPLICATION
# ============================================================

if __name__ == "__main__":

    with app.app_context():

        db.create_all()

    app.run(

        host="0.0.0.0",

        port=int(
            os.environ.get(
                "PORT",
                "5000"
            )
        ),

        debug=(
            os.environ.get(
                "FLASK_DEBUG",
                "false"
            ).lower()
            == "true"
        )
    )