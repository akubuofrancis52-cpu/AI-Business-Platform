import json
import logging

import pytest

from services.ai.observability import emit_ai_event, observe_tool


def test_ai_event_allowlist_excludes_customer_content(caplog):
    caplog.set_level(logging.INFO, logger="services.ai.observability")
    emit_ai_event(
        "ai_provider_request_completed",
        provider="Groq",
        model="test-model",
        duration_ms=12.345,
        outcome="success",
        prompt="PRIVATE CUSTOMER ORDER",
        phone="+22900000000",
        completion="PRIVATE RESPONSE",
    )
    event = json.loads(caplog.records[-1].getMessage())
    assert event["provider"] == "Groq"
    assert event["duration_ms"] == 12.35
    serialized = json.dumps(event)
    assert "PRIVATE" not in serialized
    assert "+229" not in serialized
    assert "prompt" not in event


def test_tool_wrapper_records_timing_and_reraises_without_arguments(caplog):
    caplog.set_level(logging.INFO, logger="services.ai.observability")

    @observe_tool("test_tool")
    def successful_tool(business_id, secret_argument):
        return {"success": True, "message": secret_argument}

    result = successful_tool(42, "PRIVATE CUSTOMER TEXT")
    assert result["success"] is True
    event = json.loads(caplog.records[-1].getMessage())
    assert event["event"] == "ai_tool_execution_completed"
    assert event["business_id"] == 42
    assert event["tool_name"] == "test_tool"
    assert event["result_success"] is True
    assert "PRIVATE" not in caplog.records[-1].getMessage()

    @observe_tool("failing_tool")
    def failing_tool(business_id):
        raise ValueError("private details must not be logged in event")

    with pytest.raises(ValueError):
        failing_tool(42)
    failed = json.loads(caplog.records[-1].getMessage())
    assert failed["event"] == "ai_tool_execution_failed"
    assert failed["error_type"] == "ValueError"
    assert "private details" not in caplog.records[-1].getMessage()


def test_provider_failover_emits_success_and_failover_events_without_prompt(caplog, monkeypatch):
    from types import SimpleNamespace
    import services.ai.openai_provider as provider_module

    class FakeCompletions:
        def __init__(self, outcomes):
            self.outcomes = list(outcomes)
        def create(self, **kwargs):
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=outcome))])

    class FakeOpenAI:
        def __init__(self, api_key, base_url):
            self.chat = SimpleNamespace(completions=None)

    monkeypatch.setattr(provider_module, "OpenAI", FakeOpenAI)
    monkeypatch.setenv("GROQ_API_KEY", "unit-test-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "unit-test-key")
    monkeypatch.setenv("GROQ_MODEL", "test-primary")
    monkeypatch.setenv("OPENROUTER_MODEL", "test-fallback")
    caplog.set_level(logging.INFO)

    provider = provider_module.OpenAIProvider()
    provider.client.chat.completions = FakeCompletions([RuntimeError("private provider detail"), RuntimeError("private provider detail")])
    provider.fallback_client.chat.completions = FakeCompletions(["safe response"])
    assert provider.generate("PRIVATE PROMPT TEXT") == "safe response"

    events = [
        json.loads(record.getMessage())
        for record in caplog.records
        if "ai_provider_" in record.getMessage()
    ]
    names = [event["event"] for event in events]
    assert "ai_provider_failover_started" in names
    assert "ai_provider_request_failed" in names
    assert "ai_provider_request_completed" in names
    serialized = json.dumps(events)
    assert "PRIVATE" not in serialized
    assert "private provider detail" not in serialized


def test_escalation_event_records_reason_without_customer_message(caplog):
    from services.ai.human_escalation import detect_human_escalation

    caplog.set_level(logging.INFO, logger="services.ai.observability")
    private_message = "I have a severe allergy to peanuts, call me at +22900000000"
    assert detect_human_escalation(private_message) == "allergy_or_intolerance"
    event = json.loads(caplog.records[-1].getMessage())
    assert event["event"] == "ai_escalation_detected"
    assert event["reason"] == "allergy_or_intolerance"
    assert event["outcome"] == "routed_to_human"
    assert private_message not in caplog.records[-1].getMessage()
    assert "+22900000000" not in caplog.records[-1].getMessage()
