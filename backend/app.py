import hashlib
import hmac
import json
import os
import re
import secrets
import time
from urllib.parse import urlencode
import requests
from dotenv import load_dotenv

load_dotenv()

from langdetect import detect, DetectorFactory

from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import load_only

from flask import (
    Flask,
    render_template,
    request,
    redirect,
    session,
    flash,
    url_for,
    jsonify
)

from werkzeug.security import (
    generate_password_hash,
    check_password_hash
)

from database.db import db

from models.user import User
from models.account_recovery_request import AccountRecoveryRequest
from models.business import Business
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
from models.unroutable_whatsapp_message import (
    UNROUTABLE_STATUS_UNROUTABLE,
    UnroutableWhatsAppMessage,
)
from models.whatsapp_message import WhatsAppMessage
from models.turn_effect import TurnEffect
from models.order_station import OrderStation
from models.pickup_attempt import PickupAttempt
from models.order_notification import OrderNotification
from models.restaurant_onboarding import RestaurantOnboarding
from services.turn_idempotency import add_conversation_once
import services.whatsapp_lease
from services.inventory import reserve_inventory_for_order, consume_inventory_for_order, release_inventory_for_order
from services.onboarding import service as onboarding_service
from services.menu import service as menu_service
from services.menu_import import service as import_service
from services.dashboard import service as dashboard_service

# ============================================================
# PHASE 1 — RESTAURANT OPERATIONS CORE
# ============================================================
#
# Imported at module scope so every route in this file reaches the
# deterministic core rather than assigning to Order.status itself.
# The lifecycle is the only writer of that column; these are its
# supporting modules.

from services.orders.lifecycle import (
    STATUS_ACCEPTED,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_DELIVERED,
    STATUS_NEW,
    STATUS_OUT_FOR_DELIVERY,
    STATUS_PICKED_UP,
    STATUS_PREPARING,
    STATUS_READY,
    STATUS_READY_FOR_PICKUP,
    FULFILLMENT_DELIVERY,
    FULFILLMENT_PICKUP,
    ALL_FULFILLMENT_METHODS,
    ALL_STATUSES,
    OrderLifecycleError,
    can_cancel,
    normalize_status,
    utcnow,
)
from services.orders.state import (
    create_order,
    set_order_fulfillment,
    transition_order_status,
)
from services.orders.staff_actions import (
    REJECTION_REASONS,
    STATION_ACTIONS,
    available_actions_for,
    normalize_rejection_reason,
    perform_station_action,
    rejection_customer_message,
)
from services.pickup.otp import (
    MAX_FAILED_ATTEMPTS,
    PickupVerificationError,
    verify_pickup_code,
)
from services.order_management.csrf import (
    csrf_protect,
    get_csrf_token,
    hidden_csrf_field,
)
from services.auth.password_reset import (
    NEUTRAL_REQUEST_MESSAGE,
    RATE_LIMITED_MESSAGE,
    BaseUrlError,
    PasswordResetError,
    allow_reset_attempt,
    allow_reset_request,
    build_reset_email,
    build_reset_link,
    complete_reset,
    issue_reset_token,
    public_base_url,
    revoke_reset_token,
    validate_password,
    validate_reset_token,
)
from services.auth.account_recovery import (
    CONFIRM_LINK_INVALID_MESSAGE,
    EMAIL_CHANGE_RATE_LIMITED_MESSAGE,
    REQUEST_ACKNOWLEDGEMENT,
    REQUEST_RATE_LIMITED_MESSAGE,
    EmailChangeError,
    RecoveryResolutionError,
    allow_email_change_attempt,
    allow_recovery_request,
    build_email_change_email,
    build_email_change_link,
    cancel_pending_email_change,
    confirm_email_change as apply_email_change_confirmation,
    open_recovery_requests,
    request_email_change,
    resolve_recovery_request,
    submit_recovery_request,
    validate_email_change_token,
    validate_recovery_request_fields,
)

from services.order_management.query import (
    MAX_PAGE_SIZE,
    PAGE_SIZE,
    PAYMENT_STATES,
    OrderFilterError,
    list_orders,
    parse_filters,
)
from services.notifications.dispatcher import (
    build_message,
    claim_notification,
    deliver_notification,
    notify_order_event,
)
from services.notifications.events import (
    EVENT_ORDER_ACCEPTED,
    EVENT_ORDER_CANCELLED,
    EVENT_ORDER_COMPLETED,
    EVENT_ORDER_CREATED,
    EVENT_ORDER_DELIVERED,
    EVENT_ORDER_OUT_FOR_DELIVERY,
    EVENT_ORDER_PICKED_UP,
    EVENT_ORDER_PREPARING,
    EVENT_ORDER_READY,
    EVENT_ORDER_READY_FOR_PICKUP,
    EVENT_ORDER_REJECTED,
    event_for_transition,
)
from services.restaurant_station.station import (
    StationError,
    find_station,
    new_order_alert_payload,
    record_heartbeat,
    end_shift as staff_end_shift,
    start_shift as staff_start_shift,
    register_station,
    station_payload,
    station_status,
    stations_for_business,
)
from services.printing.tickets import (
    DOCUMENT_KITCHEN_TICKET,
    NullPrinterAdapter,
    build_customer_receipt,
    build_kitchen_ticket,
    print_kitchen_ticket_for_order,
)
from services.order_extraction.fulfillment_intent import (
    detect_fulfillment_intent,
)
from threading import Thread

from services.ai.prompt_builder import build_restaurant_prompt
from services.ai.provider import get_provider
from services.ai.voice_transcriber import (
    transcribe_audio
)

from services.ai.tts_service import (
    synthesize_speech
)

from services.ai import tts_service

from services.voice_style import (
    VoiceStyle,
    build_voice_style,
    prepare_for_speech,
    segment_by_language,
    summarize_for_log,
)

from services.response_modality import (
    INBOUND_AUDIO,
    REASON_OVER_THRESHOLD,
    VOICE_RESPONSE_MAX_CHARACTERS,
    count_response_characters,
    select_response_modality,
)

from services.ai.menu_intent import full_menu_intent_detail

from services.language_state import (
    FR,
    EN,
    MIXED,
    TurnLanguage,
    language_name,
    normalize_language_code,
    resolve_turn_language,
    resolve_response_language,
    should_update_persisted_preference,
    persisted_preference_value,
    to_stt_language_value,
    to_tts_language_value,
    describe as describe_turn_language,
)


from services.ai.order_extractor import (
    load_available_menu
)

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

        app.logger.warning(
            "[n8n] Background webhook → %s",
            n8n_webhook_url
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
                "[n8n] Webhook returned %s: %s",
                response.status_code,
                response.text[:500],
            )

    except Exception as exc:

        app.logger.warning(
            "[n8n] Optional webhook unavailable: %s",
            exc,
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


def detect_customer_language(
    message,
    fallback="English",
    preference=None,
):
    """
    Backwards-compatible string wrapper around the authoritative
    language decision in ``services.language_state``.

    This function used to be a ~360-line standalone heuristic table
    with its own hardcoded fallbacks. A second, different copy lived in
    ``services/ai/agent.py`` and overrode whatever this one decided, so
    the text reply and the spoken reply could disagree.

    It is now a thin adapter that keeps the historical string return
    contract so no caller has to change, while the actual decision
    lives in exactly one place.

    ``preference`` is the customer's established language. When the
    message is too short or too ambiguous to decide, the preference is
    preserved instead of falling back to English.
    """

    turn = resolve_turn_language(
        message,
        preference=preference if preference is not None else fallback,
    )

    return turn.name


app = Flask(__name__)

# ============================================================
# APPLICATION CONFIG
# ============================================================

app.secret_key = os.environ.get(
    "SECRET_KEY",
    "dev-only-change-me"
)


database_url = os.environ.get(
    "DATABASE_URL",
    "sqlite:///business.db"
)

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

# PostgreSQL connection-pool tuning is only valid for PostgreSQL.
# SQLite uses StaticPool/SingletonThreadPool and rejects these options.
if database_url.startswith("postgresql"):
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "pool_size": 5,
        "max_overflow": 2,
        "pool_timeout": 5,
        "pool_recycle": 1800,
        "pool_pre_ping": True,
    }
else:
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {}

app.config["SESSION_COOKIE_HTTPONLY"] = True

app.config["SESSION_COOKIE_SAMESITE"] = os.environ.get(
    "SESSION_COOKIE_SAMESITE",
    "Lax"
)

app.config["SESSION_COOKIE_SECURE"] = (
    os.environ.get(
        "SESSION_COOKIE_SECURE",
        "false"
    ).lower() == "true"
)


db.init_app(app)


# ============================================================
# WHATSAPP CONFIG
# ============================================================

WHATSAPP_VERIFY_TOKEN = os.environ.get(
    "WHATSAPP_VERIFY_TOKEN",
    ""
)

META_APP_SECRET = os.environ.get(
    "META_APP_SECRET",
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
# WHATSAPP GRAPH API
# ============================================================
#
# One version, one place. Text replies, voice notes and media
# uploads must not drift onto different Graph versions, and the
# version is not a per-call argument: it is a property of this
# deployment.

WHATSAPP_GRAPH_API_VERSION = "v23.0"

#: Graph API host for this deployment. Overridable so a deployment
#: can point at a Meta-compatible proxy or a staging Graph host; the
#: production host is the default and no caller hardcodes it.
WHATSAPP_GRAPH_HOST = os.environ.get(
    "WHATSAPP_GRAPH_HOST",
    "https://graph.facebook.com",
).rstrip("/")

#: WhatsApp's own voice-note encoding. Not a preference: the Cloud
#: API only renders `audio/ogg` as a push-to-talk clip, so anything
#: else arrives as a file the customer has to tap to open.
WHATSAPP_VOICE_NOTE_MIME_TYPE = "audio/ogg"

#: Timeouts, matching the rest of the WhatsApp client: short for a
#: message send, longer for a multipart media upload.
WHATSAPP_SEND_TIMEOUT = 10
WHATSAPP_MEDIA_UPLOAD_TIMEOUT = 30
WHATSAPP_MEDIA_SEND_TIMEOUT = 30


class WhatsAppDeliveryError(RuntimeError):
    """
    A step of the WhatsApp send pipeline failed.

    Every stage raises a distinct subclass so a failure names the
    step that actually broke. The previous implementation returned
    False from a single flat function, which made "the voice note
    never arrived" indistinguishable between a missing ffmpeg, a
    rejected upload and a rejected send.
    """


class WhatsAppCredentialsError(WhatsAppDeliveryError):
    """The Graph API token or phone number ID is not configured."""


class WhatsAppAudioFormatError(WhatsAppDeliveryError):
    """
    Local audio could not be turned into an uploadable voice note.

    Raised from the TTS conversion layer (FFmpegUnavailableError /
    AudioConversionError) so a missing ffmpeg is reported as a
    missing ffmpeg.
    """


class WhatsAppMediaUploadError(WhatsAppDeliveryError):
    """The media upload was rejected, or returned no media ID."""


class WhatsAppSendError(WhatsAppDeliveryError):
    """The message send itself was rejected."""


def whatsapp_graph_api_url(
    *segments
):
    """
    Build any Graph API URL for this deployment.

    One host and one version, for every endpoint this application
    calls: media upload, message send, and the inbound media lookup
    used to download a customer's voice note or photo. The inbound
    lookup used to spell out `graph.facebook.com` and the version
    itself, which is a second client that can drift from the shared
    constant without anything failing.

    WHATSAPP_GRAPH_HOST exists for deployments that must reach a
    Meta-compatible proxy or a staging Graph host. It is empty by
    default, so the production host is unchanged.
    """

    path = "/".join(
        str(segment).strip("/")
        for segment in segments
        if str(segment).strip("/")
    )

    return (
        f"{WHATSAPP_GRAPH_HOST}/"
        f"{WHATSAPP_GRAPH_API_VERSION}/"
        f"{path}"
    )


def resolve_outbound_phone_number_id(
    business_id=None
):
    """
    The phone_number_id an OUTBOUND message for this tenant must use.

    Inbound resolution is per tenant: find_whatsapp_business() maps the
    inbound phone_number_id to exactly one Business. Outbound used to
    ignore that mapping entirely and always send from the single
    env-configured WHATSAPP_PHONE_NUMBER_ID, so a tenant whose own
    number differs was answered from someone else's number: the reply
    reached the customer from the wrong restaurant's WhatsApp identity
    even though every database read and write was correctly scoped.

    Four outcomes, and the distinction between the last two matters:

      1. The tenant has an explicit mapping -> that mapping.
      2. The tenant exists and has never configured one -> the env
         value. This is the documented single-tenant fallback, and it
         is safe precisely because the tenant is known to exist and is
         known not to own a different number.
      3. The tenant id does not resolve to a Business -> None. The
         caller refuses to send. There is no tenant here, so using any
         number would mean answering an unknown party under an
         identity that may belong to someone else.
      4. The lookup itself failed (database unreachable, session
         error) -> None. The caller refuses to send. This case used to
         return the env value, which meant a transient database error
         during delivery silently answered a mapped tenant from the
         deployment-global number. An unavailable database and an
         absent configuration look identical downstream if they are
         allowed to collapse onto the same fallback, and only one of
         them is safe to guess.

    `business_id=None` means the caller has no tenant context at all
    (single-tenant operation, tooling). That is the other documented
    fallback and returns the env value.

    Returning None is the fail-closed signal. Every transport in this
    module treats a falsy phone_number_id as "do not send", so a
    refused send is never an exception on the delivery path: the turn's
    business work is already committed, and losing the reply is
    strictly better than sending it as the wrong tenant.
    """

    if business_id is None:
        return WHATSAPP_PHONE_NUMBER_ID

    try:
        column = getattr(
            Business,
            "whatsapp_phone_number_id",
            None,
        )

        if column is None:
            app.logger.error(
                "[OUTBOUND] Business has no "
                "whatsapp_phone_number_id column; refusing to send "
                "for business %s rather than guessing an identity.",
                business_id,
            )
            return None

        business = db.session.get(Business, business_id)

        if business is None:
            app.logger.error(
                "[OUTBOUND] business_id=%s does not resolve to a "
                "tenant; refusing to send rather than answering from "
                "the deployment-global number.",
                business_id,
            )
            return None

        mapped = getattr(business, "whatsapp_phone_number_id", None)

        # Strip before deciding, so a value that is only whitespace is
        # treated as absent rather than becoming an empty path segment
        # in the Graph URL.
        mapped = str(mapped or "").strip()

        if mapped:
            return mapped

        # Case 2: a real tenant that has never configured a number.
        return WHATSAPP_PHONE_NUMBER_ID

    except Exception:
        app.logger.exception(
            "[OUTBOUND] Could not read the outbound WhatsApp number "
            "for business %s. Refusing to send: falling back to the "
            "deployment-global number here would answer this tenant "
            "under another business's WhatsApp identity.",
            business_id,
        )
        return None


def whatsapp_graph_base_url(
    phone_number_id=None,
):
    """
    Base URL of the Graph API for this deployment's number.

    There is exactly one WhatsApp client in this application. Every
    outbound call builds its URL here so a second client with its
    own version, its own credentials or its own timeout cannot be
    introduced by a second code path.

    Callers that know which tenant a reply belongs to pass its
    business_id through resolve_outbound_phone_number_id() first.
    """

    return whatsapp_graph_api_url(
        phone_number_id or WHATSAPP_PHONE_NUMBER_ID
    )


def whatsapp_bearer_headers(
    content_type=None,
):
    """
    Authorization for the Graph API, using the configured token.

    The token is read from configuration at call time and never
    embedded in a URL, a payload or a log line.
    """
    headers = {
        "Authorization": (
            f"Bearer {WHATSAPP_TOKEN}"
        )
    }

    if content_type:
        headers["Content-Type"] = content_type

    return headers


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
# PUBLIC URL
# ============================================================
#
# The trusted public origin, used to build absolute links that leave the
# application: today that is the password reset email and nothing else.
#
# It is configured, never derived. Building a security-sensitive link
# from the incoming `Host` header hands an attacker their own domain
# inside a legitimate password reset email; `services/auth/
# password_reset.py` refuses to build a link at all when this is unset,
# and refuses an `http://` value in production.

PUBLIC_BASE_URL = os.environ.get(
    "PUBLIC_BASE_URL",
    ""
).strip().rstrip("/")


# ============================================================
# PAYMENT CONSTANTS
# ============================================================

PAYMENT_UNPAID = "Unpaid"
PAYMENT_PAID = "Paid"


# ============================================================
# WHATSAPP MESSAGE
# ============================================================

def send_whatsapp_message(
    to_phone,
    message_text,
    reply_to_message_id=None,
    business_id=None,
):

    """
    Send a text reply through WhatsApp Cloud API.

    `business_id` is the tenant this reply belongs to. It selects the
    sending number, so a reply is never delivered from another
    tenant's WhatsApp identity.
    """

    phone_number_id = (
        resolve_outbound_phone_number_id(business_id)
    )

    if not phone_number_id:
        # Already logged in detail by the resolver. Failing closed
        # here is deliberate: sending under the deployment-global
        # number would answer this customer as another business.
        app.logger.warning(
            "[OUTBOUND] Text reply for business %s was not sent: the "
            "tenant's WhatsApp identity could not be resolved.",
            business_id,
        )
        return False

    if not WHATSAPP_TOKEN:

        app.logger.warning(
            "WhatsApp credentials are not configured."
        )

        return False

    try:

        import requests

        url = (
            whatsapp_graph_base_url(phone_number_id)
            + "/messages"
        )

        payload = {
            "messaging_product": "whatsapp",
            "to": to_phone,
            "type": "text",
            "text": {
                "body": message_text
            }
        }

        # When the inbound wamid is known, the reply is anchored to
        # it, so the customer sees the answer under their own
        # message instead of as an unrelated bubble.
        if reply_to_message_id:
            payload["context"] = {
                "message_id": reply_to_message_id
            }

        _wa_start = time.perf_counter()

        response = requests.post(

            url,

            headers=whatsapp_bearer_headers(
                content_type="application/json",
            ),

            json=payload,

            timeout=WHATSAPP_SEND_TIMEOUT
        )

        app.logger.warning(
            "[PERF WA] Graph API request: %.3fs status=%s",
            time.perf_counter() - _wa_start,
            response.status_code,
        )

        if response.ok:
            return True

        app.logger.error(
            "WhatsApp API error %s: %s",
            response.status_code,
            response.text[:1000]
        )

        return False

    except Exception:

        app.logger.exception(
            "WhatsApp message delivery failed."
        )

        return False



def upload_whatsapp_media(
    media_path,
    mime_type,
    filename=None,
    business_id=None,
):
    """
    Upload a local file to the WhatsApp media endpoint.

    POST /{phone-number-id}/media, multipart/form-data, carrying
    messaging_product=whatsapp and file=<the artifact>.

    Returns the media ID. That ID, and never the local path, is the
    only thing WhatsApp is told about the audio: the path exists on
    this host and means nothing to Meta.

    `business_id` selects the uploading tenant's own number id.

    Raises:
        WhatsAppCredentialsError: no token or phone number ID.
        WhatsAppMediaUploadError: the upload was rejected, the
            response was not JSON, or it carried no media ID.
    """
    import os
    import requests

    media_path = str(media_path)

    phone_number_id = (
        resolve_outbound_phone_number_id(business_id)
    )

    if not phone_number_id:
        # Fail closed: the tenant's sending identity is unknown, and
        # the deployment-global number may belong to another business.
        raise WhatsAppCredentialsError(
            "The tenant's WhatsApp identity could not be resolved for "
            "business %s, so media cannot be uploaded."
            % business_id
        )

    if not WHATSAPP_TOKEN:
        raise WhatsAppCredentialsError(
            "WhatsApp credentials are not configured, so media "
            "cannot be uploaded."
        )

    if not os.path.isfile(media_path):
        raise WhatsAppMediaUploadError(
            f"Cannot upload media that does not exist: {media_path}"
        )

    upload_start = time.perf_counter()

    with open(media_path, "rb") as media_file:

        upload_response = requests.post(
            whatsapp_graph_base_url(phone_number_id) + "/media",

            headers=whatsapp_bearer_headers(),

            data={
                "messaging_product": "whatsapp",
                "type": mime_type,
            },

            files={
                "file": (
                    filename
                    or os.path.basename(media_path),
                    media_file,
                    mime_type,
                )
            },

            timeout=WHATSAPP_MEDIA_UPLOAD_TIMEOUT,
        )

    app.logger.warning(
        "[PERF WA] Media upload: %.3fs status=%s mime=%s",
        time.perf_counter() - upload_start,
        upload_response.status_code,
        mime_type,
    )

    if not upload_response.ok:
        raise WhatsAppMediaUploadError(
            "WhatsApp media upload failed "
            f"{upload_response.status_code}: "
            f"{upload_response.text[:1000]}"
        )

    try:
        media_data = upload_response.json()
    except ValueError as exc:
        raise WhatsAppMediaUploadError(
            "WhatsApp media upload returned a non-JSON response."
        ) from exc

    media_id = (media_data or {}).get("id")

    if not media_id:
        raise WhatsAppMediaUploadError(
            "WhatsApp media upload returned no media ID."
        )

    return media_id


def send_whatsapp_voice_note(
    to_phone,
    media_id,
    reply_to_message_id=None,
    business_id=None,
):
    """
    Send an already-uploaded audio clip as a voice note.

    `audio.voice = true` is what makes WhatsApp render the message
    as a push-to-talk bubble. Without it the customer receives an
    audio file, which is not a voice note and is the bug this whole
    path exists to fix.

    `business_id` selects the sending tenant's own number id.

    Raises:
        WhatsAppCredentialsError: no token or phone number ID.
        WhatsAppSendError: the send was rejected.
    """
    import requests

    phone_number_id = (
        resolve_outbound_phone_number_id(business_id)
    )

    if not phone_number_id:
        # Fail closed: sending under the deployment-global number
        # would answer this customer as another business.
        raise WhatsAppCredentialsError(
            "The tenant's WhatsApp identity could not be resolved for "
            "business %s, so a voice note cannot be sent."
            % business_id
        )

    if not WHATSAPP_TOKEN:
        raise WhatsAppCredentialsError(
            "WhatsApp credentials are not configured, so a voice "
            "note cannot be sent."
        )

    payload = {
        "messaging_product": "whatsapp",
        "to": to_phone,
        "type": "audio",
        "audio": {
            "id": media_id,
            "voice": True,
        },
    }

    if reply_to_message_id:
        payload["context"] = {
            "message_id": reply_to_message_id
        }

    send_start = time.perf_counter()

    send_response = requests.post(
        whatsapp_graph_base_url(phone_number_id) + "/messages",

        headers=whatsapp_bearer_headers(
            content_type="application/json",
        ),

        json=payload,

        timeout=WHATSAPP_MEDIA_SEND_TIMEOUT,
    )

    app.logger.warning(
        "[PERF WA] Voice note send: %.3fs status=%s",
        time.perf_counter() - send_start,
        send_response.status_code,
    )

    if not send_response.ok:
        raise WhatsAppSendError(
            "WhatsApp voice note send failed "
            f"{send_response.status_code}: "
            f"{send_response.text[:1000]}"
        )

    return True


def send_whatsapp_audio(
    to_phone,
    audio_path,
    mime_type=None,
    reply_to_message_id=None,
    business_id=None,
):
    """
    Deliver a synthesized reply as a real WhatsApp voice note.

    The agent produced the text; `audio_path` is what the TTS service
    rendered from it. WhatsApp does not accept that render as a
    voice note, so it is normalized first:

        local WAV/PCM/MP3
            -> OGG container, Opus codec, mono, audio/ogg
            -> POST /{phone-number-id}/media
            -> type=audio, audio.id=<media id>, audio.voice=true

    Every step is explicit. A missing ffmpeg, a failed transcode, a
    rejected upload and a rejected send are four different logged
    failures, and none of them is ever reported as a delivery.

    `reply_to_message_id` is the inbound WhatsApp message id. When
    it is available the voice note is anchored to the customer's own
    message, so it belongs to the same conversation.

    `business_id` selects the sending tenant's own number id, and is
    used for both the upload and the send: a clip uploaded against one
    number is not necessarily sendable from another.

    Returns True only when Meta accepted the message.
    """
    import os

    phone_number_id = (
        resolve_outbound_phone_number_id(business_id)
    )

    if not phone_number_id:
        # Fail closed, for the same reason: an unresolved tenant must
        # not be answered from the deployment-global number.
        app.logger.error(
            "[OUTBOUND] Voice note for business %s was not sent: the "
            "tenant's WhatsApp identity could not be resolved.",
            business_id,
        )
        return False

    if not WHATSAPP_TOKEN:
        app.logger.error(
            "WhatsApp credentials are not configured; the voice "
            "note was not sent."
        )
        return False

    if not audio_path or not os.path.isfile(str(audio_path)):
        app.logger.error(
            "WhatsApp audio artifact is missing: %r",
            audio_path,
        )
        return False

    voice_note = None
    owns_voice_note = False

    try:
        # -------------------------------------------------
        # STEP 1: NORMALIZE TO WHATSAPP VOICE-NOTE FORMAT
        # -------------------------------------------------
        #
        # The renderer writes WAV; WhatsApp wants OGG/Opus. A WAV is
        # never uploaded. An ffmpeg that is absent, or built without
        # libopus, fails loudly here instead of producing a file
        # WhatsApp would refuse or mangle.

        try:
            voice_note = tts_service.to_whatsapp_voice_note(
                audio_path,
                mime_type=mime_type,
            )
        except (
            tts_service.FFmpegUnavailableError,
            tts_service.AudioConversionError,
        ) as conversion_error:
            raise WhatsAppAudioFormatError(
                str(conversion_error)
            ) from conversion_error

        voice_note_path = str(voice_note)

        # Only a file this function created may be deleted here. The
        # caller's own TTS artifact stays the caller's to clean up.
        owns_voice_note = voice_note_path != str(audio_path)

        app.logger.warning(
            "[VOICE] Voice note ready: %s",
            voice_note.describe(),
        )

        # -------------------------------------------------
        # STEP 2: UPLOAD TO THE WHATSAPP MEDIA ENDPOINT
        # -------------------------------------------------

        media_id = upload_whatsapp_media(
            voice_note_path,
            voice_note.mime_type,
            business_id=business_id,
        )

        app.logger.warning(
            "[VOICE] Uploaded voice note as media id %s",
            media_id,
        )

        # -------------------------------------------------
        # STEP 3: SEND IT AS A VOICE NOTE
        # -------------------------------------------------

        send_whatsapp_voice_note(
            to_phone,
            media_id,
            reply_to_message_id=reply_to_message_id,
            business_id=business_id,
        )

        return True

    except WhatsAppCredentialsError as error:

        app.logger.error(
            "[VOICE] Voice note credentials error: %s",
            error,
        )

        return False

    except WhatsAppAudioFormatError as error:

        app.logger.error(
            "[VOICE] Voice note conversion failed, nothing was "
            "uploaded: %s",
            error,
        )

        return False

    except WhatsAppMediaUploadError as error:

        app.logger.error(
            "[VOICE] Voice note upload failed, nothing was sent: %s",
            error,
        )

        return False

    except WhatsAppSendError as error:

        app.logger.error(
            "[VOICE] Voice note send failed, the customer was not "
            "notified: %s",
            error,
        )

        return False

    except Exception:

        app.logger.exception(
            "WhatsApp audio delivery failed."
        )

        return False

    finally:
        # No orphaned audio: the temporary OGG is removed whether the
        # send succeeded or failed, and the caller's own artifact is
        # left in place for the caller to clean up.
        if owns_voice_note and voice_note is not None:
            voice_note.cleanup()

# ============================================================
# WHATSAPP AUDIO TRANSCRIPTION
# ============================================================

def download_whatsapp_audio(
    media_id
):
    """
    Download a WhatsApp audio file from Meta.
    Returns the local temporary file path.
    """

    if (
        not WHATSAPP_TOKEN
        or not media_id
    ):
        raise RuntimeError(
            "WhatsApp credentials or media ID are missing."
        )

    import os
    import tempfile
    import requests

    try:

        # ----------------------------------------------------
        # STEP 1: GET MEDIA URL
        # ----------------------------------------------------

        media_url = whatsapp_graph_api_url(
            media_id
        )

        media_response = requests.get(
            media_url,
            headers=whatsapp_bearer_headers(),
            timeout=10
        )

        if not media_response.ok:

            app.logger.error(
                "WhatsApp media lookup failed %s: %s",
                media_response.status_code,
                media_response.text[:1000]
            )

            raise RuntimeError(
                "Could not retrieve WhatsApp audio."
            )

        media_data = (
            media_response.json()
        )

        download_url = (
            media_data.get("url")
        )

        if not download_url:

            raise RuntimeError(
                "WhatsApp did not return an audio URL."
            )

        # ----------------------------------------------------
        # STEP 2: DOWNLOAD AUDIO
        # ----------------------------------------------------

        audio_response = requests.get(
            download_url,
            headers=whatsapp_bearer_headers(),
            timeout=30
        )

        if not audio_response.ok:

            app.logger.error(
                "WhatsApp audio download failed %s: %s",
                audio_response.status_code,
                audio_response.text[:1000]
            )

            raise RuntimeError(
                "Could not download WhatsApp audio."
            )

        # ----------------------------------------------------
        # STEP 3: SAVE TEMPORARILY
        # ----------------------------------------------------

        temp_file = tempfile.NamedTemporaryFile(
            delete=False,
            suffix=".ogg"
        )

        temp_file.write(
            audio_response.content
        )

        temp_file.close()

        return temp_file.name

    except Exception:

        app.logger.exception(
            "WhatsApp audio download failed."
        )

        raise


def download_whatsapp_image(
    media_id
):
    """
    Download a WhatsApp image from Meta.

    Returns:
        tuple:
            image_bytes,
            mime_type
    """

    if (
        not WHATSAPP_TOKEN
        or not media_id
    ):
        raise RuntimeError(
            "WhatsApp credentials or media ID are missing."
        )

    try:

        media_url = whatsapp_graph_api_url(
            media_id
        )

        media_response = requests.get(
            media_url,
            headers=whatsapp_bearer_headers(),
            timeout=10
        )

        if not media_response.ok:

            app.logger.error(
                "WhatsApp image media lookup failed %s: %s",
                media_response.status_code,
                media_response.text[:1000]
            )

            raise RuntimeError(
                "Could not retrieve WhatsApp image."
            )

        media_data = (
            media_response.json()
        )

        download_url = (
            media_data.get("url")
        )

        mime_type = (
            media_data.get(
                "mime_type",
                "image/jpeg"
            )
        )

        if not download_url:

            raise RuntimeError(
                "WhatsApp did not return an image URL."
            )

        image_response = requests.get(
            download_url,
            headers=whatsapp_bearer_headers(),
            timeout=30
        )

        if not image_response.ok:

            app.logger.error(
                "WhatsApp image download failed %s: %s",
                image_response.status_code,
                image_response.text[:1000]
            )

            raise RuntimeError(
                "Could not download WhatsApp image."
            )

        if not image_response.content:

            raise RuntimeError(
                "WhatsApp returned an empty image."
            )

        return (
            image_response.content,
            mime_type
        )

    except Exception:

        app.logger.exception(
            "WhatsApp image download failed."
        )

        raise


class VoiceTranscript:
    """
    A transcribed voice message plus the authoritative language
    decision for that turn.

    This used to be a bare string, which is why the language of a
    voice turn had to be guessed again further down the pipeline. The
    transcript and the decision are produced together here, from the
    same evidence, so they cannot disagree.
    """

    __slots__ = (
        "text",
        "language",
        "provider",
        "stt_language_hint",
        "code_switch",
        "elapsed_ms",
    )

    def __init__(
        self,
        text,
        language,
        provider=None,
        stt_language_hint=None,
        code_switch=False,
        elapsed_ms=0,
    ):
        self.text = text
        self.language = language
        self.provider = provider
        self.stt_language_hint = stt_language_hint
        self.code_switch = code_switch
        self.elapsed_ms = elapsed_ms

    def __repr__(self):
        return (
            f"VoiceTranscript(text={self.text!r}, "
            f"language={self.language!r})"
        )


def process_whatsapp_audio(
    business_id,
    media_id,
    language_hint=None,
    code_switch=False,
):
    """
    Download and transcribe a WhatsApp voice message.

    The returned VoiceTranscript carries the authoritative turn
    language, computed from the transcript itself. The transcript is
    far better evidence than the pre-transcription guess, so the
    decision is deliberately made here, after the audio has been read,
    rather than being carried in from a pre-audio assumption.

    `language_hint` is a *prior* handed to Whisper to improve accuracy
    on a known monolingual customer. It is None when the prior is
    unknown or the customer is known to code-switch, because
    constraining the decoder to one language would then discard the
    other one.

    The transcript is passed into the normal text-message agent
    pipeline, which remains authoritative for restaurant facts.
    """

    audio_path = None
    stt_started = time.perf_counter()

    try:

        audio_path = download_whatsapp_audio(
            media_id
        )

        if not audio_path:
            raise RuntimeError(
                "WhatsApp audio download returned no file."
            )

        # Load the restaurant's currently available menu so
        # Whisper receives real restaurant vocabulary context.
        menu_items = (
            Menu.query
            .filter(
                Menu.business_id == business_id,
                Menu.available.is_(True),
            )
            .order_by(*menu_service.menu_ordering_order())
            .limit(100)
            .all()
        )

        app.logger.warning(
            "[VOICE] STT starting hint=%s code_switch=%s menu_terms=%s",
            language_hint,
            code_switch,
            len(menu_items),
        )

        transcript = transcribe_audio(
            audio_path,
            language=language_hint,
            menu_items=menu_items,
            code_switch=code_switch,
        )

        transcript = (
            transcript
            or ""
        ).strip()

        if not transcript:
            raise RuntimeError(
                "Speech-to-text returned empty text."
            )

        elapsed_ms = int(
            (time.perf_counter() - stt_started) * 1000
        )

        app.logger.warning(
            "[VOICE] STT complete elapsed_ms=%s transcript=%s",
            elapsed_ms,
            transcript,
        )

        return transcript, elapsed_ms

    finally:

        if audio_path:

            try:
                os.remove(
                    audio_path
                )

            except OSError:
                pass

# ============================================================
# SUPPORT EMAIL
# ============================================================

def _smtp_is_configured():
    return bool(
        SMTP_HOST
        and SMTP_USERNAME
        and SMTP_PASSWORD
    )


def _deliver_email(msg, log_label):
    """
    Hand a prepared message to the configured SMTP server.

    Returns True only when the server accepted the message. Every
    failure - unresolvable host, refused TLS, bad credentials, a 5xx
    rejection - is logged and reported as False. Nothing here claims a
    delivery that did not happen, and nothing prints a credential: the
    log records the class of failure and the label only.
    """

    if not _smtp_is_configured():

        app.logger.warning(
            "%s: SMTP is not configured, nothing was sent.",
            log_label
        )

        return False

    try:

        import smtplib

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
            "%s: email delivery failed.",
            log_label
        )

        return False


def send_email(
    recipient,
    subject,
    text_body,
    html_body=None,
    reply_to=None,
    log_label="Email"
):
    """
    Send one email, as both a plain-text part and an HTML part.

    The same SMTP configuration the support ticket route already uses
    (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`,
    `SMTP_USE_TLS`) - no second mail configuration is introduced.

    A multipart/alternative message is built only when an HTML body is
    supplied; a text-only caller still gets a valid single-part message.
    The HTML part is the second part of the alternative, never the
    first, so a client that cannot render HTML still shows the text.

    Returns True only on an accepted delivery.
    """

    if not recipient:
        return False

    try:

        from email.message import EmailMessage

        msg = EmailMessage()

        msg["Subject"] = subject
        msg["From"] = SMTP_USERNAME
        msg["To"] = recipient

        if reply_to:
            msg["Reply-To"] = reply_to

        msg.set_content(text_body)

        if html_body:
            msg.add_alternative(
                html_body,
                subtype="html"
            )

    except Exception:

        app.logger.exception(
            "%s: the message could not be built.",
            log_label
        )

        return False

    return _deliver_email(msg, log_label)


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

    return send_email(
        recipient,
        subject,
        body,
        html_body=None,
        reply_to=reply_to,
        log_label="Support email"
    )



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

    paid_at records when the payment was FIRST confirmed. Payment
    providers redeliver callbacks, so this function must be safe to
    call more than once for the same payment: re-stamping paid_at on
    every replay would rewrite the authoritative revenue timestamp.
    """

    order.payment_status = PAYMENT_PAID

    if not order.paid_at:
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

def run_customer_agent(
    business,
    phone,
    message,
    customer_name=None,
    image_context=None,
    turn_message_id=None,
):

    """
    Find/create customer, load recent memory, run central
    AI agent and save conversation.

    turn_message_id is the inbound Meta message id (wamid) when the
    turn was delivered by WhatsApp. It is threaded to run_agent and
    recorded on the Conversation row so a replayed delivery cannot
    duplicate the business effects or the history record. It is None
    for callers that are not driven by an inbound WhatsApp turn.
    """

    _rca_start = time.perf_counter()

    customer = Customer.query.filter_by(
        phone=phone,
        business_id=business.id
    ).first()

    app.logger.warning(
        "[PERF RCA] customer lookup: %.3fs",
        time.perf_counter() - _rca_start,
    )

    if not customer:

        customer = Customer(
            name=customer_name or "New Customer",
            phone=phone,
            language="English",
            business_id=business.id
        )

        db.session.add(customer)

        db.session.flush()
        
    elif (
        customer_name
        and (
            not customer.name
            or customer.name == "New Customer"
        )
    ):
        customer.name = customer_name


    # ========================================================
    # DETECT CURRENT CUSTOMER LANGUAGE
    # ========================================================

    _rca_stage = time.perf_counter()

    # The customer's established language is the *preference*, and is
    # passed in as such so an ambiguous turn defers to it. It used to
    # be passed as `fallback` and then the result was written straight
    # back onto the column with no confidence gate, so a single "ok"
    # permanently rewrote a French customer's stored language to
    # English.
    #
    # This is the only place Customer.language is updated, and it now
    # updates only on a confident single-language decision.
    turn_language = resolve_turn_language(
        message,
        preference=customer.language,
    )

    response_language = resolve_response_language(
        turn_language
    )

    detected_language = persisted_preference_value(
        turn_language
    )

    app.logger.warning(
        "[PERF RCA] language detection: %.3fs turn=%s",
        time.perf_counter() - _rca_stage,
        describe_turn_language(turn_language),
    )

    if should_update_persisted_preference(
        turn_language,
        current_preference=customer.language,
    ):
        customer.language = detected_language
    elif not customer.language:
        # Never leave the column empty; it has always held a value.
        customer.language = detected_language
        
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

    result = run_agent(
        business.id,
        customer.phone,
        message,
        # The authoritative *response* language, which for a
        # code-switched turn is "French/English". The persisted
        # preference above stores only the primary language, because
        # Customer.language is a single column; the agent still needs
        # to be told the turn was bilingual so it can answer that way.
        response_language.name,
        history,
        image_context,
        turn_message_id=turn_message_id,
    )

    app.logger.warning(
        "[PERF RCA] run_agent: %.3fs",
        time.perf_counter() - _rca_stage,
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

    _rca_stage = time.perf_counter()

    # The record carries the inbound wamid, so a replayed delivery
    # of the same message cannot append a second equivalent row.
    add_conversation_once(
        conversation,
        turn_message_id=turn_message_id,
    )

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

def whatsapp_phone_number_id_from_event(
    value
):

    """
    The Meta phone_number_id that actually delivered this event.

    Returned as a stripped string, or None when the payload carries
    no number id at all. Legacy and locally constructed payloads do
    not carry one, and callers must be able to tell "this event has
    no number id" apart from "this event has a number id we do not
    own", because only the second is a configuration gap.
    """

    metadata = (
        value.get(
            "metadata",
            {}
        )
        if isinstance(value, dict)
        else {}
    )

    raw_phone_number_id = (
        metadata.get(
            "phone_number_id"
        )
        if isinstance(metadata, dict)
        else None
    )

    if raw_phone_number_id is None:

        return None

    return str(raw_phone_number_id).strip() or None


def find_whatsapp_business(value):

    """
    Resolve the tenant that owns an inbound Meta event.

    A phone_number_id identifies exactly one WhatsApp Business
    number, so the mapping is resolved deterministically:

      * the number id is mapped to a tenant
          -> that tenant, and no other.

      * the number id is present but unmapped, AND this deployment
        has configured at least one tenant mapping
          -> None. This case previously fell back to "the first
          business by id", which answers a real customer on one
            restaurant's behalf with another restaurant's menu,
            prices and WhatsApp number. Once a deployment has opted
            in to the mapping, an unmapped number is a
            configuration gap, not a reason to guess.

      * the number id is absent, or no tenant has ever configured
        one
          -> the first business, unchanged. A deployment that has
            never used the column has no mapping to violate, so
            local development and the existing tests keep behaving
            exactly as before.

    None means "this event belongs to no configured tenant". The
    webhook records that durably rather than discarding the message.
    """

    phone_number_id = whatsapp_phone_number_id_from_event(
        value
    )

    column = getattr(
        Business,
        "whatsapp_phone_number_id",
        None
    )

    if (
        column is None
        or not phone_number_id
    ):

        return (
            Business.query
            .order_by(
                Business.id.asc()
            )
            .first()
        )

    business = Business.query.filter(
        column == phone_number_id
    ).first()

    if business:

        return business

    # This deployment uses the mapping, so the number above is
    # genuinely unknown here and must not be answered by an
    # arbitrary tenant.
    any_mapping_configured = Business.query.filter(
        column.isnot(None),
        column != "",
    ).first()

    if any_mapping_configured is not None:

        return None

    return (
        Business.query
        .order_by(
            Business.id.asc()
        )
        .first()
    )


# ============================================================
# HOME
# ============================================================

@app.route("/")
def home():

    return render_template(
        "index.html"
    )

# ============================================================
# RESTAURANT AI DEMO
# ============================================================

from itsdangerous import (
    URLSafeTimedSerializer,
    BadSignature,
    SignatureExpired,
)


DEMO_RESTAURANT_NAME = (
    "Italian Ice Cream Cornetto"
)

DEMO_TRIAL_SECONDS = (
    4 * 24 * 60 * 60
)


def get_demo_business():
    return (
        Business.query
        .filter_by(
            name=DEMO_RESTAURANT_NAME
        )
        .first()
    )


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

                    # This is a demo-data teardown, not a business
                    # transition, so it deliberately does NOT go
                    # through transition_order_status(): wiping a
                    # sandbox must not attempt notifications, must not
                    # fail halfway on one bad row, and must not
                    # attempt an inventory release for rows that may
                    # already be released. The canonical status is
                    # still used so a reset demo order and a
                    # customer-cancelled one are indistinguishable to
                    # any query that filters on status.
                    order.status = STATUS_CANCELLED
                    order.cancelled_at = utcnow()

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

        user = User.query.filter_by(
            email=email
        ).first()

        if (
            user
            and check_password_hash(
                user.password,
                password
            )
        ):

            session.clear()

            session["user_id"] = user.id

            flash(
                f"Welcome back, {user.username}.",
                "success"
            )

            return redirect(
                "/dashboard"
            )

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

        if len(password) < 6:

            flash(
                "Password must be at least 6 characters.",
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
            language=language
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

        flash(
            "Account created successfully. Sign in to continue.",
            "success"
        )

        return redirect(
            "/login"
        )

    return render_template(
        "register.html"
    )


# ============================================================
# PASSWORD RECOVERY
# ============================================================
#
# Phase 1.6A. Two unauthenticated screens, reachable from a
# "Forgot password?" link on the login page:
#
#   GET  /forgot-password          ask for a reset link
#   POST /forgot-password
#   GET  /reset-password/<token>   choose a new password
#   POST /reset-password/<token>
#
# Both POSTs are CSRF-protected unconditionally by the hook just below
# (see AUTH_RECOVERY_CSRF_ENDPOINTS) and rate limited by
# services/auth/password_reset.py.
#
# What the forgot-password response is allowed to say
# --------------------------------------------------
# For a handled request: exactly one thing, whether or not the address
# is registered - the neutral confirmation, which instructs rather than
# claims. That is the only way the form cannot be used to discover
# which email addresses hold an account, which is the whole question
# an attacker asks it.
#
# The consequence is stated plainly here because it is a real
# limitation, not an oversight: when SMTP delivery fails for a
# *registered* address, the user is shown the same neutral text rather
# than an error. Telling them the mail failed would confirm the address
# is registered. The failure is instead recorded at ERROR level in the
# application log and the undelivered token is destroyed, so the
# deployment is never left holding a live link nobody received. An
# operator sees the outage; a prober learns nothing.
#
# When the request budget is exhausted the answer is a distinct
# rate-limit message instead. It still reveals nothing about the
# address: the budget is charged before any lookup, so registered and
# unknown addresses are refused identically. Showing the neutral
# text here as well would tell the user to check an inbox into which
# nothing was ever attempted.

#: Neutral for every handled outcome. An instruction, not a delivery
#: claim: it promises nothing about whether an email was sent, so it
#: stays true when SMTP or PUBLIC_BASE_URL is broken.
RESET_REQUEST_MESSAGE = NEUTRAL_REQUEST_MESSAGE


def _client_key():
    """
    The caller's network identity, for rate limiting only.

    `request.remote_addr` is behind a proxy in most deployments, so it
    is only as good as the proxy. That is acceptable for a rate limit
    (over-counting a shared NAT is the safe direction) and it is never
    used for authorisation or for building a URL.
    """

    return request.remote_addr or "unknown"


def _normalize_email(value):
    """
    Normalise an address for account lookup.

    Exactly what /login and /register do - strip, then lower - so a
    request that logs in successfully can also recover, and a request
    that fails to log in cannot be used to probe.
    """

    return str(value or "").strip().lower()


@app.route(
    "/forgot-password",
    methods=["GET", "POST"]
)
def forgot_password():

    if request.method == "POST":

        email = _normalize_email(
            request.form.get("email")
        )

        if not email or "@" not in email:

            flash(
                "Enter a valid email address.",
                "error"
            )

            return render_template(
                "forgot_password.html",
                email=email
            )

        if not allow_reset_request(
            _client_key(),
            email
        ):

            # Over budget. A distinct message is safe here precisely
            # because the budget is charged above, before any account
            # lookup: registered and unknown addresses hit this branch
            # at the same point, so the refusal says nothing about the
            # address. The neutral text is wrong to show here - it
            # would tell the user to check an inbox into which nothing
            # was ever attempted.
            app.logger.warning(
                "Password reset request rate limited."
            )

            flash(
                RATE_LIMITED_MESSAGE,
                "error"
            )

            return redirect(
                url_for("forgot_password")
            )

        user = User.query.filter_by(
            email=email
        ).first()

        if user is not None:

            _issue_and_deliver_reset(user)

        # Same response either way. No branch above can change what is
        # rendered, only what is logged and what is emailed.
        flash(
            RESET_REQUEST_MESSAGE,
            "success"
        )

        return redirect(
            url_for("forgot_password")
        )

    return render_template(
        "forgot_password.html",
        email=""
    )


def _issue_and_deliver_reset(user):
    """
    Mint a reset link for `user` and try to deliver it.

    Returns True only when the mail server accepted the message. On any
    failure the token is revoked before returning, so a link that was
    never delivered cannot be redeemed by anyone who guesses it.

    The plaintext token exists only as a local variable and inside the
    email body. It is not logged, not flashed, and not stored.
    """

    try:

        base_url = public_base_url()

    except BaseUrlError as error:

        app.logger.error(
            "Password reset not attempted for user=%s: %s",
            user.id,
            error
        )

        return False

    token = issue_reset_token(user)

    try:

        reset_link = build_reset_link(
            token,
            base_url=base_url
        )

    except BaseUrlError as error:

        app.logger.error(
            "Password reset link could not be built for "
            "user=%s: %s",
            user.id,
            error
        )

        revoke_reset_token(user)

        return False

    subject, text_body, html_body = build_reset_email(
        user.username,
        reset_link,
        support_email=SUPPORT_EMAIL
    )

    delivered = send_email(
        user.email,
        subject,
        text_body,
        html_body=html_body,
        log_label="Password reset email"
    )

    if not delivered:

        # The link never left the building. Destroy it rather than
        # leaving a live token for an account owner who has no way to
        # learn it exists.
        revoke_reset_token(user)

        app.logger.error(
            "Password reset email was not delivered for user=%s; "
            "the reset token has been revoked. Check SMTP_HOST, "
            "SMTP_PORT, SMTP_USERNAME, SMTP_PASSWORD and "
            "SMTP_USE_TLS.",
            user.id
        )

        return False

    app.logger.info(
        "Password reset email delivered for user=%s "
        "(the token and the recipient are never logged)",
        user.id
    )

    return True


@app.route(
    "/reset-password/<path:token>",
    methods=["GET", "POST"]
)
def reset_password(token):

    # A token is validated on GET too, so an invalid link is reported
    # before the user types a password into a form that could never
    # work. It is NOT consumed here: opening the link must not change
    # the password or burn the link, so validation and consumption stay
    # separate steps.
    try:

        validate_reset_token(token)

        token_valid = True

    except PasswordResetError:

        token_valid = False

        app.logger.info(
            "A password reset link was refused (invalid, expired, "
            "already used, or wrong purpose)."
        )

    if request.method == "POST":

        # Charged per submission only, never per page view: mail
        # clients and security scanners prefetch links in a GET, and
        # spending the budget on those would lock out the real owner
        # before they typed anything.
        if not allow_reset_attempt(_client_key()):

            app.logger.warning(
                "Password reset submission rate limited."
            )

            flash(
                "Too many attempts. Please wait a few minutes and "
                "request a new reset link.",
                "error"
            )

            return render_template(
                "reset_password.html",
                token=token,
                token_valid=token_valid
            )

        password = request.form.get(
            "password",
            ""
        )

        confirmation = request.form.get(
            "confirm_password",
            ""
        )

        if not token_valid:

            flash(
                "This reset link is invalid or has expired. "
                "Please request a new one.",
                "error"
            )

            return render_template(
                "reset_password.html",
                token=token,
                token_valid=False
            )

        problem = validate_password(
            password,
            confirmation
        )

        if problem is not None:

            flash(
                problem,
                "error"
            )

            return render_template(
                "reset_password.html",
                token=token,
                token_valid=True
            )

        try:

            complete_reset(
                token,
                password,
                confirmation
            )

        except PasswordResetError:

            flash(
                "This reset link is invalid or has expired. "
                "Please request a new one.",
                "error"
            )

            return render_template(
                "reset_password.html",
                token=token,
                token_valid=False
            )

        except ValueError as error:

            # validate_password() ran above and passed; a policy
            # failure here means the two calls disagreed, which is a
            # bug rather than user error. Nothing was committed.
            db.session.rollback()

            app.logger.error(
                "Password reset refused after policy validation: %s",
                error
            )

            flash(
                "Choose a different password and try again.",
                "error"
            )

            return render_template(
                "reset_password.html",
                token=token,
                token_valid=True
            )

        except Exception:

            db.session.rollback()

            app.logger.exception(
                "Password reset failed for a validated token."
            )

            flash(
                "We couldn't update your password. "
                "Please try again.",
                "error"
            )

            return render_template(
                "reset_password.html",
                token=token,
                token_valid=True
            )

        # No session is opened. Recovery returns the user to the login
        # page like any other visitor; the new password is proved by
        # signing in with it.
        flash(
            "Your password has been updated. Please sign in.",
            "success"
        )

        return redirect(
            url_for("login")
        )

    return render_template(
        "reset_password.html",
        token=token,
        token_valid=token_valid
    )


# ============================================================
# ACCOUNT RECOVERY — FORGOTTEN EMAIL (Phase 1.6B)
# ============================================================
#
# Two flows, split by what this application can actually verify:
#
#   GET  /forgot-email                        record a manual request
#   POST /forgot-email
#   GET  /account/email                       change *your own* address
#   POST /account/email                           (signed in + password)
#   GET  /account/email/confirm/<token>       confirm the new address
#   POST /account/email/confirm/<token>
#   GET  /admin/account-recovery              staff inbox
#   POST /admin/account-recovery/<id>/resolve staff action, noted
#
# There is no verified phone number, no backup address, no second
# factor and no external identity provider in this application, so an
# owner who has lost the address AND the password has no self-service
# channel left to prove anything with. The public form therefore does
# not pretend otherwise: it records an auditable request with no
# lookup of any kind, and a staff member verifies identity out-of-band
# (only the ADMIN_EMAIL account can reach the staff routes) before any
# account is touched — with a note saying what was verified, required
# by the service, not by the template.
#
# /account/email is the safe self-service half: session + current
# password, then a confirmation link delivered to the NEW address so
# control of that address is proven too. The account keeps signing in
# with the old address until that link is opened.
#
# Both anonymous POSTs are CSRF-protected unconditionally by the hook
# below and rate limited in the service.

@app.route(
    "/forgot-email",
    methods=["GET", "POST"]
)
def forgot_email():

    if request.method == "POST":

        values = {
            "name": request.form.get("name"),
            "contact_hint": request.form.get("contact_hint"),
            "restaurant_hint": request.form.get("restaurant_hint"),
            "details": request.form.get("details"),
        }

        # Field rules first — a malformed submission is answered on
        # its merits and costs nobody's budget, exactly like
        # /forgot-password's address check.
        try:

            validate_recovery_request_fields(**values)

        except ValueError as exc:

            flash(str(exc), "error")

            return render_template(
                "forgot_email.html",
                values=values
            )

        # Then the budget, before the write.
        if not allow_recovery_request(_client_key()):

            app.logger.warning(
                "Account recovery request rate limited."
            )

            flash(
                REQUEST_RATE_LIMITED_MESSAGE,
                "error"
            )

            return redirect(
                url_for("forgot_email")
            )

        try:

            row = submit_recovery_request(
                request_ip=_client_key(),
                **values
            )

        except ValueError as exc:

            db.session.rollback()

            flash(str(exc), "error")

            return render_template(
                "forgot_email.html",
                values=values
            )

        except Exception:

            db.session.rollback()

            app.logger.exception(
                "Account recovery request could not be recorded."
            )

            flash(
                "We couldn't record your request. Please try again.",
                "error"
            )

            return render_template(
                "forgot_email.html",
                values=values
            )

        # The acknowledgement says only what this requester just did
        # and just gave us; it is issued for every accepted submission
        # and therefore confirms nothing about any account.
        flash(
            REQUEST_ACKNOWLEDGEMENT.format(
                reference=row.reference
            ),
            "success"
        )

        return redirect(
            url_for("forgot_email")
        )

    return render_template(
        "forgot_email.html",
        values={}
    )


@app.route(
    "/account/email",
    methods=["GET", "POST"]
)
def account_email():

    if "user_id" not in session:

        return redirect(
            url_for("login")
        )

    user = db.session.get(
        User,
        session["user_id"]
    )

    if user is None:

        session.clear()

        return redirect(
            url_for("login")
        )

    if request.method == "POST":

        # Abandoning a staged change must be possible without
        # completing it, and it must move nothing.
        if request.form.get("cancel") == "1":

            cancel_pending_email_change(user)

            flash(
                "The pending email change was cancelled. "
                "Your address has not changed.",
                "success"
            )

            return redirect(
                url_for("account_email")
            )

        if not allow_email_change_attempt(
            _client_key(),
            user.id
        ):

            app.logger.warning(
                "Email change request rate limited for user=%s",
                user.id,
            )

            flash(
                EMAIL_CHANGE_RATE_LIMITED_MESSAGE,
                "error"
            )

            return redirect(
                url_for("account_email")
            )

        try:

            token, new_email = request_email_change(
                user,
                request.form.get("new_email"),
                request.form.get("current_password"),
            )

        except EmailChangeError as exc:

            flash(str(exc), "error")

            return render_template(
                "account_email.html",
                user=user
            )

        # From here the only thing that can fail is delivery, and this
        # page is allowed to say so plainly: the requester is already
        # authenticated as the account's owner, so there is no
        # enumeration to protect — unlike /forgot-password, an honest
        # error here reveals nothing an attacker in this session could
        # not already see.
        try:

            link = build_email_change_link(token)

        except BaseUrlError:

            cancel_pending_email_change(user)

            app.logger.error(
                "Email change confirmation refused: PUBLIC_BASE_URL "
                "is not configured."
            )

            flash(
                "The confirmation email could not be sent: this "
                "server's public URL is not configured. Please "
                "contact support.",
                "error"
            )

            return redirect(
                url_for("account_email")
            )

        subject, text_body, html_body = build_email_change_email(
            user.username,
            new_email,
            link,
            support_email=SUPPORT_EMAIL or ADMIN_EMAIL,
        )

        delivered = send_email(
            new_email,
            subject,
            text_body,
            html_body,
            log_label="Email change confirmation",
        )

        if not delivered:

            # Nothing was accepted: destroy the pending state instead
            # of leaving a live link nobody received, and say so.
            cancel_pending_email_change(user)

            flash(
                "The confirmation email could not be sent. Please "
                "try again in a few minutes.",
                "error"
            )

            return redirect(
                url_for("account_email")
            )

        flash(
            f"A confirmation link was sent to {new_email}. Open it "
            "to finish the change.",
            "success"
        )

        return redirect(
            url_for("account_email")
        )

    return render_template(
        "account_email.html",
        user=user
    )


@app.route(
    "/account/email/confirm/<path:token>",
    methods=["GET", "POST"]
)
def confirm_email_change(token):

    if request.method == "POST":

        try:

            user = apply_email_change_confirmation(token)

        except EmailChangeError as exc:

            flash(str(exc), "error")

            return redirect(
                url_for(
                    "confirm_email_change",
                    token=token
                )
            )

        # No session is opened here, by design: the change is proved
        # by the link, and the *next* sign-in is with the new address
        # — the same shape as a password reset. The old address stops
        # working for login in that same commit.
        flash(
            f"Your email address has been changed to {user.email}. "
            "Please sign in with it.",
            "success"
        )

        return redirect(
            url_for("login")
        )

    # GET changes nothing: it renders the confirmation, or the refusal
    # for a link that is dead. Opening a link must not burn it.
    try:

        user = validate_email_change_token(token)

        token_valid = True

    except EmailChangeError:

        user = None

        token_valid = False

    return render_template(
        "confirm_email_change.html",
        token=token,
        token_valid=token_valid,
        pending_email=(
            user.pending_email if token_valid else None
        ),
        invalid_message=CONFIRM_LINK_INVALID_MESSAGE
        if not token_valid else None
    )


@app.route(
    "/admin/account-recovery"
)
def admin_account_recovery():

    user, error = support_admin_required()

    if error:

        return error

    status = request.args.get(
        "status",
        "").strip()

    query = AccountRecoveryRequest.query

    if status:

        query = query.filter_by(status=status)

    recovery_requests = (

        query
        .order_by(
            AccountRecoveryRequest.created_at.desc()
        )
        .all()
    )

    return render_template(

        "admin_account_recovery.html",

        recovery_requests=recovery_requests,

        current_status=status
    )


@app.route(
    "/admin/account-recovery/<int:request_id>/resolve",
    methods=["POST"]
)
def resolve_account_recovery_request(request_id):

    user, error = support_admin_required()

    if error:

        return error

    action = str(
        request.form.get("action") or ""
    ).strip()

    try:

        row = resolve_recovery_request(
            request_id,
            action,
            note=request.form.get("note"),
            handled_by=user.id,
            target_email=request.form.get("target_email"),
            new_email=request.form.get("new_email"),
        )

    except RecoveryResolutionError as exc:

        flash(str(exc), "error")

        return redirect(
            url_for("admin_account_recovery")
        )

    except Exception:

        db.session.rollback()

        app.logger.exception(
            "Staff action on recovery request %s failed.",
            request_id,
        )

        flash(
            "The request could not be updated. Please try again.",
            "error"
        )

        return redirect(
            url_for("admin_account_recovery")
        )

    if row.status == "declined":

        flash(
            f"Request {row.reference} declined.",
            "success"
        )

    elif action == "apply":

        flash(
            f"Request {row.reference} resolved: the account's "
            f"email address is now {row.user.email}.",
            "success"
        )

    else:

        flash(
            f"Request {row.reference} resolved.",
            "success"
        )

    return redirect(
        url_for("admin_account_recovery")
    )


# ============================================================
# PASSWORD RECOVERY CSRF
# ============================================================
#
# The application's global CSRF hook deliberately stands down when
# there is no signed-in user: with no session-bound privilege there is
# nothing for a cross-site request to borrow, and the route's own
# authentication answers instead.
#
# Recovery is the exception, and it is an exception about *this* pair of
# routes rather than about being anonymous:
#
#   /reset-password/<token> takes a plaintext new password in a POST
#   body. Leaving it open makes password entry a cross-site surface
#   reachable without any credential at all.
#
#   /forgot-password turns any visitor's browser into a mail trigger
#   for an address of the attacker's choosing, which is a delivery
#   amplifier against a third party's inbox.
#
# Both are therefore enforced unconditionally, whether or not anyone is
# signed in, using the same helper and the same signed, session-bound
# token as every other form in the application.

AUTH_RECOVERY_CSRF_ENDPOINTS = frozenset({
    "forgot_password",
    "reset_password",
    # Phase 1.6B: the two anonymous write paths — recording a
    # recovery request, and confirming an email change from a link
    # (whose POST body carries the session's CSRF token, taken from
    # the confirmation page the same way the reset page's is).
    "forgot_email",
    "confirm_email_change",
})


@app.before_request
def _password_recovery_csrf():
    if request.endpoint in AUTH_RECOVERY_CSRF_ENDPOINTS:
        return csrf_protect()

    return None


@app.after_request
def _password_recovery_response_headers(response):
    """
    A recovery token travels in a URL, so the responses that render
    one are hardened against the two places a URL leaks from.

      no-referrer     keeps the token out of the `Referer` header of
                      any request the page makes, including to a
                      third party. These pages load only same-origin
                      assets today; that is not a property to depend
                      on forever.
      no-store        keeps a valid token out of the browser cache and
                      out of any proxy cache, where it would outlive
                      its 30 minutes for the next person to hit Back.

    Covers both the Phase 1.6A reset pages and the Phase 1.6B email
    change confirmation, which carries its bearer token in exactly the
    same way.
    """

    if request.endpoint in ("reset_password", "confirm_email_change"):
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"

    return response


# ============================================================
# DASHBOARD
# ============================================================

@app.route("/dashboard")
def dashboard():

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    businesses = Business.query.filter_by(
        owner_id=session["user_id"]
    ).all()

    # Setup state per business, so the dashboard can offer "continue
    # setup" only to restaurants that are actually mid-onboarding.
    setup_states = {}

    if businesses:

        records = RestaurantOnboarding.query.filter(
            RestaurantOnboarding.business_id.in_(
                [business.id for business in businesses]
            )
        ).all()

        setup_states = {
            record.business_id: (
                "live" if record.went_live_at else "pending"
            )
            for record in records
        }

    return render_template(
        "dashboard.html",
        businesses=businesses,
        setup_states=setup_states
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

        db.session.commit()

        # A brand-new restaurant has nothing configured yet, so it
        # lands in its own onboarding wizard instead of an empty
        # dashboard with no next step.
        return redirect(
            f"/business/{business.id}/onboarding"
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

    order.total_price = total

    return total


def order_can_be_modified(order):

    # Compare through the canonical vocabulary. The old literal check
    # against "Pending"/"Preparing" only matched rows written before the
    # lifecycle existed, so an order created as canonical NEW could
    # never be modified.
    return normalize_status(order.status) in {
        STATUS_NEW,
        STATUS_PREPARING,
    }


def order_can_be_cancelled(order):

    # The canonical cancellation predicate. Terminal states (COMPLETED,
    # CANCELLED) are refused; the lifecycle service re-checks this under
    # the row lock, so this is the cheap pre-filter, not the guarantee.
    return can_cancel(order.status)


# ============================================================
# BUSINESS OPERATIONS DASHBOARD (PHASE 1.4)
# ============================================================
#
# This is the screen an owner opens to answer "what is happening in my
# restaurant right now". Every number, card and alert on it comes from
# services.dashboard.service, which reads the same tables the order
# pipeline, the order station and the menu service already write to.
#
# Two rules are enforced here rather than left to the template:
#
#   1. The restaurant comes from the URL but the *permission* comes
#      from the session. A business_id in a query string is a request,
#      not an authorisation, so both must agree before anything is
#      read. The same shape as `_import_owner_required`: refuse on
#      None, so authorisation cannot be forgotten at a call site.
#
#   2. No widget decides anything. The service returns real values or
#      None, and the template renders what it is given.


def _dashboard_business_or_refuse(business_id):
    """
    The restaurant this session may view, or a response that refuses.

    No session is a login redirect; a session that does not own the
    restaurant is a 404. A 404 rather than a 403 is deliberate and is
    what the rest of the app does: confirming that another
    restaurant's dashboard exists is itself a disclosure.
    """

    if "user_id" not in session:
        return None, redirect("/login")

    business = Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"],
    ).first()

    if business is None:
        return None, ("Business not found", 404)

    return business, None


@app.route(
    "/business/<int:business_id>"
)
def business_dashboard(
    business_id
):

    business, refusal = _dashboard_business_or_refuse(business_id)

    if refusal is not None:
        return refusal

    view = dashboard_service.build_view(business)

    return render_template(
        "business_dashboard.html",
        business=business,
        view=view,
        metrics=view["metrics"],
        board=view["board"],
        attention=view["attention"],
        activity=view["activity"],
        widget_errors=view["errors"],
        onboarding_pending=bool(
            getattr(business, "onboarding", None)
            and not business.onboarding.went_live_at
        ),
    )


@app.route(
    "/business/<int:business_id>/dashboard/live"
)
def business_dashboard_live(
    business_id
):
    """
    The parts of the dashboard that change while nobody is looking at
    them: today's numbers, the live board and the alert count.

    Polled by the dashboard instead of re-rendering the page, because
    the expensive part of this screen is not the HTML — it is deciding
    that nothing changed, which a full reload throws away.

    The response is the same tenant-scoped data the page renders, from
    the same service, so the two cannot disagree.
    """

    business, refusal = _dashboard_business_or_refuse(business_id)

    if refusal is not None:
        return refusal

    metrics = dashboard_service.today_metrics(business.id)
    board = dashboard_service.live_board(business.id)
    attention = dashboard_service.attention(business)

    return jsonify({
        "generated_at": dashboard_service.utcnow().isoformat(),
        "timezone_label": metrics.get("timezone_label", "UTC"),
        "metrics": {
            "orders": metrics.get("orders", 0),
            "revenue": metrics.get("revenue", 0.0),
            "open_orders": metrics.get("open_orders", 0),
            "paid_orders": metrics.get("paid_orders", 0),
            "active_customers": metrics.get("active_customers", 0),
            "messages": metrics.get("messages", 0),
        },
        "board": [
            {
                "key": column["key"],
                "label": column["label"],
                "orders": [
                    {
                        "reference": card["reference"],
                        "customer_name": card["customer_name"],
                        "status_label": card["status_label"],
                        "total": card["total"],
                        "item_count": card["item_count"],
                        "age": card["age"],
                    }
                    for card in column["orders"]
                ],
            }
            for column in board["columns"]
        ],
        "board_total": board["total"],
        "board_truncated": board["truncated"],
        "alerts": [
            {
                "kind": alert["kind"],
                "severity": alert["severity"],
                "title": alert["title"],
                "count": alert["count"],
            }
            for alert in attention["alerts"]
        ],
        "critical": attention["critical"],
    })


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

    order = Order.query.filter_by(
        id=order_id,
        business_id=business.id
    ).first()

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

    item = OrderItem.query.filter_by(
        id=item_id,
        order_id=order.id
    ).first()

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

        if quantity < 1:

            return (
                "Quantity must be at least 1.",
                400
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

    # Free any reserved ingredient stock. Leaking a reservation here
    # makes that stock permanently unavailable to every other
    # customer of this tenant.
    #
    # The transition service performs the release and the status write
    # in one transaction, so an order can never end up CANCELLED while
    # still holding a reservation.
    try:

        transition_order_status(
            order,
            STATUS_CANCELLED,
            actor=f"dashboard:user{session['user_id']}",
            business_id=business.id,
        )

    except OrderLifecycleError as error:

        db.session.rollback()

        return (str(error), 400)

    except Exception:

        db.session.rollback()

        app.logger.exception(
            "Could not cancel order %s.",
            order_id,
        )

        return (
            "Could not cancel the order.",
            500,
        )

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

    # ==========================================
    # FILTERS
    # ==========================================
    #
    # Every filter value is validated by the read library before it
    # reaches the database. A value the library cannot honour (an
    # unknown status, a malformed date) is refused rather than silently
    # ignored, because "show me failed payments" returning every order
    # is a wrong answer, not an empty one. Pagination parameters are
    # normalized instead of refused: a page size is a display
    # preference, and a bad one should not stop the page loading.
    try:

        filters = parse_filters(request.args)

    except OrderFilterError as error:

        return str(error), 400

    # ==========================================
    # ONE BOUNDED PAGE
    # ==========================================
    #
    # `list_orders` scopes every query to this business, reads at most
    # one page, and loads the page's item lines in a single batched
    # query. The route never calls `.all()` over the whole table.
    view = list_orders(business.id, filters)

    # Pagination links are built from the raw query string so a page
    # link carries the active filters, the chosen sort and the page
    # size back to the server unchanged. Rebuilding them from the
    # parsed values would lose the exact text the operator typed.
    def page_url(page_number):

        args = request.args.to_dict(flat=True)

        args["page"] = page_number

        return (
            f"/business/{business.id}/orders?"
            + urlencode(args)
        )

    return render_template(

        "orders.html",

        business=business,

        orders=view["orders"],

        view=view,

        filters=view["filters"],

        previous_url=page_url(view["previous_page"]),

        next_url=page_url(view["next_page"]),

        status_options=sorted(ALL_STATUSES),

        payment_options=list(PAYMENT_STATES),

        fulfillment_options=sorted(ALL_FULFILLMENT_METHODS),

        sort_options=[
            ("newest", "Newest first"),
            ("oldest", "Oldest first"),
        ],

        page_size_options=sorted({
            10,
            PAGE_SIZE,
            50,
            MAX_PAGE_SIZE,
        }),
    )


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
# Legacy dashboard status names mapped onto the canonical
    # vocabulary. The dropdown in orders.html still posts the old
    # strings, so they are translated here rather than changing the
    # template and every existing bookmarked action URL.
    legacy_status_map = {
        "Pending": "NEW",
        "Preparing": "PREPARING",
        "Ready": "READY",
        "Completed": "COMPLETED",
        "Cancelled": "CANCELLED",
    }

    new_status = legacy_status_map.get(
        new_status,
        new_status,
    )

    # ==========================================
    # CANONICAL STATE TRANSITION
    # ==========================================
    #
    # The lifecycle service is the only writer of Order.status. It
    # re-reads the order under a row lock, rejects illegal moves, and
    # owns the inventory side effects that belong to CANCELLED and
    # COMPLETED. Doing it here rather than inline is what stops the
    # dashboard, the AI cancel tool and the order executor from
    # holding three different opinions about what is legal.

    try:

        transition_order_status(
            order,
            new_status,
            actor=(
                f"dashboard:user{session['user_id']}"
            ),
            business_id=business.id,
        )

    except OrderLifecycleError as error:

        db.session.rollback()

        app.logger.warning(
            "Rejected status change for order %s: %s",
            order_id,
            error,
        )

        return (str(error), 400)

    except Exception:

        db.session.rollback()

        app.logger.exception(
            "Could not update the status of order %s.",
            order_id,
        )

        return (
            "Could not update the order because the "
            "transition could not be completed.",
            500,
        )

    # Learn customer preferences only after the order is completed.
    if new_status == "COMPLETED":

        try:
            learn_customer_preferences_from_order(order)

        except Exception:
            app.logger.exception(
                "Customer preference learning failed for order %s.",
                order.id,
            )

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

    order = Order.query.filter_by(
        id=order_id,
        business_id=business.id
    ).first()

    if not order:

        return "Order not found.", 404

    if normalize_status(order.status) == STATUS_CANCELLED:

        return (
            "A cancelled order cannot be marked as paid.",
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

    mark_order_as_paid(

        order,

        payment_method=payment_method,

        transaction_id=transaction_id
    )

    try:

        db.session.commit()

    except Exception:

        db.session.rollback()

        app.logger.exception(
            "Could not mark order %s as paid.",
            order_id,
        )

        return (
            "Could not mark the order as paid.",
            500,
        )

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

    order = Order.query.filter_by(
        id=order_id,
        business_id=business.id
    ).first()

    if not order:

        return "Order not found.", 404

    mark_order_as_unpaid(
        order
    )

    try:

        db.session.commit()

    except Exception:

        db.session.rollback()

        app.logger.exception(
            "Could not mark order %s as unpaid.",
            order_id,
        )

        return (
            "Could not mark the order as unpaid.",
            500,
        )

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

def _manual_create_replay(
    existing,
    business,
    customer_name,
    customer_phone,
    delivery_address,
    total_price
):
    """
    Answer a repeated manual create that reuses an idempotency key.

    The same key with the same fields is the same submission arriving
    twice - a double-click, a refresh, a retried request - so the
    caller is sent to the order list exactly as a fresh create would
    send it, and nothing is inserted.

    The same key with different fields is a different order wearing a
    reused key. That is refused rather than merged, because silently
    returning an order whose details do not match what was submitted
    would be worse than an error: the operator would believe their
    edit was saved.
    """

    if (
        existing.customer_name == customer_name
        and (existing.customer_phone or "") == customer_phone
        and (existing.delivery_address or "") == (delivery_address or "")
        and float(existing.total_price) == float(total_price)
    ):

        return redirect(
            f"/business/{business.id}/orders"
        )

    return (
        "This form was already submitted with different details. "
        "Reload the page and try again.",
        409,
    )


@app.route(
    "/business/<int:business_id>/orders/create",
    methods=["GET", "POST"]
)
def create_order(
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

        customer_name = (
            request.form.get("customer_name") or ""
        ).strip()

        customer_phone = (
            request.form.get("customer_phone") or ""
        ).strip()

        delivery_address = (
            request.form.get("delivery_address") or ""
        ).strip()

        total_raw = (
            request.form.get("total_price") or ""
        ).strip()

        idempotency_key = (
            request.form.get("idempotency_key") or ""
        ).strip()

        if not customer_name:

            return (
                "Customer name is required.",
                400,
            )

        try:

            total_price = float(total_raw)

        except (TypeError, ValueError):

            return (
                "Total price must be a number.",
                400,
            )

        # Rejects negatives, NaN and infinities in one comparison:
        # the chained comparison is False for NaN and for +/-inf.
        if not (0 <= total_price < float("inf")):

            return (
                "Total price must be a finite, non-negative number.",
                400,
            )

        # A retried submission carries the key the form was rendered
        # with. If an order already holds it, this is the same
        # submission arriving twice: answer with what the first one
        # produced instead of inserting a second row.
        if idempotency_key:

            existing = Order.query.filter_by(
                business_id=business.id,
                idempotency_key=idempotency_key,
            ).first()

            if existing is not None:

                return _manual_create_replay(
                    existing,
                    business=business,
                    customer_name=customer_name,
                    customer_phone=customer_phone,
                    delivery_address=delivery_address,
                    total_price=total_price,
                )

        order = Order(

            customer_name=customer_name,

            customer_phone=customer_phone,

            delivery_address=delivery_address or None,

            total_price=total_price,

            status=STATUS_NEW,

            payment_status=PAYMENT_UNPAID,

            business_id=business.id,

            idempotency_key=idempotency_key or None
        )

        db.session.add(
            order
        )

        # Durable state first. The order must exist before anything
        # external is told about it: the n8n payload is built from the
        # ORM object, which has no primary key until the INSERT has
        # been flushed and committed. Notifying first announced an
        # order with "order_id": null, and announced orders that a
        # failing commit then rolled back.
        try:

            db.session.commit()

        except IntegrityError:

            # Two identical submissions raced and the other one won
            # the unique-index insert on (business_id,
            # idempotency_key). The winner is the order; answer with
            # it and create nothing here.
            db.session.rollback()

            if not idempotency_key:

                raise

            existing = Order.query.filter_by(
                business_id=business.id,
                idempotency_key=idempotency_key,
            ).first()

            if existing is None:

                raise

            return _manual_create_replay(
                existing,
                business=business,
                customer_name=customer_name,
                customer_phone=customer_phone,
                delivery_address=delivery_address,
                total_price=total_price,
            )

        # ========================================================
        # N8N ORDER AUTOMATION
        # ========================================================

        n8n_webhook_url = os.environ.get(
            "N8N_WEBHOOK_URL"
        )

        if n8n_webhook_url:

            try:

                requests.post(
                    n8n_webhook_url,
                    json={
                        "event": "order_created",
                        "order_id": order.id,
                        "business_id": business.id,
                        "customer_name": order.customer_name,
                        "customer_phone": order.customer_phone,
                        "delivery_address": order.delivery_address,
                        "total_price": order.total_price,
                        "status": order.status,
                        "payment_status": order.payment_status,
                    },
                    timeout=5
                )

            except Exception as e:

                app.logger.warning(
                    "[n8n] Order webhook failed for order %s: %s",
                    order.id,
                    type(e).__name__,
                )

        return redirect(
            f"/business/{business.id}/orders"
        )

    return render_template(
        "create_order.html",
        business=business,
        idempotency_key=secrets.token_urlsafe(32)
    )


# ============================================================
# MENU MANAGEMENT (PHASE 1.2)
# ============================================================
#
# One canonical menu. These routes are the only place the owner-facing
# menu is written, and they go through services.menu.service, which
# owns the three columns the AI and the ordering pipeline read:
# `category`, `available` and `price`. A change made here is visible to
# `get_restaurant_context()`, the prompt builder, the order extractor
# and the order executor immediately, because all four read the same
# rows.
#
# Tenancy is resolved once per request, from the session, and every
# subsequent lookup is filtered by that business_id. Nothing below
# reads a row by id alone, so a client-supplied business_id or menu_id
# cannot select another restaurant's data: an id belonging to another
# tenant resolves to nothing and answers 404, the same as a row that
# does not exist.


def _menu_business_or_none(business_id):
    """
    Owner session only. Returns None for a business the session does
    not own, and every route here refuses on None, so authorisation
    cannot be forgotten at a call site.
    """

    if "user_id" not in session:
        return None

    return Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"],
    ).first()


def _menu_owner_required():
    """
    Shared preamble. Returns (business, error_response); exactly one
    of the two is ever non-None.
    """

    if "user_id" not in session:

        return None, redirect("/login")

    business = _menu_business_or_none(request.view_args["business_id"])

    if business is None:

        return None, ("Menu not found", 404)

    return business, None


def _menu_redirect(business, anchor="menu"):
    return redirect(
        f"/business/{business.id}/menu#{anchor}"
    )


def _menu_error_page(business, messages, step):
    """
    A rejected submission re-renders the management page with the
    owner's input intact rather than bouncing them to a bare error.
    """

    db.session.rollback()

    return (
        render_template(
            "menu_manage.html",
            business=business,
            menu_context=menu_service.build_management_view(
                business
            ),
            error=" ".join(messages),
            failed_step=step,
            form_data=request.form.to_dict(),
        ),
        400,
    )


# ------------------------------------------------------------
# MANAGEMENT PAGE
# ------------------------------------------------------------

@app.route(
    "/business/<int:business_id>/menu",
    methods=["GET"],
)
def menu_manage(business_id):

    if "user_id" not in session:

        return redirect("/login")

    business = _menu_business_or_none(business_id)

    if business is None:

        return "Menu not found", 404

    return render_template(
        "menu_manage.html",
        business=business,
        menu_context=menu_service.build_management_view(
            business
        ),
        error=None,
        failed_step=None,
        form_data={},
    )


# ------------------------------------------------------------
# CATEGORIES
# ------------------------------------------------------------

@app.route(
    "/business/<int:business_id>/menu/categories",
    methods=["POST"],
)
def menu_category_create(business_id):

    business, failure = _menu_owner_required()

    if failure is not None:
        return failure

    try:

        menu_service.create_category(
            business,
            request.form,
        )

        db.session.commit()

    except menu_service.MenuError as exc:

        return _menu_error_page(
            business, exc.messages, "category"
        )

    return _menu_redirect(business, "categories")


@app.route(
    "/business/<int:business_id>/menu/categories/"
    "<int:category_id>",
    methods=["POST"],
)
def menu_category_update(business_id, category_id):

    business, failure = _menu_owner_required()

    if failure is not None:
        return failure

    try:

        menu_service.rename_category(
            business,
            category_id,
            request.form,
        )

        db.session.commit()

    except menu_service.MenuError as exc:

        return _menu_error_page(
            business, exc.messages, f"category-{category_id}"
        )

    return _menu_redirect(business, "categories")


@app.route(
    "/business/<int:business_id>/menu/categories/reorder",
    methods=["POST"],
)
def menu_category_reorder(business_id):

    business, failure = _menu_owner_required()

    if failure is not None:
        return failure

    try:

        menu_service.reorder_categories(
            business,
            request.form.getlist("category_id"),
        )

        db.session.commit()

    except menu_service.MenuError as exc:

        return _menu_error_page(
            business, exc.messages, "categories"
        )

    return _menu_redirect(business, "categories")


@app.route(
    "/business/<int:business_id>/menu/categories/"
    "<int:category_id>/archive",
    methods=["POST"],
)
def menu_category_archive(business_id, category_id):

    return _menu_category_set_archived(
        business_id, category_id, True
    )


@app.route(
    "/business/<int:business_id>/menu/categories/"
    "<int:category_id>/restore",
    methods=["POST"],
)
def menu_category_restore(business_id, category_id):

    return _menu_category_set_archived(
        business_id, category_id, False
    )


def _menu_category_set_archived(business_id, category_id, archived):

    business, failure = _menu_owner_required()

    if failure is not None:
        return failure

    try:

        menu_service.set_category_archived(
            business,
            category_id,
            archived,
        )

        db.session.commit()

    except menu_service.MenuError as exc:

        return _menu_error_page(
            business, exc.messages, f"category-{category_id}"
        )

    return _menu_redirect(business, "categories")


# ------------------------------------------------------------
# ITEMS
# ------------------------------------------------------------

@app.route(
    "/business/<int:business_id>/menu/items",
    methods=["POST"],
)
def menu_item_create(business_id):

    business, failure = _menu_owner_required()

    if failure is not None:
        return failure

    try:

        menu_service.create_menu_item(
            business,
            request.form,
        )

        db.session.commit()

    except menu_service.MenuError as exc:

        return _menu_error_page(
            business, exc.messages, "item"
        )

    return _menu_redirect(business, "items")


@app.route(
    "/business/<int:business_id>/menu/items/<int:menu_id>",
    methods=["POST"],
)
def menu_item_update(business_id, menu_id):

    business, failure = _menu_owner_required()

    if failure is not None:
        return failure

    try:

        menu_service.update_menu_item(
            business,
            menu_id,
            request.form,
        )

        db.session.commit()

    except menu_service.MenuError as exc:

        return _menu_error_page(
            business, exc.messages, f"item-{menu_id}"
        )

    return _menu_redirect(business, f"item-{menu_id}")


@app.route(
    "/business/<int:business_id>/menu/items/reorder",
    methods=["POST"],
)
def menu_item_reorder(business_id):

    business, failure = _menu_owner_required()

    if failure is not None:
        return failure

    try:

        menu_service.reorder_items(
            business,
            request.form.getlist("menu_id"),
        )

        db.session.commit()

    except menu_service.MenuError as exc:

        return _menu_error_page(
            business, exc.messages, "items"
        )

    return _menu_redirect(business, "items")


@app.route(
    "/business/<int:business_id>/menu/items/<int:menu_id>/archive",
    methods=["POST"],
)
def menu_item_archive(business_id, menu_id):

    return _menu_item_set_archived(business_id, menu_id, True)


@app.route(
    "/business/<int:business_id>/menu/items/<int:menu_id>/restore",
    methods=["POST"],
)
def menu_item_restore(business_id, menu_id):

    return _menu_item_set_archived(business_id, menu_id, False)


def _menu_item_set_archived(business_id, menu_id, archived):

    business, failure = _menu_owner_required()

    if failure is not None:
        return failure

    try:

        menu_service.set_item_archived(
            business,
            menu_id,
            archived,
        )

        db.session.commit()

    except menu_service.MenuError as exc:

        return _menu_error_page(
            business, exc.messages, f"item-{menu_id}"
        )

    return _menu_redirect(business, f"item-{menu_id}")


# ------------------------------------------------------------
# VARIANTS
# ------------------------------------------------------------

@app.route(
    "/business/<int:business_id>/menu/items/<int:menu_id>"
    "/variants",
    methods=["POST"],
)
def menu_variant_create(business_id, menu_id):

    business, failure = _menu_owner_required()

    if failure is not None:
        return failure

    try:

        menu_service.create_variant(
            business,
            menu_id,
            request.form,
        )

        db.session.commit()

    except menu_service.MenuError as exc:

        return _menu_error_page(
            business, exc.messages, f"item-{menu_id}"
        )

    return _menu_redirect(business, f"item-{menu_id}")


@app.route(
    "/business/<int:business_id>/menu/items/<int:menu_id>"
    "/variants/<int:variant_id>",
    methods=["POST"],
)
def menu_variant_update(business_id, menu_id, variant_id):

    business, failure = _menu_owner_required()

    if failure is not None:
        return failure

    try:

        variant = menu_service.get_variant(
            business, menu_id, variant_id
        )

        menu_service.update_variant(
            business, variant.id, request.form
        )

        db.session.commit()

    except menu_service.MenuError as exc:

        return _menu_error_page(
            business, exc.messages, f"item-{menu_id}"
        )

    return _menu_redirect(business, f"item-{menu_id}")


@app.route(
    "/business/<int:business_id>/menu/items/<int:menu_id>"
    "/variants/<int:variant_id>/archive",
    methods=["POST"],
)
def menu_variant_archive(business_id, menu_id, variant_id):

    return _menu_option_archive(
        business_id, menu_id, variant_id, "variant"
    )


@app.route(
    "/business/<int:business_id>/menu/items/<int:menu_id>"
    "/variants/<int:variant_id>/restore",
    methods=["POST"],
)
def menu_variant_restore(business_id, menu_id, variant_id):

    return _menu_option_archive(
        business_id, menu_id, variant_id, "variant", archived=False
    )


# ------------------------------------------------------------
# EXTRAS / MODIFIERS
# ------------------------------------------------------------

@app.route(
    "/business/<int:business_id>/menu/items/<int:menu_id>"
    "/modifiers",
    methods=["POST"],
)
def menu_modifier_create(business_id, menu_id):

    business, failure = _menu_owner_required()

    if failure is not None:
        return failure

    try:

        menu_service.create_modifier(
            business,
            menu_id,
            request.form,
        )

        db.session.commit()

    except menu_service.MenuError as exc:

        return _menu_error_page(
            business, exc.messages, f"item-{menu_id}"
        )

    return _menu_redirect(business, f"item-{menu_id}")


@app.route(
    "/business/<int:business_id>/menu/items/<int:menu_id>"
    "/modifiers/<int:modifier_id>",
    methods=["POST"],
)
def menu_modifier_update(business_id, menu_id, modifier_id):

    business, failure = _menu_owner_required()

    if failure is not None:
        return failure

    try:

        modifier = menu_service.get_modifier(
            business, menu_id, modifier_id
        )

        menu_service.update_modifier(
            business, modifier.id, request.form
        )

        db.session.commit()

    except menu_service.MenuError as exc:

        return _menu_error_page(
            business, exc.messages, f"item-{menu_id}"
        )

    return _menu_redirect(business, f"item-{menu_id}")


@app.route(
    "/business/<int:business_id>/menu/items/<int:menu_id>"
    "/modifiers/<int:modifier_id>/archive",
    methods=["POST"],
)
def menu_modifier_archive(business_id, menu_id, modifier_id):

    return _menu_option_archive(
        business_id, menu_id, modifier_id, "modifier"
    )


@app.route(
    "/business/<int:business_id>/menu/items/<int:menu_id>"
    "/modifiers/<int:modifier_id>/restore",
    methods=["POST"],
)
def menu_modifier_restore(business_id, menu_id, modifier_id):

    return _menu_option_archive(
        business_id, menu_id, modifier_id, "modifier",
        archived=False,
    )


def _menu_option_archive(
    business_id,
    menu_id,
    option_id,
    kind,
    archived=True,
):
    """
    Archive or restore one variant or extra, scoped through its own
    parent item so another tenant's option id resolves to nothing.
    """

    business, failure = _menu_owner_required()

    if failure is not None:
        return failure

    try:

        if kind == "variant":

            resolved = menu_service.get_variant(
                business, menu_id, option_id
            )

            menu_service.set_variant_archived(
                business, resolved.id, archived
            )

        else:

            resolved = menu_service.get_modifier(
                business, menu_id, option_id
            )

            menu_service.set_modifier_archived(
                business, resolved.id, archived
            )

        db.session.commit()

    except menu_service.MenuError as exc:

        return _menu_error_page(
            business, exc.messages, f"item-{menu_id}"
        )

    return _menu_redirect(business, f"item-{menu_id}")


# ------------------------------------------------------------
# IMAGES
# ------------------------------------------------------------

@app.route(
    "/business/<int:business_id>/menu/items/<int:menu_id>/image",
    methods=["POST"],
)
def menu_item_image(business_id, menu_id):

    """
    Upload, replace or remove a menu photograph.

    Files are written under the existing /static tree, addressed by
    business so one restaurant can never overwrite another's image,
    and named by a generated token rather than by anything the client
    supplied, so the client cannot choose a filename or a path. Only
    the resulting /static URL is ever stored or shown; the path on
    disk is never exposed.
    """

    business, failure = _menu_owner_required()

    if failure is not None:
        return failure

    menu = menu_service.get_menu_item(business.id, menu_id)

    if menu is None:

        return "Menu not found", 404

    try:

        if "remove_image" in request.form:

            menu_service.remove_item_image(business, menu)

        else:

            upload = request.files.get("image")

            if upload is None or not upload.filename:

                raise menu_service.MenuError(
                    "Choose an image to upload."
                )

            menu_service.store_item_image(
                business, menu, upload
            )

        db.session.commit()

    except menu_service.MenuError as exc:

        return _menu_error_page(
            business, exc.messages, f"item-{menu_id}"
        )

    return _menu_redirect(business, f"item-{menu_id}")


# ------------------------------------------------------------
# LEGACY ENTRY POINTS
#
# The dashboard and the AI's frontend actions already link to these
# two paths, so they stay. What changed is that they no longer trust
# the browser: the price is validated, an unparseable one is a 400 with
# a message rather than a 500 traceback, and the restaurant always
# comes from the session.
# ------------------------------------------------------------

@app.route(
    "/business/<int:business_id>/menu/create",
    methods=["GET", "POST"],
)
def create_menu(
    business_id
):

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    business = _menu_business_or_none(business_id)

    if not business:

        return "Business not found", 404

    if request.method == "POST":

        try:

            menu_service.create_menu_item(
                business,
                request.form,
            )

            db.session.commit()

        except menu_service.MenuError as exc:

            db.session.rollback()

            return (
                render_template(
                    "create_menu.html",
                    business=business,
                    error=" ".join(exc.messages),
                    form_data=request.form.to_dict(),
                    categories=menu_service.list_categories(
                        business.id
                    ),
                ),
                400,
            )

        return redirect(
            f"/business/{business.id}"
        )

    return render_template(
        "create_menu.html",
        business=business,
        error=None,
        form_data={},
        categories=menu_service.list_categories(
            business.id
        ),
    )


@app.route(
    "/menu/<int:menu_id>/edit",
    methods=["GET", "POST"],
)
def edit_menu(
    menu_id
):

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    # Resolved through the owner's businesses rather than fetched by
    # id first. The old code did `Menu.query.get_or_404(menu_id)` and
    # checked ownership afterwards, which both confirmed that somebody
    # else's item exists and answered "Unauthorized" with HTTP 200.
    menu = None

    for business in Business.query.filter_by(
        owner_id=session["user_id"]
    ).all():

        menu = menu_service.get_menu_item(
            business.id, menu_id
        )

        if menu is not None:
            break

    if menu is None:

        return "Menu not found", 404

    business = menu.business

    if request.method == "POST":

        try:

            menu_service.update_menu_item(
                business,
                menu.id,
                request.form,
            )

            db.session.commit()

        except menu_service.MenuError as exc:

            db.session.rollback()

            return (
                render_template(
                    "edit_menu.html",
                    menu=menu,
                    business=business,
                    error=" ".join(exc.messages),
                    form_data=request.form.to_dict(),
                    categories=menu_service.list_categories(
                        business.id
                    ),
                ),
                400,
            )

        return redirect(
            f"/business/{business.id}"
        )

    return render_template(
        "edit_menu.html",
        menu=menu,
        business=business,
        error=None,
        form_data={},
        categories=menu_service.list_categories(
            business.id
        ),
    )


@app.route(
    "/menu/<int:menu_id>/delete",
    methods=["POST"],
)
def delete_menu(
    menu_id
):
    """
    Retired to an archive.

    This used to be a GET that destroyed the row and its recipe, which
    meant any link, prefetch or image loader pointing at it deleted a
    menu item. It is now a POST that archives, so the owner can bring
    the item back, and the recipe is still attached.
    """

    return _legacy_menu_archive(menu_id)


def _legacy_menu_archive(menu_id):

    if "user_id" not in session:

        return redirect(
            "/login"
        )

    menu = None
    business = None

    for candidate in Business.query.filter_by(
        owner_id=session["user_id"]
    ).all():

        menu = menu_service.get_menu_item(
            candidate.id, menu_id
        )

        if menu is not None:
            business = candidate
            break

    if menu is None or business is None:

        return "Menu not found", 404

    try:

        menu_service.set_item_archived(
            business, menu.id, True
        )

        db.session.commit()

    except menu_service.MenuError as exc:

        return (
            render_template(
                "menu_manage.html",
                business=business,
                menu_context=menu_service.build_management_view(
                    business
                ),
                error=" ".join(exc.messages),
                failed_step=None,
                form_data={},
            ),
            400,
        )

    return redirect(
        f"/business/{business.id}/menu#items"
    )

# ============================================================
# MENU IMPORT (PHASE 1.3)
# ============================================================
#
# upload -> extract -> normalise -> validate -> preview ->
# owner approval -> publish
#
# Extraction writes only to menu_imports / menu_import_rows. Nothing
# in this block can reach the `menu` table except publish_import, which
# writes only rows the owner approved and only through the Phase 1.2
# menu service. That is the whole reason AI extraction is not allowed
# to publish: an AI reading a photographed menu produces guesses, and
# the approval step is where a guess becomes a fact.
#
# Files are stored under the tenant's own private directory outside the
# web root, named by a generated token. The uploaded filename is only
# ever displayed, never used to build a path.


def _import_business_or_none(business_id):
    """
    Owner session only. Every route below refuses on None, so
    authorisation cannot be forgotten at a call site.
    """

    if "user_id" not in session:
        return None

    return Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"],
    ).first()


def _import_owner_required():
    if "user_id" not in session:
        return None, redirect("/login")

    business = _import_business_or_none(
        request.view_args["business_id"]
    )

    if business is None:
        return None, ("Import not found", 404)

    return business, None


def _import_batch_or_none(business, import_id):
    """
    A batch, scoped to the tenant. Another restaurant's batch id
    resolves to None, so its uploaded file and its rows are unreachable.
    """

    return import_service.MenuImport.query.filter_by(
        id=import_id,
        business_id=business.id,
    ).first()


def _import_redirect(business, import_id, anchor="rows"):
    return redirect(
        f"/business/{business.id}/menu/imports/{import_id}"
        f"#{anchor}"
    )


# ------------------------------------------------------------
# HISTORY
# ------------------------------------------------------------

@app.route(
    "/business/<int:business_id>/menu/imports",
    methods=["GET"],
)
def menu_import_list(business_id):

    if "user_id" not in session:
        return redirect("/login")

    business = _import_business_or_none(business_id)

    if business is None:
        return "Import not found", 404

    return render_template(
        "menu_import_list.html",
        business=business,
        imports=import_service.list_imports(business.id),
    )


# ------------------------------------------------------------
# UPLOAD
# ------------------------------------------------------------

@app.route(
    "/business/<int:business_id>/menu/imports/upload",
    methods=["POST"],
)
def menu_import_upload(business_id):

    business, failure = _import_owner_required()

    if failure is not None:
        return failure

    upload = request.files.get("file")

    if upload is None or not upload.filename:
        return (
            render_template(
                "menu_import_list.html",
                business=business,
                imports=import_service.list_imports(business.id),
                error="Choose a file to upload.",
            ),
            400,
        )

    payload = upload.read()

    try:

        batch = import_service.create_import(
            business,
            payload,
            upload.filename,
        )

    except import_service.ImportError as exc:

        return (
            render_template(
                "menu_import_list.html",
                business=business,
                imports=import_service.list_imports(business.id),
                error=exc.message,
            ),
            400,
        )

    # Extraction can fail on content the type check cannot judge (a
    # corrupt archive, a PDF with no text layer). It records its own
    # failure on the batch rather than raising, so the owner lands on
    # the batch and can see why.
    batch = import_service.run_extraction(batch)

    return _import_redirect(business, batch.id)


# ------------------------------------------------------------
# PREVIEW AND REVIEW
# ------------------------------------------------------------

@app.route(
    "/business/<int:business_id>/menu/imports/<int:import_id>",
    methods=["GET"],
)
def menu_import_review(business_id, import_id):

    if "user_id" not in session:
        return redirect("/login")

    business = _import_business_or_none(business_id)

    if business is None:
        return "Import not found", 404

    batch = _import_batch_or_none(business, import_id)

    if batch is None:
        return "Import not found", 404

    return render_template(
        "menu_import_review.html",
        business=business,
        batch=batch,
        rows=batch.rows,
        grouped=_group_import_rows(batch.rows),
        categories=menu_service.list_categories(business.id),
    )


def _group_import_rows(rows):
    """
    Group by classification for the review screen.

    The order is the owner's priority order: what needs attention
    first. ADDED is last because it needs the least.
    """

    preferred = (
        import_service.ROW_INVALID,
        import_service.ROW_AMBIGUOUS,
        import_service.ROW_CHANGED,
        import_service.ROW_DUPLICATE,
        import_service.ROW_ADDED,
    )

    grouped = {key: [] for key in preferred}

    for row in rows:
        grouped.setdefault(
            row.classification, []
        ).append(row)

    return [
        (key, grouped[key])
        for key in preferred
        if grouped.get(key)
    ]


@app.route(
    "/business/<int:business_id>/menu/imports/<int:import_id>"
    "/rows/<int:row_id>",
    methods=["POST"],
)
def menu_import_row_update(
    business_id, import_id, row_id
):

    business, failure = _import_owner_required()

    if failure is not None:
        return failure

    batch = _import_batch_or_none(business, import_id)

    if batch is None:
        return "Import not found", 404

    row = import_service.get_row(
        business.id, import_id, row_id
    )

    if row is None:
        return "Import not found", 404

    if batch.status != import_service.IMPORT_REVIEW:
        return (
            _import_review_error(
                business, batch,
                "This import can no longer be edited.",
            ),
            400,
        )

    try:

        import_service.update_row(business, batch, row, request.form)
        db.session.commit()

    except import_service.ImportError as exc:

        db.session.rollback()

        return (
            _import_review_error(business, batch, exc.message),
            400,
        )

    except menu_service.MenuError as exc:

        db.session.rollback()

        return (
            _import_review_error(
                business, batch, " ".join(exc.messages)
            ),
            400,
        )

    import_service._recount(batch)
    db.session.commit()

    return _import_redirect(
        business, batch.id, f"row-{row.id}"
    )


@app.route(
    "/business/<int:business_id>/menu/imports/<int:import_id>"
    "/rows/<int:row_id>/decision",
    methods=["POST"],
)
def menu_import_row_decision(
    business_id, import_id, row_id
):

    business, failure = _import_owner_required()

    if failure is not None:
        return failure

    batch = _import_batch_or_none(business, import_id)

    if batch is None:
        return "Import not found", 404

    row = import_service.get_row(
        business.id, import_id, row_id
    )

    if row is None:
        return "Import not found", 404

    if batch.status != import_service.IMPORT_REVIEW:
        return (
            _import_review_error(
                business, batch,
                "This import can no longer be edited.",
            ),
            400,
        )

    action = (request.form.get("action") or "").strip().upper()

    # The submitted intent is what the owner's add/change choice was.
    # Reading it here rather than from the stored row is what makes
    # "approve this row as a new item" work at all.
    intent = (
        request.form.get("intent") or ""
    ).strip().upper() or None

    try:

        import_service.set_row_action(
            business, batch, row, action, intent=intent
        )

        db.session.commit()

    except import_service.ImportError as exc:

        db.session.rollback()

        return (
            _import_review_error(business, batch, exc.message),
            400,
        )

    import_service._recount(batch)
    db.session.commit()

    return _import_redirect(
        business, batch.id, f"row-{row.id}"
    )


@app.route(
    "/business/<int:business_id>/menu/imports/<int:import_id>"
    "/rows/bulk",
    methods=["POST"],
)
def menu_import_rows_bulk(business_id, import_id):

    """
    Approve or reject every currently-valid row at once.

    Rows that are INVALID are left alone: bulk approval is for the
    rows that are simply fine, and quietly approving a row with no
    price would be exactly the silent guess this feature forbids.
    """

    business, failure = _import_owner_required()

    if failure is not None:
        return failure

    batch = _import_batch_or_none(business, import_id)

    if batch is None:
        return "Import not found", 404

    if batch.status != import_service.IMPORT_REVIEW:
        return (
            _import_review_error(
                business, batch,
                "This import can no longer be edited.",
            ),
            400,
        )

    action = (request.form.get("action") or "").strip().upper()

    if action not in (
        import_service.ROW_APPROVED,
        import_service.ROW_REJECTED,
    ):
        return (
            _import_review_error(
                business, batch,
                "That is not a valid decision.",
            ),
            400,
        )

    # The add-vs-change policy lives in the service, not here, so it can
    # be tested without a request.
    touched, refused = import_service.bulk_decide_rows(
        business, batch, action
    )

    import_service._recount(batch)
    db.session.commit()

    if refused and not touched:
        return (
            _import_review_error(
                business, batch,
                f"None of the {refused} row(s) could be updated.",
            ),
            400,
        )

    return _import_redirect(business, batch.id)


def _import_review_error(business, batch, message):
    """
    Re-render the review screen with a message rather than bouncing the
    owner to a bare error page and losing their place.
    """

    return render_template(
        "menu_import_review.html",
        business=business,
        batch=batch,
        rows=batch.rows,
        grouped=_group_import_rows(batch.rows),
        categories=menu_service.list_categories(business.id),
        error=message,
    )


# ------------------------------------------------------------
# PUBLISH
# ------------------------------------------------------------

@app.route(
    "/business/<int:business_id>/menu/imports/<int:import_id>"
    "/publish",
    methods=["POST"],
)
def menu_import_publish(business_id, import_id):

    business, failure = _import_owner_required()

    if failure is not None:
        return failure

    batch = _import_batch_or_none(business, import_id)

    if batch is None:
        return "Import not found", 404

    try:

        result = import_service.publish_import(business, batch)

    except import_service.ImportError as exc:

        db.session.rollback()

        return (
            _import_review_error(business, batch, exc.message),
            400,
        )

    return redirect(
        f"/business/{business.id}/menu/imports/{batch.id}"
        f"?published={result['written'].__len__()}"
    )


@app.route(
    "/business/<int:business_id>/menu/imports/<int:import_id>"
    "/discard",
    methods=["POST"],
)
def menu_import_discard(business_id, import_id):

    """
    Abandon a batch and delete its uploaded file.

    Rows go with the batch; nothing was written to the canonical menu,
    so discarding cannot lose a menu item.
    """

    business, failure = _import_owner_required()

    if failure is not None:
        return failure

    batch = _import_batch_or_none(business, import_id)

    if batch is None:
        return "Import not found", 404

    if batch.status == import_service.IMPORT_PUBLISHED:
        return (
            _import_review_error(
                business, batch,
                "This import has already been published, so it "
                "cannot be discarded.",
            ),
            400,
        )

    import_service.delete_stored_file(
        business.id, batch.stored_filename
    )

    db.session.delete(batch)
    db.session.commit()

    return redirect(
        f"/business/{business.id}/menu/imports"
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

        existing_customer = (
            Customer.query
            .filter_by(
                phone=phone,
                business_id=business.id
            )
            .first()
        )

        if existing_customer:

            return redirect(
                f"/business/{business.id}/customer/"
                f"{existing_customer.id}"
            )

        customer = Customer(

            name=name or None,

            phone=phone,

            language=language,

            business_id=business.id
        )

        db.session.add(
            customer
        )

        db.session.commit()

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

    from sqlalchemy import func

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

        business_type = request.form.get(
            "business_type",
            ""
        ).strip()

        address = request.form.get(
            "address",
            ""
        ).strip()

        phone = request.form.get(
            "phone",
            ""
        ).strip()

        opening_hours = request.form.get(
            "opening_hours",
            ""
        ).strip()

        delivery_policy = request.form.get(
            "delivery_policy",
            ""
        ).strip()

        if not name:

            return (
                "Business name is required.",
                400
            )

        if not business_type:

            return (
                "Business type is required.",
                400
            )

        business.name = name

        business.business_type = (
            business_type
        )

        business.address = (
            address or None
        )

        business.phone = (
            phone or None
        )

        business.phone = (
            phone or None
        )

        business.opening_hours = (
            opening_hours or None
        )

        business.delivery_policy = (
            delivery_policy or None
        )

        business.delivery_policy = (
            delivery_policy or None
        )

        db.session.commit()

        return redirect(
            f"/business/{business.id}/settings"
        )

    return render_template(

        "business_settings.html",

        business=business
    )


# ============================================================
# RESTAURANT ONBOARDING (PHASE 1.1)
# ============================================================
#
# The wizard is a thin shell over real configuration. Every save
# validates the submitted value, writes it to this tenant's own
# Business/onboarding row, and completion is re-derived from the
# database afterwards — never from the fact that a page was
# rendered. business_id always comes from the URL and is re-scoped
# through the owner's session; no request body ever chooses which
# restaurant it belongs to.


def _owner_business_or_none(business_id):
    """
    Tenant-scoped resolution for onboarding routes: owner session
    only, None otherwise. Every route here refuses on None, so
    authorisation cannot be forgotten at a call site.
    """

    if "user_id" not in session:
        return None

    return Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"],
    ).first()


def _render_onboarding(
    business,
    onboarding,
    step,
    error=None,
    notice=None,
    form_data=None,
    test_result=None,
    status=200,
):

    menu_count = menu_service.active_menu_count(business.id)

    # The same definition the count uses, so the wizard cannot show an
    # archived item next to a checklist that does not count it.
    menu_items = (
        Menu.query
        .filter(
            Menu.business_id == business.id,
            Menu.archived_at.is_(None),
            Menu.available.is_(True),
        )
        .order_by(*menu_service.menu_ordering_order())
        .all()
    )

    state = onboarding_service.build_state(
        business,
        onboarding,
        menu_count,
        paydunya_configured(),
        PAYDUNYA_MODE,
        requested_step=step,
    )

    body = render_template(

        "onboarding.html",

        business=business,

        onboarding=onboarding,

        state=state,

        menu_items=menu_items,

        payment_configured=paydunya_configured(),

        payment_provider_mode=PAYDUNYA_MODE,

        hours_rows=onboarding_service.hours_rows(
            business,
            form_data,
        ),

        form_data=form_data or {},

        error=error,

        notice=notice,

        test_result=test_result,
    )

    return body, status


@app.route(
    "/business/<int:business_id>/onboarding",
    methods=["GET"],
)
def onboarding_wizard(business_id):

    if "user_id" not in session:

        return redirect("/login")

    business = _owner_business_or_none(business_id)

    if not business:

        return "Business not found", 404

    onboarding = onboarding_service.get_or_create_onboarding(
        business
    )

    notice = None

    saved = request.args.get("saved")

    if saved in onboarding_service.STEP_ORDER:

        if saved == "go-live":
            notice = "Your restaurant is live."
        else:
            notice = (
                onboarding_service.STEP_LABELS[saved]
                + " saved."
            )

    return _render_onboarding(
        business,
        onboarding,
        request.args.get("step"),
        notice=notice,
    )


@app.route(
    "/business/<int:business_id>/onboarding/save/<step>",
    methods=["POST"],
)
def onboarding_save_step(business_id, step):

    if "user_id" not in session:

        return redirect("/login")

    business = _owner_business_or_none(business_id)

    if not business:

        return "Business not found", 404

    if step not in onboarding_service.FORM_STEPS:

        return "Unknown onboarding step", 404

    onboarding = onboarding_service.get_or_create_onboarding(
        business
    )

    provider_configured = paydunya_configured()

    form = request.form

    try:

        if step == "restaurant-info":

            values = (
                onboarding_service.validate_restaurant_info(
                    form
                )
            )

            business.name = values["name"]
            business.business_type = values["business_type"]
            business.address = values["address"]
            business.phone = values["phone"]
            business.description = (
                values["description"] or None
            )

        elif step == "opening-hours":

            structured = (
                onboarding_service.validate_hours_payload(form)
            )

            business.opening_hours_json = json.dumps(structured)

            # The AI prompt reads `opening_hours`; keeping it as the
            # derived summary of the structured week is what stops
            # the model and the editor from disagreeing.
            business.opening_hours = (
                onboarding_service.hours_summary(structured)
            )

        elif step == "service-modes":

            values = (
                onboarding_service.validate_service_modes(form)
            )

            business.fulfillment_pickup_enabled = (
                values["pickup"]
            )
            business.fulfillment_delivery_enabled = (
                values["delivery"]
            )

            # The policy field is only rendered while delivery is
            # checked; leaving delivery off must not wipe a policy
            # the restaurant configured earlier.
            if values["delivery"]:
                business.delivery_policy = (
                    values["delivery_policy"]
                )

            if "estimated_preparation_minutes" in form:
                business.estimated_preparation_minutes = (
                    values["estimated_preparation_minutes"]
                )

        elif step == "payment":

            onboarding.payment_mode = (
                onboarding_service.validate_payment_choice(
                    form,
                    provider_configured,
                )
            )

        elif step == "whatsapp":

            number_id = (
                onboarding_service.validate_whatsapp_number(
                    form,
                    business,
                )
            )

            if number_id != (
                business.whatsapp_phone_number_id or None
            ):

                business.whatsapp_phone_number_id = number_id

                # An operator confirmed the *previous* mapping. A
                # new (or cleared) number must not inherit that
                # confirmation.
                business.whatsapp_phone_number_id_confirmed_at = (
                    None
                )

        menu_count = menu_service.active_menu_count(business.id)

        completion = onboarding_service.step_completion(
            business,
            onboarding,
            menu_count,
            provider_configured,
        )

        next_step = onboarding_service.advance_pointer(
            onboarding,
            step,
            completion,
        )

        onboarding.updated_at = datetime.now(timezone.utc)

        db.session.commit()

    except onboarding_service.OnboardingError as exc:

        db.session.rollback()

        return _render_onboarding(
            business,
            onboarding,
            step,
            error=" ".join(exc.messages),
            form_data=form.to_dict(),
            status=400,
        )

    return redirect(
        f"/business/{business.id}/onboarding"
        f"?step={next_step}&saved={step}"
    )


@app.route(
    "/business/<int:business_id>/onboarding/test-ai",
    methods=["POST"],
)
def onboarding_test_ai(business_id):

    if "user_id" not in session:

        return redirect("/login")

    business = _owner_business_or_none(business_id)

    if not business:

        return "Business not found", 404

    onboarding = onboarding_service.get_or_create_onboarding(
        business
    )

    # The existing agent, the existing restaurant-context loader.
    # Nothing here invents a second test agent: the same code path a
    # customer turn takes must succeed, with this restaurant's
    # context loaded, before the server records a pass.
    result = onboarding_service.run_ai_test(business)

    notice = None

    if result.get("ok"):

        onboarding.ai_test_passed_at = datetime.now(
            timezone.utc
        )

        menu_count = menu_service.active_menu_count(business.id)

        completion = onboarding_service.step_completion(
            business,
            onboarding,
            menu_count,
            paydunya_configured(),
        )

        onboarding_service.advance_pointer(
            onboarding,
            "test-ai",
            completion,
        )

        onboarding.updated_at = datetime.now(timezone.utc)

        db.session.commit()

        notice = "AI test passed. Restaurant context loaded."

    return _render_onboarding(
        business,
        onboarding,
        "test-ai",
        notice=notice,
        test_result=result,
    )


@app.route(
    "/business/<int:business_id>/onboarding/go-live",
    methods=["POST"],
)
def onboarding_go_live(business_id):

    if "user_id" not in session:

        return redirect("/login")

    business = _owner_business_or_none(business_id)

    if not business:

        return "Business not found", 404

    onboarding = onboarding_service.get_or_create_onboarding(
        business
    )

    menu_count = menu_service.active_menu_count(business.id)

    checklist = onboarding_service.build_checklist(
        business,
        onboarding,
        menu_count,
        paydunya_configured(),
        PAYDUNYA_MODE,
    )

    try:

        onboarding_service.validate_go_live(checklist)

    except onboarding_service.OnboardingError as exc:

        return _render_onboarding(
            business,
            onboarding,
            "go-live",
            error=" ".join(exc.messages),
            status=400,
        )

    if onboarding.went_live_at is None:

        onboarding.went_live_at = datetime.now(timezone.utc)

    onboarding.current_step = "go-live"

    onboarding.updated_at = datetime.now(timezone.utc)

    db.session.commit()

    return redirect(
        f"/business/{business.id}/onboarding"
        "?step=go-live&saved=go-live"
    )


@app.route(
    "/business/<int:business_id>/onboarding/status",
    methods=["GET"],
)
def onboarding_status(business_id):

    if "user_id" not in session:

        return redirect("/login")

    business = _owner_business_or_none(business_id)

    if not business:

        return "Business not found", 404

    onboarding = onboarding_service.get_or_create_onboarding(
        business
    )

    menu_count = menu_service.active_menu_count(business.id)

    state = onboarding_service.build_state(
        business,
        onboarding,
        menu_count,
        paydunya_configured(),
        PAYDUNYA_MODE,
        requested_step=request.args.get("step"),
    )

    return jsonify(
        {
            "business_id": business.id,
            "started": True,
            "current_step": state["current_step"],
            "went_live": state["went_live"],
            "ready_to_go_live": state["ready_to_go_live"],
            "progress_percent": state["progress_percent"],
            "open_now": state["open_now"],
            "steps": state["steps"],
            "checklist": state["checklist"],
        }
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
    methods=["GET", "POST"]
)
def ai_playground(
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

    response = None

    customer = None

    conversations = []

    customer_phone = ""

    message = ""

    frontend_action = None

    if request.method == "POST":

        message = request.form.get(
            "message",
            ""
        ).strip()

        customer_phone = request.form.get(
            "phone",
            ""
        ).strip()

        if not message or not customer_phone:

            response = (
                "Please enter a customer phone number "
                "and message."
            )

        else:

            customer = Customer.query.filter_by(

                phone=customer_phone,

                business_id=business.id

            ).first()

            if not customer:

                customer = Customer(

                    name="New Customer",

                    phone=customer_phone,

                    language="English",

                    business_id=business.id
                )

                db.session.add(
                    customer
                )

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

                agent_result = run_agent(

                    business.id,

                    customer.phone,

                    message,

                    customer.language,

                    history
                )

                if not isinstance(
                    agent_result,
                    dict
                ):

                    response = (
                        "I received an invalid "
                        "response from the AI agent."
                    )

                elif agent_result.get(
                    "type"
                ) == "frontend_action":

                    frontend_action = (
                        agent_result.get(
                            "action"
                        )
                    )

                    action_messages = {

                        "open_dashboard":
                            "Opening the business dashboard.",

                        "open_orders":
                            "Opening your orders.",

                        "open_customers":
                            "Opening your customers.",

                        "open_menu":
                            "Opening your menu.",

                        "open_ai":
                            "Opening the AI assistant.",

                        "open_settings":
                            "Opening restaurant settings."
                    }

                    response = action_messages.get(

                        frontend_action,

                        "Opening that section."
                    )

                else:

                    response = (

                        agent_result.get(
                            "message"
                        )

                        or
                        "I couldn't generate a response right now."
                    )

            except Exception:

                db.session.rollback()

                app.logger.exception(
                    "AI playground agent error."
                )

                response = (
                    "AI agent error. "
                    "Please try again."
                )

            if response:

                conversation = Conversation(

                    customer_id=customer.id,

                    message=message,

                    response=response
                )

                db.session.add(
                    conversation
                )

                try:

                    db.session.commit()

                except Exception:

                    db.session.rollback()

    if customer:

        conversations = (

            Conversation.query
            .filter_by(
                customer_id=customer.id
            )
            .order_by(
                Conversation.id.asc()
            )
            .all()
        )

    return render_template(

        "ai_playground.html",

        business=business,

        response=response,

        customer=customer,

        conversations=conversations,

        customer_phone=customer_phone,

        message=message,

        frontend_action=frontend_action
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

        return "Business not found."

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

                        result = {

                            "order":
                                extracted,

                            "total":
                                extracted["total"],

                            "restaurant":
                                business.name,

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

                            "total":
                                extracted["total"]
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

                    customer = (
                        Customer.query
                        .filter_by(
                            phone=phone,
                            business_id=business.id
                        )
                        .first()
                    )

                    if not customer:

                        customer = Customer(

                            name="New Customer",

                            phone=phone,

                            language="English",

                            business_id=business.id
                        )

                        db.session.add(
                            customer
                        )

                        db.session.flush()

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

                        subtotal = (

                            float(
                                menu.price
                            )
                            *
                            quantity
                        )

                        final_items.append({

                            "name":
                                menu.name,

                            "quantity":
                                quantity,

                            "price":
                                float(
                                    menu.price
                                ),

                            "subtotal":
                                subtotal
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

                        order = Order(

                            customer_name=
                                customer.name,

                            customer_phone=
                                customer.phone,

                            delivery_address=
                                "Unknown",

                            total_price=
                                final_total,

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

                            customer_id=
                                customer.id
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

                                name=
                                    item["name"],

                                quantity=
                                    item["quantity"],

                                price=
                                    item["price"],

                                subtotal=
                                    item["subtotal"],

                                order_id=
                                    order.id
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

                                "total":
                                    final_total,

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

            "total":
                pending["total"],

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

    customer = Customer.query.filter_by(

        business_id=business.id,

        phone=phone

    ).first()

    if not customer:

        customer = Customer(

            name="New Customer",

            phone=phone,

            language="English",

            business_id=business.id
        )

        db.session.add(
            customer
        )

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


def _mark_whatsapp_message_completed(message_id, owner_token=None):
    """
    Mark an inbound WhatsApp message as successfully processed.

    When `owner_token` is given the write is conditional on that worker
    still owning the message (D-04). A worker that stalled, was
    reclaimed by another process and then woke up cannot overwrite the
    new owner's terminal state. Without a token the legacy
    unconditional behaviour is kept, for callers that act before any
    worker owns the row.
    """
    if not message_id:
        return

    if owner_token:

        services.whatsapp_lease.complete_message(
            message_id,
            owner_token,
        )

        return

    try:
        record = WhatsAppMessage.query.filter_by(
            message_id=message_id
        ).first()

        if record:
            record.mark_completed()
            db.session.commit()
    except Exception:
        db.session.rollback()
        app.logger.exception(
            "Failed to mark WhatsApp message %s as completed",
            message_id,
        )


def _mark_whatsapp_message_failed(
    message_id,
    error,
    owner_token=None,
):
    """
    Mark an inbound WhatsApp message as failed so a retry can reclaim it.

    Ownership-checked when `owner_token` is given, for the same reason
    as the completion path.
    """
    if not message_id:
        return

    if owner_token:

        services.whatsapp_lease.fail_message(
            message_id,
            owner_token,
            error,
        )

        return

    try:
        record = WhatsAppMessage.query.filter_by(
            message_id=message_id
        ).first()

        if record:
            record.mark_failed(error)
            db.session.commit()
    except Exception:
        db.session.rollback()
        app.logger.exception(
            "Failed to mark WhatsApp message %s as failed",
            message_id,
        )


def process_whatsapp_image_async(
    business_id,
    from_phone,
    media_id,
    caption,
    contact_name,
    message_id,
    owner_token=None,
):
    """
    Download and analyze a WhatsApp image, then pass the
    result into the central restaurant agent.

    `owner_token` is the D-04 lease the webhook took before submitting
    this worker. The lease is held for the whole worker, so the media
    download and the vision call are covered too, not just the nested
    text turn.
    """

    with app.app_context():

        try:

            # ------------------------------------------------
            # DURABLE LEASE HEARTBEAT (D-04)
            # ------------------------------------------------
            #
            # Started here, inside the worker, so the lease measures
            # running time and never queue wait. The nested text
            # worker joins this same lease.
            services.whatsapp_lease.acquire_message_lease(
                message_id,
                owner_token,
            )

            app.logger.warning(
                "[ASYNC IMAGE] Starting image processing for %s",
                from_phone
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

            app.logger.warning(
                "[ASYNC IMAGE] Caption: %s",
                customer_message
            )

            app.logger.warning(
                "[ASYNC IMAGE] Vision context: %s",
                image_context
            )

            process_whatsapp_message_async(
                business_id,
                from_phone,
                customer_message,
                contact_name,
                message_id,
                image_context=image_context,
                owner_token=owner_token,
            )

        except Exception as error:
            _mark_whatsapp_message_failed(
                message_id,
                error,
                owner_token=owner_token,
            )

            db.session.rollback()

            app.logger.exception(
                "[ASYNC IMAGE] Failed to process image "
                "from %s",
                from_phone
            )

            # Keep the failure concise and human, but make it
            # language-aware instead of exposing a generic backend
            # error message.
            failure_language = "French"

            try:
                failure_language = detect_customer_language(
                    caption or "",
                    fallback="French",
                )
            except Exception:
                pass

            if failure_language == "French":
                failure_message = (
                    "Je n’arrive pas à lire cette photo pour le moment. "
                    "Vous pouvez me la renvoyer ?"
                )
            else:
                failure_message = (
                    "I couldn't read that photo just now. "
                    "Could you send it again?"
                )

            send_whatsapp_message(
                from_phone,
                failure_message,
                business_id=business_id,
            )

        finally:

            # Stop before clearing the in-process set, so the lease
            # outlives the flag by no more than the statement below.
            services.whatsapp_lease.release_message_lease(
                message_id,
                owner_token,
            )

            with WHATSAPP_IN_FLIGHT_LOCK:

                WHATSAPP_IN_FLIGHT.discard(
                    message_id
                )


def process_whatsapp_audio_async(
    business_id,
    from_phone,
    media_id,
    contact_name,
    message_id,
    owner_token=None,
):

    with app.app_context():

        turn_started = time.perf_counter()

        try:

            # Durable lease heartbeat (D-04). Started in the worker so
            # the lease measures running time, not queue wait.
            services.whatsapp_lease.acquire_message_lease(
                message_id,
                owner_token,
            )

            # -------------------------------------------------
            # PRE-AUDIO LANGUAGE PRIOR
            # -------------------------------------------------
            #
            # The only language evidence available before the audio is
            # read is what we already know about this customer. It is
            # a useful accuracy hint for Whisper when it is a single
            # confident language, and is deliberately withheld when it
            # is unknown or known to be mixed, because Whisper's
            # `language` field constrains decoding rather than merely
            # hinting and would discard the other language.
            established_language = None

            try:
                existing_customer = Customer.query.filter_by(
                    phone=from_phone,
                    business_id=business_id,
                ).first()

                if existing_customer is not None:
                    established_language = existing_customer.language

            except Exception:
                db.session.rollback()

            prior = resolve_turn_language(
                "",
                preference=established_language,
            )

            language_hint = to_stt_language_value(prior)
            code_switch = prior.is_mixed

            app.logger.warning(
                "[ASYNC AUDIO] Starting transcription for %s "
                "prior=%s hint=%s code_switch=%s",
                from_phone,
                describe_turn_language(prior),
                language_hint,
                code_switch,
            )

            text_body, stt_elapsed_ms = process_whatsapp_audio(
                business_id,
                media_id,
                language_hint=language_hint,
                code_switch=code_switch,
            )

            if not text_body:

                raise RuntimeError(
                    "WhatsApp audio transcription returned empty text."
                )

            # -------------------------------------------------
            # AUTHORITATIVE TURN LANGUAGE
            # -------------------------------------------------
            #
            # Decided from the transcript, which is better evidence
            # than the pre-audio prior, while still deferring to an
            # established customer language when the transcript is too
            # short or ambiguous to call.

            turn_language = resolve_turn_language(
                text_body,
                preference=established_language,
            )

            response_language = resolve_response_language(
                turn_language
            )

            app.logger.warning(
                "[ASYNC AUDIO] Transcript: %s | turn=%s",
                text_body,
                describe_turn_language(turn_language),
            )

            process_whatsapp_message_async(
                business_id,
                from_phone,
                text_body,
                contact_name,
                message_id,
                prefer_audio=True,
                owner_token=owner_token,
                turn_language=response_language.name,
                stt_elapsed_ms=stt_elapsed_ms,
                turn_started=turn_started,
            )

            app.logger.warning(
                "[VOICE PERF] total_turn_ms=%s stt_ms=%s",
                int((time.perf_counter() - turn_started) * 1000),
                stt_elapsed_ms,
            )

        except Exception as error:
            _mark_whatsapp_message_failed(
                message_id,
                error,
                owner_token=owner_token,
            )

            db.session.rollback()

            app.logger.exception(
                "[ASYNC AUDIO] Failed to process voice message "
                "from %s",
                from_phone
            )

            # The apology must be in the customer's language. It used
            # to be a hardcoded English string sent to every voice
            # sender, including French ones, and to a mixed-language
            # turn.
            failure_language = "English"
            failure_turn = None

            try:
                existing_customer = Customer.query.filter_by(
                    phone=from_phone,
                    business_id=business_id,
                ).first()

                failure_preference = (
                    existing_customer.language
                    if existing_customer is not None
                    else None
                )

                failure_turn = resolve_turn_language(
                    "",
                    preference=failure_preference,
                )

                failure_language = to_tts_language_value(
                    failure_turn
                )

            except Exception:
                db.session.rollback()

            send_whatsapp_message(
                from_phone,
                localize_voice_failure(
                    failure_language,
                ),
                business_id=business_id,
            )

        finally:

            services.whatsapp_lease.release_message_lease(
                message_id,
                owner_token,
            )

            with WHATSAPP_IN_FLIGHT_LOCK:

                WHATSAPP_IN_FLIGHT.discard(
                    message_id
                )

# ============================================================
# FAST WHATSAPP RESPONSE PATH
# ============================================================

def fast_whatsapp_response(
    business_id,
    phone,
    message,
    turn_message_id=None,
    turn_language=None,
):
    """
    Handle deterministic, high-frequency WhatsApp messages without
    loading conversation history or running the full AI agent.

    `turn_language` is the authoritative response language already
    decided for this turn by the caller. It is used as the preference
    so the fast path cannot answer in a different language from the
    full path.

    Returns:
        dict | None
    """

    from services.ai.agent import (
        CUSTOMER_LANGUAGE,
        clean_text,
        normalize_text,
        customer_response,
        classify_message_fast,
        update_pending_order_quantity,
        modify_pending_order,
        looks_like_quantity_assignment,
    )

    message = clean_text(message)

    if not message:
        return None

    normalized = normalize_text(message)

    # --------------------------------------------------------
    # FAST LANGUAGE DETECTION
    # --------------------------------------------------------
    #
    # This used to pass a hardcoded fallback="English", so any
    # short or unrecognised message in an established French
    # conversation was answered in English on the fast path while
    # the same message on the full path was answered in French.
    #
    # The caller's already-decided response language is now passed
    # through as the preference, so this path cannot disagree with
    # the one decision made upstream for the turn.

    language = resolve_turn_language(
        message,
        preference=turn_language or None,
    )

    language = to_tts_language_value(
        resolve_response_language(language)
    )

    CUSTOMER_LANGUAGE.set(language)

    # --------------------------------------------------------
    # FAST GREETINGS
    # --------------------------------------------------------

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

    # The canonical grammar decides what a quantity change is, in
    # both languages, so this entry point and the database-backed
    # handler can never disagree about which messages belong to it.
    # The check itself is pure text processing, so it costs nothing
    # and cannot touch the database.

    looks_like_quantity_update = (
        looks_like_quantity_assignment(message)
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
            turn_message_id=turn_message_id,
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
    turn_message_id=None,
):

    """
    Persist a fast-path WhatsApp conversation after the response
    has already been sent to the customer.

    The same inbound wamid identity and the same unique constraint as
    the full AI path apply, so a replayed delivery cannot append a
    second equivalent record.
    """

    try:

        customer = Customer.query.filter_by(
            phone=phone,
            business_id=business_id,
        ).first()

        if not customer:

            customer = Customer(
                name=customer_name or "New Customer",
                phone=phone,
                language="English",
                business_id=business_id,
            )

            db.session.add(customer)
            db.session.flush()

        elif (
            customer_name
            and (
                not customer.name
                or customer.name == "New Customer"
            )
        ):

            customer.name = customer_name

        conversation = Conversation(
            customer_id=customer.id,
            message=message,
            response=response_message,
        )

        add_conversation_once(
            conversation,
            turn_message_id=turn_message_id,
        )

        db.session.commit()

    except Exception:

        db.session.rollback()

        app.logger.exception(
            "[FAST] Conversation persistence failed."
        )


# ============================================================
# WHATSAPP WEBHOOK
# ============================================================

def log_voice_menu_trace(
    business_id,
    message_id,
    transcript,
    reply_text,
    language=None,
):
    """
    Audit one full-menu decision, without logging the menu itself.

    This answers the question a menu bug actually asks: "what did this
    tenant think the customer asked for, how many items does this tenant
    actually have available, and was the customer shown all of them?"

    `menu_items` is read from the database rather than from the reply, so
    a response that silently dropped items is visible here even though the
    trace never reveals prices or dish names.

    Only the tenant's own available-row count is recorded. No prices, no
    dish names, no transcript echo.
    """

    is_full_menu, intent_reason = full_menu_intent_detail(transcript)

    if not is_full_menu:

        app.logger.warning(
            "[VOICE MENU TRACE] wamid=%s business_id=%s language=%s "
            "full_menu_intent=False reason=%s",
            message_id,
            business_id,
            language,
            intent_reason,
        )
        return

    try:

        available_count = len(
            load_available_menu(business_id) or []
        )

    except Exception:

        app.logger.exception(
            "[VOICE MENU TRACE] wamid=%s business_id=%s "
            "full_menu_intent=True reason=%s menu_items=unavailable",
            message_id,
            business_id,
            intent_reason,
        )
        return

    reply_characters = count_response_characters(reply_text)

    app.logger.warning(
        "[VOICE MENU TRACE] wamid=%s business_id=%s language=%s "
        "full_menu_intent=True reason=%s menu_items=%s reply_chars=%s "
        "threshold=%s long_reply_sent_as_text=%s",
        message_id,
        business_id,
        language,
        intent_reason,
        available_count,
        reply_characters,
        VOICE_RESPONSE_MAX_CHARACTERS,
        reply_characters > VOICE_RESPONSE_MAX_CHARACTERS,
    )


def send_whatsapp_response(
    to_phone,
    response_text,
    language=None,
    prefer_audio=False,
    turn_language=None,
    reply_to_message_id=None,
    business_id=None,
):
    """
    Deliver a restaurant-agent response.

    This is the single response dispatch for every WhatsApp turn. A
    voice turn and a text turn both come through here, so a voice
    reply is never sent by a private side channel: it is the same
    agent text, the same language decision and the same fallback
    behaviour, rendered as audio.

    Text remains the authoritative fallback. TTS is deliberately
    optional so a voice-generation or provider failure can never break
    the restaurant agent or undo a business effect it already applied.

    `reply_to_message_id` is the inbound WhatsApp message id (wamid).
    When the caller has it, both the voice note and the text fallback
    are anchored to the customer's own message, so the reply stays in
    the conversation it answered.

    This function is called AFTER the turn's business work has been
    committed, so a TTS failure here can only affect delivery, never
    correctness of the order.
    """
    response_text = (
        str(response_text or "")
        .strip()
    )

    if not response_text:
        app.logger.warning(
            "Attempted to send an empty WhatsApp response."
        )
        return False

    # --------------------------------------------------------
    # ONE AUTHORITATIVE MODALITY DECISION
    # --------------------------------------------------------
    #
    # This is the only place in the application that decides whether a
    # reply is a voice note or a text message. It is measured on the
    # final customer-facing response that was generated above, and it
    # never edits that response: a reply that is too long to speak is
    # delivered complete, as text, because customer information
    # correctness outranks output modality.
    #
    # A text turn is still always a text turn.

    decision = select_response_modality(
        inbound_was_audio=bool(prefer_audio),
        response_text=response_text,
    )

    app.logger.warning(
        "[VOICE MODALITY] %s",
        decision.describe(),
    )

    if not decision.use_audio:

        if (
            decision.inbound == INBOUND_AUDIO
            and decision.reason == REASON_OVER_THRESHOLD
        ):
            app.logger.warning(
                "[VOICE] Text modality selected for a voice turn: "
                "the final response is %s characters (threshold %s). "
                "Sent complete, no TTS, nothing truncated.",
                decision.response_characters,
                decision.threshold,
            )

        return send_whatsapp_message(
            to_phone,
            response_text,

            # A voice turn answered as text stays in the conversation
            # it answered, exactly as the audio fallback has always
            # done. A text turn keeps its existing delivery shape.
            reply_to_message_id=(
                reply_to_message_id
                if decision.inbound == INBOUND_AUDIO
                else None
            ),
            business_id=business_id,
        )

    audio_path = None
    tts_started = time.perf_counter()

    try:
        # The reply is already written and already factually correct.
        # Speech preparation only removes things an ear cannot use
        # (emoji, markdown, raw URLs); it never alters menu items,
        # prices or order details.
        turn = resolve_turn_language(
            response_text,
            preference=language,
        )

        if turn_language:
            turn = TurnLanguage(
                code=normalize_language_code(turn_language)
                or turn.code,
                confidence=1.0,
                source="forced",
                preference=normalize_language_code(language),
            )

        style = build_voice_style(turn)

        speech_text, _truncated = prepare_for_speech(
            response_text,
            style,
        )

        if not speech_text:
            # The reply was nothing speakable (e.g. only an emoji).
            # Send the text rather than synthesise an empty clip.
            app.logger.warning(
                "[VOICE] Audio delivery failed: "
                "reason=empty_speech_text; sending the text instead."
            )
            return send_whatsapp_message(
                to_phone,
                response_text,
                reply_to_message_id=reply_to_message_id,
                business_id=business_id,
            )

        # The agent decided what to say; this renders it. The
        # renderer is given the speech-prepared text, the resolved
        # language and the VoiceStyle, and changes nothing else.
        #
        # Stage 1 of 2: synthesis. Chatterbox is a local model, so a
        # failure here is a device, cache, timeout or model error, and
        # it must not be reported as if Meta had rejected the audio.
        try:

            audio_path = synthesize_speech(
                speech_text,
                language=style.response_language,
                style=style,
            )

            tts_ms = int(
                (time.perf_counter() - tts_started) * 1000
            )

            if not audio_path:
                raise RuntimeError(
                    "tts_returned_no_audio"
                )

            if not os.path.isfile(str(audio_path)):
                raise RuntimeError(
                    "tts_audio_missing_on_disk"
                )

            app.logger.warning(
                "[VOICE] TTS ok provider=%s elapsed_ms=%s",
                getattr(audio_path, "provider", None),
                tts_ms,
            )

        except Exception:

            app.logger.exception(
                "[VOICE] TTS failed: stage=synthesis "
                "reason=chatterbox_error; falling back to text. "
                "Business effects for this turn are already committed "
                "and are not rolled back."
            )

            raise

        # Stage 2 of 2: transport. The outbound layer normalizes the
        # render to OGG/Opus, uploads it and sends it with voice=true,
        # anchored to the inbound message when the caller supplied its
        # wamid. A failure here is conversion, MIME/codec, Meta upload
        # or Meta send, and is logged as such.
        try:

            audio_sent = send_whatsapp_audio(
                to_phone,
                audio_path,
                reply_to_message_id=reply_to_message_id,
                business_id=business_id,
            )

        except Exception:

            app.logger.exception(
                "[VOICE] Audio delivery failed: stage=transport "
                "reason=normalize_upload_or_send_error; "
                "falling back to text."
            )

            raise

        app.logger.warning(
            "%s",
            summarize_for_log(
                style,
                tts_ms=tts_ms,
            ),
        )

        if audio_sent:
            return True

        app.logger.warning(
            "[VOICE] Audio delivery failed: stage=transport "
            "reason=meta_send_returned_false; falling back to text."
        )

    except Exception:
        # The stage that failed has already logged its own reason and
        # traceback above, so this handler deliberately does not log a
        # second, less specific traceback. It exists so that a voice
        # failure can never escape this function and leave the customer
        # with no reply at all.
        app.logger.warning(
            "[VOICE] Voice note abandoned after a logged failure; "
            "sending the complete text instead. Business effects for "
            "this turn are already committed and are not rolled back."
        )

    finally:
        # The caller's contract: whatever the renderer produced is
        # temporary and must not outlive the turn, on success and on
        # failure alike.
        if audio_path:
            cleanup = getattr(audio_path, "cleanup", None)

            if callable(cleanup):
                cleanup()
            else:
                try:
                    os.remove(audio_path)
                except OSError:
                    pass

    return send_whatsapp_message(
        to_phone,
        response_text,
        reply_to_message_id=reply_to_message_id,
        business_id=business_id,
    )


def localize_voice_failure(language=None):
    """
    The "I did not understand that voice message" apology, in the
    customer's language.

    This was a hardcoded English string, so a French customer whose
    voice note failed to transcribe was answered in English at the
    exact moment the product was least credible.
    """
    name = str(language or "").strip().lower()

    if name.startswith("fr") or "french" in name or "fr/" in name:
        return (
            "Désolé, je n'ai pas compris ce message vocal. "
            "Pouvez-vous réessayer ?"
        )

    return (
        "Sorry, I couldn't understand that voice message. "
        "Please try again."
    )


def process_whatsapp_message_async(
    business_id,
    from_phone,
    text_body,
    contact_name,
    message_id,
    image_context=None,
    prefer_audio=False,
    owner_token=None,
    turn_language=None,
    stt_elapsed_ms=None,
    turn_started=None,
):
    """
    Run one inbound WhatsApp turn.

    `owner_token` is the D-04 lease the webhook took before submitting
    this worker. It is refreshed for as long as the turn runs, and it
    is the only credential that may mark this message completed or
    failed, so a worker that lost the lease cannot corrupt the state of
    whichever worker owns the turn now.
    """

    with app.app_context():
        whatsapp_processing_succeeded = False
        lease = None

        # The customer's established language, when one is already
        # known. This is read rather than hardcoded: the old code
        # passed a literal fallback="French" here, so an unrecognised
        # message from an English customer was sent to TTS as French
        # while the fast path used "English" for the very same turn.
        #
        # When the caller has already made the authoritative decision
        # (the voice path decides it from the transcript, which is
        # better evidence than anything available before the audio is
        # read) that decision is honoured rather than re-derived.
        established_language = None

        try:
            existing_customer = Customer.query.filter_by(
                phone=from_phone,
                business_id=business_id,
            ).first()

            if existing_customer is not None:
                established_language = existing_customer.language

        except Exception:
            db.session.rollback()

        if turn_language:
            turn_decision = TurnLanguage(
                code=normalize_language_code(turn_language)
                or EN,
                confidence=1.0,
                source="forced",
                preference=normalize_language_code(
                    established_language
                ),
            )
        else:
            turn_decision = resolve_turn_language(
                text_body,
                preference=established_language,
            )

        response_language = resolve_response_language(
            turn_decision
        )

        customer_language = to_tts_language_value(
            response_language
        )

        app.logger.warning(
            "[ASYNC] Worker started for %s: %s | turn=%s",
            from_phone,
            text_body,
            describe_turn_language(turn_decision),
        )

        try:

            # Durable lease heartbeat (D-04).
            #
            # Started here, inside the worker, so the lease measures
            # running time and never queue wait. If an image or audio
            # worker already holds this lease, this joins it instead of
            # starting a second heartbeat.
            lease = services.whatsapp_lease.acquire_message_lease(
                message_id,
                owner_token,
            )

            # The webhook already resolved the business before
            # submitting this worker. Avoid another PostgreSQL query
            # on the critical WhatsApp response path.
            business = type(
                "WhatsAppBusinessRef",
                (),
                {"id": business_id},
            )()

            # ====================================================
            # FAST DETERMINISTIC WHATSAPP PATH
            # ====================================================

            fast_start = time.perf_counter()

            fast_result = fast_whatsapp_response(
                business_id,
                from_phone,
                text_body,
                turn_message_id=message_id,
                turn_language=customer_language,
            )

            fast_elapsed = time.perf_counter() - fast_start

            if fast_result is not None:

                reply_text = (
                    fast_result.get("message")
                    or fast_result.get("response")
                    or ""
                )

                app.logger.warning(
                    "[PERF FAST] handler: %.3fs",
                    fast_elapsed,
                )

                send_start = time.perf_counter()

                log_voice_menu_trace(
                    business_id=business_id,
                    message_id=message_id,
                    transcript=text_body,
                    reply_text=reply_text,
                    language=customer_language,
                )

                send_whatsapp_response(
                    from_phone,
                    reply_text,
                    language=customer_language,
                    prefer_audio=prefer_audio,

                    # The inbound wamid, so a voice reply stays
                    # attached to the customer's own message. A text
                    # turn keeps its existing delivery shape.
                    reply_to_message_id=(
                        message_id if prefer_audio else None
                    ),
                    business_id=business_id,
                )

                app.logger.warning(
                    "[PERF FAST] WhatsApp send: %.3fs",
                    time.perf_counter() - send_start,
                )

                # Persist after the customer has already received
                # the response, so database writes are not on the
                # critical response path.
                save_start = time.perf_counter()

                save_fast_whatsapp_conversation(
                    business_id=business_id,
                    phone=from_phone,
                    message=text_body,
                    response_message=reply_text,
                    customer_name=contact_name,
                    turn_message_id=message_id,
                )

                app.logger.warning(
                    "[PERF FAST] conversation save: %.3fs",
                    time.perf_counter() - save_start,
                )

                whatsapp_processing_succeeded = True
                return

            # ====================================================
            # FULL AI PATH
            # ====================================================

            app.logger.warning(
                "[ASYNC] Starting run_customer_agent"
            )

            ai_start = time.perf_counter()

            (
                agent_result,
                reply_text,
                customer
            ) = run_customer_agent(
                business,
                from_phone,
                text_body,
                contact_name,
                image_context=image_context,
                turn_message_id=message_id,
            )

            app.logger.info(
                "[PERF] AI processing: %.2fs",
                time.perf_counter() - ai_start
            )

            send_start = time.perf_counter()

            agent_elapsed_ms = int(
                (time.perf_counter() - ai_start) * 1000
            )

            log_voice_menu_trace(
                business_id=business_id,
                message_id=message_id,
                transcript=text_body,
                reply_text=reply_text,
                language=customer_language,
            )

            send_whatsapp_response(
                from_phone,
                reply_text,
                language=customer_language,
                prefer_audio=prefer_audio,
                turn_language=customer_language,

                # Same rule as the fast path: a voice reply is
                # anchored to the inbound wamid, a text reply is
                # delivered exactly as it always was.
                reply_to_message_id=(
                    message_id if prefer_audio else None
                ),
                business_id=business_id,
            )

            if prefer_audio:
                app.logger.warning(
                    "%s",
                    summarize_for_log(
                        None,
                        stt_ms=stt_elapsed_ms,
                        agent_ms=agent_elapsed_ms,
                        total_ms=(
                            int(
                                (time.perf_counter() - turn_started)
                                * 1000
                            )
                            if turn_started is not None
                            else None
                        ),
                    ),
                )

            app.logger.info(
                "[PERF] WhatsApp send: %.2fs",
                time.perf_counter() - send_start
            )

        except Exception as error:
            db.session.rollback()

            _mark_whatsapp_message_failed(
                message_id,
                error,
                owner_token=owner_token,
            )

            app.logger.exception(
                "Async WhatsApp processing failed for %s",
                from_phone
            )

        else:
            whatsapp_processing_succeeded = True

        finally:

            if (
                lease is not None
                and lease.ownership_lost
            ):
                app.logger.warning(
                    "Turn %s finished after losing its lease; another "
                    "worker owns this message. The terminal write was "
                    "refused.",
                    message_id,
                )

            if whatsapp_processing_succeeded:

                _mark_whatsapp_message_completed(
                    message_id,
                    owner_token=owner_token,
                )

            # The terminal state is durable, so the heartbeat has
            # nothing left to protect.
            services.whatsapp_lease.release_message_lease(
                message_id,
                owner_token,
            )

            with WHATSAPP_IN_FLIGHT_LOCK:
                WHATSAPP_IN_FLIGHT.discard(
                    message_id
                )

def _record_unroutable_whatsapp_messages(
    messages,
    phone_number_id,
):
    """
    Durably record real inbound messages that no tenant owns.

    An inbound Meta event carries the phone_number_id of the number
    it was delivered to. When that number is not mapped to a tenant
    the message cannot be answered, but it is still a real customer
    message that this process accepted responsibility for.

    Previously it was discarded by a bare `continue`: no log, no
    durable row, a 200 to Meta. A real voice note that arrived and
    was never even claimed is indistinguishable from one that was
    never sent, which is exactly the failure that made the voice
    pipeline undiagnosable.

    The row is written to `unroutable_whatsapp_messages`, which
    carries a NULL `business_id` on purpose: the point of the row is
    that no tenant owns this message, and inventing an owner would be
    the same cross-tenant mistake in the database that the resolver
    was changed to avoid. `whatsapp_messages.business_id` is NOT NULL
    precisely because a claimed turn belongs to exactly one tenant.

    UNIQUE(message_id) keeps the redelivery guarantee the normal path
    gets from its claim: Meta may send the same wamid more than once,
    and it is recorded once.
    """

    for wa_message in messages or []:

        if not isinstance(
            wa_message,
            dict
        ):

            continue

        message_id = wa_message.get("id")

        if not message_id:

            continue

        from_phone = wa_message.get("from")

        message_type = wa_message.get("type")

        app.logger.error(
            "[WA ROUTING] Unroutable WhatsApp message "
            "wamid=%s phone_number_id=%s from=%s type=%s: no "
            "business is mapped to this WhatsApp number.",
            message_id,
            phone_number_id,
            from_phone,
            message_type,
        )

        existing = (
            UnroutableWhatsAppMessage.query.filter_by(
                message_id=message_id
            ).first()
        )

        if existing is not None:

            # A Meta redelivery of a message already recorded. It
            # stays exactly as it was: still unanswered, still
            # waiting for an operator to map the number.
            app.logger.error(
                "[WA ROUTING] Unroutable WhatsApp message redelivered "
                "and ignored, already recorded: wamid=%s "
                "phone_number_id=%s created_at=%s",
                message_id,
                phone_number_id,
                existing.created_at,
            )

            continue

        db.session.add(UnroutableWhatsAppMessage(
            message_id=message_id,
            business_id=None,
            phone_number_id=phone_number_id,
            from_phone=from_phone,
            message_type=message_type,
            status=UNROUTABLE_STATUS_UNROUTABLE,
            error=(
                "No business is mapped to WhatsApp phone number id "
                f"{phone_number_id}."
            ),
        ))

        try:

            db.session.commit()

        except IntegrityError:

            db.session.rollback()

            # Lost a race with a concurrent delivery of the same
            # wamid. The unique message_id is the authority, so the
            # other writer's row is the correct one.
            app.logger.error(
                "[WA ROUTING] Unroutable WhatsApp message already "
                "recorded concurrently: wamid=%s "
                "phone_number_id=%s",
                message_id,
                phone_number_id,
            )

        except Exception:

            db.session.rollback()

            app.logger.exception(
                "[WA ROUTING] Failed to record unroutable "
                "WhatsApp message wamid=%s",
                message_id,
            )


def verify_whatsapp_webhook_signature():
    """
    Verify Meta's X-Hub-Signature-256 header using the configured
    Meta App Secret.

    Fail closed when the secret is missing or the signature is invalid.
    """
    if not META_APP_SECRET:
        app.logger.error(
            "WhatsApp webhook rejected: META_APP_SECRET is not configured."
        )
        return False

    signature = request.headers.get(
        "X-Hub-Signature-256",
        ""
    ).strip()

    if not signature.startswith("sha256="):
        app.logger.warning(
            "WhatsApp webhook rejected: missing or malformed "
            "X-Hub-Signature-256 header."
        )
        return False

    provided_digest = signature[len("sha256="):]

    if len(provided_digest) != 64:
        app.logger.warning(
            "WhatsApp webhook rejected: invalid signature length."
        )
        return False

    try:
        int(provided_digest, 16)
    except ValueError:
        app.logger.warning(
            "WhatsApp webhook rejected: signature is not valid hex."
        )
        return False

    expected_digest = hmac.new(
        META_APP_SECRET.encode("utf-8"),
        request.get_data(),
        hashlib.sha256,
    ).hexdigest()

    return hmac.compare_digest(
        provided_digest,
        expected_digest,
    )


@app.route(
    "/webhook/whatsapp",
    methods=["GET", "POST"]
)
def whatsapp_webhook():

    import time
    webhook_start = time.perf_counter()

    if request.method == "GET":

        mode = request.args.get(
            "hub.mode"
        )

        token = request.args.get(
            "hub.verify_token"
        )

        challenge = request.args.get(
            "hub.challenge"
        )

        # Fail closed. A deployment with no WHATSAPP_VERIFY_TOKEN has
        # not configured the handshake, and an unconfigured secret must
        # never be satisfied by a caller presenting an empty token.
        # The comparison is constant-time for the same reason the POST
        # signature is: a timing side channel on the handshake token is
        # still a side channel.
        if (
            WHATSAPP_VERIFY_TOKEN
            and mode == "subscribe"
            and token
            and hmac.compare_digest(
                str(token),
                str(WHATSAPP_VERIFY_TOKEN),
            )
        ):

            return challenge, 200

        return (
            "Verification failed",
            403
        )

    # Meta signs POST webhook bodies with the App Secret.
    # Reject unsigned/invalid requests before touching the payload.
    if not verify_whatsapp_webhook_signature():
        return (
            "Invalid webhook signature",
            403
        )

    data = request.get_json(
        silent=True
    )

    if not isinstance(
        data,
        dict
    ):

        return "OK", 200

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

                messages = value.get(
                    "messages",
                    []
                )

                if (
                    not isinstance(
                        messages,
                        list
                    )
                    or not messages
                ):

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

                business = find_whatsapp_business(
                    value
                )

                if not business:

                    # A real customer message reached this process and
                    # no tenant owns the number it arrived on. It used
                    # to be dropped here with no log, no row and a 200
                    # to Meta, so the message vanished: nothing ran,
                    # nothing failed, and nothing anywhere recorded
                    # that it had arrived. Record it durably instead.
                    _record_unroutable_whatsapp_messages(
                        messages,
                        whatsapp_phone_number_id_from_event(
                            value
                        ),
                    )

                    continue

                for wa_message in messages:

                    contact_name = "New Customer"

                    if not isinstance(
                        wa_message,
                        dict
                    ):
                        continue

                    message_id = (
                        wa_message.get(
                            "id"
                        )
                    )

                    if not message_id:

                        app.logger.warning(
                            "WhatsApp message has no message ID."
                        )

                        continue

                    # ------------------------------------------------
                    # DURABLE WHATSAPP IDEMPOTENCY + LEASE (D-04)
                    # ------------------------------------------------
                    #
                    # The database is the authority on ownership.
                    #
                    # WHATSAPP_IN_FLIGHT is a best-effort same-process
                    # short circuit. It cannot answer "is the worker
                    # that claimed this wamid still running?", because
                    # it only knows about this process. The claim below
                    # is a single atomic compare-and-set on the durable
                    # row, guarded by a lease that the owning worker
                    # refreshes for as long as it runs, so a second
                    # process cannot take a live turn while a genuinely
                    # abandoned one is always reclaimable.
                    #
                    # The same statement increments attempts, so one
                    # delivery costs exactly one attempt.

                    claim = services.whatsapp_lease.claim_whatsapp_message(
                        message_id,
                        business_id=business.id,
                        from_phone=wa_message.get("from"),
                    )

                    if not claim.claimed:

                        if claim.reason in (
                            services.whatsapp_lease.CLAIM_REJECTED_COMPLETED,
                        ):

                            app.logger.info(
                                "Skipping completed duplicate WhatsApp "
                                "message: %s",
                                message_id,
                            )

                        elif claim.reason in (
                            services.whatsapp_lease.CLAIM_REJECTED_LIVE,
                        ):

                            app.logger.info(
                                "Skipping WhatsApp message owned by a live "
                                "lease: %s",
                                message_id,
                            )

                        else:

                            app.logger.info(
                                "Skipping concurrently claimed WhatsApp "
                                "message: %s (%s)",
                                message_id,
                                claim.reason,
                            )

                        continue

                    if claim.reason in (
                        services.whatsapp_lease.CLAIM_RECLAIMED_EXPIRED,
                    ):

                        app.logger.warning(
                            "Reclaimed WhatsApp message with an expired "
                            "lease: %s",
                            message_id,
                        )

                    elif claim.reason in (
                        services.whatsapp_lease.CLAIM_RECLAIMED_FAILED,
                    ):

                        app.logger.info(
                            "Retrying previously failed WhatsApp "
                            "message: %s",
                            message_id,
                        )

                    owner_token = claim.owner_token

                    # A same-process short circuit only. The durable
                    # lease above is the authority; this set just
                    # avoids the extra UPDATE for a duplicate that
                    # arrives on the worker that already holds it.
                    with WHATSAPP_IN_FLIGHT_LOCK:

                        if message_id in WHATSAPP_IN_FLIGHT:

                            app.logger.info(
                                "Skipping duplicate WhatsApp "
                                "message: %s",
                                message_id
                            )

                            # The durable claim succeeded, so hand it
                            # back: this process is not going to
                            # dispatch anything, and leaving the lease
                            # held would block a genuine retry for the
                            # full lease duration. Reached only when the
                            # previously dispatched worker no longer
                            # holds a live lease (it never started its
                            # heartbeat, or it died), so clearing the
                            # lease cannot orphan a live turn.
                            services.whatsapp_lease.release_claim(
                                message_id,
                                owner_token,
                            )

                            continue

                        WHATSAPP_IN_FLIGHT.add(
                            message_id
                        )

                    from_phone = (
                        wa_message.get(
                            "from"
                        )
                    )

                    message_type = (
                        wa_message.get(
                            "type"
                        )
                    )

                    # ------------------------------------------------
                    # TEXT MESSAGE
                    # ------------------------------------------------

                    if message_type == "text":

                        text_body = (
                            wa_message.get(
                                "text",
                                {}
                            )
                            or {}
                        ).get(
                            "body",
                            ""
                        ).strip()

                    # ------------------------------------------------
                    # VOICE MESSAGE
                    # ------------------------------------------------

                    elif message_type == "audio":

                        audio_data = (
                            wa_message.get(
                                "audio",
                                {}
                            )
                            or {}
                        )

                        media_id = audio_data.get(
                            "id"
                        )

                        if not media_id:

                            app.logger.warning(
                                "WhatsApp audio message "
                                "has no media ID."
                            )

                            _mark_whatsapp_message_failed(
                                message_id,
                                "Audio message has no media ID.",
                                owner_token=owner_token,
                            )

                            with WHATSAPP_IN_FLIGHT_LOCK:

                                WHATSAPP_IN_FLIGHT.discard(
                                    message_id
                                )

                            continue

                        try:

                            WHATSAPP_EXECUTOR.submit(
                                process_whatsapp_audio_async,
                                business.id,
                                from_phone,
                                media_id,
                                contact_name,
                                message_id,
                                owner_token,
                            )

                        except Exception as exc:

                            _mark_whatsapp_message_failed(
                                message_id,
                                f"Failed to submit WhatsApp audio worker: {exc}",
                                owner_token=owner_token,
                            )

                            with WHATSAPP_IN_FLIGHT_LOCK:

                                WHATSAPP_IN_FLIGHT.discard(
                                    message_id
                                )

                            app.logger.exception(
                                "Failed to submit WhatsApp audio worker "
                                "for message %s",
                                message_id,
                            )

                        continue

                    # ------------------------------------------------
                    # IMAGE MESSAGE
                    # ------------------------------------------------

                    elif message_type == "image":

                        image_data = (
                            wa_message.get(
                                "image",
                                {}
                            )
                            or {}
                        )

                        media_id = image_data.get(
                            "id"
                        )

                        caption = (
                            image_data.get(
                                "caption",
                                ""
                            )
                            or ""
                        ).strip()

                        if not media_id:

                            app.logger.warning(
                                "WhatsApp image message "
                                "has no media ID."
                            )

                            _mark_whatsapp_message_failed(
                                message_id,
                                "Image message has no media ID.",
                                owner_token=owner_token,
                            )

                            with WHATSAPP_IN_FLIGHT_LOCK:

                                WHATSAPP_IN_FLIGHT.discard(
                                    message_id
                                )

                            continue

                        try:

                            WHATSAPP_EXECUTOR.submit(
                                process_whatsapp_image_async,
                                business.id,
                                from_phone,
                                media_id,
                                caption,
                                contact_name,
                                message_id,
                                owner_token,
                            )

                        except Exception as exc:

                            _mark_whatsapp_message_failed(
                                message_id,
                                f"Failed to submit WhatsApp image worker: {exc}",
                                owner_token=owner_token,
                            )

                            with WHATSAPP_IN_FLIGHT_LOCK:

                                WHATSAPP_IN_FLIGHT.discard(
                                    message_id
                                )

                            app.logger.exception(
                                "Failed to submit WhatsApp image worker "
                                "for message %s",
                                message_id,
                            )

                        continue

                    # ------------------------------------------------
                    # UNSUPPORTED MESSAGE TYPE
                    # ------------------------------------------------

                    else:

                        app.logger.info(
                            "Ignoring unsupported WhatsApp "
                            "message type: %s",
                            message_type
                        )

                        _mark_whatsapp_message_completed(
                            message_id,
                            owner_token=owner_token,
                        )

                        with WHATSAPP_IN_FLIGHT_LOCK:

                            WHATSAPP_IN_FLIGHT.discard(
                                message_id
                            )

                        continue

                    if not from_phone or not text_body:

                        _mark_whatsapp_message_failed(
                            message_id,
                            "WhatsApp text message is missing sender or body.",
                            owner_token=owner_token,
                        )

                        with WHATSAPP_IN_FLIGHT_LOCK:

                            WHATSAPP_IN_FLIGHT.discard(
                                message_id
                            )

                        continue

                    # ------------------------------------------------
                    # SEND WHATSAPP MESSAGE TO N8N
                    # ------------------------------------------------

                    n8n_webhook_url = os.environ.get(
                        "N8N_WEBHOOK_URL"
                    )

                    # n8n is optional. Do not attempt localhost/127.0.0.1
                    # webhooks when the local n8n service is not running.
                    if (
                        n8n_webhook_url
                        and not n8n_webhook_url.startswith(
                            ("http://localhost:", "http://127.0.0.1:")
                        )
                    ):

                        WHATSAPP_EXECUTOR.submit(
                            send_n8n_webhook_async,
                            n8n_webhook_url,
                            message_id,
                            business.id,
                            from_phone,
                            message_type,
                            text_body,
                        )

                    # Resolve the sender's display name.
                    #
                    # This is presentation only. It is deliberately
                    # resolved BEFORE dispatch and the dispatch itself
                    # sits OUTSIDE this loop: previously the text
                    # worker submission was nested inside the
                    # "contact wa_id matches from" branch, so a payload
                    # with an empty contacts array, or a wa_id formatted
                    # differently from `from`, submitted no worker at
                    # all. The claimed row then sat in `processing` with
                    # a 10 minute lease and no heartbeat, and the
                    # customer got no reply at all.
                    contact_name = (
                        "New Customer"
                    )

                    for contact in contacts:

                        if not isinstance(
                            contact,
                            dict
                        ):

                            continue

                        if (
                            contact.get(
                                "wa_id"
                            )
                            == from_phone
                        ):

                            resolved_name = (

                                contact.get(
                                    "profile",
                                    {}
                                )
                                or {}
                            ).get(
                                "name"
                            )

                            if (
                                isinstance(resolved_name, str)
                                and resolved_name.strip()
                            ):

                                contact_name = (
                                    resolved_name.strip()
                                )

                            break

                    try:

                        WHATSAPP_EXECUTOR.submit(
                            process_whatsapp_message_async,
                            business.id,
                            from_phone,
                            text_body,
                            contact_name,
                            message_id,
                            owner_token=owner_token,
                        )

                    except Exception as exc:

                        _mark_whatsapp_message_failed(
                            message_id,
                            f"Failed to submit WhatsApp worker: {exc}",
                            owner_token=owner_token,
                        )

                        with WHATSAPP_IN_FLIGHT_LOCK:

                            WHATSAPP_IN_FLIGHT.discard(
                                message_id
                            )

                        app.logger.exception(
                            "Failed to submit WhatsApp worker "
                            "for message %s",
                            message_id,
                        )

    except Exception:

        db.session.rollback()

        app.logger.exception(
            "WhatsApp webhook processing failed."
        )

    return "OK", 200


# ============================================================
# PHASE 1 — RESTAURANT OPERATIONS API
# ============================================================
#
# Three audiences, three authorisation models, deliberately separated:
#
#   Station JSON API  authenticated by station_id, the only credential
#                     the tablet carries. Tenant scoping is enforced
#                     by requiring the caller to present its own
#                     business_id, which must match the station's.
#
#   Staff HTML routes authenticated by the owner session, exactly like
#                     the existing dashboard routes. business_id always
#                     comes from the session, never the request body.
#
#   Nothing here is reachable by the language model. The AI has no
#   route into any of it: it cannot accept an order, reject one, mark
#   one ready, or verify a pickup.


def _staff_business(business_id):
    """
    Resolve the business this session is allowed to act on.

    Returns None when there is no session or the session does not own
    this business. Every staff route calls this and refuses on None,
    so authorisation cannot be forgotten at a call site.
    """

    if "user_id" not in session:
        return None

    return Business.query.filter_by(
        id=business_id,
        owner_id=session["user_id"],
    ).first()


def _station_for(business_id, station_id):
    """
    Resolve a station and confirm it belongs to this business.

    The business_id is supplied by the caller, so this comparison is
    the tenant check. A station id presented with someone else's
    business id is refused rather than served.
    """

    station = find_station(station_id)

    if station is None:
        return None

    if station.business_id != business_id:
        return None

    return station


# ------------------------------------------------------------
# STATION LIFECYCLE
# ------------------------------------------------------------

@app.route(
    "/business/<int:business_id>/station/register",
    methods=["POST"],
)
def station_register(business_id):

    """
    Issue a station id to a new tablet.

    Staff-authenticated: a tablet cannot register itself and declare
    its own tenant. The station id it receives is the only credential
    it carries from here on.
    """

    business = _staff_business(business_id)

    if business is None:
        return jsonify({
            "error": "not_authorized",
        }), 403

    station = register_station(
        business_id=business.id,
        label=(request.form.get("label") or None),
        station_kind=(request.form.get("kind") or None),
    )

    # The only time the station id is ever revealed. It is not a
    # password the operator chose, so it is not rotated by hand.
    return jsonify({
        "station_id": station.station_id,
        "status": station_status(station),
        "heartbeat_seconds": 30,
    }), 201


@app.route(
    "/business/<int:business_id>/station/<station_id>/shift",
    methods=["POST"],
)
def station_shift(business_id, station_id):

    """
    START SHIFT / END SHIFT.

    The gesture a staff member makes once on the tablet. It unlocks
    browser audio at the point a user gesture is in progress - which
    is the only moment a browser will allow it - and marks the station
    as the active order station.
    """

    business = _staff_business(business_id)

    if business is None:
        return jsonify({
            "error": "not_authorized",
        }), 403

    station = _station_for(business.id, station_id)

    if station is None:
        return jsonify({
            "error": "unknown_station",
        }), 404

    action = (request.form.get("action") or "").strip().lower()

    if action == "start":
        staff_start_shift(station)
    elif action == "end":
        staff_end_shift(station)
    else:
        return jsonify({
            "error": "action_must_be_start_or_end",
        }), 400

    return jsonify({
        "station_id": station.station_id,
        "shift_active": bool(station.shift_active),
        "status": station_status(station),
    })


@app.route(
    "/business/<int:business_id>/station/<station_id>/heartbeat",
    methods=["POST"],
)
def station_heartbeat(business_id, station_id):

    """
    The ~30 second keepalive.

    Records that the tablet is alive. ONLINE/OFFLINE is derived from
    this timestamp, never stored as a flag.
    """

    try:

        record_heartbeat(
            station_id=station_id,
            business_id=business_id,
        )

    except StationError as error:

        db.session.rollback()

        app.logger.warning(
            "Station heartbeat refused: %s", error
        )

        return jsonify({
            "error": str(error),
        }), 403

    station = find_station(station_id)

    return jsonify({
        "station_id": station.station_id,
        "status": station_status(station),
        "shift_active": bool(station.shift_active),
    })


@app.route(
    "/business/<int:business_id>/station/<station_id>/state",
    methods=["GET"],
)
def station_state(business_id, station_id):

    """
    The whole station state in one poll.

    One round trip per heartbeat, not one per order: a tablet on
    restaurant wifi should not be making a burst of requests every
    thirty seconds.
    """

    station = _station_for(business_id, station_id)

    if station is None:
        return jsonify({
            "error": "unknown_station",
        }), 404

    return jsonify(station_payload(station))


@app.route(
    "/business/<int:business_id>/station/<station_id>/action",
    methods=["POST"],
)
def station_order_action(business_id, station_id):

    """
    One named action on one order.

    The tablet sends `action=ACCEPT`, never `status=ACCEPTED`. That
    distinction is the whole point: an action name is resolved through
    a fixed table on this side, so a tablet - or anything else
    posting to this URL - cannot name a state transition the backend
    has not defined.

    business_id comes from the URL and must match the station's own
    tenant, so a station cannot act on another restaurant's order.
    """

    station = _station_for(business_id, station_id)

    if station is None:
        return jsonify({
            "error": "unknown_station",
        }), 404

    order_id = request.form.get("order_id")

    try:
        order_id = int(order_id)
    except (TypeError, ValueError):
        return jsonify({
            "error": "order_id_required",
        }), 400

    action = (request.form.get("action") or "").strip()

    params = {}

    if "reason" in request.form:
        params["reason"] = request.form.get("reason")

    if "note" in request.form:
        params["note"] = request.form.get("note")

    if "code" in request.form:
        params["code"] = request.form.get("code")

    try:

        result = perform_station_action(
            action,
            order_id,
            business_id,
            params=params,
            station_id=station.station_id,
            actor=(
                f"station:{station.station_id[:8]}"
            ),
        )

    except PickupVerificationError as error:

        db.session.rollback()

        # Deliberately vague: "wrong code", "expired", "already
        # picked up" and "not your order" all produce this same
        # answer, because distinguishing them tells an attacker about
        # the order they are guessing at.
        app.logger.info(
            "Pickup verification refused for order=%s station=%s%s",
            order_id,
            station.station_id,
            " (locked out)" if error.locked_out else "",
        )

        return jsonify({
            "error": "INVALID CODE",
            "locked_out": bool(error.locked_out),
        }), 403

    except OrderLifecycleError as error:

        db.session.rollback()

        return jsonify({
            "error": str(error),
            "current_status": error.current_status,
            "allowed": error.allowed,
        }), 409

    except Exception:

        db.session.rollback()

        app.logger.exception(
            "Station action %s failed for order %s.",
            action,
            order_id,
        )

        return jsonify({
            "error": "action_failed",
        }), 500

    order = result.order

    # The order is committed at this point. Notification happens
    # AFTER, and a failure there leaves the order exactly as it is.
    event = event_for_transition(
        order,
        result.previous_status,
        result.status,
    )

    notification = None

    if event is not None:
        notification = notify_order_event(
            order,
            event,
            # Already committed by the lifecycle; the claim is
            # committed separately and cannot affect order state.
            commit_order_state=True,
            pickup_code=result.pickup_code,
        )

    payload = {
        "ok": True,
        "order_id": order.id,
        "status": result.status,
        "previous_status": result.previous_status,
        "fulfillment_method": result.fulfillment_method,
        "actions": available_actions_for(order),
    }

    if result.pickup_code:
        # Returned once, to the restaurant, so staff can read it to
        # the customer if the customer lost their message. The station
        # never sees it again: it is not stored.
        payload["pickup_code"] = result.pickup_code

    if notification is not None:
        payload["notified"] = bool(notification.delivered)

    return jsonify(payload)


# ------------------------------------------------------------
# STAFF HTML ROUTES
# ------------------------------------------------------------

@app.route(
    "/business/<int:business_id>/order-station",
    methods=["GET"],
)
def order_station_page(business_id):

    """
    The staff-facing station overview.

    Owner-session authenticated. Renders the current active orders and
    their available actions. The action buttons are generated from the
    lifecycle, so a button for an illegal move cannot appear.
    """

    business = _staff_business(business_id)

    if business is None:
        return redirect("/login")

    from services.restaurant_station.station import (
        active_orders_for,
    )

    orders = active_orders_for(business.id)

    return render_template(
        "order_station.html",
        business=business,
        orders=orders,
        stations=stations_for_business(business.id),
        rejection_reasons=sorted(REJECTION_REASONS),
        actions_for=available_actions_for,
        fulfillment_delivery=FULFILLMENT_DELIVERY,
        fulfillment_pickup=FULFILLMENT_PICKUP,
    )


@app.route(
    "/business/<int:business_id>/orders/<int:order_id>/action",
    methods=["POST"],
)
def staff_order_action(business_id, order_id):

    """
    Accept / reject / advance / verify, from the staff dashboard.

    Same deterministic core the station uses. The only difference is
    the authorisation: a session here, a station id there.
    """

    business = _staff_business(business_id)

    if business is None:
        return redirect("/login")

    action = (request.form.get("action") or "").strip()

    params = {
        "reason": request.form.get("reason"),
        "note": request.form.get("note"),
        "code": request.form.get("code"),
    }

    try:

        result = perform_station_action(
            action,
            order_id,
            business.id,
            params=params,
            actor=f"dashboard:user{session['user_id']}",
        )

    except PickupVerificationError:

        db.session.rollback()

        flash("INVALID CODE", "error")

        return redirect(
            f"/business/{business.id}/order-station"
        )

    except OrderLifecycleError as error:

        db.session.rollback()

        flash(str(error), "error")

        return redirect(
            f"/business/{business.id}/order-station"
        )

    order = result.order

    event = event_for_transition(
        order,
        result.previous_status,
        result.status,
    )

    if event is not None:
        notify_order_event(
            order,
            event,
            commit_order_state=True,
            pickup_code=result.pickup_code,
        )

    if result.pickup_code:
        # Shown once so staff can pass it on. Never stored, so it
        # cannot be read back later.
        flash(
            "Pickup code for this order: "
            f"{result.pickup_code}",
            "success",
        )

    return redirect(
        f"/business/{business.id}/order-station"
    )


@app.route(
    "/business/<int:business_id>/orders/<int:order_id>/fulfillment",
    methods=["POST"],
)
def staff_set_fulfillment(business_id, order_id):

    """
    Change how an order will be fulfilled.

    Only legal while the order is still NEW. Once the restaurant has
    accepted, what the kitchen was told and what the customer was told
    are both settled.
    """

    business = _staff_business(business_id)

    if business is None:
        return redirect("/login")

    order = Order.query.filter_by(
        id=order_id,
        business_id=business.id,
    ).first()

    if order is None:
        return "Order not found.", 404

    method = (request.form.get("fulfillment") or "").strip()

    try:

        set_order_fulfillment(
            order,
            method,
            delivery_address=request.form.get(
                "delivery_address"
            ),
            delivery_notes=request.form.get(
                "delivery_notes"
            ),
        )

    except OrderLifecycleError as error:

        db.session.rollback()

        flash(str(error), "error")

    return redirect(
        f"/business/{business.id}/order-station"
    )


@app.route(
    "/business/<int:business_id>/orders/<int:order_id>/kitchen-ticket",
    methods=["GET"],
)
def staff_kitchen_ticket(business_id, order_id):

    """
    The kitchen ticket, as rendered JSON.

    No adapter is configured in Phase 1, so this returns the document
    a printer would receive rather than pretending to print. That
    document is the contract the future adapters implement.
    """

    business = _staff_business(business_id)

    if business is None:
        return redirect("/login")

    order = Order.query.filter_by(
        id=order_id,
        business_id=business.id,
    ).first()

    if order is None:
        return "Order not found.", 404

    return jsonify(
        build_kitchen_ticket(order)
    )


@app.route(
    "/business/<int:business_id>/orders/<int:order_id>/receipt",
    methods=["GET"],
)
def staff_customer_receipt(business_id, order_id):

    """
    The customer receipt document. Kept separate from the kitchen
    ticket on purpose: different audience, different contents.
    """

    business = _staff_business(business_id)

    if business is None:
        return redirect("/login")

    order = Order.query.filter_by(
        id=order_id,
        business_id=business.id,
    ).first()

    if order is None:
        return "Order not found.", 404

    return jsonify(
        build_customer_receipt(order)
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

                f"[Botify Support #{ticket.id}] "
                f"{ticket.subject}",

                (
                    f"New Botify support ticket "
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

                f"Botify support request "
                f"#{ticket.id}",

                (
                    f"Hi {ticket.name},\n\n"

                    f"We received your support request: "
                    f"“{ticket.subject}”.\n\n"

                    f"Your ticket number is "
                    f"#{ticket.id}. "
                    f"Our team will review it and "
                    f"get back to you.\n\n"

                    f"Botify Support"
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

                f"Botify Support"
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


if PAYDUNYA_MODE == "live":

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


def create_paydunya_invoice(order):

    """
    Create a PayDunya checkout invoice.

    The order remains unpaid until PayDunya
    confirms that the payment was completed.
    """

    if not paydunya_configured():
        return {
            "success": False,
            "error": "PayDunya credentials are not configured."
        }

    if not order:
        return {
            "success": False,
            "error": "Order not found."
        }

    if order.status == "Cancelled":
        return {
            "success": False,
            "error": "Cancelled orders cannot be paid."
        }

    if is_order_paid(order):
        return {
            "success": False,
            "error": "This order has already been paid."
        }

    try:

        # ========================================================
        # SERIALIZE INVOICE CREATION PER ORDER
        # ========================================================
        #
        # The first lightweight checks above are only advisory.
        # The authoritative state check happens after acquiring
        # the PostgreSQL row lock below.
        #
        # Holding this lock until the PayDunya request and local
        # commit complete guarantees that concurrent workers cannot
        # both create invoices for the same order.

        locked_order = (
            Order.query
            .filter_by(id=order.id)
            .populate_existing()
            .with_for_update()
            .first()
        )

        if not locked_order:
            db.session.rollback()
            return {
                "success": False,
                "error": "Order not found."
            }

        order = locked_order

        # Re-check all mutable payment/order state AFTER the lock.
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
            "Completed",
        }:
            return {
                "success": False,
                "error": (
                    "This order cannot receive a new payment "
                    f"because its status is {order.status}."
                ),
                "order_id": order.id,
                "status": order.status
            }

        # Another worker may have completed invoice creation while
        # this worker was waiting for the row lock.
        if order.payment_token:
            payment_record = Payment.query.filter_by(
                order_id=order.id
            ).first()

            if payment_record and payment_record.status == "Paid":
                return {
                    "success": False,
                    "error": "This order has already been paid.",
                    "already_paid": True,
                    "order_id": order.id,
                    "payment_token": order.payment_token,
                    "checkout_url": payment_record.checkout_url
                }

            return {
                "success": True,
                "token": str(order.payment_token),
                "checkout_url": (
                    payment_record.checkout_url
                    if payment_record
                    else None
                ),
                "already_exists": True
            }

        app.logger.warning(
            "========== PAYDUNYA CREATE FUNCTION REACHED =========="
        )

        import requests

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

        actions = {}

        if PAYDUNYA_RETURN_URL:
            actions["return_url"] = PAYDUNYA_RETURN_URL

        if PAYDUNYA_CALLBACK_URL:
            actions["callback_url"] = PAYDUNYA_CALLBACK_URL

        payload = {
            "invoice": {
                "items": items,
                "total_amount": int(
                    float(order.total_price or 0)
                ),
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
                "name": "Botify AI"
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

        app.logger.warning(
            "========== PAYDUNYA RESPONSE %s ==========",
            response.status_code
        )

        app.logger.warning(
            "PayDunya response: %s",
            response.text[:2000]
        )

        try:
            data = response.json()
        except ValueError:
            data = {}

        if not response.ok:

            app.logger.error(
                "PayDunya HTTP error %s: %s",
                response.status_code,
                response.text[:1000]
            )

            return {
                "success": False,
                "error": "PayDunya request failed.",
                "details": data
            }

        response_code = str(
            data.get("response_code", "")
        )

        if response_code != "00":

            return {
                "success": False,
                "error": data.get(
                    "response_text",
                    "PayDunya could not create the payment."
                ),
                "details": data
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

        # Persist the checkout URL so concurrent requests that
        # discover the existing invoice can reuse the same URL.
        payment_record.checkout_url = checkout_url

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
                    "PayDunya status request failed.",

                "details":
                    data
            }


        response_code = str(
            data.get(
                "response_code",
                ""
            )
        )


        if response_code != "00":

            return {

                "success":
                    False,

                "error":
                    data.get(

                        "response_text",

                        "Unable to verify payment."
                    ),

                "details":
                    data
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


        return {

            "success":
                True,

            "status":
                status,

            "transaction_id":
                transaction_id,

            "payment_method":
                payment_method,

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


def _paydunya_custom_data_matches_order(
    payment,
    order
):

    """
    Assert that the AUTHORITATIVE PayDunya verification response
    belongs to this order and this tenant.

    PayDunya echoes the custom_data we sent at invoice creation time.
    When it is present it is an independent, provider-side assertion
    that this exact invoice was created for this exact order of this
    exact tenant. If it disagrees with the locally resolved order, the
    token does not belong to that order and no payment state may move.

    When the provider omits custom_data there is nothing to check
    against, so the token lookup performed by the caller stands.
    """

    data = payment.get("data") or {}

    if not isinstance(data, dict):
        return True

    invoice = data.get("invoice")

    if not isinstance(invoice, dict):
        invoice = {}

    custom_data = (
        invoice.get("custom_data")
        or data.get("custom_data")
    )

    if not isinstance(custom_data, dict) or not custom_data:
        return True

    verified_business_id = custom_data.get("business_id")

    if verified_business_id is not None:
        try:
            verified_business_id = int(verified_business_id)
        except (TypeError, ValueError):
            return False

        if verified_business_id != int(order.business_id):
            return False

    verified_order_id = custom_data.get("order_id")

    if verified_order_id is not None:
        try:
            verified_order_id = int(verified_order_id)
        except (TypeError, ValueError):
            return False

        if verified_order_id != int(order.id):
            return False

    return True


def process_paydunya_payment(token):

    """
    Verify a PayDunya payment and update the
    corresponding order.

    Idempotent: providers redeliver callbacks and customers reload the
    return page, so this may run many times for one payment.
    """

    if not token:
        return {
            "success": False,
            "error": "Missing payment token."
        }

    order = Order.query.filter_by(
        payment_token=str(token)
    ).first()

    if not order:
        return {
            "success": False,
            "error": (
                "No order was found for "
                "this payment."
            )
        }

    payment = confirm_paydunya_payment(
        str(token)
    )

    if not payment.get("success"):
        return payment

    status = (
        payment.get("status", "")
        or ""
    ).lower().strip()

    # ========================================================
    # SUCCESSFUL PAYMENT
    # ========================================================

    if status in {
        "completed",
        "complete",
        "paid",
        "success",
        "successful"
    }:

        if order.status == "Cancelled":
            return {
                "success": False,
                "paid": False,
                "error": (
                    "This order was cancelled "
                    "and cannot be marked paid."
                )
            }

        payment_method = (
            payment.get("payment_method")
            or "PayDunya"
        )

        transaction_id = payment.get(
            "transaction_id"
        )

        # ----------------------------------------------------
        # TENANT / ORDER CROSS-CHECK
        # ----------------------------------------------------
        #
        # The callback payload is not trusted. This assertion is made
        # against the AUTHORITATIVE PayDunya verification response
        # above, not against anything the caller posted. When the
        # verified invoice carries our own custom_data, it must point
        # at this same order and this same tenant. A mismatch means the
        # token does not belong to the order we resolved, so refuse to
        # move any payment state.

        if not _paydunya_custom_data_matches_order(
            payment,
            order
        ):
            db.session.rollback()

            app.logger.error(
                "Refusing to mark order %s paid: verified PayDunya "
                "invoice does not belong to this order/tenant.",
                order.id,
            )

            return {
                "success": False,
                "paid": False,
                "error": (
                    "The verified payment does not match "
                    "this order."
                )
            }

        # ----------------------------------------------------
        # LOCK + RE-READ
        # ----------------------------------------------------
        #
        # Providers redeliver callbacks and customers double-click
        # the return link, so two workers can enter this block for the
        # same order. Serialize on the order row and re-read the
        # authoritative state before deciding what to do.

        try:
            locked_order = (
                Order.query
                .filter_by(id=order.id)
                .populate_existing()
                .with_for_update()
                .first()
            )
        except Exception:
            db.session.rollback()
            app.logger.exception(
                "Could not lock order %s for payment "
                "confirmation.",
                order.id,
            )
            return {
                "success": False,
                "paid": False,
                "error": (
                    "Could not confirm this payment "
                    "right now."
                )
            }

        if not locked_order:
            db.session.rollback()

            return {
                "success": False,
                "paid": False,
                "error": (
                    "No order was found for "
                    "this payment."
                )
            }

        order = locked_order

        if order.status == "Cancelled":
            db.session.rollback()

            return {
                "success": False,
                "paid": False,
                "error": (
                    "This order was cancelled "
                    "and cannot be marked paid."
                )
            }

        # ----------------------------------------------------
        # IDEMPOTENT REPLAY
        # ----------------------------------------------------
        #
        # Already confirmed as paid: report success and change
        # nothing. Re-applying the transition would rewrite paid_at,
        # re-write the Payment row and risk a unique-constraint
        # failure on payment.transaction_id.

        if order.payment_status == PAYMENT_PAID:
            db.session.rollback()

            return {
                "success": True,
                "paid": True,
                "already_paid": True,
                "order_id": order.id,
                "status": "Completed"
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
                status="Pending"
            )

            db.session.add(payment_record)

        elif payment_record.business_id != order.business_id:

            db.session.rollback()

            app.logger.error(
                "Refusing to mark order %s paid: its payment record "
                "belongs to business %s.",
                order.id,
                payment_record.business_id,
            )

            return {
                "success": False,
                "paid": False,
                "error": (
                    "Payment record does not belong to "
                    "this tenant."
                )
            }

        # A replayed callback can carry a transaction_id that another
        # payment row already owns. Only write it when it is ours.
        if transaction_id:
            transaction_id = str(transaction_id).strip()

            conflicting_payment = (
                Payment.query
                .filter(
                    Payment.transaction_id == transaction_id,
                )
                .filter(Payment.order_id != order.id)
                .first()
            )

            if conflicting_payment:
                transaction_id = None

        payment_record.mark_paid(
            method=payment_method,
            transaction_id=transaction_id
        )

        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            app.logger.exception(
                "Payment confirmation for order %s violated a "
                "database constraint.",
                order.id,
            )
            return {
                "success": False,
                "paid": False,
                "error": (
                    "This payment could not be recorded."
                )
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

        return {
            "success": True,
            "paid": False,
            "order_id": order.id,
            "status": status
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

    result = process_paydunya_payment(token)

    order = Order.query.filter_by(
        payment_token=token
    ).first()

    if not order:
        return (
            "Order not found.",
            404
        )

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

@app.route(
    "/payment/paydunya/ipn",
    methods=["POST"]
)
@app.route(
    "/payment/paydunya/callback",
    methods=["POST"]
)
def paydunya_ipn():

    data = request.get_json(
        silent=True
    )


    if not isinstance(
        data,
        dict
    ):

        data = request.form.to_dict()


    token = (

        data.get(
            "token"
        )

        or data.get(
            "invoice_token"
        )
    )


    # Some callback structures may nest
    # the payment data.

    if not token:

        nested = data.get(
            "data"
        )


        if isinstance(
            nested,
            dict
        ):

            token = (

                nested.get(
                    "token"
                )

                or nested.get(
                    "invoice_token"
                )
            )


    if not token:

        return {

            "success":
                False,

            "error":
                "Missing payment token."
        }, 400


    result = process_paydunya_payment(
        str(token).strip()
    )


    if not result.get(
        "success"
    ):

        app.logger.warning(

            "PayDunya IPN failed: %s",

            result
        )

        return {

            "success":
                False,

            "error":
                result.get(
                    "error",
                    "Payment processing failed."
                )
        }, 400


    return {
        "success": True,
        "paid": result.get(
            "paid",
            False
        ),
        "status": result.get(
            "status"
        ),
        "order_id": result.get(
            "order_id"
        )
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
    "/logout"
)
def logout():

    session.pop(
        "user_id",
        None
    )

    return redirect(
        "/login"
    )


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
# HEALTH
# ============================================================
#
# Railway calls this without credentials, so it must stay
# outside every login/decorator wrapper and must never leak
# DATABASE_URL, credentials or a stack trace: the response is a
# fixed shape and the failure detail is swallowed, not reported.

@app.route("/health")
def health():

    try:

        # Lightweight connectivity probe. SELECT 1 needs no table,
        # so it verifies the connection rather than the schema.
        db.session.execute(
            text("SELECT 1")
        )

        db.session.rollback()

    except Exception:

        # A failed check leaves a broken session behind; drop it so
        # the request that follows does not inherit the failure.
        try:

            db.session.remove()

        except Exception:

            pass

        return jsonify({
            "status": "unhealthy"
        }), 503

    return jsonify({
        "status": "ok"
    }), 200


# ============================================================
# ERROR HANDLERS
# ============================================================

@app.errorhandler(404)
def page_not_found(error):

    return render_template(
        "404.html"
    ), 404


@app.errorhandler(500)
def server_error(error):

    return render_template(
        "500.html"
    ), 500


# ============================================================
# CONTEXT PROCESSOR
# ============================================================

@app.context_processor
def inject_globals():

    return {
        "app_name": "Botify AI",
        "currency": "FCFA",
        "payment_paid": PAYMENT_PAID,
        "payment_unpaid": PAYMENT_UNPAID,
        "hidden_csrf_field": hidden_csrf_field,
        "get_csrf_token": get_csrf_token,
    }


# ============================================================
# CSRF — GLOBAL, DENY-BY-DEFAULT
# ============================================================
#
# Phase 1.5 first protected the six order-management endpoints. That
# left every other browser POST — the menu editor, onboarding, settings,
# the staff station, the AI playground — forgeable from a cross-site
# form while the owner held a session cookie. The protection is now the
# same for all of them because the defect is the same for all of them.
#
# The check runs on *every* unsafe request and only stops for endpoints
# that are named below. Denying by default is the point: a route added
# later is protected until someone deliberately exempts it, rather than
# exposed until someone remembers to protect it.
#
# `csrf_protect` skips GET/HEAD/OPTIONS (safe methods) and refuses an
# unsafe request that does not carry a valid, signed, session-bound
# token back to this application.
#
# What is exempt, and why
# -----------------------
#
#   External integrations verify authenticity themselves and are not
#   driven by a browser session, so a browser CSRF token is the wrong
#   control:
#
#     paydunya_ipn         (PayDunya IPN + callback; the paid decision
#                           comes from a server-side PayDunya confirm
#                           call, never the callback body)
#     whatsapp_webhook     (Meta webhook; HMAC-verified with the app
#                           secret before the payload is touched)
#
#   Pre-authentication and public forms change no authenticated state,
#   so there is no session-bound privilege for a forged request to
#   borrow (login is a CSRF class of its own, tracked separately):
#
#     login, register, demo_chat, demo_reset, support
#
#   The station device API authenticates with a `station_id` bearer
#   credential, not the session cookie. There is no cookie for a
#   cross-site request to ride, and requiring a session token would
#   break the device that holds only the station id:
#
#     station_order_action, station_heartbeat
#
# Everything else — including station_register/station_shift, which DO
# use the session — is protected.

CSRF_EXEMPT_ENDPOINTS = frozenset({
    # External integrations with their own authenticity verification.
    "paydunya_ipn",
    "whatsapp_webhook",
    # Pre-authentication / public forms (no authenticated state).
    "login",
    "register",
    "demo_chat",
    "demo_reset",
    "support",
    # Station device API (station_id bearer credential, not a cookie).
    "station_order_action",
    "station_heartbeat",
})


@app.before_request
def _csrf_protection():
    endpoint = request.endpoint

    # No endpoint means the URL did not match a route; let the 404
    # handler answer, and never enforce CSRF on the static handler.
    if endpoint is None or endpoint == "static":
        return None

    if endpoint in CSRF_EXEMPT_ENDPOINTS:
        return None

    # CSRF protects an authenticated session. With no signed-in user
    # there is no session-bound privilege for a forged request to
    # borrow, so the route's own authentication decides the answer
    # (a redirect to login, or a 404 that does not leak existence).
    # A cross-site forgery still carries the victim's cookies
    # automatically, so the check below still runs for it.
    if not session.get("user_id"):
        return None

    return csrf_protect()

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
