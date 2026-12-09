from types import SimpleNamespace

from services.ai.contextual_order_workflow import (
    try_resolve_contextual_order_reference,
)
from services.ai.language import normalize_text


def _dependencies(*, provider_text, language="English", preview_result=None):
    calls = []
    history = [
        {"message": "What do you recommend?", "response": "The Chicken Burger is popular."}
    ]
    menu_items = [
        SimpleNamespace(name="Chicken Burger"),
        SimpleNamespace(name="Fresh Lemonade"),
    ]
    preview = {
        "items": [{"name": "Chicken Burger", "quantity": 2}],
        "total": 7000,
    }
    result = preview_result or {"success": True, "preview": preview}
    provider = SimpleNamespace(
        generate=lambda prompt, **kwargs: calls.append(("generate", prompt, kwargs)) or provider_text
    )

    def compose_preview(**kwargs):
        calls.append(("compose", kwargs))
        return ["Your order:", "• Chicken Burger × 2", kwargs["closing_prompt"]]

    dependencies = {
        "normalized_message": "ill take that one",
        "message": "I'll take that one",
        "history": history,
        "language": language,
        "business_id": 44,
        "phone": "+22901020304",
        "customer_id": 901,
        "menu_items_loader_fn": lambda business_id: calls.append(("menu", business_id)) or menu_items,
        "format_history_fn": lambda supplied_history: calls.append(("history", supplied_history)) or "Assistant: The Chicken Burger is popular.",
        "provider_factory": lambda: calls.append(("provider",)) or provider,
        "clean_text_fn": lambda value: "" if value is None else str(value).strip(),
        "create_order_preview_fn": lambda business_id, phone, text: calls.append(("create_preview", business_id, phone, text)) or result,
        "recommendation_opted_out_fn": lambda message: False,
        "build_complementary_suggestion_fn": lambda business_id, items, customer_id=None: calls.append(("suggestion", business_id, items, customer_id)) or "You could also add a drink.",
        "currency_symbol_for_business_fn": lambda business_id: calls.append(("currency", business_id)) or "FCFA",
        "compose_order_preview_lines_fn": compose_preview,
        "append_item_customization_lines_fn": lambda *args: None,
        "append_tax_breakdown_fn": lambda *args: None,
        "translate_order_preview_fn": lambda lines, language, provider=None: list(lines),
        "customer_response_fn": lambda text, original_message: f"{original_message}: {text}",
    }
    return dependencies, calls, history, preview


def test_non_contextual_message_returns_none_without_loading_menu_or_provider():
    dependencies, calls, _, _ = _dependencies(provider_text='{"item":"Chicken Burger","quantity":1}')
    dependencies["normalized_message"] = "i want two chicken burgers"

    result = try_resolve_contextual_order_reference(**dependencies)

    assert result is None
    assert calls == []


def test_contextual_reference_resolves_exact_menu_item_and_composes_preview():
    dependencies, calls, history, preview = _dependencies(
        provider_text='Resolved item: ```json\n{"item":"chicken burger","quantity":2}\n```'
    )

    result = try_resolve_contextual_order_reference(**dependencies)

    assert result == {
        "type": "response",
        "message": "I'll take that one: Your order:\n• Chicken Burger × 2\nWould you like delivery or pickup?",
    }
    assert calls[0] == ("menu", 44)
    assert calls[1] == ("history", history)
    generation = next(call for call in calls if call[0] == "generate")
    assert "The Chicken Burger is popular." in generation[1]
    assert "- Chicken Burger" in generation[1]
    assert "- Fresh Lemonade" in generation[1]
    assert generation[2] == {"temperature": 0, "max_tokens": 120}
    assert ("create_preview", 44, "+22901020304", "order 2 Chicken Burger") in calls
    assert ("suggestion", 44, preview["items"], 901) in calls
    compose = next(call[1] for call in calls if call[0] == "compose")
    assert compose["currency_symbol"] == "FCFA"
    assert compose["closing_prompt"] == "Would you like delivery or pickup?"
    assert compose["suggestion"] == "You could also add a drink."


def test_contextual_reference_rejects_provider_item_not_in_tenant_menu():
    dependencies, calls, _, _ = _dependencies(
        provider_text='{"item":"Imaginary Pizza","quantity":1}'
    )

    result = try_resolve_contextual_order_reference(**dependencies)

    assert result is None
    assert not any(call[0] == "create_preview" for call in calls)
    assert not any(call[0] == "compose" for call in calls)


def test_ambiguous_provider_result_returns_none_for_existing_explicit_order_fallback():
    dependencies, calls, _, _ = _dependencies(
        provider_text='{"item":null,"quantity":0}'
    )

    result = try_resolve_contextual_order_reference(**dependencies)

    assert result is None
    assert any(call[0] == "generate" for call in calls)
    assert not any(call[0] == "create_preview" for call in calls)


def test_failed_preview_returns_none_without_recommending_or_formatting():
    dependencies, calls, _, _ = _dependencies(
        provider_text='{"item":"Chicken Burger","quantity":1}',
        preview_result={"success": False, "message": "Preview unavailable"},
    )

    result = try_resolve_contextual_order_reference(**dependencies)

    assert result is None
    assert any(call[0] == "create_preview" for call in calls)
    assert not any(call[0] in {"suggestion", "compose"} for call in calls)


def test_french_contextual_reference_uses_french_fulfillment_prompt_and_language():
    dependencies, calls, _, _ = _dependencies(
        provider_text='{"item":"Chicken Burger","quantity":1}',
        language="fr-FR",
    )
    dependencies["message"] = "Je vais prendre ça"
    dependencies["normalized_message"] = normalize_text(dependencies["message"])

    result = try_resolve_contextual_order_reference(**dependencies)

    assert result is not None
    generation = next(call for call in calls if call[0] == "generate")
    assert "je vais prendre ça" in generation[1]
    assert "English or French" in generation[1]
    compose = next(call[1] for call in calls if call[0] == "compose")
    assert compose["language"] == "French"
    assert compose["closing_prompt"] == "Souhaitez-vous une livraison ou un retrait ?"


def test_french_contextual_reference_variants_are_recognized():
    for phrase in (
        "Celui-là",
        "Celle-ci",
        "Je prends le même",
        "Donnez-moi ça",
    ):
        dependencies, calls, _, _ = _dependencies(
            provider_text='{"item":"Chicken Burger","quantity":1}',
            language="French",
        )
        dependencies["message"] = phrase
        dependencies["normalized_message"] = normalize_text(phrase)

        result = try_resolve_contextual_order_reference(**dependencies)

        assert result is not None, phrase
        assert any(call[0] == "generate" for call in calls), phrase


def test_provider_or_menu_failure_is_logged_as_fallback_not_unhandled_exception():
    dependencies, calls, _, _ = _dependencies(provider_text='{"item":"Chicken Burger","quantity":1}')
    dependencies["provider_factory"] = lambda: (_ for _ in ()).throw(RuntimeError("provider down"))

    result = try_resolve_contextual_order_reference(**dependencies)

    assert result is None
    assert not any(call[0] == "create_preview" for call in calls)
