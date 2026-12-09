from services.ai.information_handler import (
    handle_off_topic_intent,
    handle_restaurant_info_intent,
)


def test_off_topic_response_uses_existing_scope_boundary_text():
    calls = []
    result = handle_off_topic_intent(
        message="Tell me about football",
        customer_response_fn=lambda text, message: calls.append((text, message)) or f"{message}: {text}",
    )

    assert result["type"] == "response"
    assert "only help with the menu, orders, delivery" in result["message"]
    assert calls[0][1] == "Tell me about football"


def test_restaurant_info_failure_returns_tool_message_without_provider_initialization():
    calls = []
    result = handle_restaurant_info_intent(
        business_id=12,
        phone="+22901020304",
        message="Where are you located?",
        language="English",
        history=[],
        get_restaurant_info_fn=lambda business_id, message: {
            "success": False,
            "message": "The restaurant address is not configured.",
        },
        provider_factory=lambda: calls.append("provider") or object(),
        build_tool_response_fn=lambda **kwargs: calls.append("builder"),
        customer_response_fn=lambda text, message: f"{message}: {text}",
    )

    assert result == {
        "type": "response",
        "message": "Where are you located?: The restaurant address is not configured.",
    }
    assert calls == []


def test_restaurant_info_success_composes_response_with_tenant_and_context():
    calls = []
    payload = {"success": True, "info_type": "general", "name": "Test Kitchen"}
    history = [{"role": "user", "content": "Hi"}]
    provider = object()

    def lookup(business_id, message):
        calls.append(("lookup", business_id, message))
        return payload

    def make_provider():
        calls.append(("provider",))
        return provider

    def compose(**kwargs):
        calls.append(("compose", kwargs))
        return {"type": "response", "message": "Welcome to Test Kitchen."}

    result = handle_restaurant_info_intent(
        business_id=12,
        phone="+22901020304",
        message="Tell me about this restaurant",
        language="French",
        history=history,
        get_restaurant_info_fn=lookup,
        provider_factory=make_provider,
        build_tool_response_fn=compose,
        customer_response_fn=lambda text, message: text,
    )

    assert result == {"type": "response", "message": "Welcome to Test Kitchen."}
    assert [call[0] for call in calls] == ["lookup", "provider", "compose"]
    compose_args = calls[2][1]
    assert compose_args["provider"] is provider
    assert compose_args["business_id"] == 12
    assert compose_args["phone"] == "+22901020304"
    assert compose_args["message"] == "Tell me about this restaurant"
    assert compose_args["language"] == "French"
    assert compose_args["history"] is history
    assert compose_args["tool_result"] is payload


def test_restaurant_info_exception_returns_safe_fallback():
    calls = []

    def fail_lookup(business_id, message):
        raise RuntimeError("database connection details should not escape")

    result = handle_restaurant_info_intent(
        business_id=12,
        phone="+22901020304",
        message="What are your opening hours?",
        language="English",
        history=[],
        get_restaurant_info_fn=fail_lookup,
        provider_factory=lambda: calls.append("provider") or object(),
        build_tool_response_fn=lambda **kwargs: calls.append("builder"),
        customer_response_fn=lambda text, message: f"{message}: {text}",
    )

    assert result == {
        "type": "response",
        "message": "What are your opening hours?: I couldn't retrieve that restaurant information right now.",
    }
    assert calls == []
