from types import SimpleNamespace

from services.ai.feedback_handler import handle_customer_feedback


class FakeSession:
    def __init__(self):
        self.commits = 0
        self.rollbacks = 0

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def _run_handler(**overrides):
    customer = overrides.pop("customer", SimpleNamespace(id=42))
    session = overrides.pop("db_session", FakeSession())
    provider = object()
    captured = {}

    dependencies = {
        "customer": customer,
        "business_id": 7,
        "phone": "+22901020304",
        "message": "The meal was excellent",
        "language": "English",
        "history": [],
        "image_context": None,
        "provider_factory": lambda: provider,
        "classify_customer_feedback_fn": lambda message: "positive",
        "classify_customer_feedback_ai_fn": lambda provider_arg, message: "positive",
        "get_recent_relevant_order_fn": lambda customer_id, business_id: None,
        "save_customer_interaction_fn": lambda **kwargs: None,
        "generate_feedback_response_fn": lambda **kwargs: "Thank you for sharing that.",
        "db_session": session,
        "customer_response_fn": lambda text, message: text,
    }
    dependencies.update(overrides)
    captured["provider"] = provider
    return handle_customer_feedback(**dependencies), session, captured


def test_feedback_without_customer_returns_safe_fallback_without_side_effects():
    result, session, _ = _run_handler(
        customer=None,
        customer_response_fn=lambda text, message: f"{message}: {text}",
        classify_customer_feedback_fn=lambda message: (_ for _ in ()).throw(AssertionError("classifier should not run")),
        get_recent_relevant_order_fn=lambda *args: (_ for _ in ()).throw(AssertionError("order lookup should not run")),
        save_customer_interaction_fn=lambda **kwargs: (_ for _ in ()).throw(AssertionError("persistence should not run")),
    )

    assert result["type"] == "response"
    assert result["message"].startswith("The meal was excellent: Thank you for your feedback.")
    assert session.commits == 0
    assert session.rollbacks == 0


def test_feedback_handler_persists_tenant_scoped_context_and_generates_response():
    customer = SimpleNamespace(id=42, business_id=7)
    recent_order = SimpleNamespace(id=91, business_id=7, customer_id=42)
    session = FakeSession()
    saved = {}
    looked_up = {}
    generated = {}

    def get_recent_order(customer_id, business_id):
        looked_up.update(customer_id=customer_id, business_id=business_id)
        return recent_order

    def save_interaction(**kwargs):
        saved.update(kwargs)

    def generate_response(**kwargs):
        generated.update(kwargs)
        return "Thank you for sharing that."

    result, _, captured = _run_handler(
        customer=customer,
        db_session=session,
        get_recent_relevant_order_fn=get_recent_order,
        save_customer_interaction_fn=save_interaction,
        generate_feedback_response_fn=generate_response,
    )

    assert result == {"type": "response", "message": "Thank you for sharing that."}
    assert looked_up == {"customer_id": 42, "business_id": 7}
    assert saved["customer"] is customer
    assert saved["business_id"] == 7
    assert saved["interaction_type"] == "feedback"
    assert saved["sentiment"] == "positive"
    assert saved["order"] is recent_order
    assert generated["provider"] is captured["provider"]
    assert generated["order"] is recent_order
    assert generated["sentiment"] == "positive"
    assert session.commits == 1
    assert session.rollbacks == 0


def test_feedback_handler_rolls_back_failed_persistence_and_still_replies():
    session = FakeSession()
    ai_calls = []

    def classify_with_ai(provider, message):
        ai_calls.append((provider, message))
        return "negative"

    def fail_to_save(**kwargs):
        raise RuntimeError("database temporarily unavailable")

    result, _, captured = _run_handler(
        classify_customer_feedback_fn=lambda message: None,
        classify_customer_feedback_ai_fn=classify_with_ai,
        save_customer_interaction_fn=fail_to_save,
        db_session=session,
    )

    assert result == {"type": "response", "message": "Thank you for sharing that."}
    assert len(ai_calls) == 1
    assert ai_calls[0][0] is captured["provider"]
    assert ai_calls[0][1] == "The meal was excellent"
    assert session.commits == 0
    assert session.rollbacks == 1
