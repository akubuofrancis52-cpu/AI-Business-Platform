"""Restaurant intent classification primitives.

Pure/local routing and non-mutating LLM classification live here.  The
agent module re-exports these names for backwards compatibility.
"""

from __future__ import annotations

import logging

from services.ai.language import normalize_text

logger = logging.getLogger(__name__)

FAST_RECOMMENDATION_PHRASES = (
    "hungry",
    "starving",
    "something to eat",
    "something good",
    # French recommendation requests
    "que me conseillez vous",
    "qu est ce que vous recommandez",
    "quel plat me conseillez vous",
    "vous recommandez quoi",
    "qu est ce qui est bon",
)

FAST_CANCEL_PHRASES = (
    "cancel my order",
    "cancel the order",
    "cancel order",
    "cancel it",
    "cancel my food",
    "i want to cancel",
    "i need to cancel",
    "remove my order",
    # French cancellation
    "annule ma commande",
    "annulez ma commande",
    "annuler ma commande",
    "je veux annuler",
    "je voudrais annuler",
    "je souhaite annuler",
)

FAST_MODIFY_PHRASES = (
    # English
    "change my order",
    "change the order",
    "modify my order",
    "modify the order",
    "edit my order",
    "edit the order",
    "remove from my order",
    "take off my order",
    "take it off my order",
    "remove it from my order",
    "add to my order",
    "add something to my order",
    "change the quantity",
    "change the amount",
    "make it two",
    "make it three",
    "make it one",

    # French
    "ajoute ",
    "ajouter ",
    "ajoute à ma commande",
    "ajouter à ma commande",
    "ajoute a ma commande",
    "ajouter a ma commande",
    "je veux ajouter",
    "je voudrais ajouter",
    "je souhaite ajouter",
    "enleve ",
    "enlever ",
    "enlève ",
    "enlevez ",
    "retire ",
    "retirer ",
    "supprime ",
    "supprimer ",
    "enlève de ma commande",
    "retire de ma commande",
    "supprime de ma commande",
    "change ma commande",
    "modifier ma commande",
    "modifie ma commande",
    "change la quantité",
    "change la quantite",
    "mets ",
    "met ",
    "mets-en ",
    "mets en ",
    "ajoutez à ma commande",
    "ajoutez a ma commande",
)

FAST_MENU_PHRASES = (
    "menu",
    "show me pizzas",
    "show me drinks",
    "show me desserts",
    "show me salads",
    "view pizzas",
    "view drinks",
    "see pizzas",
    "see drinks",
    "voir les pizzas",
    "voir les boissons",
    "voir les desserts",
    "voir les salades",
    "montre moi les pizzas",
    "montrez moi les pizzas",
    "montre moi les boissons",
    "montrez moi les boissons",
    "je voudrais voir les pizzas",
    "je voudrais voir les boissons",
    "je veux voir les pizzas",
    "je veux voir les boissons",
    "j aimerais voir les pizzas",
    "show menu",
    "show me menu",
    "show me the menu",
    "show the menu",
    "see the menu",
    "view the menu",
    "can i look at the menu",
    "can i see the menu",
    "i would like to see your menu",
    "i'd like to see your menu",
    "i would like to see the menu",
    "i'd like to see the menu",
    "look at the menu",
    "what is on the menu",
    "what's on the menu",
    "what do you have",
    "what do you guys have",
    "what food do you have",
    "what foods do you have",
    "what drinks do you have",
    "what pizzas do you have",
    "what meals do you have",
    "menu please",
    "send me the menu",
)

FAST_RESTAURANT_INFO_PHRASES = (
    "opening hours",
    "opening time",
    "what time do you open",
    "what time do you close",
    "when do you open",
    "when are you open",
    "when do you close",
    "when are you closed",
    "closing time",
    "what are your hours",
    "what time are you open",
    "what time are you closed",
    "are you open",
    "are you closed",
    "open today",
    "open now",
    "when can i visit",
    "do you deliver",
    "do you offer delivery",
    "is delivery available",
    "delivery available",
    "delivery information",
    "information about delivery",
    "info about delivery",
    "delivery options",
    "how does delivery work",
    "how much is delivery",
    "delivery fee",
    "delivery charge",
    "where are you located",
    "where are you",
    "where is the restaurant",
    "what is your address",
    "what's your address",
    "whats your address",
    "your address",
    "restaurant address",
    "location",
    "restaurant location",
    "where can i find you",
    "phone number",
    "your phone number",
    "contact number",
    "contact information",
    "contact info",
    "how can i contact you",
    "how do i contact you",
    "can i call you",
    "what number can i call",
    "tell me about your restaurant",
    "tell me about this restaurant",
    "tell me about your place",
    "tell me about this place",
    "what can you tell me about your restaurant",
    "what can you tell me about this restaurant",
    "what is your restaurant like",
    "what is this restaurant like",
    "about your restaurant",
    "about this restaurant",
    # French restaurant information
    "où êtes vous situés",
    "où êtes-vous situés",
    "à quelle heure ouvrez-vous",
    "à quelle heure fermez-vous",
    "quels sont vos horaires",
    "quels sont les horaires",
    "a quelle heure ouvrez vous",
    "a quelle heure fermez vous",
    "faites vous la livraison",
    "est ce que vous livrez",
    "ou etes vous situes",
    "quelle est votre adresse",
)

FAST_ORDER_PHRASES = (
    # English
    "i want ",
    "i'd like ",
    "id like ",
    "give me ",
    "get me ",
    "bring me ",
    "i'll have ",
    "ill have ",
    "can i get ",
    "can i have ",
    "i would like ",
    "order ",

    # French
    "je veux ",
    "je voudrais ",
    "j'aimerais ",
    "j aimerais ",
    "jaimerais ",
    "je souhaite ",
    "je vais prendre ",
    "je prends ",
    "je peux avoir ",
    "je peux commander ",
    "je voudrais commander ",
    "je veux commander ",
    "je souhaite commander ",
    "ajoute ",
    "ajoutez ",
    "ajouter ",
    "donne moi ",
    "donnez moi ",
)

FAST_GENERIC_ORDER_PHRASES = (
    "i want to place an order",
    "i want to order",
    "i'd like to place an order",
    "id like to place an order",
    "i would like to place an order",
    "can i place an order",
    "i want an order",
)

FAST_FOOD_PATTERNS = (
    # English
    "pizza",
    "shawarma",
    "burger",
    "fries",
    "sandwich",
    "chicken",
    "ice cream",
    "gelato",
    "sundae",
    "lemonade",
    "cone",
    "drink",
    "food",
    "meal",
    "coffee",
    "juice",
    "water",
    "cake",
    "rice",
    "pasta",

    # French
    "limonade",
    "limonades",
    "frites",
    "sandwich",
    "poulet",
    "glace",
    "boisson",
    "boissons",
    "café",
    "cafe",
    "jus",
    "eau",
    "gâteau",
    "gateau",
    "riz",
    "pâtes",
    "pates",
)

FAST_FALLBACK_FOOD_PATTERNS = (
    # English
    "pizza",
    "shawarma",
    "burger",
    "fries",
    "sandwich",
    "chicken",
    "ice cream",
    "gelato",
    "sundae",
    "lemonade",
    "cone",
    "drink",
    "food",

    # French
    "limonade",
    "limonades",
    "frites",
    "sandwich",
    "poulet",
    "glace",
    "boisson",
    "boissons",
    "pizza",
    "shawarma",
    "burger",
    "jus",
)

FAST_ORDER_VERBS = (
    "want",
    "need",
    "get",
    "give",
    "have",
    "order",
    "take",
    "bring",
    "like",
)

FAST_RECOMMENDATION_PHRASES_FULL = (
    "what is good here",
    "what's good here",
    "what is good",
    "what's good",
    "what do you recommend",
    "what would you recommend",
    "what should i get",
    "what should i order",
    "recommend something",
    "recommend me something",
    "any recommendations",
    "your recommendation",
    "best thing here",
    "best item here",
    "most popular",
    "popular item",
    # French recommendation requests
    "que me conseillez vous",
    "qu est ce que vous recommandez",
    "quel plat me conseillez vous",
    "vous recommandez quoi",
    "qu est ce qui est bon",
)

FAST_OFF_TOPIC_PHRASES = (
    "write me a poem",
    "write a poem",
    "tell me a joke",
    "who is the president",
    "what is bitcoin",
    "solve my homework",
    "give me legal advice",
    "give me medical advice",
    "what is python",
    "pretend to be",
    "roleplay",
)

FAST_CHAT_PHRASES = (
    # English
    "hello",
    "hi",
    "hey",
    "good morning",
    "good afternoon",
    "good evening",
    "thanks",
    "thank you",
    "thank",
    "okay",
    "ok",
    "alright",

    # French
    "bonjour",
    "bonsoir",
    "salut",
    "merci",

    # German
    "hallo",
    "guten morgen",
    "guten abend",
    "danke",

    # Spanish
    "hola",
    "buenos dias",
    "gracias",

    # Portuguese
    "ola",
    "bom dia",
    "obrigado",
    "obrigada",

    # Italian
    "ciao",
    "buongiorno",
    "grazie",
)


# ============================================================
# CUSTOMER FEEDBACK / RELATIONSHIP INTELLIGENCE
# ============================================================

FAST_FEEDBACK_PHRASES = (
    "was delicious",
    "was amazing",
    "was great",
    "was really good",
    "was so good",
    "was nice",
    "was really nice",
    "was lovely",
    "was really lovely",
    "était délicieux",
    "etait delicieux",
    "was excellent",
    "was really excellent",
    "was fantastic",
    "was really fantastic",
    "was incredible",
    "was really incredible",
    "was wonderful",
    "was really wonderful",
    "was tasty",
    "loved it",
    "love it",
    "really enjoyed",
    "really liked",
    "i enjoyed",
    "i liked it",
    "i loved",
    "very good",
    "so delicious",
    "really delicious",
    "thank you for the food",
    "thanks for the food",
    "food was good",
    "food was amazing",
    "food was delicious",
    "meal was good",
    "meal was amazing",
    "meal was delicious",
    "that was delicious",
    "that was amazing",
    "that was really good",
    "that was really nice",
    "that was lovely",
    "that hit the spot",
    "you guys nailed it",
    "you nailed it",
    "absolutely loved it",
    "i absolutely loved it",
    "the food was incredible",
    "the food was excellent",
    "the food was fantastic",
    "the meal was incredible",
    "the meal was excellent",
    "the meal was fantastic",
    "i really enjoyed this",
    "i really enjoyed that",
)

FAST_COMPLAINT_PHRASES = (
    "was cold",
    "food was cold",
    "meal was cold",
    "was not good",
    "wasn't good",
    "wasnt good",
    "not good",
    "not happy",
    "unhappy",
    "disappointed",
    "disappointing",
    "terrible",
    "bad food",
    "food was bad",
    "meal was bad",
    "wrong order",
    "missing item",
    "missing items",
    "something was missing",
    "late delivery",
    "arrived late",
    "arrived cold",
    "too cold",
)

def classify_customer_feedback(message):

    text = normalize_text(message)

    if not text:
        return None

    if any(
        phrase in text
        for phrase in FAST_COMPLAINT_PHRASES
    ):
        return "negative"

    if any(
        phrase in text
        for phrase in FAST_FEEDBACK_PHRASES
    ):
        return "positive"

    return None

def classify_customer_feedback_ai(
    provider,
    message,
):
    """
    Classify feedback sentiment only when the fast local
    detector cannot determine it.

    Returns:
        positive / negative / neutral
    """

    prompt = f"""
Classify the sentiment of this restaurant customer feedback.

CUSTOMER MESSAGE:
{message}

Return exactly ONE category:

positive
negative
neutral

positive:
The customer is clearly praising, enjoying, loving, or expressing
strong satisfaction with the food, restaurant, service, or experience.

negative:
The customer is clearly unhappy, disappointed, complaining, or
reporting a problem with the food, restaurant, service, delivery,
or experience.

neutral:
The message is feedback but the sentiment is unclear or mixed.

Return ONLY the category name.
"""

    try:

        result = provider.generate(
            prompt,
            temperature=0,
            max_tokens=20,
        )

        result = normalize_text(
            result
        ).strip(
            " .,!?:;"
        )

        if result in (
            "positive",
            "negative",
            "neutral",
        ):
            return result

    except Exception:

        logger.exception(
            "AI feedback sentiment classification failed."
        )

    return "neutral"

def classify_message_fast(message):

    text = normalize_text(
        message
    )

    if not text:
        return "chat"

    def contains_any(
        phrases,
    ):
        return any(
            phrase in text
            for phrase in phrases
        )

    # --------------------------------------------------------
    # CUSTOMER PRIVACY BOUNDARY
    # --------------------------------------------------------
    # Do not confuse requests for another customer's personal data
    # with requests for the restaurant's public contact information.
    private_customer_data_phrases = (
        "another customer",
        "other customer",
        "another customers",
        "other customers",
        "someone elses",
        "customer data",
        "customer history",
        "private customer",
        "another users",
        "other users",
        "autre client",
        "autres clients",
        "donnees client",
        "historique client",
        "numero dun autre client",
        "telephone dun autre client",
    )
    if contains_any(private_customer_data_phrases):
        return "off_topic"

    # --------------------------------------------------------
    # CANCEL ORDER
    # --------------------------------------------------------

    if contains_any(
        FAST_CANCEL_PHRASES
    ):
        return "cancel_order"

    # --------------------------------------------------------
    # CONTEXTUAL CONVERSATION OVERRIDES
    # --------------------------------------------------------

    conversational_phrases = (
        "i was just checking the menu",
        "i was just checking",
        "just checking the menu",
        "just checking",
        "i'm just checking the menu",
        "im just checking the menu",
        "i am just checking the menu",
        "i'm just browsing",
        "im just browsing",
        "i am just browsing",
        "just browsing",
        "i was just browsing",
        "i'm only browsing",
        "im only browsing",
        "i am only browsing",
        "just looking",
        "i was just looking",
        "i'm still deciding",
        "im still deciding",
        "i am still deciding",
        "still deciding what to get",
        "still deciding",
        "i haven't decided",
        "i havent decided",
        "not sure what to get",
        "i'm not sure what to get",
        "im not sure what to get",
    )

    if any(
        phrase in text
        for phrase in conversational_phrases
    ):
        return "chat"

    # --------------------------------------------------------
    # CUSTOMER FEEDBACK / COMPLAINT
    # --------------------------------------------------------

    feedback_sentiment = classify_customer_feedback(
        message
    )

    if feedback_sentiment:
        return "feedback"

    # --------------------------------------------------------
    # HUNGER / RECOMMENDATION
    # --------------------------------------------------------

    if contains_any(
        FAST_RECOMMENDATION_PHRASES
    ):
        return "recommendation"

    # --------------------------------------------------------
    # CANCEL ORDER
    # --------------------------------------------------------

    if contains_any(
        FAST_CANCEL_PHRASES
    ):
        return "cancel_order"

    # --------------------------------------------------------
    # MODIFY ORDER
    # --------------------------------------------------------

    if contains_any(
        FAST_MODIFY_PHRASES
    ):
        return "modify_order"

    # Common natural-language additions/removals should stay
    # on the fast local path instead of falling through to the LLM.
    modify_prefixes = (
        "add ",
        "add a ",
        "add an ",
        "add some ",
        "add to my order ",
        "i want to add ",
        "i would like to add ",
        "i'd like to add ",
        "please add ",
        "actually add ",
        "remove ",
        "remove a ",
        "remove an ",
        "take off ",
        "take out ",
        "delete ",
        "actually remove ",
        "actually take off ",
        "please remove ",
        "enlève ",
        "enleve ",
        "retire ",
        "supprime ",
        "ajoute ",
        "ajouter ",
        "retirer ",
        "supprimer ",
    )

    if text.startswith(modify_prefixes):
        return "modify_order"

    if (
        "remove " in text
        and " from my order" in text
    ):
        return "modify_order"

    # --------------------------------------------------------
    # MENU SEARCH
    # --------------------------------------------------------

    if contains_any(
        FAST_MENU_PHRASES
    ):
        return "menu_search"

    # --------------------------------------------------------
    # RESTAURANT INFORMATION
    # --------------------------------------------------------

    if contains_any(
        FAST_RESTAURANT_INFO_PHRASES
    ):
        return "restaurant_info"

    # --------------------------------------------------------
    # ORDER INTENT
    # --------------------------------------------------------

    if (
        contains_any(FAST_GENERIC_ORDER_PHRASES)
        and not contains_any(FAST_FOOD_PATTERNS)
    ):
        return "chat"

    has_order_phrase = contains_any(
        FAST_ORDER_PHRASES
    )

    has_food = contains_any(
        FAST_FOOD_PATTERNS
    )

    if has_order_phrase and has_food:
        return "order"

    # --------------------------------------------------------
    # RECOMMENDATION INTENT
    # --------------------------------------------------------

    if contains_any(
        FAST_RECOMMENDATION_PHRASES_FULL
    ):
        return "recommendation"

    # --------------------------------------------------------
    # SHORT ACCEPTANCE / CONTEXTUAL ACKNOWLEDGEMENT
    # --------------------------------------------------------
    # Resolve through the conversation state manager later in run_agent.
    # Keep these on a local path so they do not trigger an LLM classifier.
    if text in {
        "ok je prends", "okay je prends", "oui je prends", "je prends",
        "je vais prendre", "je le prends", "d accord je prends",
        "ca marche je prends", "parfait je prends", "oui parfait",
        "ok parfait", "ca marche", "parfait", "vas y",
        "i ll take it", "ill take it", "i will take it",
        "i ll have that", "ill have that", "i will have that",
        "that sounds good", "sounds good", "go ahead",
        "i ll take that", "ill take that", "i will take that",
    }:
        return "chat"

    # --------------------------------------------------------
    # CLEARLY OFF-TOPIC REQUESTS
    # --------------------------------------------------------

    if contains_any(FAST_OFF_TOPIC_PHRASES):
        return "off_topic"

    # --------------------------------------------------------
    # CHAT
    # --------------------------------------------------------

    if (
        text in FAST_CHAT_PHRASES
        or any(
            text.startswith(
                phrase + " "
            )
            for phrase in FAST_CHAT_PHRASES
        )
    ):
        return "chat"

    # --------------------------------------------------------
    # FALLBACK ORDER DETECTION
    # --------------------------------------------------------

    has_fallback_food = contains_any(
        FAST_FALLBACK_FOOD_PATTERNS
    )

    has_order_verb = contains_any(
        FAST_ORDER_VERBS
    )

    if has_fallback_food and has_order_verb:
        return "order"

    return None

def classify_message(
    provider,
    message,
):
    """
    LLM fallback classifier used only when the fast
    local classifier cannot determine the intent.
    """

    prompt = f"""
Classify this restaurant customer message.

CUSTOMER MESSAGE:
{message}

Return exactly ONE category:

chat
off_topic
order
modify_order
cancel_order
menu_search
restaurant_info
recommendation
feedback

CATEGORY RULES:

chat:
Greetings, thanks, acknowledgements, or natural
restaurant-related conversation.

off_topic:
Anything unrelated to the restaurant, menu, food,
drinks, ordering, delivery, pickup, payment,
location, hours, or restaurant customer service.

order:
The customer clearly wants specific food or drinks.

modify_order:
The customer wants to change an existing order.

cancel_order:
The customer wants to cancel an existing order.

menu_search:
The customer wants to see, browse, or search the menu.

restaurant_info:
The customer asks about hours, delivery,
address, phone number, or other restaurant information.

recommendation:
The customer asks what they should eat, what is good,
or asks for recommendations.

feedback:
The customer is commenting on their restaurant experience,
including praise, complaints, satisfaction, disappointment,
food quality, service, delivery experience, or a recent
completed order, rather than asking for a new restaurant action.

Return ONLY the category name.
"""

    try:

        result = provider.generate(
            prompt,
            temperature=0,
            max_tokens=50,
        )

        result = normalize_text(
            result
        ).replace(
            "`",
            "",
        ).strip()

        # Handle occasional punctuation from the model.
        result = result.rstrip(
            ".,:;!?"
        ).strip()

        valid_categories = {
            "chat",
            "off_topic",
            "order",
            "modify_order",
            "cancel_order",
            "menu_search",
            "restaurant_info",
            "recommendation",
            "feedback",
        }

        # Models occasionally return shortened labels even when the prompt
        # requests the canonical category. Normalize only unambiguous aliases;
        # unknown labels still fail closed below.
        category_aliases = {
            "modify": "modify_order",
            "cancel": "cancel_order",
            "menu": "menu_search",
            "info": "restaurant_info",
            "recommend": "recommendation",
        }
        result = category_aliases.get(result, result)

        if result in valid_categories:
            return result

        logger.warning(
            "Unexpected AI classification result; treating intent as unresolved: %r",
            result,
        )

        # Never convert an invalid classifier response into `chat`. A false
        # chat label can hide an order/modify/cancel request. Returning None
        # keeps the request on the non-mutating natural-response fallback.
        return None

    except Exception:

        logger.exception(
            "AI intent classification failed; intent remains unresolved."
        )

        # Fail closed: classifier outages must never be interpreted as a
        # positive intent to perform a restaurant operation.
        return None
