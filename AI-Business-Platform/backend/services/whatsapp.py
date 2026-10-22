"""
Thin Meta Cloud API helper.

This module used to carry a hard-coded WhatsApp Cloud API access token
and a hard-coded phone_number_id. A live bearer token committed to
source is readable by anyone with the repository and cannot be
rotated by editing code, so the credentials now come from the
environment like every other WhatsApp call in this service.

Note for operators: the token that was previously committed here must
be treated as compromised and revoked in the Meta app dashboard. It
has to be removed server-side; no code change can invalidate it.

Prefer app.send_whatsapp_message(), which resolves the sending
phone_number_id per tenant and carries the configured timeouts.
"""

import os

import requests


WHATSAPP_GRAPH_VERSION = "v17.0"


def send_whatsapp_message(phone_number, message_text):
    """
    Send a WhatsApp text message using Meta's Cloud API.

    Returns True only when Meta accepted the message.
    """
    token = (
        os.getenv("WHATSAPP_TOKEN")
        or ""
    ).strip()

    phone_number_id = (
        os.getenv("WHATSAPP_PHONE_NUMBER_ID")
        or ""
    ).strip()

    if not token or not phone_number_id:
        raise RuntimeError(
            "WhatsApp credentials (token or phone number ID) are "
            "missing from the environment."
        )

    url = (
        f"https://graph.facebook.com/"
        f"{WHATSAPP_GRAPH_VERSION}/"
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
        "text": {
            "body": message_text,
        },
    }

    try:
        response = requests.post(
            url,
            json=payload,
            headers=headers,
            timeout=float(
                os.getenv(
                    "WHATSAPP_SEND_TIMEOUT",
                    "10",
                )
            ),
        )

        if response.status_code == 200:
            return True

        raise RuntimeError(
            f"Failed to send WhatsApp message "
            f"{response.status_code}: {response.text[:1000]}"
        )

    except requests.RequestException as error:
        raise RuntimeError(
            f"Error sending WhatsApp message: {error}"
        ) from error
