"""Fast acknowledgements and contextual conversation routing.

The main agent supplies its lazy provider and tenant-scoped pending-order
lookup so this module remains independent of Flask and database state.
"""

from __future__ import annotations


_CHAT_RESPONSES = {'hi': 'Hi! How can I help you today?', 'hello': 'Hello! How can I help you today?', 'hey': 'Hey! How can I help you today?', 'good morning': 'Good morning! How can I help you today?', 'good afternoon': 'Good afternoon! How can I help you today?', 'good evening': 'Good evening! How can I help you today?', 'thanks': "You're welcome! Let me know if you need anything else.", 'thank you': "You're welcome! Let me know if you need anything else.", 'thank': "You're welcome! Let me know if you need anything else.", 'okay': 'Alright! Let me know if you need anything.', 'ok': 'Alright! Let me know if you need anything.', 'alright': 'Alright! Let me know if you need anything.', 'bonjour': 'Bonjour ! Comment puis-je vous aider ?', 'bonsoir': 'Bonsoir ! Comment puis-je vous aider ?', 'salut': 'Salut ! Comment puis-je vous aider ?', 'merci': "Avec plaisir ! N'hésitez pas si vous avez besoin de quoi que ce soit.", 'hallo': 'Hallo! Wie kann ich Ihnen helfen?', 'guten morgen': 'Guten Morgen! Wie kann ich Ihnen helfen?', 'guten abend': 'Guten Abend! Wie kann ich Ihnen helfen?', 'danke': 'Gerne! Lassen Sie mich wissen, wenn Sie etwas brauchen.', 'hola': '¡Hola! ¿Cómo puedo ayudarte?', 'buenos dias': '¡Buenos días! ¿Cómo puedo ayudarte?', 'gracias': '¡De nada! Avísame si necesitas algo más.', 'ola': 'Olá! Como posso ajudar?', 'bom dia': 'Bom dia! Como posso ajudar?', 'obrigado': 'De nada! Avise-me se precisar de mais alguma coisa.', 'obrigada': 'De nada! Avise-me se precisar de mais alguma coisa.', 'ciao': 'Ciao! Come posso aiutarti?', 'buongiorno': 'Buongiorno! Come posso aiutarti?', 'grazie': 'Prego! Fammi sapere se hai bisogno di altro.'}


def handle_chat_intent(
    *,
    normalized_message,
    business_id,
    phone,
    message,
    language,
    history,
    pending,
    customer_id,
    get_pending_order_fn,
    provider_factory,
    generate_natural_response_fn,
    customer_response_fn,
):
    """Return a local acknowledgement or generate a contextual reply.

    The pending-order preview already loaded by the main router is reused.
    A tenant-scoped lookup occurs only when that value is ``None``. Provider
    initialization remains lazy and only happens for the natural response.
    """
    direct_chat_response = _CHAT_RESPONSES.get(normalized_message)
    if direct_chat_response:
        return {
            "type": "response",
            "message": customer_response_fn(direct_chat_response, message),
        }

    if pending is None:
        pending = get_pending_order_fn(business_id, phone)

    return generate_natural_response_fn(
        provider=provider_factory(),
        business_id=business_id,
        phone=phone,
        message=message,
        language=language,
        history=history,
        pending=pending,
        customer_id=customer_id,
    )
