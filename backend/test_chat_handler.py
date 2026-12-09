from services.ai.chat_handler import handle_chat_intent


def _base_dependencies(**overrides):
    calls = []
    history = [{"role": "user", "content": "I wanted something warm"}]
    pending = {"items": [{"name": "Chicken Soup", "quantity": 1}], "total": 2500}
    provider = object()

    dependencies = {
        "normalized_message": "hello",
        "business_id": 27,
        "phone": "+22901020304",
        "message": "Hello",
        "language": "English",
        "history": history,
        "pending": pending,
        "customer_id": 81,
        "get_pending_order_fn": lambda business_id, phone: calls.append(("pending", business_id, phone)) or None,
        "provider_factory": lambda: calls.append(("provider",)) or provider,
        "generate_natural_response_fn": lambda **kwargs: calls.append(("generate", kwargs)) or {"type": "response", "message": "Here is a suggestion."},
        "customer_response_fn": lambda text, message: f"{message}: {text}",
    }
    dependencies.update(overrides)
    return dependencies, calls, history, pending, provider


def test_direct_multilingual_chat_acknowledgement_skips_pending_and_provider():
    dependencies, calls, _, _, _ = _base_dependencies(
        normalized_message="merci",
        message="Merci",
    )

    result = handle_chat_intent(**dependencies)

    assert result == {
        "type": "response",
        "message": "Merci: Avec plaisir ! N'hésitez pas si vous avez besoin de quoi que ce soit.",
    }
    assert calls == []


def test_contextual_chat_reuses_existing_pending_preview_and_history():
    dependencies, calls, history, pending, provider = _base_dependencies(
        normalized_message="can you suggest something similar?",
        message="Can you suggest something similar?",
    )

    result = handle_chat_intent(**dependencies)

    assert result == {"type": "response", "message": "Here is a suggestion."}
    assert [call[0] for call in calls] == ["provider", "generate"]
    generation = calls[1][1]
    assert generation["pending"] is pending
    assert generation["history"] is history
    assert generation["provider"] is provider
    assert generation["business_id"] == 27
    assert generation["phone"] == "+22901020304"
    assert generation["customer_id"] == 81
    assert generation["language"] == "English"


def test_contextual_chat_fetches_pending_preview_only_when_not_already_loaded():
    dependencies, calls, history, _, provider = _base_dependencies(
        normalized_message="tell me more about it",
        pending=None,
    )
    fetched_pending = {"items": [{"name": "Grilled Fish", "quantity": 2}], "total": 5000}

    def get_pending_order(business_id, phone):
        calls.append(("pending", business_id, phone))
        return fetched_pending

    dependencies["get_pending_order_fn"] = get_pending_order

    result = handle_chat_intent(**dependencies)

    assert result["type"] == "response"
    assert [call[0] for call in calls] == ["pending", "provider", "generate"]
    generation = calls[2][1]
    assert generation["pending"] is fetched_pending
    assert generation["history"] is history
    assert generation["provider"] is provider


def test_contextual_chat_without_customer_passes_no_customer_id():
    dependencies, calls, _, _, _ = _base_dependencies(
        normalized_message="what do you recommend?",
        customer_id=None,
    )

    handle_chat_intent(**dependencies)

    generation = calls[-1][1]
    assert generation["customer_id"] is None
