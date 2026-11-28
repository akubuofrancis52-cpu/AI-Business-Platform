"""One-shot retry worker for persisted WhatsApp replies.

Schedule this script with cron or a process scheduler in production.
It never invokes the AI agent; it only resends saved response_text values.
"""

import os
import sys

from dotenv import load_dotenv

load_dotenv()

if os.environ.get("APP_ENV") != "production":
    raise SystemExit(
        "Refusing to run WhatsApp delivery retries unless APP_ENV=production."
    )

if os.environ.get("BOTIFY_ENABLE_WHATSAPP_DELIVERY_RETRY_WORKER") != "1":
    raise SystemExit(
        "Set BOTIFY_ENABLE_WHATSAPP_DELIVERY_RETRY_WORKER=1 to enable this worker."
    )

if not os.environ.get("WHATSAPP_TOKEN"):
    raise SystemExit("WHATSAPP_TOKEN is not configured.")

from app import retry_pending_whatsapp_deliveries

result = retry_pending_whatsapp_deliveries()
print(
    "WhatsApp delivery retry result: "
    f"checked={result['checked']} "
    f"delivered={result['delivered']} "
    f"skipped={result['skipped']} "
    f"failed={result['failed']}"
)
