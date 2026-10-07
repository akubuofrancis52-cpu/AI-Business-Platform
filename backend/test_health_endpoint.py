"""
Regression tests for the /health endpoint.

Railway's healthcheckPath points at this route, so it must be
reachable with no authentication and must answer 200 when the
database answers SELECT 1 and 503 when it does not.

It must also stay quiet: a health endpoint that echoes the
database URL, a credential or a stack trace turns a public,
unauthenticated route into an information leak.
"""

import pytest


@pytest.fixture
def health_client():
    from app import app

    app.config.update(TESTING=True)

    with app.test_client() as client:
        yield client


def test_health_is_reachable_without_authentication(health_client):
    response = health_client.get("/health")

    assert response.status_code == 200


def test_health_returns_small_json_body(health_client):
    response = health_client.get("/health")

    payload = response.get_json()

    assert payload == {"status": "ok"}


def test_health_returns_503_when_database_is_unreachable(
    health_client,
    monkeypatch,
):
    from database.db import db

    def broken(*args, **kwargs):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(
        db.session,
        "execute",
        broken,
    )

    response = health_client.get("/health")

    assert response.status_code == 503
    assert response.get_json() == {"status": "unhealthy"}


def test_health_never_exposes_internals(health_client, monkeypatch):
    from database.db import db

    def broken(*args, **kwargs):
        raise RuntimeError(
            "could not connect to postgresql://user:hunter2@db:5432/app"
        )

    monkeypatch.setattr(
        db.session,
        "execute",
        broken,
    )

    response = health_client.get("/health")

    assert response.status_code == 503

    body = response.get_data(as_text=True)

    assert "hunter2" not in body
    assert "postgresql://" not in body
    assert "DATABASE_URL" not in body
    assert "Traceback" not in body
    assert "connection refused" not in body