import re

from app import app


def test_response_contains_generated_request_id():
    response = app.test_client().get("/login")
    assert response.status_code == 200
    request_id = response.headers.get("X-Request-ID", "")
    assert re.fullmatch(r"[A-Za-z0-9._-]{8,64}", request_id)


def test_valid_upstream_request_id_is_preserved():
    response = app.test_client().get(
        "/login",
        headers={"X-Request-ID": "edge-trace-2026-001"},
    )
    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == "edge-trace-2026-001"


def test_invalid_request_id_is_replaced():
    response = app.test_client().get(
        "/login",
        headers={"X-Request-ID": "invalid request id"},
    )
    assert response.status_code == 200
    value = response.headers["X-Request-ID"]
    assert "\r" not in value and "\n" not in value
    assert value != "invalid request id"
