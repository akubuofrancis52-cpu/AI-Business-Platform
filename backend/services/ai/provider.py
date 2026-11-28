class AIProvider:
    """
    Base interface for all Botify AI providers.
    """

    def generate(
        self,
        prompt,
        conversation_history=None,
        temperature=0.7,
        max_tokens=1000,
    ):
        raise NotImplementedError(
            "AI providers must implement generate()."
        )


def get_provider():
    """
    Create the configured Botify AI provider.

    The concrete provider is imported lazily so this module remains
    the dependency-free provider contract and avoids circular imports.

    This function intentionally creates a provider instance rather than
    maintaining global mutable provider state. Request-level caching,
    when useful, remains the responsibility of the caller.
    """
    from services.ai.openai_provider import OpenAIProvider

    return OpenAIProvider()
