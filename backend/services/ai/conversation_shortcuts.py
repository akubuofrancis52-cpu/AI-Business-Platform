"""Deterministic multilingual conversation shortcuts for the restaurant agent.

These maps are pure phrase-to-response data. The orchestration layer remains
responsible for normalization, response wrapping, logging, and routing order.
"""

from __future__ import annotations


_GREETING_RESPONSES = {
        "English": {
            "hi": "Hi! How can I help you today?",
            "hello": "Hello! How can I help you today?",
            "hey": "Hey! How can I help you today?",
            "good morning": "Good morning! How can I help you today?",
            "good afternoon": "Good afternoon! How can I help you today?",
            "good evening": "Good evening! How can I help you today?",
        },
        "French": {
            "bonjour": "Bonjour ! Comment puis-je vous aider ?",
            "bonsoir": "Bonsoir ! Comment puis-je vous aider ?",
            "salut": "Salut ! Comment puis-je vous aider ?",
        },
        "Spanish": {
            "hola": "¡Hola! ¿Cómo puedo ayudarte?",
        },
        "Portuguese": {
            "olá": "Olá! Como posso ajudá-lo?",
        },
        "Italian": {
            "ciao": "Ciao! Come posso aiutarti?",
        },
        "German": {
            "hallo": "Hallo! Wie kann ich Ihnen helfen?",
        },
    }

_FAST_GREETING_VARIANTS = {
        # French
        "bonjour comment puis je vous aider": (
            "Bonjour ! Comment puis-je vous aider aujourd’hui ?"
        ),
        "bonjour comment puis je vous aider": (
            "Bonjour ! Comment puis-je vous aider aujourd’hui ?"
        ),
        "bonsoir comment puis je vous aider": (
            "Bonsoir ! Comment puis-je vous aider aujourd’hui ?"
        ),
        "bonsoir comment puis je vous aider": (
            "Bonsoir ! Comment puis-je vous aider aujourd’hui ?"
        ),
        "salut comment puis je vous aider": (
            "Salut ! Comment puis-je vous aider aujourd’hui ?"
        ),
        "salut comment puis je vous aider": (
            "Salut ! Comment puis-je vous aider aujourd’hui ?"
        ),

        # English
        "hello how can i help you": (
            "Hello! How can I help you today?"
        ),
        "hello how can i help you": (
            "Hello! How can I help you today?"
        ),
        "hi how can i help you": (
            "Hi! How can I help you today?"
        ),
        "hi how can i help you": (
            "Hi! How can I help you today?"
        ),

        # Spanish
        "hola como puedo ayudarte": (
            "¡Hola! ¿Cómo puedo ayudarte hoy?"
        ),
        "hola como puedo ayudarte": (
            "¡Hola! ¿Cómo puedo ayudarte hoy?"
        ),

        # Portuguese
        "ola como posso ajudar": (
            "Olá! Como posso ajudar hoje?"
        ),
        "ola como posso ajudar": (
            "Olá! Como posso ajudar hoje?"
        ),
    }

_CONVERSATIONAL_RESPONSES = {
            # English
            "im fine": (
                "I'm glad to hear that! "
                "How can I help you today?"
            ),
            "i am fine": (
                "I'm glad to hear that! "
                "How can I help you today?"
            ),
            "i am fine thank you": (
                "I'm glad to hear that! "
                "How can I help you today?"
            ),
            "im fine thank you": (
                "I'm glad to hear that! "
                "How can I help you today?"
            ),
            "i am fine thanks": (
                "I'm glad to hear that! "
                "How can I help you today?"
            ),
            "im fine thanks": (
                "I'm glad to hear that! "
                "How can I help you today?"
            ),
            "i am doing fine": (
                "Glad to hear it! "
                "How can I help you today?"
            ),
            "im doing fine": (
                "Glad to hear it! "
                "How can I help you today?"
            ),
            "im fine thank you": (
                "I'm glad to hear that! "
                "How can I help you today?"
            ),
            "i'm fine thank you": (
                "I'm glad to hear that! "
                "How can I help you today?"
            ),
            "i am fine thanks": (
                "I'm glad to hear that! "
                "How can I help you today?"
            ),
            "im fine thanks": (
                "I'm glad to hear that! "
                "How can I help you today?"
            ),
            "i'm fine thanks": (
                "I'm glad to hear that! "
                "How can I help you today?"
            ),
            "i am doing fine": (
                "Glad to hear it! "
                "How can I help you today?"
            ),
            "im doing fine": (
                "Glad to hear it! "
                "How can I help you today?"
            ),
            "i'm doing fine": (
                "Glad to hear it! "
                "How can I help you today?"
            ),
            "i am doing fine thank you": (
                "Glad to hear it! "
                "How can I help you today?"
            ),
            "im doing fine thank you": (
                "Glad to hear it! "
                "How can I help you today?"
            ),
            "i'm doing fine thank you": (
                "Glad to hear it! "
                "How can I help you today?"
            ),
            "im good": (
                "Glad to hear it! "
                "How can I help you today?"
            ),
            "i am good": (
                "Glad to hear it! "
                "How can I help you today?"
            ),
            "im doing well": (
                "Glad to hear you're doing well! "
                "How can I help you today?"
            ),
            "i am doing well": (
                "Glad to hear you're doing well! "
                "How can I help you today?"
            ),
            "im okay": (
                "Good to hear! "
                "How can I help you today?"
            ),
            "i am okay": (
                "Good to hear! "
                "How can I help you today?"
            ),
            "im alright": (
                "Good to hear! "
                "How can I help you today?"
            ),
            "i am alright": (
                "Good to hear! "
                "How can I help you today?"
            ),

            # French
            "je vais bien": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "je vais bien merci": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "je vais bien merci beaucoup": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "je vais tres bien": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "je vais très bien": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "je vais tres bien merci": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "je vais très bien merci": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "je vais bien merci beaucoup": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "ca va tres bien": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "ça va très bien": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "ca va tres bien merci": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "ça va très bien merci": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "je me porte tres bien": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "je me porte très bien": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "je me porte tres bien merci": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "je me porte très bien merci": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "merci je vais bien": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "ca va": (
                "Ça va bien, merci ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "ca va bien": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "ça va": (
                "Ça va bien, merci ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "ça va bien": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),
            "je me porte bien": (
                "Ravi de l'entendre ! "
                "Comment puis-je vous aider aujourd'hui ?"
            ),

            # Spanish
            "estoy bien": (
                "¡Me alegra saberlo! "
                "¿Cómo puedo ayudarte hoy?"
            ),
            "estoy bien gracias": (
                "¡Me alegra saberlo! "
                "¿Cómo puedo ayudarte hoy?"
            ),

            # Portuguese
            "estou bem": (
                "Fico feliz em saber! "
                "Como posso ajudá-lo hoje?"
            ),
            "estou bem obrigado": (
                "Fico feliz em saber! "
                "Como posso ajudá-lo hoje?"
            ),
            "estou bem obrigada": (
                "Fico feliz em saber! "
                "Como posso ajudá-la hoje?"
            ),

            # Italian
            "sto bene": (
                "Mi fa piacere saperlo! "
                "Come posso aiutarti oggi?"
            ),

            # German
            "mir geht es gut": (
                "Das freut mich zu hören! "
                "Wie kann ich Ihnen heute helfen?"
            ),
        }


def get_greeting_response(normalized_message, language):
    """Return an exact greeting in the customer's selected language."""
    language_greetings = _GREETING_RESPONSES.get(
        language,
        _GREETING_RESPONSES["English"],
    )
    return language_greetings.get(normalized_message)


def get_greeting_variant_response(normalized_message):
    """Return a deterministic response for a longer greeting variant."""
    return _FAST_GREETING_VARIANTS.get(normalized_message)


def get_local_conversational_response(normalized_message):
    """Return a deterministic response for a clearly understood acknowledgement."""
    return _CONVERSATIONAL_RESPONSES.get(normalized_message)
