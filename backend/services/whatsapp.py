"""Legacy WhatsApp Cloud API sender.

The active multi-tenant sender lives in app.py. This compatibility helper
must never contain credentials or a restaurant-specific phone number ID.
"""

import os

import requests


def send_whatsapp_message(phone_number, message_text):
    """Send a text message using explicitly configured environment values."""
    token = os.environ.get("WHATSAPP_TOKEN", "").strip()
    phone_number_id = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "").strip()

    if not token or not phone_number_id:
        return False

    url = (
        f"https://graph.facebook.com/v23.0/"
        f"{phone_number_id}/messages"
    )
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "to": phone_number,
        "type": "text",
        "text": {"body": message_text},
    }

    try:
        response = requests.post(
            url,
            json=payload,
            headers=headers,
            timeout=10,
        )
        return response.ok
    except requests.RequestException:
        return False
