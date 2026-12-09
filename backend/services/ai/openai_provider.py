import os
import logging
import time
import inspect

from dotenv import load_dotenv
from openai import OpenAI

from services.ai.provider import AIProvider


load_dotenv()

logger = logging.getLogger(__name__)


def _provider_event(event, **fields):
    from services.ai.observability import emit_ai_event
    emit_ai_event(event, **fields)


class OpenAIProvider(AIProvider):
    """
    AI provider.

    Uses Groq when GROQ_API_KEY is available.
    Falls back to OpenRouter when it is not.

    Supports:
    - Normal text generation
    - Vision/image analysis
    """

    def __init__(self):
        self.groq_api_key = os.getenv(
            "GROQ_API_KEY"
        )

        self.openrouter_api_key = os.getenv(
            "OPENROUTER_API_KEY"
        )

        self.fallback_client = None
        self.fallback_provider_name = None
        self.fallback_model = None

        if self.groq_api_key:

            self.client = OpenAI(
                api_key=self.groq_api_key,
                base_url="https://api.groq.com/openai/v1",
            )

            self.provider_name = "Groq"

            self.model = os.getenv(
                "GROQ_MODEL",
                "openai/gpt-oss-20b",
            )

            # Prefer Groq, but retain OpenRouter as a real secondary provider
            # when both credentials are configured. This is request-scoped and
            # does not change the existing provider interface.
            if self.openrouter_api_key:
                self.fallback_client = OpenAI(
                    api_key=self.openrouter_api_key,
                    base_url="https://openrouter.ai/api/v1",
                )
                self.fallback_provider_name = "OpenRouter"
                self.fallback_model = os.getenv(
                    "OPENROUTER_MODEL",
                    "openrouter/free",
                )
                # Vision failover is opt-in because not every OpenRouter model
                # supports image input. Never assume the text fallback is multimodal.
                self.vision_fallback_model = os.getenv(
                    "OPENROUTER_VISION_MODEL",
                    "",
                ).strip()

        elif self.openrouter_api_key:

            self.client = OpenAI(
                api_key=self.openrouter_api_key,
                base_url="https://openrouter.ai/api/v1",
            )

            self.provider_name = "OpenRouter"

            self.model = os.getenv(
                "OPENROUTER_MODEL",
                "openrouter/free",
            )
            self.vision_fallback_model = os.getenv(
                "OPENROUTER_VISION_MODEL",
                "",
            ).strip()

        else:

            raise RuntimeError(
                "Neither GROQ_API_KEY nor "
                "OPENROUTER_API_KEY is configured."
            )

    def _generate_with_client(
        self,
        client,
        provider_name,
        model,
        messages,
        temperature,
        max_tokens,
    ):
        """Call one OpenAI-compatible provider, retrying once on failure."""
        request_kwargs = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }

        if (
            provider_name == "Groq"
            and model.startswith("openai/gpt-oss")
        ):
            request_kwargs["reasoning_effort"] = "low"

        started = time.perf_counter()
        last_error = None

        for attempt in range(2):
            try:
                response = client.chat.completions.create(**request_kwargs)
                choices = getattr(response, "choices", None) or []
                if choices:
                    content = (
                        getattr(choices[0].message, "content", None)
                        or ""
                    )
                    content = str(content).strip()
                    if content:
                        elapsed = time.perf_counter() - started
                        logger.warning(
                            "[PERF] %s %.2fs model=%s",
                            provider_name,
                            elapsed,
                            model,
                        )
                        _provider_event(
                            "ai_provider_request_completed",
                            provider=provider_name,
                            model=model,
                            duration_ms=elapsed * 1000,
                            outcome="success",
                            attempt_count=attempt + 1,
                        )
                        return content
                last_error = RuntimeError(
                    f"{provider_name} returned no usable response."
                )
            except Exception as exc:
                last_error = exc
                if attempt == 0:
                    logger.warning(
                        "%s request failed; retrying once (%s).",
                        provider_name,
                        type(exc).__name__,
                    )

        elapsed = time.perf_counter() - started
        _provider_event(
            "ai_provider_request_failed",
            provider=provider_name,
            model=model,
            duration_ms=elapsed * 1000,
            outcome="error",
            attempt_count=2,
            error_type=type(last_error).__name__ if last_error else "RuntimeError",
        )
        raise RuntimeError(
            f"{provider_name} request failed after retry."
        ) from last_error

    def generate(
        self,
        prompt,
        conversation_history=None,
        temperature=0.7,
        max_tokens=1000,
    ):
        """Generate text with primary-provider retry and optional failover."""
        messages = [
            {
                "role": "system",
                "content": str(prompt),
            }
        ]

        if conversation_history:
            for message in conversation_history:
                if not isinstance(message, dict):
                    continue
                role = message.get("role")
                content = message.get("content")
                if role not in ("user", "assistant") or not content:
                    continue
                messages.append({"role": role, "content": str(content)})

        try:
            return self._generate_with_client(
                self.client,
                self.provider_name,
                self.model,
                messages,
                temperature,
                max_tokens,
            )
        except Exception as primary_error:
            if not self.fallback_client:
                logger.exception("%s request failed; no fallback is configured.", self.provider_name)
                raise RuntimeError(
                    f"{self.provider_name} request failed: {primary_error}"
                ) from primary_error

            logger.warning(
                "Primary AI provider %s failed; attempting configured fallback %s.",
                self.provider_name,
                self.fallback_provider_name,
            )
            _provider_event(
                "ai_provider_failover_started",
                provider=self.provider_name,
                model=self.model,
                outcome="fallback_started",
                fallback_provider=self.fallback_provider_name,
            )
            try:
                return self._generate_with_client(
                    self.fallback_client,
                    self.fallback_provider_name,
                    self.fallback_model,
                    messages,
                    temperature,
                    max_tokens,
                )
            except Exception as fallback_error:
                logger.exception(
                    "Fallback AI provider %s also failed.",
                    self.fallback_provider_name,
                )
                raise RuntimeError(
                    "AI generation failed on the primary and fallback providers."
                ) from fallback_error

    def _analyze_image_with_client(
        self,
        client,
        provider_name,
        model,
        messages,
        max_tokens,
    ):
        """Run a bounded image request against one explicitly selected model."""
        request_kwargs = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
        }
        if provider_name == "Groq":
            request_kwargs["reasoning_effort"] = "none"

        started = time.perf_counter()
        last_error = None
        for attempt in range(2):
            try:
                response = client.chat.completions.create(**request_kwargs)
                choices = getattr(response, "choices", None) or []
                content = (
                    getattr(choices[0].message, "content", None)
                    if choices else None
                )
                content = str(content or "").strip()
                if "<think>" in content:
                    content = content.split("<think>", 1)[0].strip()
                if not content:
                    raise RuntimeError("The vision model returned no usable final text.")

                elapsed = time.perf_counter() - started
                _provider_event(
                    "ai_provider_request_completed",
                    provider=provider_name,
                    model=model,
                    duration_ms=elapsed * 1000,
                    outcome="success",
                    attempt_count=attempt + 1,
                    stage="vision",
                )
                logger.warning(
                    "[PERF] %s vision %.2fs model=%s",
                    provider_name,
                    elapsed,
                    model,
                )
                return content
            except Exception as exc:
                last_error = exc
                if attempt == 0:
                    logger.warning(
                        "%s vision request failed; retrying once (%s).",
                        provider_name,
                        type(exc).__name__,
                    )

        elapsed = time.perf_counter() - started
        _provider_event(
            "ai_provider_request_failed",
            provider=provider_name,
            model=model,
            duration_ms=elapsed * 1000,
            outcome="error",
            attempt_count=2,
            error_type=type(last_error).__name__ if last_error else "RuntimeError",
            stage="vision",
        )
        raise RuntimeError(
            f"{provider_name} vision request failed after retry."
        ) from last_error

    def analyze_image(
        self,
        image_data_url,
        prompt,
        max_tokens=220,
    ):
        """Analyze an image with Groq and optionally fail over to configured OpenRouter vision."""
        if not image_data_url:
            raise ValueError("Image data URL is required.")

        messages = [{
            "role": "user",
            "content": [
                {"type": "text", "text": str(prompt)},
                {"type": "image_url", "image_url": {"url": image_data_url}},
            ],
        }]

        if self.provider_name == "Groq":
            vision_model = os.getenv(
                "GROQ_VISION_MODEL",
                "qwen/qwen3.8-27b",
            ).strip()
            try:
                return self._analyze_image_with_client(
                    self.client,
                    "Groq",
                    vision_model,
                    messages,
                    max_tokens,
                )
            except Exception as primary_error:
                # The text fallback model is not assumed to support images.
                # Fail over only when a dedicated multimodal model is configured.
                if not self.fallback_client or not self.vision_fallback_model:
                    logger.exception(
                        "Groq vision failed and no explicit OpenRouter vision fallback is configured."
                    )
                    raise RuntimeError(
                        "Groq vision failed and no explicit OpenRouter vision fallback "
                        f"is configured: {primary_error}"
                    ) from primary_error

                logger.warning(
                    "Groq vision failed; attempting configured OpenRouter vision fallback."
                )
                _provider_event(
                    "ai_provider_failover_started",
                    provider="Groq",
                    model=vision_model,
                    outcome="fallback_started",
                    fallback_provider="OpenRouter",
                    fallback_model=self.vision_fallback_model,
                    stage="vision",
                )
                try:
                    return self._analyze_image_with_client(
                        self.fallback_client,
                        "OpenRouter",
                        self.vision_fallback_model,
                        messages,
                        max_tokens,
                    )
                except Exception as fallback_error:
                    logger.exception("OpenRouter vision fallback also failed.")
                    raise RuntimeError(
                        "Vision analysis failed on the primary and fallback providers."
                    ) from fallback_error

        if self.provider_name == "OpenRouter":
            if not self.vision_fallback_model:
                raise RuntimeError(
                    "OpenRouter vision requires OPENROUTER_VISION_MODEL to be configured."
                )
            return self._analyze_image_with_client(
                self.client,
                "OpenRouter",
                self.vision_fallback_model,
                messages,
                max_tokens,
            )

        raise RuntimeError(
            f"Vision image analysis is not supported by provider {self.provider_name}."
        )
