import json
import logging
from types import SimpleNamespace
from uuid import uuid4

import app as app_module
from app import app
from database.db import db
from models.business import Business
from models.user import User


def test_http_request_event_is_correlated_and_excludes_query_values(caplog):
    caplog.set_level(logging.INFO)
    request_id = "obs-trace-20261128"
    secret_query_value = "private-customer@example.test"

    response = app.test_client().get(
        f"/login?email={secret_query_value}",
        headers={"X-Request-ID": request_id},
    )

    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == request_id
    events = [
        record.getMessage()
        for record in caplog.records
        if '"event":"http_request_completed"' in record.getMessage()
    ]
    assert events
    event = json.loads(events[-1])
    assert event["request_id"] == request_id
    assert event["method"] == "GET"
    assert event["endpoint"] == "login"
    assert event["path"] == "/login"
    assert event["status_code"] == 200
    assert isinstance(event["duration_ms"], (int, float))
    assert secret_query_value not in events[-1]
    assert "email" not in event


def test_agent_execution_trace_records_outcome_without_customer_content(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    suffix = uuid4().hex
    with app.app_context():
        owner = User(
            username=f"trace-owner-{suffix}",
            email=f"trace-owner-{suffix}@example.test",
            password="test-only-hash",
        )
        db.session.add(owner)
        db.session.flush()
        business = Business(
            name="Trace Restaurant",
            business_type="restaurant",
            owner_id=owner.id,
        )
        db.session.add(business)
        db.session.commit()
        business_id = business.id

    customer_phone = f"+229{suffix[:8]}"
    customer_message = "Bonjour, je voudrais parler du menu"
    monkeypatch.setattr(
        app_module,
        "run_agent",
        lambda *args, **kwargs: {"type": "response", "message": "Bonjour !"},
    )

    with app.app_context():
        result, response, customer = app_module.run_customer_agent(
            SimpleNamespace(id=business_id),
            customer_phone,
            customer_message,
            customer_name="Trace Customer",
        )

    assert result["type"] == "response"
    assert response == "Bonjour !"
    events = [
        json.loads(record.getMessage())
        for record in caplog.records
        if '"event":"agent_execution_' in record.getMessage()
    ]
    assert [event["event"] for event in events] == [
        "agent_execution_started",
        "agent_execution_completed",
    ]
    assert events[-1]["outcome"] == "success"
    assert isinstance(events[-1]["duration_ms"], (int, float))
    for event in events:
        serialized = json.dumps(event)
        assert customer_phone not in serialized
        assert customer_message not in serialized
        assert "Trace Customer" not in serialized
