import os
import logging
import time
import inspect

from typing import NamedTuple

import httpx

from dotenv import load_dotenv
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    OpenAI,
)

from services.ai.provider import AIProvider


load_dotenv()

logger = logging.getLogger(__name__)


# ============================================================
# BOUNDED PROVIDER POLICY
#
# The WhatsApp worker pool has only 2 threads
# (backend/app.py, WHATSAPP_EXECUTOR), so one stalled upstream
# call stalls every other customer message. Every provider call
# is therefore bounded on three independent axes:
#
#   1. per-attempt idle timeout  -> AI_*_TIMEOUT_SECONDS
#   2. hard attempt count        -> AI_*_MAX_ATTEMPTS
#   3. total wall-clock deadline -> AI_*_DEADLINE_SECONDS
#
# The OpenAI client is built with max_retries=0 on purpose.
# This module owns retries in exactly one bounded, error-aware
# loop, so the number of upstream requests for one logical call
# is explicit and testable. Leaving the SDK retry loop enabled
# would multiply the manual loop by the SDK's own attempts,
# which is what made the previous worst case unbounded.
# ============================================================

# The SDK's own retry loop is disabled. Retries are performed
# here so that a single policy covers transient classification,
# attempt count, and deadline.
OPENAI_CLIENT_MAX_RETRIES = 0

# Connecting should never be slow; a failed connect is
# retried by the policy loop below.
DEFAULT_CONNECT_TIMEOUT_SECONDS = 5.0

# Per-attempt idle (read/write/pool) timeout for text calls.
# A customer-facing reply that has not produced a byte in
# 30 seconds is already too late for a 2-thread pool.
DEFAULT_TIMEOUT_SECONDS = 30.0

# One retry only: enough to ride out a single transient
# blip, not enough to turn one message into many.
DEFAULT_MAX_ATTEMPTS = 2

# Total wall-clock budget for one logical call, covering
# every attempt plus the backoff sleeps between them.
DEFAULT_DEADLINE_SECONDS = 45.0

DEFAULT_RETRY_BACKOFF_SECONDS = 0.5

# A secondary provider gets a single attempt by default. The
# primary has already spent its own attempt budget by the time
# failover happens, and the shared deadline is partly consumed,
# so the secondary is given the *remaining* budget rather than a
# fresh one. Overridable for operators who prefer more.
DEFAULT_SECONDARY_MAX_ATTEMPTS = 1

# Vision calls carry a base64 image payload and a larger
# model, so they get a longer (still finite) window.
DEFAULT_VISION_TIMEOUT_SECONDS = 60.0
DEFAULT_VISION_MAX_ATTEMPTS = 2
DEFAULT_VISION_DEADLINE_SECONDS = 90.0

# Transient upstream conditions worth one more attempt.
# 400/401/403/404/422 and every other 4xx are permanent and
# are surfaced immediately.
TRANSIENT_STATUS_CODES = frozenset({
    408,  # Request Timeout
    409,  # Conflict
    429,  # Too Many Requests / rate limited
})


class _CallPolicy(NamedTuple):
    """
    One bounded-call policy for a single provider operation.
    """

    label: str
    connect_timeout_seconds: float
    read_timeout_seconds: float
    max_attempts: int
    deadline_seconds: float
    backoff_seconds: float


class _ProviderCandidate(NamedTuple):
    """
    One configured text provider.

    Built once per OpenAIProvider instance. Carries everything
    needed to serve one request without consulting any other
    provider, so a request can be handed to a different
    candidate without any caller involvement.
    """

    name: str
    client: object
    model: str
    supports_vision: bool
    reasoning_effort: str


# The two response-shape failures the bounded loop treats as
# recoverable. Kept as module constants so the failover driver
# can recognise them by identity instead of by string guesswork.
TEXT_NO_CHOICES_ERROR = (
    "The AI provider returned no choices."
)

TEXT_EMPTY_RESPONSE_ERROR = (
    "The AI provider returned an empty response."
)


class _AllProvidersFailed(Exception):
    """
    Every configured text provider failed.

    Carries the last upstream failure so the caller can
    re-raise a RuntimeError with that error preserved as
    __cause__.
    """

    def __init__(self, message, cause):
        super().__init__(message)

        self.cause = cause


def _is_failover_eligible(
    exc,
    no_choices_error,
    empty_response_error,
):
    """
    Decide whether a failed request may be handed to the next
    configured provider.

    Eligible:
      - transient upstream conditions (connection failures,
        timeouts, 408, 409, 429, any 5xx)
      - a 200 response with no choices or no usable content,
        after that provider's own retries are exhausted

    Never eligible (permanent):
      - 400, 401, 403, 404, 422 and every other non-transient
        4xx, including invalid credentials
      - malformed / non-retryable request errors
    """

    if _is_transient_provider_error(exc):
        return True

    return str(exc) in (
        no_choices_error,
        empty_response_error,
    )


def _env_number(name, default, cast, minimum):
    """
    Read a numeric override from the environment.

    Any unreadable or out-of-range value falls back to the
    documented default instead of disabling the bound.
    """

    raw = os.getenv(name)

    if raw is None or not str(raw).strip():
        return default

    try:
        value = cast(str(raw).strip())

    except (
        TypeError,
        ValueError,
    ):

        logger.warning(
            "Ignoring invalid %s=%r; using %s.",
            name,
            raw,
            default,
        )

        return default

    if value < minimum:

        logger.warning(
            "Ignoring out-of-range %s=%s; using %s.",
            name,
            value,
            default,
        )

        return default

    return value


def _text_call_policy():
    """
    Bounded policy for chat text generation.
    """

    return _CallPolicy(
        label="chat",
        connect_timeout_seconds=_env_number(
            "AI_PROVIDER_CONNECT_TIMEOUT_SECONDS",
            DEFAULT_CONNECT_TIMEOUT_SECONDS,
            float,
            0.1,
        ),
        read_timeout_seconds=_env_number(
            "AI_PROVIDER_TIMEOUT_SECONDS",
            DEFAULT_TIMEOUT_SECONDS,
            float,
            1.0,
        ),
        max_attempts=int(
            _env_number(
                "AI_PROVIDER_MAX_ATTEMPTS",
                DEFAULT_MAX_ATTEMPTS,
                int,
                1,
            )
        ),
        deadline_seconds=_env_number(
            "AI_PROVIDER_DEADLINE_SECONDS",
            DEFAULT_DEADLINE_SECONDS,
            float,
            0.0,
        ),
        backoff_seconds=_env_number(
            "AI_PROVIDER_RETRY_BACKOFF_SECONDS",
            DEFAULT_RETRY_BACKOFF_SECONDS,
            float,
            0.0,
        ),
    )


def _vision_call_policy():
    """
    Bounded policy for vision image analysis.
    """

    return _CallPolicy(
        label="vision",
        connect_timeout_seconds=_env_number(
            "AI_PROVIDER_CONNECT_TIMEOUT_SECONDS",
            DEFAULT_CONNECT_TIMEOUT_SECONDS,
            float,
            0.1,
        ),
        read_timeout_seconds=_env_number(
            "AI_VISION_TIMEOUT_SECONDS",
            DEFAULT_VISION_TIMEOUT_SECONDS,
            float,
            1.0,
        ),
        max_attempts=int(
            _env_number(
                "AI_VISION_MAX_ATTEMPTS",
                DEFAULT_VISION_MAX_ATTEMPTS,
                int,
                1,
            )
        ),
        deadline_seconds=_env_number(
            "AI_VISION_DEADLINE_SECONDS",
            DEFAULT_VISION_DEADLINE_SECONDS,
            float,
            0.0,
        ),
        backoff_seconds=_env_number(
            "AI_PROVIDER_RETRY_BACKOFF_SECONDS",
            DEFAULT_RETRY_BACKOFF_SECONDS,
            float,
            0.0,
        ),
    )


def _build_httpx_timeout(
    connect_timeout_seconds,
    read_timeout_seconds,
):
    """
    Build an explicit httpx timeout.

    The SDK default is read/write/pool = 600s, which is far
    too long for a 2-thread WhatsApp worker pool. Every value
    is set explicitly here so no default is inherited.
    """

    return httpx.Timeout(
        connect=connect_timeout_seconds,
        read=read_timeout_seconds,
        write=read_timeout_seconds,
        pool=read_timeout_seconds,
    )


def _text_reasoning_effort(provider_name, model):
    """
    Reasoning effort to request for a text candidate.

    Unchanged from the pre-failover behaviour: the low-effort
    setting is sent only for Groq's gpt-oss family, which is
    the only configured model that accepts it. A different
    provider, or a different model, must not receive it.
    """

    if provider_name != "Groq":
        return None

    if not str(model).startswith("openai/gpt-oss"):
        return None

    return "low"


def _is_transient_provider_error(exc):
    """
    Decide whether a provider failure is worth one more attempt.

    Transient:
      - connection failures
      - timeouts
      - HTTP 408, 409, 429
      - HTTP 5xx

    Permanent (never retried):
      - HTTP 400, 401, 403, 404, 422 and every other 4xx
      - malformed request/response errors
      - invalid credentials
    """

    if isinstance(
        exc,
        (
            APITimeoutError,
            APIConnectionError,
        ),
    ):
        return True

    if isinstance(exc, APIStatusError):
        status_code = (
            exc.status_code
            or 0
        )

        if status_code in TRANSIENT_STATUS_CODES:
            return True

        return status_code >= 500

    if isinstance(
        exc,
        (
            httpx.TimeoutException,
            httpx.TransportError,
            TimeoutError,
            ConnectionError,
        ),
    ):
        return True

    return False


class OpenAIProvider(AIProvider):
    """
    AI provider.

    Provider preference is decided once, at construction, from
    the environment: Groq is primary when GROQ_API_KEY is set,
    OpenRouter is secondary when OPENROUTER_API_KEY is set.

    Text generation fails over to the next configured provider
    only after the current provider's bounded retry policy is
    exhausted with a transient failure, and only within the
    remaining total deadline. Permanent errors are never
    handed to another provider.

    Supports:
    - Normal text generation
    - Vision/image analysis (Groq only)

    Both paths are bounded by an explicit timeout, an explicit
    attempt limit, and an explicit total deadline.
    """

    def __init__(self):
        self.groq_api_key = os.getenv(
            "GROQ_API_KEY"
        )

        self.openrouter_api_key = os.getenv(
            "OPENROUTER_API_KEY"
        )

        # Bounded client defaults. Vision calls pass their own
        # longer-but-still-finite per-request timeout.
        chat_policy = _text_call_policy()

        client_timeout = _build_httpx_timeout(
            connect_timeout_seconds=(
                chat_policy.connect_timeout_seconds
            ),
            read_timeout_seconds=(
                chat_policy.read_timeout_seconds
            ),
        )

        # Every configured provider is built once, in
        # preference order, so a request can be handed to the
        # next candidate without any caller change.
        candidates = []

        if self.groq_api_key:

            candidates.append(
                self._build_candidate(
                    name="Groq",
                    api_key=self.groq_api_key,
                    base_url=(
                        "https://api.groq.com/openai/v1"
                    ),
                    client_timeout=client_timeout,
                    model=os.getenv(
                        "GROQ_MODEL",
                        "openai/gpt-oss-20b",
                    ),
                    supports_vision=True,
                )
            )

        if self.openrouter_api_key:

            candidates.append(
                self._build_candidate(
                    name="OpenRouter",
                    api_key=self.openrouter_api_key,
                    base_url=(
                        "https://openrouter.ai/api/v1"
                    ),
                    client_timeout=client_timeout,
                    model=os.getenv(
                        "OPENROUTER_MODEL",
                        "openrouter/free",
                    ),
                    # D-04: OpenRouter vision is not implemented.
                    # Vision must not be routed here, and must not
                    # be silently downgraded to a text-only call.
                    supports_vision=False,
                )
            )

        if not candidates:

            raise RuntimeError(
                "Neither GROQ_API_KEY nor "
                "OPENROUTER_API_KEY is configured."
            )

        self._text_candidates = tuple(candidates)

        # The primary provider keeps its historical attribute
        # contract, so existing callers and the error message
        # format are unchanged.
        primary = candidates[0]

        self.client = primary.client
        self.provider_name = primary.name
        self.model = primary.model

        # Vision stays Groq-only. When Groq is not configured
        # there is no vision candidate at all and analyze_image
        # raises, exactly as before.
        self._vision_candidate = next(
            (
                candidate
                for candidate in candidates
                if candidate.supports_vision
            ),
            None,
        )

    def _build_candidate(
        self,
        name,
        api_key,
        base_url,
        client_timeout,
        model,
        supports_vision,
    ):
        """
        Build one bounded client and describe it as a
        candidate.

        Every client receives the same explicit timeout and
        the same disabled SDK retry loop, so the bounded policy
        in _create_with_bounded_retries remains the only retry
        authority for every candidate.
        """

        client = OpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=client_timeout,
            max_retries=OPENAI_CLIENT_MAX_RETRIES,
        )

        return _ProviderCandidate(
            name=name,
            client=client,
            model=model,
            supports_vision=supports_vision,
            reasoning_effort=(
                _text_reasoning_effort(
                    name,
                    model,
                )
            ),
        )

    def _create_with_bounded_retries(
        self,
        client,
        provider_name,
        request_kwargs,
        policy,
        no_choices_error,
        empty_response_error,
    ):
        """
        Perform one upstream chat-completions call against one
        provider under an explicit timeout / attempt / deadline
        policy.

        Retries happen only for transient failures. Permanent
        failures (invalid credentials, malformed requests, and
        other non-retryable statuses) are raised immediately.

        The client and its name are passed in so the identical
        bounded policy can be applied to any configured
        provider, and so a single-provider call is unchanged
        from the pre-failover behaviour.
        """

        started = time.monotonic()

        last_failure = None

        for attempt in range(
            1,
            policy.max_attempts + 1,
        ):

            remaining = (
                policy.deadline_seconds
                - (
                    time.monotonic()
                    - started
                )
            )

            # The deadline is enforced at attempt boundaries:
            # once the budget for this logical call is gone,
            # no further upstream request is started.
            if (
                attempt > 1
                and remaining <= 0
            ):

                logger.warning(
                    "%s %s call hit its %.1fs deadline "
                    "after %d attempt(s); giving up.",
                    provider_name,
                    policy.label,
                    policy.deadline_seconds,
                    attempt - 1,
                )

                break

            if remaining > 0:
                attempt_read_timeout = min(
                    policy.read_timeout_seconds,
                    remaining,
                )

            else:
                attempt_read_timeout = (
                    policy.read_timeout_seconds
                )

            call_kwargs = dict(request_kwargs)

            call_kwargs["timeout"] = (
                _build_httpx_timeout(
                    connect_timeout_seconds=(
                        policy.connect_timeout_seconds
                    ),
                    read_timeout_seconds=(
                        attempt_read_timeout
                    ),
                )
            )

            try:

                response = (
                    client
                    .chat
                    .completions
                    .create(
                        **call_kwargs
                    )
                )

            except Exception as exc:

                last_failure = exc

                if not _is_transient_provider_error(
                    exc
                ):

                    logger.warning(
                        "%s %s attempt %d/%d failed with a "
                        "permanent error; not retrying: %s",
                        provider_name,
                        policy.label,
                        attempt,
                        policy.max_attempts,
                        exc,
                    )

                    raise

                if attempt >= policy.max_attempts:

                    logger.warning(
                        "%s %s attempt %d/%d failed and the "
                        "attempt limit is reached: %s",
                        provider_name,
                        policy.label,
                        attempt,
                        policy.max_attempts,
                        exc,
                    )

                    break

                logger.warning(
                    "%s %s attempt %d/%d failed with a "
                    "transient error; retrying: %s",
                    provider_name,
                    policy.label,
                    attempt,
                    policy.max_attempts,
                    exc,
                )

                self._sleep_before_retry(
                    policy,
                    attempt,
                    remaining,
                )

                continue

            if not response.choices:

                last_failure = RuntimeError(
                    no_choices_error
                )

                if attempt >= policy.max_attempts:
                    break

                logger.warning(
                    "%s returned no choices; retrying.",
                    provider_name,
                )

                self._sleep_before_retry(
                    policy,
                    attempt,
                    remaining,
                )

                continue

            content = (
                response.choices[0]
                .message
                .content
            )

            if content:

                content = str(content).strip()

                if content:
                    return content

            last_failure = RuntimeError(
                empty_response_error
            )

            if attempt >= policy.max_attempts:
                break

            logger.warning(
                "%s returned an empty response; retrying.",
                provider_name,
            )

            self._sleep_before_retry(
                policy,
                attempt,
                remaining,
            )

        if last_failure is not None:
            raise last_failure

        raise RuntimeError(
            f"{provider_name} request failed: "
            "no usable response."
        )

    def _sleep_before_retry(
        self,
        policy,
        attempt,
        remaining,
    ):
        """
        Bounded exponential backoff, never sleeping past
        the remaining deadline budget.
        """

        if policy.backoff_seconds <= 0:
            return

        delay = (
            policy.backoff_seconds
            * (2 ** (attempt - 1))
        )

        if remaining > 0:
            delay = min(
                delay,
                remaining,
            )

        if delay <= 0:
            return

        logger.info(
            "%s %s backoff %.2fs before the next attempt.",
            self.provider_name,
            policy.label,
            delay,
        )

        time.sleep(delay)

    def _secondary_max_attempts(self):
        """
        Attempt budget for a secondary provider.

        Kept separate from the primary's budget so failover can
        never widen the D-01 retry policy, and clamped to the
        primary's own budget so a secondary is never given more
        attempts than the primary was allowed.
        """

        return min(
            _text_call_policy().max_attempts,
            _env_number(
                "AI_PROVIDER_SECONDARY_MAX_ATTEMPTS",
                DEFAULT_SECONDARY_MAX_ATTEMPTS,
                int,
                1,
            ),
        )

    def _text_request_with_failover(
        self,
        messages,
        temperature,
        max_tokens,
    ):
        """
        Serve one text request, failing over to the next
        configured provider when the current one fails
        transiently.

        Deadline sharing:

          The total deadline of the text policy covers the
          whole logical request, not one provider. The primary
          is given that deadline unchanged. Each later provider
          is given only what is left of it at the moment it is
          reached, and is skipped entirely when nothing is left.

        Therefore failover cannot extend the D-01 total
        deadline, and a primary that consumed the whole budget
        causes no upstream request at all on the secondary.

        When only one provider is configured this reduces
        exactly to the pre-failover single-provider call.
        """

        base_policy = _text_call_policy()

        secondary_max_attempts = (
            self._secondary_max_attempts()
        )

        started = time.monotonic()

        failures = []

        last_name = None
        last_failure = None

        for index, candidate in enumerate(
            self._text_candidates
        ):

            is_primary = index == 0

            remaining_total = (
                base_policy.deadline_seconds
                - (
                    time.monotonic()
                    - started
                )
            )

            # A secondary provider is never started once the
            # shared deadline is gone. The primary always gets
            # its first attempt, which preserves the existing
            # single-provider behaviour exactly.
            if (
                not is_primary
                and remaining_total <= 0
            ):

                logger.warning(
                    "Not failing over to %s: the %.1fs "
                    "text deadline is already spent "
                    "(%s).",
                    candidate.name,
                    base_policy.deadline_seconds,
                    ", ".join(failures),
                )

                break

            if is_primary:

                candidate_policy = base_policy

            else:

                candidate_policy = (
                    base_policy._replace(
                        max_attempts=(
                            secondary_max_attempts
                        ),
                        deadline_seconds=(
                            remaining_total
                        ),
                    )
                )

            request_kwargs = {
                "model": candidate.model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }

            # reasoning_effort is decided per candidate, so a
            # secondary provider never inherits a parameter
            # meant for the primary's model family.
            if candidate.reasoning_effort is not None:

                request_kwargs[
                    "reasoning_effort"
                ] = (
                    candidate.reasoning_effort
                )

            try:

                content = (
                    self._create_with_bounded_retries(
                        client=candidate.client,
                        provider_name=candidate.name,
                        request_kwargs=request_kwargs,
                        policy=candidate_policy,
                        no_choices_error=(
                            TEXT_NO_CHOICES_ERROR
                        ),
                        empty_response_error=(
                            TEXT_EMPTY_RESPONSE_ERROR
                        ),
                    )
                )

            except Exception as exc:

                failures.append(
                    candidate.name
                )

                last_name = candidate.name
                last_failure = exc

                # Permanent errors are never handed to another
                # provider: a bad request or bad credentials
                # will not become valid elsewhere.
                if not _is_failover_eligible(
                    exc,
                    TEXT_NO_CHOICES_ERROR,
                    TEXT_EMPTY_RESPONSE_ERROR,
                ):

                    raise

                if index + 1 < len(
                    self._text_candidates
                ):

                    logger.warning(
                        "%s exhausted its bounded text "
                        "policy (%d/%d attempt(s)); "
                        "failing over to %s with %.1fs of the "
                        "%.1fs deadline remaining: %s",
                        candidate.name,
                        candidate_policy.max_attempts,
                        candidate_policy.max_attempts,
                        (
                            self._text_candidates[
                                index + 1
                            ].name
                        ),
                        max(remaining_total, 0.0),
                        base_policy.deadline_seconds,
                        exc,
                    )

                    continue

                break

            logger.warning(
                "[FAILOVER] request served by %s "
                "after %d provider(s) failed: %s",
                candidate.name,
                len(failures),
                ", ".join(failures) or "none",
            )

            return content, candidate

        # Every configured provider failed.
        if len(failures) <= 1:

            # Single configured provider: raise the original
            # error so the caller's existing error contract is
            # preserved byte for byte.
            raise last_failure

        raise _AllProvidersFailed(
            "All configured AI text providers failed "
            "and the request exhausted its provider "
            "options (tried: "
            + ", ".join(failures)
            + "; last failure from "
            + str(last_name)
            + "): "
            + str(last_failure),
            cause=last_failure,
        )

    def generate(
        self,
        prompt,
        conversation_history=None,
        temperature=0.7,
        max_tokens=1000,
    ):
        """
        Generate an AI response.
        """

        messages = [
            {
                "role": "system",
                "content": str(prompt),
            }
        ]

        if conversation_history:

            for message in conversation_history:

                if not isinstance(
                    message,
                    dict
                ):
                    continue

                role = message.get(
                    "role"
                )

                content = message.get(
                    "content"
                )

                if role not in (
                    "user",
                    "assistant"
                ):
                    continue

                if not content:
                    continue

                messages.append(
                    {
                        "role": role,
                        "content": str(content),
                    }
                )

        try:

            ai_start = time.perf_counter()

            content, served_by = (
                self._text_request_with_failover(
                    messages,
                    temperature,
                    max_tokens,
                )
            )

            elapsed = (
                time.perf_counter()
                - ai_start
            )

            logger.warning(
                "[PERF] %s %.2fs model=%s",
                served_by.name,
                elapsed,
                served_by.model,
            )

            if not content:

                raise RuntimeError(
                    "The AI provider returned "
                    "empty text."
                )

            return content

        except _AllProvidersFailed as exc:

            logger.exception(
                "%s request failed on all providers",
                self.provider_name,
            )

            raise RuntimeError(
                str(exc)
            ) from exc.cause

        except Exception as exc:

            logger.exception(
                "%s request failed",
                self.provider_name,
            )

            raise RuntimeError(
                f"{self.provider_name} "
                f"request failed: {exc}"
            ) from exc

    def analyze_image(
        self,
        image_data_url,
        prompt,
        max_tokens=220,
    ):
        """
        Analyze an image using a Groq vision-capable model.

        Uses non-thinking mode so that internal reasoning is
        not returned as visible text.
        """

        if not image_data_url:
            raise ValueError(
                "Image data URL is required."
            )

        # D-03 does not extend vision to other providers. A
        # request is either served by the vision-capable
        # provider or refused outright; it is never silently
        # downgraded to a text-only call, and it is never sent
        # to a provider that cannot accept an image.
        vision_candidate = self._vision_candidate

        if vision_candidate is None:
            raise RuntimeError(
                "Vision image analysis currently "
                "requires the Groq provider."
            )

        vision_model = os.getenv(
            "GROQ_VISION_MODEL",
            "qwen/qwen3.8-27b",
        )

        logger.warning(
            "[VISION] provider=%s model=%s image_bytes=%s",
            vision_candidate.name,
            vision_model,
            len(image_data_url),
        )

        messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": str(prompt),
                    },
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": image_data_url,
                        },
                    },
                ],
            }
        ]

        try:

            ai_start = time.perf_counter()

            request_kwargs = {
                "model": vision_model,
                "messages": messages,
                "max_tokens": max_tokens,
                "reasoning_effort": "none",
            }

            content = (
                self._create_with_bounded_retries(
                    client=vision_candidate.client,
                    provider_name=vision_candidate.name,
                    request_kwargs=request_kwargs,
                    policy=_vision_call_policy(),
                    no_choices_error=(
                        "The vision model returned "
                        "no choices."
                    ),
                    empty_response_error=(
                        "The vision model returned "
                        "empty text."
                    ),
                )
            )

            logger.warning(
                "[VISION] request completed in %.2fs",
                time.perf_counter() - ai_start,
            )

            # Defensive cleanup in case a provider/model
            # still returns reasoning tags.
            if "<think>" in content:

                content = (
                    content.split(
                        "<think>",
                        1
                    )[0]
                    .strip()
                )

            if not content:

                raise RuntimeError(
                    "The vision model returned "
                    "no usable final text."
                )

            elapsed = (
                time.perf_counter()
                - ai_start
            )

            logger.warning(
                "[PERF] %s vision %.2fs model=%s",
                self.provider_name,
                elapsed,
                vision_model,
            )

            return content

        except Exception as exc:

            logger.exception(
                "%s vision request failed",
                self.provider_name,
            )

            raise RuntimeError(
                f"{self.provider_name} "
                f"vision request failed: {exc}"
            ) from exc
