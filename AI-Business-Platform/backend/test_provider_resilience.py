"""
Regression tests for D-01.

defect:
    services/ai/openai_provider.py built its OpenAI clients with
    no timeout and no max_retries, so the SDK defaults applied
    (read/write/pool = 600s, 2 hidden retries). On top of that the
    module retried every Exception blindly, so one logical
    generate() call could issue 2 x 3 = 6 upstream requests and
    stall a 2-thread WhatsApp worker for up to an hour.

These tests drive the real OpenAIProvider against an in-process
httpx.MockTransport, so the real OpenAI SDK request path, the
real SDK exception types, and the real provider retry policy all
execute. No socket is opened and no AI provider (Groq,
OpenRouter, OpenAI) is ever contacted.
"""

import json
import time

import httpx
import openai
import pytest

from openai._constants import (
    DEFAULT_MAX_RETRIES as SDK_DEFAULT_MAX_RETRIES,
    DEFAULT_TIMEOUT as SDK_DEFAULT_TIMEOUT,
)

from services.ai import openai_provider
from services.ai.openai_provider import OpenAIProvider


GROQ_BASE_URL = "https://api.groq.com/openai/v1"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

TEST_GROQ_KEY = "test-groq-key-not-real"
TEST_OPENROUTER_KEY = "test-openrouter-key-not-real"

IMAGE_URL = "data:image/jpeg;base64,QUJD"

AI_ENV_KEYS = (
    "AI_PROVIDER_CONNECT_TIMEOUT_SECONDS",
    "AI_PROVIDER_TIMEOUT_SECONDS",
    "AI_PROVIDER_MAX_ATTEMPTS",
    "AI_PROVIDER_DEADLINE_SECONDS",
    "AI_PROVIDER_RETRY_BACKOFF_SECONDS",
    "AI_VISION_TIMEOUT_SECONDS",
    "AI_VISION_MAX_ATTEMPTS",
    "AI_VISION_DEADLINE_SECONDS",
)

ERROR_BODY = {
    "error": {
        "message": "upstream refused the request",
        "type": "invalid_request_error",
        "code": "d01_test",
    }
}


def _policy(name):
    """
    Read a policy constant from the provider module.

    Looked up at call time rather than imported at module
    level, so this suite still collects against a provider
    that has no explicit policy at all and each test then
    fails on its own missing bound instead of the whole
    module failing to import.
    """

    value = getattr(openai_provider, name, None)

    assert value is not None, (
        f"services.ai.openai_provider.{name} is missing, so "
        f"the provider has no explicit bound for {name}"
    )

    return value


def _completion_body(content):
    return {
        "id": "chatcmpl-d01-test",
        "object": "chat.completion",
        "created": 0,
        "model": "d01-test-model",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": content,
                },
                "finish_reason": "stop",
            }
        ],
    }


def _ok(content="  Bonjour !  "):
    """A successful upstream completion."""

    def action(request):
        return httpx.Response(
            200,
            json=_completion_body(content),
            request=request,
        )

    return action


def _empty_choices():
    """A 200 response that carries no choices."""

    def action(request):
        body = _completion_body("ignored")
        body["choices"] = []

        return httpx.Response(
            200,
            json=body,
            request=request,
        )

    return action


def _status(status, body=None):
    """An upstream HTTP error response."""

    def action(request):
        return httpx.Response(
            status,
            json=(
                body
                if body is not None
                else ERROR_BODY
            ),
            request=request,
        )

    return action


def _read_timeout():
    """An upstream read timeout at the transport level."""

    def action(request):
        raise httpx.ReadTimeout(
            "Request timed out.",
            request=request,
        )

    return action


def _connect_error():
    """A connection failure at the transport level."""

    def action(request):
        raise httpx.ConnectError(
            "Connection refused.",
            request=request,
        )

    return action


class FakeUpstream:
    """
    In-process fake upstream provider.

    Answers a scripted list of actions, repeating the final
    action forever, and records every HTTP request the real
    OpenAI SDK produced. Backed by httpx.MockTransport, so no
    socket is ever opened.

    When a FakeClock is supplied, every request also advances
    that clock by cost seconds, which models a slow upstream
    without any real waiting.
    """

    def __init__(
        self,
        script,
        delay=0.0,
        clock=None,
        cost=0.0,
    ):
        self.script = list(script)
        self.delay = delay
        self.clock = clock
        self.cost = cost
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)

        if self.clock is not None:
            self.clock.now += self.cost

        if self.delay:
            time.sleep(self.delay)

        index = min(
            len(self.requests) - 1,
            len(self.script) - 1,
        )

        return self.script[index](request)

    @property
    def count(self):
        return len(self.requests)

    def wire_timeouts(self):
        return [
            request.extensions.get("timeout") or {}
            for request in self.requests
        ]

    def bodies(self):
        return [
            json.loads(request.content)
            for request in self.requests
        ]


class FakeClock:
    """
    Deterministic monotonic clock.

    It only moves when something explicitly advances it: a
    fake upstream request or a backoff sleep. This makes the
    deadline arithmetic in the provider testable without
    relying on real elapsed time.
    """

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def perf_counter(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _install_fake_transport(
    monkeypatch,
    upstream,
    groq=True,
):
    """
    Route the provider's client to the in-process fake upstream
    and record the exact constructor kwargs the provider used.
    """

    constructor_calls = []

    def fake_openai(**kwargs):
        constructor_calls.append(kwargs)

        client_kwargs = dict(kwargs)
        client_kwargs["http_client"] = (
            httpx.Client(
                transport=httpx.MockTransport(
                    upstream
                ),
            )
        )

        return openai.OpenAI(**client_kwargs)

    monkeypatch.setattr(
        openai_provider,
        "OpenAI",
        fake_openai,
    )

    if groq:
        monkeypatch.setenv(
            "GROQ_API_KEY",
            TEST_GROQ_KEY,
        )
        monkeypatch.delenv(
            "OPENROUTER_API_KEY",
            raising=False,
        )
    else:
        monkeypatch.delenv(
            "GROQ_API_KEY",
            raising=False,
        )
        monkeypatch.setenv(
            "OPENROUTER_API_KEY",
            TEST_OPENROUTER_KEY,
        )

    return constructor_calls


def _build_provider(
    monkeypatch,
    upstream,
    groq=True,
):
    constructor_calls = _install_fake_transport(
        monkeypatch,
        upstream,
        groq=groq,
    )

    provider = OpenAIProvider()

    return provider, constructor_calls


@pytest.fixture(autouse=True)
def documented_policy(monkeypatch):
    """
    Start every test from the documented default policy with no
    environment override in play.
    """

    for key in AI_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)

    # Keep the retry backoff out of the test wall clock. The
    # backoff itself is asserted separately.
    monkeypatch.setenv(
        "AI_PROVIDER_RETRY_BACKOFF_SECONDS",
        "0",
    )

    monkeypatch.setenv(
        "GROQ_MODEL",
        "openai/gpt-oss-20b",
    )

    monkeypatch.setenv(
        "GROQ_VISION_MODEL",
        "qwen/qwen3.8-27b",
    )


# ============================================================
# A. CLIENT TIMEOUT IS EXPLICITLY CONFIGURED
# ============================================================

def test_chat_client_receives_an_explicit_timeout(monkeypatch):
    provider, constructor_calls = _build_provider(
        monkeypatch,
        FakeUpstream([_ok()]),
    )

    assert len(constructor_calls) == 1

    timeout = constructor_calls[0].get("timeout")

    assert isinstance(timeout, httpx.Timeout)
    assert timeout.connect == _policy("DEFAULT_CONNECT_TIMEOUT_SECONDS")
    assert timeout.read == _policy("DEFAULT_TIMEOUT_SECONDS")
    assert timeout.write == _policy("DEFAULT_TIMEOUT_SECONDS")
    assert timeout.pool == _policy("DEFAULT_TIMEOUT_SECONDS")

    # The effective client bound, read back from the real
    # client, must be the explicit value and not the SDK
    # default of 600s.
    assert provider.client.timeout.read == (
        _policy("DEFAULT_TIMEOUT_SECONDS")
    )
    assert provider.client.timeout.read != (
        SDK_DEFAULT_TIMEOUT.read
    )


def test_generation_sends_the_explicit_timeout_on_the_wire(
    monkeypatch,
):
    upstream = FakeUpstream([_ok()])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    provider.generate("hello")

    wire = upstream.wire_timeouts()[0]

    assert wire["read"] == _policy("DEFAULT_TIMEOUT_SECONDS")
    assert wire["connect"] == _policy("DEFAULT_CONNECT_TIMEOUT_SECONDS")
    assert wire["read"] != SDK_DEFAULT_TIMEOUT.read


def test_documented_timeout_budget_is_finite_and_small():
    # Guards the design decision itself: a 2-thread WhatsApp
    # pool cannot wait 600s for a chat reply.
    assert _policy("DEFAULT_TIMEOUT_SECONDS") == 30.0
    assert _policy("DEFAULT_DEADLINE_SECONDS") == 45.0
    assert _policy("DEFAULT_MAX_ATTEMPTS") == 2
    assert _policy("DEFAULT_CONNECT_TIMEOUT_SECONDS") == 5.0
    assert _policy("DEFAULT_RETRY_BACKOFF_SECONDS") == 0.5

    assert _policy("DEFAULT_TIMEOUT_SECONDS") < SDK_DEFAULT_TIMEOUT.read
    assert _policy("DEFAULT_DEADLINE_SECONDS") < SDK_DEFAULT_TIMEOUT.read
    assert (
        _policy("DEFAULT_TIMEOUT_SECONDS")
        * _policy("DEFAULT_MAX_ATTEMPTS")
    ) <= _policy("DEFAULT_DEADLINE_SECONDS") + _policy("DEFAULT_TIMEOUT_SECONDS")


# ============================================================
# B. CLIENT MAX_RETRIES IS EXPLICITLY CONFIGURED
# ============================================================

def test_chat_client_receives_an_explicit_max_retries(monkeypatch):
    provider, constructor_calls = _build_provider(
        monkeypatch,
        FakeUpstream([_ok()]),
    )

    assert "max_retries" in constructor_calls[0]

    assert constructor_calls[0]["max_retries"] == (
        _policy("OPENAI_CLIENT_MAX_RETRIES")
    )

    # Zero, and explicitly not the SDK default, so this module
    # owns the only retry loop.
    assert _policy("OPENAI_CLIENT_MAX_RETRIES") == 0
    assert (
        _policy("OPENAI_CLIENT_MAX_RETRIES")
        != SDK_DEFAULT_MAX_RETRIES
    )

    assert provider.client.max_retries == 0


def test_openrouter_client_receives_the_same_bounds(monkeypatch):
    provider, constructor_calls = _build_provider(
        monkeypatch,
        FakeUpstream([_ok()]),
        groq=False,
    )

    assert provider.provider_name == "OpenRouter"

    call = constructor_calls[0]

    assert call["base_url"] == OPENROUTER_BASE_URL
    assert call["api_key"] == TEST_OPENROUTER_KEY
    assert isinstance(call["timeout"], httpx.Timeout)
    assert call["timeout"].read == _policy("DEFAULT_TIMEOUT_SECONDS")
    assert call["max_retries"] == _policy("OPENAI_CLIENT_MAX_RETRIES")
    assert provider.client.max_retries == 0


# ============================================================
# C. TRANSIENT FAILURES FOLLOW THE BOUNDED RETRY POLICY
# ============================================================

@pytest.mark.parametrize(
    "status",
    [408, 409, 429, 500, 502, 503, 504],
)
def test_transient_status_is_retried_once_and_can_succeed(
    monkeypatch,
    status,
):
    upstream = FakeUpstream([
        _status(status),
        _ok(),
    ])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    content = provider.generate("hello")

    assert content == "Bonjour !"
    assert upstream.count == 2


@pytest.mark.parametrize(
    "action",
    [_read_timeout, _connect_error],
    ids=["read-timeout", "connect-error"],
)
def test_transient_transport_failure_is_retried(
    monkeypatch,
    action,
):
    upstream = FakeUpstream([
        action(),
        _ok(),
    ])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    content = provider.generate("hello")

    assert content == "Bonjour !"
    assert upstream.count == 2


def test_transient_failure_is_wrapped_in_the_existing_error(
    monkeypatch,
):
    upstream = FakeUpstream([
        _status(500),
    ])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    with pytest.raises(RuntimeError) as excinfo:
        provider.generate("hello")

    assert "Groq request failed" in str(excinfo.value)


# ============================================================
# D. PERMANENT FAILURES ARE NOT RETRIED
# ============================================================

@pytest.mark.parametrize(
    "status",
    [400, 401, 403, 404, 422],
)
def test_permanent_status_is_not_retried(
    monkeypatch,
    status,
):
    upstream = FakeUpstream([
        _status(status),
    ])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    with pytest.raises(RuntimeError) as excinfo:
        provider.generate("hello")

    assert "Groq request failed" in str(excinfo.value)

    # Exactly one upstream request: a permanent failure is
    # surfaced immediately, never retried.
    assert upstream.count == 1


def test_permanent_failure_is_not_retried_even_with_a_large_budget(
    monkeypatch,
):
    monkeypatch.setenv("AI_PROVIDER_MAX_ATTEMPTS", "5")

    upstream = FakeUpstream([
        _status(401),
    ])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    with pytest.raises(RuntimeError):
        provider.generate("hello")

    assert upstream.count == 1


def test_malformed_request_error_is_not_retried(monkeypatch):
    # A response the SDK cannot parse is a permanent client
    # error, not a transient upstream condition.
    def broken_payload(request):
        return httpx.Response(
            200,
            content=b"this is not json",
            headers={
                "content-type": "application/json",
            },
            request=request,
        )

    upstream = FakeUpstream([broken_payload])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    with pytest.raises(RuntimeError):
        provider.generate("hello")

    assert upstream.count == 1


# ============================================================
# E. THE TOTAL UPSTREAM ATTEMPT COUNT IS BOUNDED
# ============================================================

def test_transient_failure_stops_at_the_attempt_limit(
    monkeypatch,
):
    upstream = FakeUpstream([_status(500)])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    with pytest.raises(RuntimeError):
        provider.generate("hello")

    # Previously this was 2 manual attempts x 3 SDK attempts.
    assert upstream.count == _policy("DEFAULT_MAX_ATTEMPTS") == 2


def test_attempt_count_is_bounded_by_configuration(monkeypatch):
    monkeypatch.setenv("AI_PROVIDER_MAX_ATTEMPTS", "3")

    upstream = FakeUpstream([_status(503)])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    with pytest.raises(RuntimeError):
        provider.generate("hello")

    assert upstream.count == 3


def test_single_attempt_policy_never_retries(monkeypatch):
    monkeypatch.setenv("AI_PROVIDER_MAX_ATTEMPTS", "1")

    upstream = FakeUpstream([_status(500)])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    with pytest.raises(RuntimeError):
        provider.generate("hello")

    assert upstream.count == 1


def test_exhausted_deadline_prevents_any_further_attempt(
    monkeypatch,
):
    monkeypatch.setenv(
        "AI_PROVIDER_DEADLINE_SECONDS",
        "0",
    )

    upstream = FakeUpstream([_status(500)])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    with pytest.raises(RuntimeError):
        provider.generate("hello")

    assert upstream.count == 1


def test_deadline_consumed_by_the_requests_stops_retrying(
    monkeypatch,
):
    monkeypatch.setenv("AI_PROVIDER_DEADLINE_SECONDS", "0.3")
    monkeypatch.setenv("AI_PROVIDER_MAX_ATTEMPTS", "5")

    # Deterministic clock: every request costs 0.2s of the
    # budget, so only two of the five permitted attempts fit
    # inside the 0.3s deadline.
    clock = FakeClock()

    monkeypatch.setattr(
        openai_provider,
        "time",
        clock,
    )

    upstream = FakeUpstream(
        [_status(500)],
        clock=clock,
        cost=0.2,
    )

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    with pytest.raises(RuntimeError):
        provider.generate("hello")

    # Two requests fit the deadline; the third is refused
    # before it is ever sent, well short of max_attempts=5.
    assert upstream.count == 2
    assert clock.now == pytest.approx(0.4)


def test_retry_backoff_never_exceeds_the_remaining_deadline(
    monkeypatch,
):
    clock = FakeClock()

    monkeypatch.setenv(
        "AI_PROVIDER_RETRY_BACKOFF_SECONDS",
        "10",
    )
    monkeypatch.setenv("AI_PROVIDER_DEADLINE_SECONDS", "2")

    monkeypatch.setattr(
        openai_provider,
        "time",
        clock,
    )

    upstream = FakeUpstream([_status(500)])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    with pytest.raises(RuntimeError):
        provider.generate("hello")

    # A 10s backoff is requested by configuration, but the
    # sleep is clamped to the 2s deadline that is left, and
    # no further request is issued afterwards.
    assert clock.sleeps == [2.0]
    assert upstream.count == 1


def test_retry_backoff_is_applied_between_attempts(monkeypatch):
    clock = FakeClock()

    monkeypatch.setenv(
        "AI_PROVIDER_RETRY_BACKOFF_SECONDS",
        "0.5",
    )
    monkeypatch.setenv("AI_PROVIDER_DEADLINE_SECONDS", "100")

    monkeypatch.setattr(
        openai_provider,
        "time",
        clock,
    )

    upstream = FakeUpstream([
        _status(500),
        _ok("second try"),
    ])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    assert provider.generate("hello") == "second try"
    assert upstream.count == 2
    assert clock.sleeps == [0.5]


# ============================================================
# F. analyze_image() HAS AN EXPLICIT BOUND
# ============================================================

def test_analyze_image_uses_an_explicit_wire_timeout(monkeypatch):
    upstream = FakeUpstream([
        _ok("A bowl of jollof rice."),
    ])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    content = provider.analyze_image(
        IMAGE_URL,
        "What is in this photo?",
    )

    assert content == "A bowl of jollof rice."

    wire = upstream.wire_timeouts()[0]

    assert wire["read"] == _policy("DEFAULT_VISION_TIMEOUT_SECONDS")
    assert wire["connect"] == _policy("DEFAULT_CONNECT_TIMEOUT_SECONDS")
    assert wire["read"] != SDK_DEFAULT_TIMEOUT.read


def test_analyze_image_keeps_its_request_shape(monkeypatch):
    upstream = FakeUpstream([_ok("rice")])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    provider.analyze_image(IMAGE_URL, "What is this?")

    body = upstream.bodies()[0]

    assert body["model"] == "qwen/qwen3.8-27b"
    assert body["max_tokens"] == 220
    assert body["reasoning_effort"] == "none"

    parts = body["messages"][0]["content"]

    assert parts[0] == {
        "type": "text",
        "text": "What is this?",
    }
    assert parts[1] == {
        "type": "image_url",
        "image_url": {"url": IMAGE_URL},
    }


def test_analyze_image_retries_a_transient_failure(monkeypatch):
    upstream = FakeUpstream([
        _status(500),
        _ok("rice"),
    ])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    content = provider.analyze_image(
        IMAGE_URL,
        "What is this?",
    )

    assert content == "rice"
    assert upstream.count == 2


def test_analyze_image_stops_at_the_vision_attempt_limit(
    monkeypatch,
):
    upstream = FakeUpstream([_status(503)])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    with pytest.raises(RuntimeError) as excinfo:
        provider.analyze_image(IMAGE_URL, "What is this?")

    assert "vision request failed" in str(excinfo.value)
    assert upstream.count == _policy("DEFAULT_VISION_MAX_ATTEMPTS") == 2


def test_analyze_image_does_not_retry_permanent_failures(monkeypatch):
    upstream = FakeUpstream([_status(403)])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    with pytest.raises(RuntimeError):
        provider.analyze_image(IMAGE_URL, "What is this?")

    assert upstream.count == 1


def test_vision_deadline_bounds_attempts(monkeypatch):
    monkeypatch.setenv("AI_VISION_DEADLINE_SECONDS", "0.3")
    monkeypatch.setenv("AI_VISION_MAX_ATTEMPTS", "5")

    clock = FakeClock()

    monkeypatch.setattr(
        openai_provider,
        "time",
        clock,
    )

    upstream = FakeUpstream(
        [_status(500)],
        clock=clock,
        cost=0.2,
    )

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    with pytest.raises(RuntimeError):
        provider.analyze_image(IMAGE_URL, "What is this?")

    # The vision path is bounded by its own deadline, not by
    # the text path's.
    assert upstream.count == 2
    assert clock.now == pytest.approx(0.4)


def test_analyze_image_preserves_its_guards(monkeypatch):
    provider, _ = _build_provider(
        monkeypatch,
        FakeUpstream([_ok()]),
    )

    with pytest.raises(ValueError):
        provider.analyze_image("", "What is this?")

    openrouter_provider, _ = _build_provider(
        monkeypatch,
        FakeUpstream([_ok()]),
        groq=False,
    )

    with pytest.raises(RuntimeError) as excinfo:
        openrouter_provider.analyze_image(
            IMAGE_URL,
            "What is this?",
        )

    assert "requires the Groq provider" in str(excinfo.value)


# ============================================================
# G. EXISTING SUCCESSFUL BEHAVIOUR REMAINS INTACT
# ============================================================

def test_successful_generation_preserves_content_and_request(
    monkeypatch,
):
    upstream = FakeUpstream([_ok("  Bonjour !  ")])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    content = provider.generate(
        "You are a restaurant assistant.",
        conversation_history=[
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi there"},
            {"role": "system", "content": "ignored"},
            {"role": "user", "content": ""},
            "not-a-dict",
        ],
        temperature=0.2,
        max_tokens=64,
    )

    # Whitespace-stripped content, as before.
    assert content == "Bonjour !"

    body = upstream.bodies()[0]

    assert body["model"] == "openai/gpt-oss-20b"
    assert body["temperature"] == 0.2
    assert body["max_tokens"] == 64
    assert body["reasoning_effort"] == "low"

    # The system prompt plus only the valid history entries.
    assert body["messages"] == [
        {
            "role": "system",
            "content": "You are a restaurant assistant.",
        },
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi there"},
    ]


def test_reasoning_effort_is_only_sent_for_the_gpt_oss_family(
    monkeypatch,
):
    monkeypatch.setenv("GROQ_MODEL", "llama-3.3-70b-versatile")

    upstream = FakeUpstream([_ok("ok")])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    provider.generate("hello")

    assert "reasoning_effort" not in upstream.bodies()[0]


def test_empty_choices_are_retried_once(monkeypatch):
    upstream = FakeUpstream([
        _empty_choices(),
        _ok("recovered"),
    ])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    assert provider.generate("hello") == "recovered"
    assert upstream.count == 2


def test_repeated_empty_choices_raise_the_existing_message(
    monkeypatch,
):
    upstream = FakeUpstream([_empty_choices()])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    with pytest.raises(RuntimeError) as excinfo:
        provider.generate("hello")

    assert "no choices" in str(excinfo.value)
    assert upstream.count == 2


def test_repeated_empty_content_raises_the_existing_message(
    monkeypatch,
):
    upstream = FakeUpstream([_ok("   ")])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    with pytest.raises(RuntimeError) as excinfo:
        provider.generate("hello")

    assert "empty response" in str(excinfo.value)
    assert upstream.count == 2


def test_vision_think_tags_are_stripped(monkeypatch):
    # Unchanged from the original implementation: everything
    # from the first <think> onwards is discarded.
    upstream = FakeUpstream([
        _ok("Jollof rice. <think>hidden reasoning</think>"),
    ])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    content = provider.analyze_image(
        IMAGE_URL,
        "What is this?",
    )

    assert content == "Jollof rice."


def test_leading_think_block_still_yields_no_usable_text(monkeypatch):
    # Parity check: the original split kept only the text
    # *before* <think>, so a leading think block still left
    # nothing behind and still raised the same message.
    upstream = FakeUpstream([
        _ok("<think>hidden</think>Jollof rice."),
    ])

    provider, _ = _build_provider(
        monkeypatch,
        upstream,
    )

    with pytest.raises(RuntimeError) as excinfo:
        provider.analyze_image(IMAGE_URL, "What is this?")

    assert "no usable final text" in str(excinfo.value)

    # Parity: this post-processing check stayed outside the
    # retry helper, so it is not retried.
    assert upstream.count == 1


# ============================================================
# PROVIDER SELECTION IS UNCHANGED (NO RUNTIME FAILOVER)
# ============================================================

def test_groq_is_still_preferred_when_both_keys_exist(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", TEST_GROQ_KEY)
    monkeypatch.setenv(
        "OPENROUTER_API_KEY",
        TEST_OPENROUTER_KEY,
    )

    provider, constructor_calls = _build_provider(
        monkeypatch,
        FakeUpstream([_ok()]),
    )

    assert provider.provider_name == "Groq"
    assert provider.model == "openai/gpt-oss-20b"
    assert len(constructor_calls) == 1
    assert constructor_calls[0]["base_url"] == GROQ_BASE_URL
    assert constructor_calls[0]["api_key"] == TEST_GROQ_KEY


def test_openrouter_is_used_when_groq_is_absent(monkeypatch):
    provider, constructor_calls = _build_provider(
        monkeypatch,
        FakeUpstream([_ok()]),
        groq=False,
    )

    assert provider.provider_name == "OpenRouter"
    assert provider.model == "openrouter/free"
    assert len(constructor_calls) == 1
    assert constructor_calls[0]["base_url"] == (
        OPENROUTER_BASE_URL
    )


def test_missing_keys_still_raise_at_construction(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv(
        "OPENROUTER_API_KEY",
        raising=False,
    )

    with pytest.raises(RuntimeError) as excinfo:
        OpenAIProvider()

    assert "Neither GROQ_API_KEY" in str(excinfo.value)


def test_no_runtime_failover_is_attempted_after_a_failure(monkeypatch):
    upstream = FakeUpstream([_status(500)])

    provider, constructor_calls = _build_provider(
        monkeypatch,
        upstream,
        groq=True,
    )

    with pytest.raises(RuntimeError):
        provider.generate("hello")

    # Exactly one client was ever built: the failing provider is
    # not silently replaced by the other one.
    assert len(constructor_calls) == 1
    assert constructor_calls[0]["base_url"] == GROQ_BASE_URL
    assert upstream.count == _policy("DEFAULT_MAX_ATTEMPTS")
