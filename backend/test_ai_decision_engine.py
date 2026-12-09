from types import SimpleNamespace

from services.ai import decision_engine


class FakeResponse:
    def __init__(self, body, status_code=200):
        self._body = body
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("HTTP error")

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def post(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.error:
            raise self.error
        return self.response


def _choice(choice, confidence=0.91, probabilities=None):
    return {"answers": {"intent": {
        "type": "choice",
        "choice": choice,
        "confidence": confidence,
        "probabilities": probabilities or {choice: confidence, "chat": 1 - confidence},
    }}}


def test_decision_engine_disabled_does_not_call_api(monkeypatch):
    monkeypatch.setenv("DECISION_ENGINE_ENABLED", "false")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    session = FakeSession(FakeResponse(_choice("order")))
    assert decision_engine.classify_intent("I want a shawarma", session=session) is None
    assert session.calls == []


def test_decision_engine_sends_decisions_payload_and_returns_confident_choice(monkeypatch):
    monkeypatch.setenv("DECISION_ENGINE_ENABLED", "true")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("OPENROUTER_DECISION_MODEL", "perplexity/pplx-decider-flash-v1.3:free")
    monkeypatch.setenv("OPENROUTER_DECISION_URL", "https://openrouter.ai/api/alpha/decisions")
    session = FakeSession(FakeResponse(_choice("modify_order")))

    assert decision_engine.classify_intent("Actually remove the Mango Juice", session=session) == "modify_order"
    args, kwargs = session.calls[0]
    assert args[0] == "https://openrouter.ai/api/alpha/decisions"
    assert kwargs["headers"]["Authorization"] == "Bearer test-key"
    assert kwargs["json"]["model"] == "perplexity/pplx-decider-flash-v1.3:free"
    assert kwargs["json"]["questions"]["intent"]["type"] == "choice"
    assert kwargs["timeout"] == (2, 5)


def test_decision_engine_rejects_low_confidence_and_ties(monkeypatch):
    monkeypatch.setenv("DECISION_ENGINE_ENABLED", "true")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    low = FakeSession(FakeResponse(_choice("order", confidence=0.55)))
    tied = FakeSession(FakeResponse(_choice(
        "order", confidence=0.7, probabilities={"order": 0.7, "modify_order": 0.68}
    )))
    assert decision_engine.classify_intent("maybe food", session=low) is None
    assert decision_engine.classify_intent("maybe food", session=tied) is None


def test_decision_engine_fails_closed_on_bad_response_or_network_error(monkeypatch):
    monkeypatch.setenv("DECISION_ENGINE_ENABLED", "true")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    bad = FakeSession(FakeResponse({"answers": {"intent": {"type": "refusal"}}}))
    down = FakeSession(error=TimeoutError("timeout"))
    assert decision_engine.classify_intent("Cancel my order", session=bad) is None
    assert decision_engine.classify_intent("Cancel my order", session=down) is None


def test_decision_engine_rejects_unknown_category(monkeypatch):
    monkeypatch.setenv("DECISION_ENGINE_ENABLED", "true")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    session = FakeSession(FakeResponse(_choice("mark_paid")))
    assert decision_engine.classify_intent("Mark it paid", session=session) is None
