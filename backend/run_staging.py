from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parent
STAGING_ENV = ROOT / ".env.staging"
EXPECTED_HOST = "ep-ancient-cake-bghnonja-pooler.c-9.eu-central-1.aws.neon.tech"
EXPECTED_DATABASE = "neondb"
EXPECTED_USER = "neondb_owner"

if not STAGING_ENV.is_file():
    raise SystemExit("backend/.env.staging is missing.")

os.chdir(ROOT)

# Load staging first. Values here take precedence over the normal .env.
load_dotenv(dotenv_path=STAGING_ENV, override=True)

# Fail closed if this launcher is not pointed at the dedicated staging DB.
database_url = os.environ.get("DATABASE_URL", "")
try:
    parsed_url = make_url(database_url)
except Exception:
    raise SystemExit("Staging DATABASE_URL is missing or invalid.")

if (
    parsed_url.host != EXPECTED_HOST
    or parsed_url.database != EXPECTED_DATABASE
    or parsed_url.username != EXPECTED_USER
    or "-pooler" not in (parsed_url.host or "")
):
    raise SystemExit("Refusing to start: DATABASE_URL is not the approved staging endpoint.")

if os.environ.get("APP_ENV") != "staging":
    raise SystemExit("Refusing to start: APP_ENV must be staging.")

# Block real outbound integrations before importing app/provider modules.
BLOCKED_EXTERNAL_KEYS = (
    "PAYDUNYA_MASTER_KEY",
    "PAYDUNYA_PRIVATE_KEY",
    "PAYDUNYA_TOKEN",
    "PAYDUNYA_PUBLIC_KEY",
    "PAYDUNA_PUBLIC_KEY",
    "PAYDUNYA_RETURN_URL",
    "PAYDUNYA_CALLBACK_URL",
    "PAYDUNYA_CANCEL_URL",
    "WHATSAPP_VERIFY_TOKEN",
    "WHATSAPP_APP_SECRET",
    "WHATSAPP_TOKEN",
    "WHATSAPP_PHONE_NUMBER_ID",
    "N8N_WEBHOOK_URL",
    "SMTP_HOST",
    "SMTP_USERNAME",
    "SMTP_PASSWORD",
    "SUPPORT_EMAIL",
    "TWILIO_ACCOUNT_SID",
    "TWILIO_AUTH_TOKEN",
    "TWILIO_MESSAGING_SERVICE_SID",
    "TWILIO_FROM_NUMBER",
)
for key in BLOCKED_EXTERNAL_KEYS:
    os.environ[key] = ""

os.environ["PAYDUNYA_MODE"] = "sandbox"
# Keep a small warm connection pool available for local dashboard benchmarks.
# Production can tune these independently to its worker count and DB limits.
os.environ.setdefault("DB_POOL_SIZE", "5")
os.environ.setdefault("DB_MAX_OVERFLOW", "2")
os.environ.setdefault("DB_POOL_TIMEOUT", "5")
os.environ.setdefault("DB_POOL_RECYCLE", "1800")
os.environ.setdefault("DB_CONNECT_TIMEOUT", "8")
os.environ["FLASK_DEBUG"] = "false"
# This launcher binds to loopback HTTP for local staging verification.
# Real HTTPS staging deployments must set SESSION_COOKIE_SECURE=true.
os.environ["SESSION_COOKIE_SECURE"] = "false"
os.environ["ALLOW_INSECURE_STAGING_COOKIE"] = "true"

# Reuse only the AI/provider credentials and other non-blocked configuration
# from .env. Existing staging values and blank safety overrides are preserved.
load_dotenv(dotenv_path=ROOT / ".env", override=False)

# Reassert blocked integrations in case another dotenv loader ran.
for key in BLOCKED_EXTERNAL_KEYS:
    os.environ[key] = ""
os.environ["PAYDUNYA_MODE"] = "sandbox"

# Import only after the staging DB and outbound-integration guards are active.
from app import app, db

# Keep staging login cookies separate from the normal local app.
app.config["SESSION_COOKIE_NAME"] = "botify_staging_session"
# This launcher binds to loopback HTTP only; public staging keeps HTTPS URLs.
app.config["PREFERRED_URL_SCHEME"] = "http"

with app.app_context():
    actual_url = db.engine.url
    if (
        actual_url.host != EXPECTED_HOST
        or actual_url.database != EXPECTED_DATABASE
        or actual_url.username != EXPECTED_USER
    ):
        raise SystemExit("Refusing to continue: Flask SQLAlchemy is not using the approved staging DB.")

    identity = db.session.execute(text("""
        SELECT current_database(), current_user, current_setting('server_version')
    """)).one()

    if identity[0] != EXPECTED_DATABASE or identity[1] != EXPECTED_USER:
        raise SystemExit("Connected PostgreSQL identity did not match staging.")

    print("Environment: staging")
    print("Database:", identity[0])
    print("Role:", identity[1])
    print("PostgreSQL:", identity[2])
    print("PayDunya credentials available:", bool(
        os.environ.get("PAYDUNYA_MASTER_KEY")
        and os.environ.get("PAYDUNYA_PRIVATE_KEY")
        and os.environ.get("PAYDUNYA_TOKEN")
    ))
    print("WhatsApp token available:", bool(os.environ.get("WHATSAPP_TOKEN")))
    print("n8n webhook configured:", bool(os.environ.get("N8N_WEBHOOK_URL")))

    if "--migrate-menu-customizations" in sys.argv:
        from migrations.add_menu_customizations import upgrade

        added = upgrade(db.engine)
        print("Menu customization migration complete.")
        for table_name, columns in added.items():
            print(f"{table_name} columns added:", ", ".join(columns) if columns else "none")
        raise SystemExit(0)

    if "--migrate-customer-identity" in sys.argv:
        from migrations.add_customer_business_phone_unique import upgrade

        index_name = upgrade(db.engine)
        print("Customer tenant identity migration complete.")
        print("Unique index:", index_name)
        raise SystemExit(0)

    if "--migrate-payment-checkout-url" in sys.argv:
        from migrations.add_payment_checkout_url import migrate

        migrate(db.engine)
        print("Payment checkout URL migration complete.")
        raise SystemExit(0)

    if "--migrate-pending-order-id" in sys.argv:
        from migrations.add_pending_order_id import migrate

        migrate(db.engine)
        print("Pending-order idempotency migration complete.")
        raise SystemExit(0)

    if "--migrate-order-pricing" in sys.argv:
        from migrations.add_order_pricing_snapshot import upgrade

        added = upgrade(db.engine)
        print("Order pricing snapshot migration complete.")
        for table_name, columns in added.items():
            print(f"{table_name} columns added:", ", ".join(columns) if columns else "none")
        raise SystemExit(0)

    if "--migrate-whatsapp-message-outbox" in sys.argv:
        from migrations.add_whatsapp_message_outbox import upgrade

        added_columns = upgrade(db.engine)
        print("WhatsApp message outbox migration complete.")
        print("Columns added:", ", ".join(added_columns) if added_columns else "none")
        raise SystemExit(0)

    if "--migrate-whatsapp-message-leases" in sys.argv:
        from migrations.add_whatsapp_message_leases import upgrade

        added_columns = upgrade(db.engine)
        print("WhatsApp message lease migration complete.")
        print("Columns added:", ", ".join(added_columns) if added_columns else "none")
        raise SystemExit(0)

    if "--migrate-whatsapp-delivery-status" in sys.argv:
        from migrations.add_whatsapp_delivery_status import upgrade

        added_columns = upgrade(db.engine)
        print("WhatsApp delivery-status migration complete.")
        print("Columns added:", ", ".join(added_columns) if added_columns else "none")
        raise SystemExit(0)

    if "--migrate-whatsapp-turn-effects" in sys.argv:
        from migrations.add_whatsapp_turn_effects import upgrade

        changes = upgrade(db.engine)
        print("WhatsApp turn-effect migration complete.")
        print("Schema changes:", ", ".join(changes) if changes else "none")
        raise SystemExit(0)

    if "--migrate-order-staff-acknowledgement" in sys.argv:
        from migrations.add_order_staff_acknowledgement import upgrade

        added_columns = upgrade(db.engine)
        print("Order staff acknowledgement migration complete.")
        print("Columns added:", ", ".join(added_columns) if added_columns else "none")
        raise SystemExit(0)

    if "--migrate-human-supervision" in sys.argv:
        from migrations.add_human_supervision import upgrade

        changes = upgrade(db.engine)
        print("Human supervision migration complete.")
        print("Schema changes:", ", ".join(changes) if changes else "none")
        raise SystemExit(0)

    if "--migrate-business-demo-flag" in sys.argv:
        from migrations.add_business_demo_flag import upgrade

        changes = upgrade(db.engine)
        print("Business demo-flag migration complete.")
        print("Schema changes:", ", ".join(changes) if changes else "none")
        raise SystemExit(0)

    if "--migrate-auth-otp" in sys.argv:
        from migrations.add_auth_otp import upgrade

        changes = upgrade(db.engine)
        print("Account recovery and phone verification migration complete.")
        print("Schema changes:", ", ".join(changes) if changes else "none")
        raise SystemExit(0)

    if "--migrate-login-throttle" in sys.argv:
        from migrations.add_login_throttle import upgrade

        changes = upgrade(db.engine)
        print("Login throttle migration complete.")
        print("Schema changes:", ", ".join(changes) if changes else "none")
        raise SystemExit(0)

    if "--migrate-rate-limit-bucket" in sys.argv:
        from migrations.add_rate_limit_bucket import upgrade

        changes = upgrade(db.engine)
        print("Rate-limit bucket migration complete.")
        print("Schema changes:", ", ".join(changes) if changes else "none")
        raise SystemExit(0)

    if "--migrate-fulfillment-policy" in sys.argv:
        from migrations.add_fulfillment_policy import upgrade

        changes = upgrade(db.engine)
        print("Fulfilment policy migration complete.")
        print("Schema changes:", ", ".join(changes) if changes else "none")
        raise SystemExit(0)

    if "--migrate-inventory-reservation-unique" in sys.argv:
        from migrations.add_inventory_reservation_unique import upgrade

        index_name = upgrade(db.engine)
        print("Inventory reservation uniqueness migration complete.")
        print("Unique index:", index_name)
        raise SystemExit(0)

    if "--init-schema" in sys.argv:
        # The repo has no Alembic/Flask-Migrate files; use the app's existing
        # SQLAlchemy metadata to create missing tables on this empty staging DB.
        db.create_all()
        tables = sorted(inspect(db.engine).get_table_names())
        print("Staging schema initialized.")
        print("Tables created:", len(tables))
        for table in tables:
            print(" -", table)
        raise SystemExit(0)

port = int(os.environ.get("PORT", "5001"))
print(f"Starting local staging server at http://127.0.0.1:{port}")
app.run(host="127.0.0.1", port=port, debug=False, use_reloader=False)
