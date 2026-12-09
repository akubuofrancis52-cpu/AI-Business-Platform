from types import SimpleNamespace

import pytest

import services.ai.openai_provider as provider_module


class FakeCompletions:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        message = SimpleNamespace(content=outcome)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class FakeOpenAI:
    instances = []

    def __init__(self, api_key, base_url):
        self.api_key = api_key
        self.base_url = base_url
        self.chat = SimpleNamespace(completions=None)
        self.instances.append(self)


def test_groq_fails_over_to_openrouter(monkeypatch):
    FakeOpenAI.instances = []
    monkeypatch.setattr(provider_module, "OpenAI", FakeOpenAI)
    monkeypatch.setenv("GROQ_API_KEY", "groq-test-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-test-key")
    monkeypatch.setenv("GROQ_MODEL", "openai/gpt-oss-20b")
    monkeypatch.setenv("OPENROUTER_MODEL", "openrouter/test-model")

    provider = provider_module.OpenAIProvider()
    primary = FakeCompletions([RuntimeError("primary down"), RuntimeError("primary down")])
    fallback = FakeCompletions(["fallback response"])
    provider.client.chat.completions = primary
    provider.fallback_client.chat.completions = fallback

    result = provider.generate("hello", temperature=0, max_tokens=20)

    assert result == "fallback response"
    assert len(primary.calls) == 2
    assert len(fallback.calls) == 1
    assert fallback.calls[0]["model"] == "openrouter/test-model"


def test_primary_success_does_not_call_fallback(monkeypatch):
    FakeOpenAI.instances = []
    monkeypatch.setattr(provider_module, "OpenAI", FakeOpenAI)
    monkeypatch.setenv("GROQ_API_KEY", "groq-test-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-test-key")

    provider = provider_module.OpenAIProvider()
    primary = FakeCompletions(["primary response"])
    fallback = FakeCompletions(["should not be used"])
    provider.client.chat.completions = primary
    provider.fallback_client.chat.completions = fallback

    assert provider.generate("hello") == "primary response"
    assert len(primary.calls) == 1
    assert fallback.calls == []


def test_vision_uses_current_groq_model_default(monkeypatch):
    FakeOpenAI.instances = []
    monkeypatch.setattr(provider_module, "OpenAI", FakeOpenAI)
    monkeypatch.setenv("GROQ_API_KEY", "groq-test-key")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_VISION_MODEL", raising=False)

    provider = provider_module.OpenAIProvider()
    completions = FakeCompletions(["A yellow circle inside a red ring."])
    provider.client.chat.completions = completions

    result = provider.analyze_image(
        "data:image/png;base64,dGVzdA==",
        "Describe the image.",
        max_tokens=40,
    )

    assert result == "A yellow circle inside a red ring."
    assert completions.calls[0]["model"] == "qwen/qwen3.8-27b"
    assert completions.calls[0]["messages"][0]["content"][1]["type"] == "image_url"


def test_without_fallback_primary_failure_raises(monkeypatch):
    FakeOpenAI.instances = []
    monkeypatch.setattr(provider_module, "OpenAI", FakeOpenAI)
    monkeypatch.setenv("GROQ_API_KEY", "groq-test-key")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    provider = provider_module.OpenAIProvider()
    provider.client.chat.completions = FakeCompletions([
        RuntimeError("down"), RuntimeError("down")
    ])

    with pytest.raises(RuntimeError, match="Groq request failed"):
        provider.generate("hello")



def test_groq_vision_fails_over_only_to_explicit_openrouter_vision_model(monkeypatch):
    FakeOpenAI.instances = []
    monkeypatch.setattr(provider_module, "OpenAI", FakeOpenAI)
    monkeypatch.setenv("GROQ_API_KEY", "groq-test-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-test-key")
    monkeypatch.setenv("OPENROUTER_MODEL", "openrouter/text-only-model")
    monkeypatch.setenv("OPENROUTER_VISION_MODEL", "openrouter/test-vision-model")

    provider = provider_module.OpenAIProvider()
    primary = FakeCompletions([RuntimeError("vision unavailable"), RuntimeError("vision unavailable")])
    fallback = FakeCompletions(["A customer uploaded a menu photo."])
    provider.client.chat.completions = primary
    provider.fallback_client.chat.completions = fallback

    result = provider.analyze_image(
        "data:image/png;base64,dGVzdA==",
        "Describe the image.",
    )

    assert result == "A customer uploaded a menu photo."
    assert len(primary.calls) == 2
    assert len(fallback.calls) == 1
    assert fallback.calls[0]["model"] == "openrouter/test-vision-model"
    assert "reasoning_effort" not in fallback.calls[0]


def test_groq_vision_does_not_assume_text_fallback_supports_images(monkeypatch):
    FakeOpenAI.instances = []
    monkeypatch.setattr(provider_module, "OpenAI", FakeOpenAI)
    monkeypatch.setenv("GROQ_API_KEY", "groq-test-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-test-key")
    monkeypatch.setenv("OPENROUTER_MODEL", "openrouter/text-only-model")
    monkeypatch.delenv("OPENROUTER_VISION_MODEL", raising=False)

    provider = provider_module.OpenAIProvider()
    primary = FakeCompletions([RuntimeError("vision unavailable"), RuntimeError("vision unavailable")])
    fallback = FakeCompletions(["must not be called"])
    provider.client.chat.completions = primary
    provider.fallback_client.chat.completions = fallback

    with pytest.raises(RuntimeError, match="no explicit OpenRouter vision fallback"):
        provider.analyze_image(
            "data:image/png;base64,dGVzdA==",
            "Describe the image.",
        )
    assert len(primary.calls) == 2
    assert fallback.calls == []


def test_openrouter_primary_can_analyze_images_with_explicit_vision_model(monkeypatch):
    FakeOpenAI.instances = []
    monkeypatch.setattr(provider_module, "OpenAI", FakeOpenAI)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-test-key")
    monkeypatch.setenv("OPENROUTER_VISION_MODEL", "openrouter/test-vision-model")

    provider = provider_module.OpenAIProvider()
    completions = FakeCompletions(["The image contains a restaurant menu."])
    provider.client.chat.completions = completions

    result = provider.analyze_image(
        "data:image/png;base64,dGVzdA==",
        "Describe the image.",
    )

    assert result == "The image contains a restaurant menu."
    assert completions.calls[0]["model"] == "openrouter/test-vision-model"
