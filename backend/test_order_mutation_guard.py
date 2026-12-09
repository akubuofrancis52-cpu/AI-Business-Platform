from types import SimpleNamespace

from app import app
from services.ai import agent
from services.ai.execution_context import ORDER_MUTATIONS_ALLOWED


def _disable_unrelated_agent_routes(monkeypatch):
    monkeypatch.setattr(agent, "handle_pending_order_fulfillment", lambda **kwargs: None)
    monkeypatch.setattr(agent, "update_pending_order_quantity", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent, "learn_explicit_customer_preference", lambda **kwargs: None)
    monkeypatch.setattr(agent, "is_confirmation", lambda *args, **kwargs: False)
    monkeypatch.setattr(agent, "is_rejection", lambda *args, **kwargs: False)
    monkeypatch.setattr(agent, "get_greeting_response", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent, "get_greeting_variant_response", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent, "emit_ai_event", lambda *args, **kwargs: None)


def _forbidden_side_effect(*args, **kwargs):
    raise AssertionError("read-only order request must not initialize providers or create previews")


def test_read_only_explicit_order_is_blocked_before_ai_or_preview_work(monkeypatch):
    with app.app_context():
        _disable_unrelated_agent_routes(monkeypatch)
        monkeypatch.setattr(agent, "classify_message_fast", lambda message: "order")
        monkeypatch.setattr(agent, "create_ai_provider", _forbidden_side_effect)
        monkeypatch.setattr(agent, "create_order_preview", _forbidden_side_effect)
        permission_token = ORDER_MUTATIONS_ALLOWED.set(False)
        try:
            result = agent.run_agent(
                business_id=901,
                phone="+22901020304",
                message="Please order one chicken burger",
                language="English",
                history=[],
                customer=SimpleNamespace(id=12, business_id=901),
            )
        finally:
            ORDER_MUTATIONS_ALLOWED.reset(permission_token)

    assert result["type"] == "response"
    assert "Order actions are disabled" in result["message"]
    assert "menu questions and recommendations" in result["message"]


def test_read_only_same_as_last_time_is_blocked_before_order_preview(monkeypatch):
    with app.app_context():
        _disable_unrelated_agent_routes(monkeypatch)
        monkeypatch.setattr(agent, "create_order_preview", _forbidden_side_effect)
        monkeypatch.setattr(agent, "create_ai_provider", _forbidden_side_effect)
        permission_token = ORDER_MUTATIONS_ALLOWED.set(False)
        try:
            result = agent.run_agent(
                business_id=902,
                phone="+22901020305",
                message="Same as last time",
                language="English",
                history=[],
                customer=SimpleNamespace(id=13, business_id=902),
            )
        finally:
            ORDER_MUTATIONS_ALLOWED.reset(permission_token)

    assert result["type"] == "response"
    assert "Order actions are disabled" in result["message"]


def test_blocked_order_response_supports_french_language_aliases():
    result = agent._blocked_order_action_response(
        "Je voudrais commander un burger",
        "fr-FR",
    )

    assert result["type"] == "response"
    assert "Les actions de commande sont désactivées" in result["message"]
    assert "menu et les recommandations" in result["message"]
