import re

import pytest
from flask import g

from app import app


@pytest.fixture
def csrf_enabled():
    previous = app.config.get("WTF_CSRF_ENABLED", True)
    app.config["WTF_CSRF_ENABLED"] = True

    # The database fixture keeps an application context open for the full
    # test session. Flask-WTF caches generated CSRF tokens on `g`, so clear
    # that request cache between client sessions to prevent cross-client reuse.
    for attribute in ("csrf_token", "csrf_valid"):
        try:
            delattr(g, attribute)
        except AttributeError:
            pass

    try:
        yield
    finally:
        app.config["WTF_CSRF_ENABLED"] = previous
        for attribute in ("csrf_token", "csrf_valid"):
            try:
                delattr(g, attribute)
            except AttributeError:
                pass


def test_browser_post_requires_csrf_token(csrf_enabled):
    response = app.test_client().post(
        "/login",
        data={"email": "nobody@example.test", "password": "not-a-real-password"},
    )
    assert response.status_code == 400


def test_login_form_contains_usable_csrf_token(csrf_enabled):
    client = app.test_client()
    page = client.get("/login")
    assert page.status_code == 200
    match = re.search(rb'name="csrf_token" value="([^"]+)"', page.data)
    assert match, "login form must render a CSRF token"
    response = client.post(
        "/login",
        data={
            "csrf_token": match.group(1).decode(),
            "email": "nobody@example.test",
            "password": "not-a-real-password",
        },
    )
    assert response.status_code == 200, response.data[:500]
    assert b"Invalid email or password" in response.data


def test_invalid_csrf_token_is_rejected(csrf_enabled):
    response = app.test_client().post(
        "/login",
        data={
            "csrf_token": "invalid-token",
            "email": "nobody@example.test",
            "password": "not-a-real-password",
        },
    )
    assert response.status_code == 400


def test_whatsapp_webhook_uses_provider_signature_not_browser_csrf(csrf_enabled):
    response = app.test_client().post(
        "/webhook/whatsapp",
        json={"object": "whatsapp_business_account", "entry": []},
    )
    assert response.status_code == 401


def test_paydunya_ipn_is_exempt_from_browser_csrf(csrf_enabled):
    response = app.test_client().post("/payment/paydunya/ipn", json={})
    # The route's own payload validation returns this exact error. A CSRF
    # rejection would instead return the generic CSRF error handler message.
    assert response.status_code == 401
    assert b"Invalid callback signature" in response.data
    assert b"CSRF token missing or invalid" not in response.data


def test_live_order_acknowledgement_api_requires_csrf(csrf_enabled):
    response = app.test_client().post(
        "/api/business/1/orders/1/acknowledge",
    )
    assert response.status_code == 400
    assert b"CSRF token missing or invalid" in response.data


def test_human_takeover_toggle_requires_csrf(csrf_enabled):
    response = app.test_client().post(
        "/business/1/customer/1/human-takeover",
        data={"enabled": "true"},
    )
    assert response.status_code == 400
    assert b"form session expired" in response.data


def test_logout_requires_csrf_token(csrf_enabled):
    response = app.test_client().post("/logout")
    assert response.status_code == 400
    assert b"form session expired" in response.data
