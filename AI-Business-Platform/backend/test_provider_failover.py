"""
Regression tests for D-03.

defect:
    services/ai/openai_provider.py selected a single provider
    once, in __init__. If that provider returned a transient
    error (429, 5xx, timeout, refused connection), the request
    retried the same provider and then raised. The other
    configured provider was never contacted, even when it was
    configured and healthy.

These tests drive the real OpenAIProvider against an in-process
httpx.MockTransport that scripts Groq and OpenRouter
independently by host, so a secondary provider can be made to
succeed and any contact with it is observable. No socket is
opened and no AI provider (Groq, OpenRouter, OpenAI) is ever
contacted.

D-04 is deliberately NOT covered as a feature: vision must stay
Groq-only, and the tests assert that it does.
"""

import inspect
import json

import httpx
import openai
import pytest

from services.ai import openai_provider
from services.ai.openai_provider import OpenAIProvider


GROQ_HOST = "api.groq.com"
OPENROUTER_HOST = "openrouter.ai"

GROQ_BASE_URL = "https://api.groq.com/openai/v1"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

TEST_GROQ_KEY = "test-groq-key-not-real"
TEST_OPENROUTER_KEY = "test-openrouter-key-not-real"

AI_ENV_KEYS = (
    "AI_PROVIDER_CONNECT_TIMEOUT_SECONDS",
    "AI_PROVIDER_TIMEOUT_SECONDS",
    "AI_PROVIDER_MAX_ATTEMPTS",
    "AI_PROVIDER_DEADLINE_SECONDS",
    "AI_PROVIDER_RETRY_BACKOFF_SECONDS",
    "AI_PROVIDER_SECONDARY_MAX_ATTEMPTS",
    "AI_VISION_TIMEOUT_SECONDS",
    "AI_VISION_MAX_ATTEMPTS",
    "AI_VISION_DEADLINE_SECONDS",
)

GROQ_MODEL = "openai/gpt-oss-20b"
OPENROUTER_MODEL = "openrouter/free"

GROQ_REPLY = "GROQ REPLY"
OPENROUTER_REPLY = "OPENROUTER REPLY"

IMAGE_URL = "data:image/jpeg;base64,QUJD"


def _completion_body(content):
    return {
        "id": "chatcmpl-d03-test",
        "object": "chat.completion",
        "created": 0,
        "model": "d03-test-model",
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


def _ok(content):
    """A successful upstream completion."""

    def action(request):
        return httpx.Response(
            200,
            json=_completion_body(content),
            request=request,
        )

    return action


def _status(status):
    """An upstream HTTP error response."""

    def action(request):
        return httpx.Response(
            status,
            json={
                "error": {
                    "message": (
                        "simulated "
                        + str(status)
                        + " from "
                        + request.url.host
                    ),
                    "type": "simulated_error",
                }
            },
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


def _malformed():
    """A 200 response the SDK cannot parse."""

    def action(request):
        return httpx.Response(
            200,
            content=b"this is not json",
            headers={
                "content-type": "application/json",
            },
            request=request,
        )

    return action


class FakeHost:
    """
    Scripted behaviour for one upstream host.

    Answers the scripted actions in order, repeating the last
    one forever, and records every request the real OpenAI SDK
    produced. A FakeClock can be attached so each request costs
    a fixed slice of the provider's deadline budget without any
    real waiting.
    """

    def __init__(
        self,
        script,
        clock=None,
        cost=0.0,
    ):
        self.script = list(script)
        self.clock = clock
        self.cost = cost
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)

        if self.clock is not None:
            self.clock.now += self.cost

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

    def read_timeouts(self):
        return [
            timeout.get("read")
            for timeout in self.wire_timeouts()
        ]

    def bodies(self):
        return [
            json.loads(request.content)
            for request in self.requests
        ]


class FakeNetwork:
    """
    Routes each request to the FakeHost for its own host, so the
    two providers are genuinely independent.
    """

    def __init__(self, groq, openrouter):
        self.groq = groq
        self.openrouter = openrouter
        self.unexpected = []

    def handler(self, request):
        host = request.url.host

        if host == GROQ_HOST:
            return self.groq(request)

        if host == OPENROUTER_HOST:
            return self.openrouter(request)

        self.unexpected.append(str(request.url))

        raise AssertionError(
            "unexpected host: " + str(host)
        )


class FakeClock:
    """
    Deterministic monotonic clock. It only moves when something
    advances it explicitly, so deadline arithmetic is testable
    without real elapsed time.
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


def _policy(name):
    """
    Read a policy constant at call time, so this module still
    collects against a provider that has no explicit policy and
    each test then fails on its own missing behaviour instead of
    the whole module failing to import.
    """

    value = getattr(openai_provider, name, None)

    assert value is not None, (
        "services.ai.openai_provider." + name
        + " is missing"
    )

    return value


def _build(
    monkeypatch,
    groq_script,
    openrouter_script,
    groq_key=True,
    openrouter_key=True,
    clock=None,
    groq_cost=0.0,
):
    """
    Construct a provider whose two clients both point at the
    in-process fake network.

    Returns the provider, the network, and the recorded client
    constructor kwargs.
    """

    network = FakeNetwork(
        groq=FakeHost(
            groq_script,
            clock=clock,
            cost=groq_cost,
        ),
        openrouter=FakeHost(
            openrouter_script,
            clock=clock,
        ),
    )

    constructor_calls = []

    def fake_openai(**kwargs):
        constructor_calls.append(kwargs)

        client_kwargs = dict(kwargs)
        client_kwargs["http_client"] = (
            httpx.Client(
                transport=httpx.MockTransport(
                    network.handler
                ),
            )
        )

        return openai.OpenAI(**client_kwargs)

    monkeypatch.setattr(
        openai_provider,
        "OpenAI",
        fake_openai,
    )

    if groq_key:
        monkeypatch.setenv(
            "GROQ_API_KEY",
            TEST_GROQ_KEY,
        )
    else:
        monkeypatch.delenv(
            "GROQ_API_KEY",
            raising=False,
        )

    if openrouter_key:
        monkeypatch.setenv(
            "OPENROUTER_API_KEY",
            TEST_OPENROUTER_KEY,
        )
    else:
        monkeypatch.delenv(
            "OPENROUTER_API_KEY",
            raising=False,
        )

    provider = OpenAIProvider()

    return provider, network, constructor_calls


@pytest.fixture(autouse=True)
def documented_policy(monkeypatch):
    """
    Start from the documented default policy with no environment
    override in play, and keep the retry backoff out of the test
    wall clock.
    """

    for key in AI_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv(
        "AI_PROVIDER_RETRY_BACKOFF_SECONDS",
        "0",
    )

    monkeypatch.setenv("GROQ_MODEL", GROQ_MODEL)
    monkeypatch.setenv(
        "OPENROUTER_MODEL",
        OPENROUTER_MODEL,
    )


# ============================================================
# Public contract is unchanged (no caller changes required)
# ============================================================

def test_public_signatures_are_unchanged():
    generate = inspect.signature(
        OpenAIProvider.generate
    )
    analyze_image = inspect.signature(
        OpenAIProvider.analyze_image
    )

    assert list(generate.parameters) == [
        "self",
        "prompt",
        "conversation_history",
        "temperature",
        "max_tokens",
    ]
    assert generate.parameters[
        "conversation_history"
    ].default is None
    assert generate.parameters[
        "temperature"
    ].default == 0.7
    assert generate.parameters[
        "max_tokens"
    ].default == 1000

    assert list(analyze_image.parameters) == [
        "self",
        "image_data_url",
        "prompt",
        "max_tokens",
    ]
    assert analyze_image.parameters[
        "max_tokens"
    ].default == 220


def test_both_clients_are_built_once_at_construction(monkeypatch):
    provider, _, constructor_calls = _build(
        monkeypatch,
        [_ok(GROQ_REPLY)],
        [_ok(OPENROUTER_REPLY)],
    )

    # One client per configured provider, built once, in
    # preference order. No client is built later.
    assert len(constructor_calls) == 2
    assert constructor_calls[0]["base_url"] == (
        GROQ_BASE_URL
    )
    assert constructor_calls[1]["base_url"] == (
        OPENROUTER_BASE_URL
    )

    assert provider.provider_name == "Groq"
    assert provider.model == GROQ_MODEL

    # Both keep the D-01 bounds.
    for call in constructor_calls:
        assert isinstance(
            call["timeout"], httpx.Timeout
        )
        assert call["max_retries"] == 0

    # The same two clients serve repeated requests.
    for _ in range(3):
        assert provider.generate("hi") == GROQ_REPLY

    assert len(constructor_calls) == 2


# ============================================================
# A. Groq succeeds
# ============================================================

def test_groq_success_never_contacts_openrouter(monkeypatch):
    provider, network, _ = _build(
        monkeypatch,
        [_ok(GROQ_REPLY)],
        [_ok(OPENROUTER_REPLY)],
    )

    content = provider.generate("hello")

    assert content == GROQ_REPLY
    assert network.groq.count == 1
    assert network.openrouter.count == 0
    assert network.unexpected == []


# ============================================================
# B. Groq 429 -> bounded D-01 retries -> OpenRouter
# ============================================================

def test_groq_429_fails_over_to_openrouter(monkeypatch):
    provider, network, _ = _build(
        monkeypatch,
        [_status(429)],
        [_ok(OPENROUTER_REPLY)],
    )

    content = provider.generate("hello")

    # The result comes from the secondary provider.
    assert content == OPENROUTER_REPLY

    # Groq used exactly the bounded D-01 attempt policy.
    assert network.groq.count == _policy(
        "DEFAULT_MAX_ATTEMPTS"
    ) == 2

    # And only then was the secondary tried, exactly once.
    assert network.openrouter.count == 1


def test_secondary_request_uses_its_own_model_and_params(
    monkeypatch,
):
    provider, network, _ = _build(
        monkeypatch,
        [_status(429)],
        [_ok(OPENROUTER_REPLY)],
    )

    provider.generate(
        "hello",
        temperature=0.1,
        max_tokens=42,
    )

    groq_body = network.groq.bodies()[0]
    openrouter_body = network.openrouter.bodies()[0]

    # Each provider gets its own model.
    assert groq_body["model"] == GROQ_MODEL
    assert openrouter_body["model"] == OPENROUTER_MODEL

    # reasoning_effort is per candidate: sent for Groq's gpt-oss
    # family, never leaked to the secondary.
    assert groq_body["reasoning_effort"] == "low"
    assert "reasoning_effort" not in openrouter_body

    # Caller parameters still reach both providers.
    for body in (groq_body, openrouter_body):
        assert body["temperature"] == 0.1
        assert body["max_tokens"] == 42
        assert body["messages"] == [
            {
                "role": "system",
                "content": "hello",
            }
        ]


def test_secondary_may_retry_when_budget_remains(monkeypatch):
    monkeypatch.setenv(
        "AI_PROVIDER_SECONDARY_MAX_ATTEMPTS",
        "2",
    )

    provider, network, _ = _build(
        monkeypatch,
        [_status(429)],
        [_status(500), _ok(OPENROUTER_REPLY)],
    )

    content = provider.generate("hello")

    assert content == OPENROUTER_REPLY
    assert network.groq.count == 2
    assert network.openrouter.count == 2


def test_secondary_attempts_never_exceed_the_primary_budget(
    monkeypatch,
):
    # An operator cannot widen the D-01 policy through the
    # secondary knob.
    monkeypatch.setenv(
        "AI_PROVIDER_SECONDARY_MAX_ATTEMPTS",
        "9",
    )

    provider, network, _ = _build(
        monkeypatch,
        [_status(429)],
        [_status(500)],
    )

    with pytest.raises(RuntimeError):
        provider.generate("hello")

    assert network.groq.count == 2
    assert network.openrouter.count == 2


# ============================================================
# C. Groq 500 -> failover
# ============================================================

@pytest.mark.parametrize(
    "status",
    [500, 502, 503, 504, 408, 409],
)
def test_groq_transient_status_fails_over(monkeypatch, status):
    provider, network, _ = _build(
        monkeypatch,
        [_status(status)],
        [_ok(OPENROUTER_REPLY)],
    )

    assert provider.generate("hello") == (
        OPENROUTER_REPLY
    )
    assert network.groq.count == 2
    assert network.openrouter.count == 1


# ============================================================
# D. Groq transport failure -> failover, still bounded
# ============================================================

@pytest.mark.parametrize(
    "action",
    [_read_timeout, _connect_error],
    ids=["read-timeout", "connect-error"],
)
def test_groq_transport_failure_fails_over(
    monkeypatch,
    action,
):
    provider, network, _ = _build(
        monkeypatch,
        [action()],
        [_ok(OPENROUTER_REPLY)],
    )

    content = provider.generate("hello")

    assert content == OPENROUTER_REPLY
    assert network.groq.count == 2
    assert network.openrouter.count == 1

    # The timeout stayed bounded on the wire for both
    # providers: never the SDK default.
    from openai._constants import DEFAULT_TIMEOUT

    for host in (network.groq, network.openrouter):
        for read in host.read_timeouts():
            assert read == pytest.approx(30.0)
            assert read != DEFAULT_TIMEOUT.read


# ============================================================
# E. Permanent errors must NOT fail over
# ============================================================

@pytest.mark.parametrize(
    "status",
    [400, 401, 403, 404, 422],
)
def test_permanent_status_never_fails_over(
    monkeypatch,
    status,
):
    provider, network, _ = _build(
        monkeypatch,
        [_status(status)],
        [_ok(OPENROUTER_REPLY)],
    )

    with pytest.raises(RuntimeError) as excinfo:
        provider.generate("hello")

    # Not retried, and not handed to the secondary.
    assert network.groq.count == 1
    assert network.openrouter.count == 0

    # The existing single-provider error contract is kept.
    assert "Groq request failed" in str(excinfo.value)
    assert "all providers" not in str(excinfo.value).lower()


def test_malformed_response_never_fails_over(monkeypatch):
    provider, network, _ = _build(
        monkeypatch,
        [_malformed()],
        [_ok(OPENROUTER_REPLY)],
    )

    with pytest.raises(RuntimeError):
        provider.generate("hello")

    assert network.groq.count == 1
    assert network.openrouter.count == 0


def test_permanent_error_is_not_retried_even_with_a_budget(
    monkeypatch,
):
    monkeypatch.setenv("AI_PROVIDER_MAX_ATTEMPTS", "5")
    monkeypatch.setenv(
        "AI_PROVIDER_SECONDARY_MAX_ATTEMPTS",
        "5",
    )

    provider, network, _ = _build(
        monkeypatch,
        [_status(401)],
        [_ok(OPENROUTER_REPLY)],
    )

    with pytest.raises(RuntimeError):
        provider.generate("hello")

    assert network.groq.count == 1
    assert network.openrouter.count == 0


# ============================================================
# F. OpenRouter primary with no Groq key
# ============================================================

def test_openrouter_primary_has_no_secondary(monkeypatch):
    provider, network, constructor_calls = _build(
        monkeypatch,
        [_ok(GROQ_REPLY)],
        [_status(500)],
        groq_key=False,
    )

    assert provider.provider_name == "OpenRouter"
    assert len(constructor_calls) == 1

    with pytest.raises(RuntimeError) as excinfo:
        provider.generate("hello")

    # No nonexistent fallback was invented: only the single
    # configured provider was used.
    assert network.openrouter.count == 2
    assert network.groq.count == 0
    assert network.unexpected == []

    # Single-provider error contract preserved exactly.
    assert "OpenRouter request failed" in str(excinfo.value)
    assert "all providers" not in str(excinfo.value).lower()


def test_groq_key_presence_keeps_groq_primary(monkeypatch):
    # Provider preference is unchanged by failover: a present
    # GROQ_API_KEY keeps Groq primary even though OpenRouter is
    # also configured.
    provider, network, _ = _build(
        monkeypatch,
        [_ok(GROQ_REPLY)],
        [_status(500)],
        groq_key=True,
    )

    assert provider.provider_name == "Groq"
    assert provider.generate("hello") == GROQ_REPLY
    assert network.openrouter.count == 0


# ============================================================
# G. Both providers fail transiently
# ============================================================

def test_both_providers_failing_is_deterministic_and_bounded(
    monkeypatch,
):
    provider, network, _ = _build(
        monkeypatch,
        [_status(500)],
        [_status(503)],
    )

    with pytest.raises(RuntimeError) as excinfo:
        provider.generate("hello")

    # Both were attempted, each under the bounded policy.
    assert network.groq.count == 2
    assert network.openrouter.count == 1

    message = str(excinfo.value)

    # The failure names every provider it tried and says the
    # provider options were exhausted.
    assert "Groq" in message
    assert "OpenRouter" in message
    assert "exhausted its provider" in message

    # The last upstream error is preserved as the cause.
    assert excinfo.value.__cause__ is not None
    assert "503" in str(excinfo.value.__cause__)

    # No secret is exposed.
    assert TEST_GROQ_KEY not in message
    assert TEST_OPENROUTER_KEY not in message


def test_both_providers_failing_is_repeatable(monkeypatch):
    # Same input, same request pattern, every time.
    patterns = []

    for _ in range(3):
        provider, network, _ = _build(
            monkeypatch,
            [_status(500)],
            [_status(503)],
        )

        with pytest.raises(RuntimeError):
            provider.generate("hello")

        patterns.append(
            (network.groq.count, network.openrouter.count)
        )

    assert patterns == [(2, 1), (2, 1), (2, 1)]


def test_total_upstream_requests_stay_bounded(monkeypatch):
    monkeypatch.setenv("AI_PROVIDER_MAX_ATTEMPTS", "3")
    monkeypatch.setenv(
        "AI_PROVIDER_SECONDARY_MAX_ATTEMPTS",
        "3",
    )

    provider, network, _ = _build(
        monkeypatch,
        [_status(500)],
        [_status(500)],
    )

    with pytest.raises(RuntimeError):
        provider.generate("hello")

    # Never more than the primary budget, and never more for the
    # secondary than for the primary.
    assert network.groq.count == 3
    assert network.openrouter.count == 3
    assert (
        network.groq.count + network.openrouter.count
    ) == 6


# ============================================================
# H. Deadline sharing
# ============================================================

def test_failover_cannot_outlive_the_total_deadline(monkeypatch):
    clock = FakeClock()

    monkeypatch.setenv(
        "AI_PROVIDER_DEADLINE_SECONDS",
        "0.3",
    )
    monkeypatch.setenv("AI_PROVIDER_MAX_ATTEMPTS", "5")
    monkeypatch.setenv(
        "AI_PROVIDER_SECONDARY_MAX_ATTEMPTS",
        "5",
    )

    monkeypatch.setattr(
        openai_provider,
        "time",
        clock,
    )

    # Each Groq attempt costs 0.2s of the 0.3s budget.
    provider, network, _ = _build(
        monkeypatch,
        [_status(500)],
        [_ok(OPENROUTER_REPLY)],
        clock=clock,
        groq_cost=0.2,
    )

    with pytest.raises(RuntimeError):
        provider.generate("hello")

    # The primary spent the deadline, so the secondary is not
    # contacted at all: failover cannot extend the total bound.
    assert network.groq.count == 2
    assert network.openrouter.count == 0
    assert clock.now == pytest.approx(0.4)


def test_secondary_receives_only_the_remaining_budget(monkeypatch):
    clock = FakeClock()

    monkeypatch.setenv(
        "AI_PROVIDER_DEADLINE_SECONDS",
        "0.5",
    )
    monkeypatch.setenv(
        "AI_PROVIDER_SECONDARY_MAX_ATTEMPTS",
        "3",
    )

    monkeypatch.setattr(
        openai_provider,
        "time",
        clock,
    )

    provider, network, _ = _build(
        monkeypatch,
        [_status(500)],
        [_ok(OPENROUTER_REPLY)],
        clock=clock,
        groq_cost=0.2,
    )

    assert provider.generate("hello") == (
        OPENROUTER_REPLY
    )

    # Primary: attempt 1 sees the full 0.5s budget, attempt 2
    # sees 0.3s left.
    assert network.groq.read_timeouts() == [
        pytest.approx(0.5),
        pytest.approx(0.3),
    ]

    # Secondary: only what the primary left behind.
    assert network.openrouter.read_timeouts() == [
        pytest.approx(0.1)
    ]


def test_zero_remaining_budget_skips_the_secondary(monkeypatch):
    monkeypatch.setenv(
        "AI_PROVIDER_DEADLINE_SECONDS",
        "0",
    )

    provider, network, _ = _build(
        monkeypatch,
        [_status(500)],
        [_ok(OPENROUTER_REPLY)],
    )

    with pytest.raises(RuntimeError):
        provider.generate("hello")

    # The primary still gets its first attempt (unchanged
    # behaviour); the secondary gets none.
    assert network.groq.count == 1
    assert network.openrouter.count == 0


# ============================================================
# D-04 is NOT implemented: vision stays Groq-only
# ============================================================

def test_vision_is_never_routed_to_openrouter(monkeypatch):
    provider, network, _ = _build(
        monkeypatch,
        [_ok(GROQ_REPLY)],
        [_ok(OPENROUTER_REPLY)],
    )

    content = provider.analyze_image(
        IMAGE_URL,
        "What is this?",
    )

    assert content == GROQ_REPLY
    assert network.groq.count == 1
    assert network.openrouter.count == 0

    # The image payload was really sent.
    parts = network.groq.bodies()[0]["messages"][0][
        "content"
    ]
    assert parts[1]["type"] == "image_url"


def test_vision_does_not_fail_over_when_groq_fails(monkeypatch):
    provider, network, _ = _build(
        monkeypatch,
        [_status(500)],
        [_ok(OPENROUTER_REPLY)],
    )

    with pytest.raises(RuntimeError) as excinfo:
        provider.analyze_image(IMAGE_URL, "What is this?")

    # Groq exhausted its own budget and then raised. Vision is
    # not silently turned into a text-only call.
    assert network.groq.count == 2
    assert network.openrouter.count == 0
    assert "vision request failed" in str(excinfo.value)


def test_vision_still_requires_groq(monkeypatch):
    provider, network, _ = _build(
        monkeypatch,
        [_ok(GROQ_REPLY)],
        [_ok(OPENROUTER_REPLY)],
        groq_key=False,
    )

    with pytest.raises(RuntimeError) as excinfo:
        provider.analyze_image(IMAGE_URL, "What is this?")

    assert "requires the Groq provider" in str(excinfo.value)
    assert network.groq.count == 0
    assert network.openrouter.count == 0


def test_candidates_declare_their_capabilities(monkeypatch):
    provider, _, _ = _build(
        monkeypatch,
        [_ok(GROQ_REPLY)],
        [_ok(OPENROUTER_REPLY)],
    )

    candidates = provider._text_candidates

    assert [c.name for c in candidates] == [
        "Groq",
        "OpenRouter",
    ]
    assert candidates[0].supports_vision is True
    assert candidates[1].supports_vision is False
    assert provider._vision_candidate is candidates[0]


# ============================================================
# Preserved behaviour that must not regress
# ============================================================

def test_missing_keys_still_raise_at_construction(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv(
        "OPENROUTER_API_KEY",
        raising=False,
    )

    with pytest.raises(RuntimeError) as excinfo:
        OpenAIProvider()

    assert "Neither GROQ_API_KEY" in str(excinfo.value)


def test_groq_is_still_preferred_when_both_keys_exist(monkeypatch):
    provider, _, constructor_calls = _build(
        monkeypatch,
        [_ok(GROQ_REPLY)],
        [_ok(OPENROUTER_REPLY)],
    )

    assert provider.provider_name == "Groq"
    assert constructor_calls[0]["api_key"] == TEST_GROQ_KEY
    assert constructor_calls[1]["api_key"] == (
        TEST_OPENROUTER_KEY
    )


def test_history_filtering_is_unchanged_across_failover(
    monkeypatch,
):
    provider, network, _ = _build(
        monkeypatch,
        [_status(429)],
        [_ok(OPENROUTER_REPLY)],
    )

    provider.generate(
        "You are a restaurant assistant.",
        conversation_history=[
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi there"},
            {"role": "system", "content": "ignored"},
            {"role": "user", "content": ""},
            "not-a-dict",
        ],
    )

    expected = [
        {
            "role": "system",
            "content": "You are a restaurant assistant.",
        },
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi there"},
    ]

    for host in (network.groq, network.openrouter):
        assert host.bodies()[0]["messages"] == expected


def test_empty_choices_on_primary_fall_over(monkeypatch):
    def empty_choices(request):
        body = _completion_body("ignored")
        body["choices"] = []

        return httpx.Response(
            200,
            json=body,
            request=request,
        )

    provider, network, _ = _build(
        monkeypatch,
        [empty_choices],
        [_ok(OPENROUTER_REPLY)],
    )

    assert provider.generate("hello") == (
        OPENROUTER_REPLY
    )
    assert network.groq.count == 2
    assert network.openrouter.count == 1
