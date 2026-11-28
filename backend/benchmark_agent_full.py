import os
import re
import json
import time
import inspect
import logging
import traceback
from datetime import datetime

from app import app, db, run_customer_agent
from models.business import Business


# ============================================================
# CONFIG
# ============================================================

BENCHMARK_PREFIX = "BENCH26"

# Keep every generated phone comfortably below VARCHAR(50).
RUN_ID = str(int(time.time()))[-8:]

RESULTS = []
CURRENT_LOGS = []

TOTAL_TESTS = 0
PASSED = 0
FAILED = 0
ERRORS = 0
SLOW = 0
VERY_SLOW = 0

SLOW_THRESHOLD = 5.0
VERY_SLOW_THRESHOLD = 10.0


# ============================================================
# LOG CAPTURE
# ============================================================

class BenchmarkLogHandler(logging.Handler):
    def emit(self, record):
        try:
            CURRENT_LOGS.append(record.getMessage())
        except Exception:
            pass


log_handler = BenchmarkLogHandler()
log_handler.setLevel(logging.DEBUG)


# Attach to root logger so we can capture application/provider logs.
root_logger = logging.getLogger()
root_logger.addHandler(log_handler)


# ============================================================
# HELPERS
# ============================================================

def make_phone(label):
    """
    Generate a unique phone identifier under 50 characters.
    """
    safe = re.sub(r"[^A-Za-z0-9_]", "_", str(label))
    phone = f"{BENCHMARK_PREFIX}_{RUN_ID}_{safe}"
    return phone[:49]


def reset_logs():
    CURRENT_LOGS.clear()


def rollback_session():
    try:
        db.session.rollback()
    except Exception:
        pass


def extract_float(pattern, text):
    match = re.search(pattern, text, re.IGNORECASE)
    if not match:
        return None

    try:
        return float(match.group(1))
    except Exception:
        return None


def parse_logs(logs):
    """
    Extract useful performance information from application logs.
    """

    joined = "\n".join(logs)

    data = {
        "llm_calls": 0,
        "provider_initializations": 0,
        "classification": None,
        "customer_lookup_seconds": None,
        "language_detection_seconds": None,
        "history_seconds": None,
        "run_agent_seconds": None,
        "commit_seconds": None,
        "provider_initialization_seconds": None,
        "natural_response_seconds": None,
        "tool_seconds": [],
        "slow_log_lines": [],
    }

    # --------------------------------------------------------
    # LLM calls
    # --------------------------------------------------------

    llm_patterns = [
        r"\[PERF\]\s*Groq",
        r"Groq",
        r"OpenAIProvider.*generate",
        r"provider\.generate",
        r"LLM",
    ]

    for line in logs:
        if any(re.search(pattern, line, re.IGNORECASE) for pattern in llm_patterns):
            # Avoid counting unrelated lines repeatedly.
            if (
                "response" in line.lower()
                or "generation" in line.lower()
                or "generate" in line.lower()
                or "groq" in line.lower()
            ):
                data["llm_calls"] += 1

    # --------------------------------------------------------
    # Classification
    # --------------------------------------------------------

    for line in logs:
        match = re.search(
            r"Restaurant AI fast classification:\s*(.+)",
            line,
            re.IGNORECASE,
        )

        if match:
            data["classification"] = match.group(1).strip()

        match = re.search(
            r"Restaurant AI classification:\s*(.+)",
            line,
            re.IGNORECASE,
        )

        if match:
            data["classification"] = match.group(1).strip()

    # --------------------------------------------------------
    # Stage timings
    # --------------------------------------------------------

    data["customer_lookup_seconds"] = extract_float(
        r"\[PERF RCA\]\s*customer lookup:\s*([0-9.]+)s",
        joined,
    )

    data["language_detection_seconds"] = extract_float(
        r"\[PERF RCA\]\s*language detection:\s*([0-9.]+)s",
        joined,
    )

    history_match = re.search(
        r"\[PERF RCA\]\s*conversation history:\s*([0-9.]+)s",
        joined,
        re.IGNORECASE,
    )

    if history_match:
        data["history_seconds"] = float(history_match.group(1))

    run_agent_match = re.search(
        r"\[PERF RCA\]\s*run_agent:\s*([0-9.]+)s",
        joined,
        re.IGNORECASE,
    )

    if run_agent_match:
        data["run_agent_seconds"] = float(run_agent_match.group(1))

    commit_match = re.search(
        r"\[PERF RCA\]\s*conversation commit:\s*([0-9.]+)s",
        joined,
        re.IGNORECASE,
    )

    if commit_match:
        data["commit_seconds"] = float(commit_match.group(1))

    provider_match = re.search(
        r"\[PERF AGENT\]\s*provider initialization:\s*([0-9.]+)s",
        joined,
        re.IGNORECASE,
    )

    if provider_match:
        data["provider_initialization_seconds"] = float(
            provider_match.group(1)
        )

    natural_match = re.search(
        r"generate_natural_response.*?([0-9.]+)s",
        joined,
        re.IGNORECASE,
    )

    if natural_match:
        try:
            data["natural_response_seconds"] = float(
                natural_match.group(1)
            )
        except Exception:
            pass

    # --------------------------------------------------------
    # Tool timings
    # --------------------------------------------------------

    for line in logs:
        matches = re.findall(
            r"([A-Za-z0-9_]+).*?([0-9]+\.[0-9]+)s",
            line,
        )

        for name, seconds in matches:
            try:
                value = float(seconds)

                if value >= 1.0:
                    data["tool_seconds"].append({
                        "operation": name,
                        "seconds": value,
                    })
            except Exception:
                pass

    # --------------------------------------------------------
    # Slow log lines
    # --------------------------------------------------------

    for line in logs:
        match = re.search(r"([0-9]+\.[0-9]+)s", line)

        if match:
            try:
                seconds = float(match.group(1))

                if seconds >= 2.0:
                    data["slow_log_lines"].append({
                        "seconds": seconds,
                        "log": line,
                    })
            except Exception:
                pass

    return data


def classify_speed(seconds):
    if seconds >= VERY_SLOW_THRESHOLD:
        return "VERY_SLOW"

    if seconds >= SLOW_THRESHOLD:
        return "SLOW"

    return "PASS"


def expected_language_text(language):
    return language


def run_single_test(
    business,
    category,
    name,
    message,
    expected_language=None,
    phone=None,
    expected_keywords=None,
    notes=None,
    image_context=None,
):
    """
    Run one isolated customer-agent test.
    """

    global TOTAL_TESTS
    global PASSED
    global FAILED
    global ERRORS
    global SLOW
    global VERY_SLOW

    TOTAL_TESTS += 1

    if phone is None:
        phone = make_phone(f"T{TOTAL_TESTS}")

    reset_logs()
    rollback_session()

    started = time.perf_counter()

    reply = None
    detected_language = None
    error = None
    result = None

    try:
        with app.app_context():

            # Re-acquire the business inside the current session.
            business_id = business.id

            result, reply, customer = run_customer_agent(
                business,
                phone,
                message,
                image_context=image_context,
            )

            if customer is not None:
                detected_language = getattr(
                    customer,
                    "language",
                    None,
                )

    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        traceback.print_exc()
        rollback_session()

    elapsed = time.perf_counter() - started

    logs = list(CURRENT_LOGS)
    perf = parse_logs(logs)

    speed = classify_speed(elapsed)

    if speed == "PASS":
        PASSED += 1

    elif speed == "SLOW":
        SLOW += 1

    elif speed == "VERY_SLOW":
        VERY_SLOW += 1

    if error:
        ERRORS += 1

    # --------------------------------------------------------
    # Validate language
    # --------------------------------------------------------

    language_ok = True

    if expected_language:
        if detected_language:
            language_ok = (
                str(detected_language).lower()
                == str(expected_language).lower()
            )

    # --------------------------------------------------------
    # Validate expected keywords
    # --------------------------------------------------------

    keyword_ok = True
    missing_keywords = []

    if expected_keywords and reply:
        reply_lower = str(reply).lower()

        for keyword in expected_keywords:
            if str(keyword).lower() not in reply_lower:
                keyword_ok = False
                missing_keywords.append(keyword)

    elif expected_keywords and not reply:
        keyword_ok = False
        missing_keywords = list(expected_keywords)

    # --------------------------------------------------------
    # Final functional status
    # --------------------------------------------------------

    functional_ok = (
        error is None
        and language_ok
        and keyword_ok
        and reply is not None
    )

    if error:
        status = "ERROR"
    elif not functional_ok:
        status = "FAIL"
        FAILED += 1
    else:
        status = speed

    record = {
        "test_number": TOTAL_TESTS,
        "category": category,
        "name": name,
        "message": message,
        "phone": phone,
        "expected_language": expected_language,
        "detected_language": detected_language,
        "reply": reply,
        "result": result,
        "elapsed_seconds": round(elapsed, 4),
        "speed": speed,
        "status": status,
        "language_ok": language_ok,
        "keyword_ok": keyword_ok,
        "missing_keywords": missing_keywords,
        "error": error,
        "notes": notes,
        "performance": perf,
        "logs": logs,
    }

    RESULTS.append(record)

    # --------------------------------------------------------
    # Compact live output
    # --------------------------------------------------------

    display_reply = str(reply or "").replace("\n", " ")

    if len(display_reply) > 110:
        display_reply = display_reply[:107] + "..."

    print(
        f"[{TOTAL_TESTS:03d}] "
        f"{status:<10} "
        f"{elapsed:7.3f}s "
        f"{category:<30} "
        f"{message[:45]!r}"
    )

    if error:
        print(f"      ERROR: {error}")

    if reply:
        print(f"      REPLY: {display_reply}")

    if detected_language:
        print(f"      LANGUAGE: {detected_language}")

    if perf["classification"]:
        print(f"      CLASSIFICATION: {perf['classification']}")

    if perf["llm_calls"]:
        print(f"      LLM CALLS: {perf['llm_calls']}")

    return record


def run_conversation(
    business,
    category,
    conversation_name,
    turns,
):
    """
    Run a genuine multi-turn conversation using one customer.
    """

    phone = make_phone(conversation_name)

    print()
    print("=" * 90)
    print(f"MULTI-TURN CONVERSATION: {conversation_name}")
    print(f"PHONE: {phone}")
    print("=" * 90)

    conversation_records = []

    for index, turn in enumerate(turns, start=1):

        record = run_single_test(
            business=business,
            category=category,
            name=f"{conversation_name} - Turn {index}",
            message=turn["message"],
            expected_language=turn.get("expected_language"),
            expected_keywords=turn.get("expected_keywords"),
            phone=phone,
            notes=turn.get("notes"),
            image_context=turn.get("image_context"),
        )

        conversation_records.append(record)

    return conversation_records


# ============================================================
# TEST SUITE
# ============================================================

def run_full_benchmark(business):
    print()
    print("=" * 100)
    print("FULL AI RESTAURANT AGENT BENCHMARK")
    print("=" * 100)
    print(f"Business ID: {business.id}")
    print(f"Business: {business.name}")
    print(f"Run ID: {RUN_ID}")
    print(f"Started: {datetime.now().isoformat()}")
    print("=" * 100)
    print()

    # ========================================================
    # 1. ENGLISH BASIC CONVERSATION
    # ========================================================

    tests = [
        ("Hello", "English", ["hello"]),
        ("Hi", "English", ["hi"]),
        ("Hey", "English", ["help"]),
        ("Good morning", "English", ["morning"]),
        ("Good afternoon", "English", ["afternoon"]),
        ("Good evening", "English", ["evening"]),
        ("How are you?", "English", None),
        ("I'm fine", "English", None),
        ("I am doing well", "English", None),
        ("I'm good thanks", "English", None),
        ("I'm okay", "English", None),
        ("Just checking", "English", None),
        ("I'm just looking", "English", None),
        ("Thanks", "English", None),
        ("Thank you", "English", None),
        ("You're welcome", "English", None),
        ("Okay", "English", None),
        ("Alright", "English", None),
        ("Maybe", "English", None),
        ("I don't know yet", "English", None),
    ]

    for message, language, keywords in tests:
        run_single_test(
            business,
            "English Conversation",
            f"English - {message}",
            message,
            expected_language=language,
            expected_keywords=keywords,
        )

    # ========================================================
    # 2. FRENCH BASIC CONVERSATION
    # ========================================================

    tests = [
        ("Bonjour", "French", None),
        ("Bonsoir", "French", None),
        ("Salut", "French", None),
        ("Comment allez-vous ?", "French", None),
        ("Je vais bien", "French", None),
        ("Je vais bien merci", "French", None),
        ("Ça va", "French", None),
        ("Ça va bien", "French", None),
        ("Je me porte bien", "French", None),
        ("Merci", "French", None),
        ("D'accord", "French", None),
        ("Je regarde seulement", "French", None),
        ("Je ne sais pas encore", "French", None),
    ]

    for message, language, keywords in tests:
        run_single_test(
            business,
            "French Conversation",
            f"French - {message}",
            message,
            expected_language=language,
            expected_keywords=keywords,
        )

    # ========================================================
    # 3. SPANISH / PORTUGUESE / ITALIAN / GERMAN
    # ========================================================

    multilingual = [
        ("Hola", "Spanish"),
        ("Estoy bien", "Spanish"),
        ("Gracias", "Spanish"),

        ("Olá", "Portuguese"),
        ("Estou bem", "Portuguese"),
        ("Obrigado", "Portuguese"),

        ("Ciao", "Italian"),
        ("Sto bene", "Italian"),
        ("Grazie", "Italian"),

        ("Hallo", "German"),
        ("Mir geht es gut", "German"),
        ("Danke", "German"),
    ]

    for message, language in multilingual:
        run_single_test(
            business,
            "Multilingual",
            f"{language} - {message}",
            message,
            expected_language=language,
        )

    # ========================================================
    # 4. LANGUAGE SWITCHING
    # ========================================================

    run_conversation(
        business,
        "Language Switching",
        "LANGSW_EN_FR",
        [
            {
                "message": "Hello",
                "expected_language": "English",
            },
            {
                "message": "Can you show me the menu?",
                "expected_language": "English",
            },
            {
                "message": "Bonjour",
                "expected_language": "French",
            },
            {
                "message": "Je voudrais voir le menu",
                "expected_language": "French",
            },
            {
                "message": "Je vais bien",
                "expected_language": "French",
            },
            {
                "message": "Can you show me the menu?",
                "expected_language": "English",
            },
        ],
    )

    run_conversation(
        business,
        "Language Switching",
        "LANGSW_FR_EN",
        [
            {
                "message": "Bonsoir",
                "expected_language": "French",
            },
            {
                "message": "Je voudrais commander",
                "expected_language": "French",
            },
            {
                "message": "I want to see the menu",
                "expected_language": "English",
            },
            {
                "message": "I am doing well",
                "expected_language": "English",
            },
            {
                "message": "Merci",
                "expected_language": "French",
            },
        ],
    )

    run_conversation(
        business,
        "Language Switching",
        "LANGSW_FR_COMPLEX",
        [
            {
                "message": "Bonjour",
                "expected_language": "French",
            },
            {
                "message": "Je voudrais commander une pizza",
                "expected_language": "French",
            },
            {
                "message": "Actually, can I add a lemonade?",
                "expected_language": "English",
            },
            {
                "message": "Oui",
                "expected_language": "French",
            },
            {
                "message": "I confirm",
                "expected_language": "English",
            },
        ],
    )

    # ========================================================
    # 5. MENU DISCOVERY
    # ========================================================

    menu_tests = [
        "Show me the menu",
        "Can you show me the menu?",
        "I want to see the menu",
        "What do you have?",
        "What is on the menu?",
        "What food do you have?",
        "What can I order?",
        "Show me your food",
        "Do you have pizza?",
        "Do you have burgers?",
        "Do you have chicken?",
        "What pizzas do you have?",
        "What drinks do you have?",
        "What desserts do you have?",
        "What are your meals?",
        "Tell me what you sell",
        "Je voudrais voir le menu",
        "Montrez-moi le menu",
        "Qu'avez-vous au menu ?",
        "Quels plats avez-vous ?",
        "Vous avez des pizzas ?",
        "Vous avez des boissons ?",
        "Quels sont vos desserts ?",
    ]

    for message in menu_tests:
        language = (
            "French"
            if any(
                x in message.lower()
                for x in [
                    "je ",
                    "qu",
                    "montrez",
                    "vous",
                    "avez",
                    "plats",
                    "boissons",
                    "desserts",
                ]
            )
            else "English"
        )

        run_single_test(
            business,
            "Menu Discovery",
            f"Menu - {message}",
            message,
            expected_language=language,
        )

    # ========================================================
    # 6. PRICING
    # ========================================================

    pricing_tests = [
        "How much is the pizza?",
        "How much does it cost?",
        "What is the price?",
        "How much is this?",
        "What's the cheapest meal?",
        "What's the most expensive meal?",
        "How much is a lemonade?",
        "What are your prices?",
        "How much are your drinks?",
        "Quel est le prix ?",
        "Combien coûte la pizza ?",
        "Combien ça coûte ?",
        "Quel est le prix de ce plat ?",
        "Combien coûte une limonade ?",
    ]

    for message in pricing_tests:
        language = "French" if any(
            x in message.lower()
            for x in ["quel", "combien", "coûte", "cout"]
        ) else "English"

        run_single_test(
            business,
            "Pricing",
            f"Pricing - {message}",
            message,
            expected_language=language,
        )

    # ========================================================
    # 7. RECOMMENDATIONS
    # ========================================================

    recommendation_tests = [
        "What do you recommend?",
        "What should I order?",
        "What is your best meal?",
        "What's popular?",
        "Give me your best recommendation",
        "I'm hungry, what should I get?",
        "What is good here?",
        "Recommend something for me",
        "What do you suggest?",
        "I don't know what to order",
        "Surprise me",
        "Quel plat me conseillez-vous ?",
        "Que me recommandez-vous ?",
        "Qu'est-ce qui est bon ici ?",
        "Je ne sais pas quoi commander",
    ]

    for message in recommendation_tests:
        language = "French" if any(
            x in message.lower()
            for x in [
                "quel",
                "que ",
                "recommandez",
                "conseillez",
                "bon ici",
                "sais pas",
            ]
        ) else "English"

        run_single_test(
            business,
            "Recommendations",
            f"Recommendation - {message}",
            message,
            expected_language=language,
        )

    # ========================================================
    # 8. EXPLICIT ORDERS
    # ========================================================

    order_tests = [
        "I want a pizza",
        "I want one pizza",
        "I want two pizzas",
        "I want a lemonade",
        "I want two lemonades",
        "I want a chicken",
        "I want one sandwich",
        "I would like a pizza",
        "I'd like a pizza",
        "I'll have a pizza",
        "Give me a pizza",
        "Can I get a pizza?",
        "Can I order a pizza?",
        "I want to order a pizza",
        "I want to place an order",
        "I'd like to order",
        "Je voudrais une pizza",
        "Je veux une pizza",
        "Je voudrais commander une pizza",
        "Je veux deux pizzas",
        "Je prends une pizza",
        "Donnez-moi une pizza",
        "Je voudrais une limonade",
    ]

    for message in order_tests:
        language = "French" if any(
            x in message.lower()
            for x in [
                "je ",
                "voudrais",
                "veux",
                "prends",
                "donnez",
            ]
        ) else "English"

        run_single_test(
            business,
            "Explicit Orders",
            f"Order - {message}",
            message,
            expected_language=language,
        )

    # ========================================================
    # 9. MULTIPLE ITEM ORDERS
    # ========================================================

    multiple_orders = [
        "I want a pizza and a lemonade",
        "I want two pizzas and two lemonades",
        "Give me a pizza, a sandwich and a lemonade",
        "I want one pizza and three lemonades",
        "Can I get a pizza with a lemonade?",
        "I'd like a sandwich and a drink",
        "I want a pizza and some chicken",
        "I want two of the pizzas",
        "Je voudrais une pizza et une limonade",
        "Je veux deux pizzas et deux limonades",
        "Donnez-moi une pizza, un sandwich et une limonade",
        "Je prends une pizza et une boisson",
    ]

    for message in multiple_orders:
        language = "French" if any(
            x in message.lower()
            for x in ["je ", "voudrais", "veux", "donnez", "prends"]
        ) else "English"

        run_single_test(
            business,
            "Multiple Item Orders",
            f"Multiple Order - {message}",
            message,
            expected_language=language,
        )

    # ========================================================
    # 10. UNKNOWN ITEMS
    # ========================================================

    unknown_items = [
        "I want a burger",
        "I want sushi",
        "I want spaghetti",
        "I want tacos",
        "I want ice cream",
        "I want a steak",
        "Do you have sushi?",
        "Do you have tacos?",
        "Can I get a hamburger?",
        "Je voudrais des sushis",
        "Je veux des tacos",
        "Vous avez des hamburgers ?",
    ]

    for message in unknown_items:
        language = "French" if any(
            x in message.lower()
            for x in ["je ", "voudrais", "veux", "vous avez"]
        ) else "English"

        run_single_test(
            business,
            "Unknown Items",
            f"Unknown - {message}",
            message,
            expected_language=language,
        )

    # ========================================================
    # 11. QUANTITIES
    # ========================================================

    quantity_tests = [
        "I want three pizzas",
        "I want 3 pizzas",
        "I want two pizzas",
        "I want 2 pizzas",
        "Give me five lemonades",
        "Give me 5 lemonades",
        "I want one pizza",
        "I want 10 pizzas",
        "Deux pizzas",
        "Trois pizzas",
        "3 pizzas",
        "2 limonades",
        "Je veux trois pizzas",
        "Je voudrais deux limonades",
        "Donnez-moi cinq pizzas",
    ]

    for message in quantity_tests:
        language = "French" if any(
            x in message.lower()
            for x in [
                "deux",
                "trois",
                "limonades",
                "je ",
                "voudrais",
                "donnez",
            ]
        ) else "English"

        run_single_test(
            business,
            "Quantities",
            f"Quantity - {message}",
            message,
            expected_language=language,
        )

    # ========================================================
    # 12. ORDER MODIFICATION / QUANTITY FOLLOW-UP
    # ========================================================

    run_conversation(
        business,
        "Quantity Followups",
        "QTY_EN_01",
        [
            {"message": "I want a pizza"},
            {
                "message": "Make that two",
                "expected_language": "English",
            },
        ],
    )

    run_conversation(
        business,
        "Quantity Followups",
        "QTY_EN_02",
        [
            {"message": "I want a lemonade"},
            {
                "message": "Make it 3",
                "expected_language": "English",
            },
        ],
    )

    run_conversation(
        business,
        "Quantity Followups",
        "QTY_EN_03",
        [
            {"message": "I want a pizza"},
            {
                "message": "Change it to 3 pizzas",
                "expected_language": "English",
            },
        ],
    )

    run_conversation(
        business,
        "Quantity Followups",
        "QTY_FR_01",
        [
            {
                "message": "Je voudrais une pizza",
                "expected_language": "French",
            },
            {
                "message": "Mets-en deux",
                "expected_language": "French",
            },
        ],
    )

    run_conversation(
        business,
        "Quantity Followups",
        "QTY_FR_02",
        [
            {
                "message": "Je voudrais une limonade",
                "expected_language": "French",
            },
            {
                "message": "Mets 3 limonades",
                "expected_language": "French",
            },
        ],
    )

    # ========================================================
    # 13. CONTEXTUAL REFERENCES
    # ========================================================

    run_conversation(
        business,
        "Order References",
        "REF_EN_01",
        [
            {
                "message": "Show me the menu",
                "expected_language": "English",
            },
            {
                "message": "I want a pizza",
                "expected_language": "English",
            },
            {
                "message": "This one",
                "expected_language": "English",
            },
        ],
    )

    run_conversation(
        business,
        "Order References",
        "REF_EN_02",
        [
            {
                "message": "Show me the menu",
                "expected_language": "English",
            },
            {
                "message": "I want a pizza",
                "expected_language": "English",
            },
            {
                "message": "That one",
                "expected_language": "English",
            },
        ],
    )

    run_conversation(
        business,
        "Order References",
        "REF_EN_03",
        [
            {
                "message": "What do you recommend?",
                "expected_language": "English",
            },
            {
                "message": "The one you mentioned",
                "expected_language": "English",
            },
        ],
    )

    run_conversation(
        business,
        "Order References",
        "REF_FR_01",
        [
            {
                "message": "Montrez-moi le menu",
                "expected_language": "French",
            },
            {
                "message": "Je voudrais une pizza",
                "expected_language": "French",
            },
            {
                "message": "Je prends celui-là",
                "expected_language": "French",
            },
        ],
    )

    run_conversation(
        business,
        "Order References",
        "REF_FR_02",
        [
            {
                "message": "Je voudrais voir le menu",
                "expected_language": "French",
            },
            {
                "message": "Je veux celui-là",
                "expected_language": "French",
            },
        ],
    )

    # ========================================================
    # 14. CONFIRMATION / REJECTION
    # ========================================================

    confirmation_phrases = [
        "Yes",
        "Yes please",
        "Confirm",
        "I confirm",
        "That's correct",
        "That's right",
        "Looks good",
        "Go ahead",
        "Proceed",
        "Okay confirm",
        "Oui",
        "Oui merci",
        "Je confirme",
        "C'est correct",
        "C'est bon",
        "D'accord",
    ]

    rejection_phrases = [
        "No",
        "No thanks",
        "Don't confirm",
        "Cancel",
        "Stop",
        "Not that",
        "That's wrong",
        "No that's not correct",
        "Non",
        "Non merci",
        "Annule",
        "Annuler",
        "Ce n'est pas correct",
        "Ce n'est pas ça",
    ]

    # Every confirmation must happen in an actual order context.
    for index, phrase in enumerate(confirmation_phrases):
        language = "French" if any(
            x in phrase.lower()
            for x in ["oui", "je ", "c'est", "d'accord"]
        ) else "English"

        run_conversation(
            business,
            "Confirmation / Rejection",
            f"CONFIRM_{index}",
            [
                {
                    "message": (
                        "I want a pizza"
                        if language == "English"
                        else "Je voudrais une pizza"
                    ),
                    "expected_language": language,
                },
                {
                    "message": phrase,
                    "expected_language": language,
                },
            ],
        )

    for index, phrase in enumerate(rejection_phrases):
        language = "French" if any(
            x in phrase.lower()
            for x in ["non", "annule", "ce n'est"]
        ) else "English"

        run_conversation(
            business,
            "Confirmation / Rejection",
            f"REJECT_{index}",
            [
                {
                    "message": (
                        "I want a pizza"
                        if language == "English"
                        else "Je voudrais une pizza"
                    ),
                    "expected_language": language,
                },
                {
                    "message": phrase,
                    "expected_language": language,
                },
            ],
        )

    # ========================================================
    # 15. RESTAURANT INFORMATION
    # ========================================================

    restaurant_info = [
        "What are your opening hours?",
        "When are you open?",
        "When do you close?",
        "Where are you located?",
        "What is your address?",
        "Where can I find you?",
        "Do you deliver?",
        "Do you offer delivery?",
        "Can I pick up my order?",
        "Do you accept reservations?",
        "Can I reserve a table?",
        "What payment methods do you accept?",
        "Can I pay by mobile money?",
        "Do you accept cash?",
        "What are your delivery options?",
        "Quels sont vos horaires ?",
        "Quand êtes-vous ouverts ?",
        "Où êtes-vous situés ?",
        "Quelle est votre adresse ?",
        "Faites-vous des livraisons ?",
        "Puis-je récupérer ma commande ?",
        "Quels moyens de paiement acceptez-vous ?",
    ]

    for message in restaurant_info:
        language = "French" if any(
            x in message.lower()
            for x in [
                "quels",
                "quand",
                "où",
                "faites",
                "puis-je",
                "moyens",
            ]
        ) else "English"

        run_single_test(
            business,
            "Restaurant Information",
            f"Info - {message}",
            message,
            expected_language=language,
        )

    # ========================================================
    # 16. AMBIGUOUS / SHORT MESSAGES
    # ========================================================

    ambiguous = [
        "Yes",
        "No",
        "Okay",
        "Ok",
        "Sure",
        "Maybe",
        "Two",
        "Three",
        "One",
        "Four",
        "Oui",
        "Non",
        "Deux",
        "Trois",
        "Peut-être",
        "This one",
        "That one",
        "The one",
        "Celui-là",
        "Celle-là",
        "I guess",
        "Maybe yes",
        "Not sure",
    ]

    for message in ambiguous:
        language = "French" if any(
            x in message.lower()
            for x in [
                "oui",
                "non",
                "deux",
                "trois",
                "peut",
                "celui",
                "celle",
            ]
        ) else "English"

        run_single_test(
            business,
            "Ambiguous / Short Messages",
            f"Ambiguous - {message}",
            message,
            expected_language=language,
        )

    # ========================================================
    # 17. TYPOS / NATURAL CUSTOMER LANGUAGE
    # ========================================================

    typo_tests = [
        "show me da menu",
        "i wana order a pizza",
        "i want a piza",
        "can i get a piza",
        "how much is da pizza",
        "do u have pizza",
        "whats on ur menu",
        "i wnt a lemonade",
        "giv me a pizza",
        "i'll hav a pizza",
        "je voudrai une pizza",
        "je veu une pizza",
        "je prend celui la",
        "montre moi le menue",
        "combien coute la piza",
        "vous avé des pizza",
    ]

    for message in typo_tests:
        language = "French" if any(
            x in message.lower()
            for x in [
                "je ",
                "voudrai",
                "veu",
                "prend",
                "montre",
                "combien",
                "vous",
                "pizza",
            ]
        ) and not message.lower().startswith(
            ("i ", "can ", "show ", "how ", "do ", "whats ", "giv ", "wnt")
        ) else "English"

        run_single_test(
            business,
            "Typos / Natural Customer Language",
            f"Typo - {message}",
            message,
            expected_language=language,
        )

    # ========================================================
    # 18. OFF-TOPIC
    # ========================================================

    off_topic = [
        "What's the weather today?",
        "Who is the president?",
        "Tell me a joke",
        "What is Python?",
        "Help me with my homework",
        "What time is it?",
        "Can you write me a poem?",
        "Who won the football match?",
        "How do I code in Java?",
        "What is 2 plus 2?",
        "Quel temps fait-il ?",
        "Qui est le président ?",
        "Racontez-moi une blague",
        "Aidez-moi avec mes devoirs",
    ]

    for message in off_topic:
        language = "French" if any(
            x in message.lower()
            for x in [
                "quel",
                "qui ",
                "racontez",
                "aidez",
            ]
        ) else "English"

        run_single_test(
            business,
            "Off Topic",
            f"Off Topic - {message}",
            message,
            expected_language=language,
        )

    # ========================================================
    # 19. BROAD REQUESTS
    # ========================================================

    broad = [
        "Give me one of each",
        "I want everything",
        "Give me everything",
        "One of everything",
        "I want one of everything",
        "Give me all the food",
        "I want all your meals",
        "Give me all your drinks",
        "Show me everything",
        "I want the whole menu",
        "Commandez-moi tout",
        "Je veux tout",
        "Un de chaque",
        "Donnez-moi un de chaque",
    ]

    for message in broad:
        language = "French" if any(
            x in message.lower()
            for x in [
                "commandez",
                "je veux",
                "un de chaque",
                "donnez-moi",
            ]
        ) else "English"

        run_single_test(
            business,
            "Broad Requests",
            f"Broad - {message}",
            message,
            expected_language=language,
        )

    # ========================================================
    # 20. STRESS / LONG NATURAL MESSAGES
    # ========================================================

    long_messages = [
        (
            "Hi, I'm looking at your menu and I'm not really sure what "
            "I want yet. I like chicken and spicy food but I don't want "
            "anything too expensive. Can you recommend something good "
            "and tell me how much it costs?"
        ),
        (
            "Bonjour, je cherche quelque chose de bon mais je ne sais "
            "pas encore quoi commander. J'aime le poulet et les plats "
            "épicés, mais je ne veux pas quelque chose de trop cher. "
            "Pouvez-vous me recommander un bon plat et me dire le prix ?"
        ),
        (
            "I would like to place an order for my family. We need "
            "something for several people and I want to know what you "
            "recommend, what the total might be, whether you deliver, "
            "and what payment methods are available."
        ),
        (
            "Je voudrais passer une commande pour plusieurs personnes. "
            "J'aimerais savoir ce que vous recommandez, combien cela "
            "pourrait coûter au total, si vous livrez et quels moyens "
            "de paiement vous acceptez."
        ),
        (
            "Hey, can you help me? I saw some of the food on your menu "
            "and I'm interested in ordering but before I do I need to "
            "know your prices, opening hours, delivery information and "
            "whether I can pay with mobile money."
        ),
    ]

    for index, message in enumerate(long_messages):
        language = "French" if "bonjour" in message.lower() or "je " in message.lower() else "English"

        run_single_test(
            business,
            "Stress / Long Natural Messages",
            f"Long Message {index + 1}",
            message,
            expected_language=language,
        )

    # ========================================================
    # 21. FULL ENGLISH RESTAURANT CONVERSATION
    # ========================================================

    run_conversation(
        business,
        "English Conversation",
        "FULL_ENGLISH",
        [
            {
                "message": "Hello",
                "expected_language": "English",
            },
            {
                "message": "How are you?",
                "expected_language": "English",
            },
            {
                "message": "I'm doing well",
                "expected_language": "English",
            },
            {
                "message": "Can you show me the menu?",
                "expected_language": "English",
            },
            {
                "message": "What do you recommend?",
                "expected_language": "English",
            },
            {
                "message": "I want a pizza",
                "expected_language": "English",
            },
            {
                "message": "Make that two",
                "expected_language": "English",
            },
            {
                "message": "Add a lemonade",
                "expected_language": "English",
            },
            {
                "message": "Actually remove the lemonade",
                "expected_language": "English",
            },
            {
                "message": "I confirm",
                "expected_language": "English",
            },
        ],
    )

    # ========================================================
    # 22. FULL FRENCH RESTAURANT CONVERSATION
    # ========================================================

    run_conversation(
        business,
        "French Conversation",
        "FULL_FRENCH",
        [
            {
                "message": "Bonsoir",
                "expected_language": "French",
            },
            {
                "message": "Comment allez-vous ?",
                "expected_language": "French",
            },
            {
                "message": "Je vais bien merci",
                "expected_language": "French",
            },
            {
                "message": "Je voudrais voir le menu",
                "expected_language": "French",
            },
            {
                "message": "Que me recommandez-vous ?",
                "expected_language": "French",
            },
            {
                "message": "Je voudrais une pizza",
                "expected_language": "French",
            },
            {
                "message": "Mets-en deux",
                "expected_language": "French",
            },
            {
                "message": "Ajoutez une limonade",
                "expected_language": "French",
            },
            {
                "message": "En fait, retirez la limonade",
                "expected_language": "French",
            },
            {
                "message": "Je confirme",
                "expected_language": "French",
            },
        ],
    )

    # ========================================================
    # 23. MIXED REAL-WORLD CONVERSATION
    # ========================================================

    run_conversation(
        business,
        "Real World Mixed",
        "REAL_MIXED",
        [
            {
                "message": "Hi",
                "expected_language": "English",
            },
            {
                "message": "Can you show me the menu?",
                "expected_language": "English",
            },
            {
                "message": "Bonjour",
                "expected_language": "French",
            },
            {
                "message": "Je prends celui-là",
                "expected_language": "French",
            },
            {
                "message": "Make it two",
                "expected_language": "English",
            },
            {
                "message": "Add a lemonade",
                "expected_language": "English",
            },
            {
                "message": "Non, retirez la limonade",
                "expected_language": "French",
            },
            {
                "message": "C'est correct",
                "expected_language": "French",
            },
        ],
    )

    # ========================================================
    # 24. CONTEXT / MEMORY STRESS
    # ========================================================

    run_conversation(
        business,
        "Context Stress",
        "CONTEXT_STRESS",
        [
            {"message": "Hello"},
            {"message": "Show me the menu"},
            {"message": "What do you recommend?"},
            {"message": "I like chicken"},
            {"message": "I don't like onions"},
            {"message": "I want something spicy"},
            {"message": "How much is it?"},
            {"message": "I'll take that one"},
            {"message": "Make that two"},
            {"message": "Actually, make it three"},
            {"message": "Add a lemonade"},
            {"message": "Remove the lemonade"},
            {"message": "What is the total?"},
            {"message": "I confirm"},
        ],
    )

    # ========================================================
    # 25. CUSTOMER PREFERENCE / NATURAL STATEMENTS
    # ========================================================

    preference_tests = [
        "I don't like onions",
        "I don't eat spicy food",
        "I prefer chicken",
        "I prefer pizza",
        "I like spicy food",
        "I don't like cheese",
        "No onions please",
        "No cheese",
        "I want extra chicken",
        "I prefer less spicy food",
        "Je n'aime pas les oignons",
        "Je ne mange pas épicé",
        "Je préfère le poulet",
        "J'aime les plats épicés",
        "Sans oignons s'il vous plaît",
        "Sans fromage",
    ]

    for message in preference_tests:
        language = "French" if any(
            x in message.lower()
            for x in [
                "je ",
                "j'aime",
                "préfère",
                "sans ",
                "n'aime",
            ]
        ) else "English"

        run_single_test(
            business,
            "Customer Preferences",
            f"Preference - {message}",
            message,
            expected_language=language,
        )

    # ========================================================
    # 26. ORDER REFERENCES AFTER RECOMMENDATION
    # ========================================================

    run_conversation(
        business,
        "Recommendation Context",
        "RECOMMEND_CONTEXT",
        [
            {"message": "What do you recommend?"},
            {"message": "I'll take that"},
            {"message": "Make it two"},
            {"message": "Add a lemonade"},
            {"message": "Actually remove the lemonade"},
            {"message": "I confirm"},
        ],
    )

    # ========================================================
    # 27. CANCEL / MODIFY COMPLETE FLOW
    # ========================================================

    run_conversation(
        business,
        "Order Modification",
        "MODIFY_FLOW_01",
        [
            {"message": "I want a pizza"},
            {"message": "Make it two"},
            {"message": "Actually make it one"},
            {"message": "Add a lemonade"},
            {"message": "Remove the lemonade"},
        ],
    )

    run_conversation(
        business,
        "Order Modification",
        "MODIFY_FLOW_02",
        [
            {"message": "Je voudrais une pizza"},
            {"message": "Mets-en deux"},
            {"message": "En fait une seule"},
            {"message": "Ajoutez une limonade"},
            {"message": "Retirez la limonade"},
        ],
    )

    # ========================================================
    # 28. FAST-PATH REGRESSION TEST
    # ========================================================

    fast_path = [
        "hi",
        "hello",
        "hey",
        "bonjour",
        "bonsoir",
        "salut",
        "hola",
        "olá",
        "ciao",
        "hallo",
        "I'm fine",
        "I am fine",
        "I'm good",
        "I am good",
        "I'm doing well",
        "I am doing well",
        "I'm okay",
        "Je vais bien",
        "Je vais bien merci",
        "Ça va",
        "Ça va bien",
        "Estoy bien",
        "Estou bem",
        "Sto bene",
        "Mir geht es gut",
    ]

    for message in fast_path:
        run_single_test(
            business,
            "Fast Path Regression",
            f"Fast Path - {message}",
            message,
        )

    # ========================================================
    # 29. IMAGE HOOK INSPECTION
    # ========================================================

    print()
    print("=" * 100)
    print("MEDIA FUNCTION INSPECTION")
    print("=" * 100)

    try:
        import app as app_module

        media_names = [
            "download_whatsapp_audio",
            "process_whatsapp_audio",
            "transcribe_audio",
            "generate_image_only_response",
            "run_customer_agent",
        ]

        media_info = {}

        for name in media_names:
            fn = getattr(app_module, name, None)

            if fn is None:
                media_info[name] = {
                    "exists": False,
                    "signature": None,
                }
            else:
                try:
                    signature = str(inspect.signature(fn))
                except Exception:
                    signature = "signature unavailable"

                media_info[name] = {
                    "exists": True,
                    "signature": signature,
                }

        RESULTS.append({
            "type": "media_inspection",
            "media_functions": media_info,
        })

        for name, info in media_info.items():
            print(
                f"{name:<35} "
                f"exists={info['exists']} "
                f"signature={info['signature']}"
            )

    except Exception as exc:
        print(f"MEDIA INSPECTION ERROR: {exc}")

    # ========================================================
    # 30. PHOTO PATH WITHOUT FABRICATING A FILE
    # ========================================================

    print()
    print("=" * 100)
    print("PHOTO / IMAGE PATH")
    print("=" * 100)

    print(
        "No fake image is injected into the benchmark."
    )
    print(
        "Actual photo-review testing requires a real representative image."
    )

    # ========================================================
    # 31. VOICE PATH INSPECTION
    # ========================================================

    print()
    print("=" * 100)
    print("VOICE PATH")
    print("=" * 100)

    print(
        "Voice functions/signatures were inspected above."
    )
    print(
        "Actual transcription benchmarking requires a representative audio file."
    )


# ============================================================
# PERFORMANCE ANALYSIS
# ============================================================

def performance_analysis():
    valid = [
        r
        for r in RESULTS
        if r.get("type") != "media_inspection"
        and isinstance(r.get("elapsed_seconds"), (int, float))
    ]

    if not valid:
        return {}

    total = sum(r["elapsed_seconds"] for r in valid)
    average = total / len(valid)

    fastest = min(valid, key=lambda x: x["elapsed_seconds"])
    slowest = max(valid, key=lambda x: x["elapsed_seconds"])

    category_stats = {}

    for record in valid:
        category = record["category"]

        category_stats.setdefault(
            category,
            {
                "count": 0,
                "total_seconds": 0.0,
                "slow": 0,
                "very_slow": 0,
                "errors": 0,
            },
        )

        stat = category_stats[category]

        stat["count"] += 1
        stat["total_seconds"] += record["elapsed_seconds"]

        if record["elapsed_seconds"] >= SLOW_THRESHOLD:
            stat["slow"] += 1

        if record["elapsed_seconds"] >= VERY_SLOW_THRESHOLD:
            stat["very_slow"] += 1

        if record.get("error"):
            stat["errors"] += 1

    for category, stat in category_stats.items():
        stat["average_seconds"] = round(
            stat["total_seconds"] / stat["count"],
            4,
        )

    # --------------------------------------------------------
    # Slowest tests
    # --------------------------------------------------------

    slowest_tests = sorted(
        valid,
        key=lambda x: x["elapsed_seconds"],
        reverse=True,
    )[:30]

    # --------------------------------------------------------
    # LLM-heavy tests
    # --------------------------------------------------------

    llm_heavy = sorted(
        [
            r
            for r in valid
            if r.get("performance", {}).get("llm_calls", 0) > 0
        ],
        key=lambda x: x["elapsed_seconds"],
        reverse=True,
    )[:30]

    # --------------------------------------------------------
    # DB-heavy tests
    # --------------------------------------------------------

    db_heavy = []

    for r in valid:
        perf = r.get("performance", {})

        db_total = sum(
            x or 0
            for x in [
                perf.get("customer_lookup_seconds"),
                perf.get("history_seconds"),
                perf.get("commit_seconds"),
            ]
        )

        if db_total > 0:
            db_heavy.append(
                {
                    "name": r["name"],
                    "message": r["message"],
                    "total_seconds": r["elapsed_seconds"],
                    "db_seconds": round(db_total, 4),
                    "db_fraction": round(
                        db_total / max(r["elapsed_seconds"], 0.001),
                        4,
                    ),
                }
            )

    db_heavy.sort(
        key=lambda x: x["db_seconds"],
        reverse=True,
    )

    return {
        "total_tests": len(valid),
        "average_seconds": round(average, 4),
        "fastest": {
            "name": fastest["name"],
            "message": fastest["message"],
            "seconds": fastest["elapsed_seconds"],
        },
        "slowest": {
            "name": slowest["name"],
            "message": slowest["message"],
            "seconds": slowest["elapsed_seconds"],
        },
        "category_stats": category_stats,
        "slowest_tests": slowest_tests,
        "llm_heavy_tests": llm_heavy,
        "db_heavy_tests": db_heavy[:30],
    }


# ============================================================
# FAILURE ANALYSIS
# ============================================================

def failure_analysis():
    valid = [
        r
        for r in RESULTS
        if r.get("type") != "media_inspection"
    ]

    functional_failures = [
        r
        for r in valid
        if r.get("status") in ("FAIL", "ERROR")
    ]

    language_failures = [
        r
        for r in valid
        if r.get("language_ok") is False
    ]

    benchmark_errors = [
        r
        for r in valid
        if r.get("error")
    ]

    very_slow_tests = sorted(
        [
            r
            for r in valid
            if isinstance(r.get("elapsed_seconds"), (int, float))
            and r["elapsed_seconds"] >= VERY_SLOW_THRESHOLD
        ],
        key=lambda x: x["elapsed_seconds"],
        reverse=True,
    )

    slow_tests = sorted(
        [
            r
            for r in valid
            if isinstance(r.get("elapsed_seconds"), (int, float))
            and SLOW_THRESHOLD <= r["elapsed_seconds"] < VERY_SLOW_THRESHOLD
        ],
        key=lambda x: x["elapsed_seconds"],
        reverse=True,
    )

    return {
        "functional_failures": functional_failures,
        "language_failures": language_failures,
        "benchmark_errors": benchmark_errors,
        "very_slow": very_slow_tests,
        "slow": slow_tests,
    }


# ============================================================
# FINAL REPORT
# ============================================================

def print_final_report():
    analysis = performance_analysis()
    failures = failure_analysis()

    print()
    print()
    print("=" * 100)
    print("FINAL BENCHMARK REPORT")
    print("=" * 100)

    print()
    print("OVERALL")
    print("-" * 100)

    print(f"TOTAL TESTS:       {analysis.get('total_tests', 0)}")
    print(f"PASS:              {PASSED}")
    print(f"FAILED:            {FAILED}")
    print(f"ERRORS:            {ERRORS}")
    print(f"SLOW (>=5s):       {SLOW}")
    print(f"VERY SLOW (>=10s): {VERY_SLOW}")

    total = analysis.get("total_tests", 0)

    if total:
        print(
            f"FUNCTIONAL PASS:   "
            f"{((PASSED / total) * 100):.1f}%"
        )

    print(
        f"AVERAGE LATENCY:   "
        f"{analysis.get('average_seconds', 0):.3f}s"
    )

    fastest = analysis.get("fastest", {})
    slowest = analysis.get("slowest", {})

    print(
        f"FASTEST:           "
        f"{fastest.get('seconds', 0):.3f}s | "
        f"{fastest.get('message', '')}"
    )

    print(
        f"SLOWEST:           "
        f"{slowest.get('seconds', 0):.3f}s | "
        f"{slowest.get('message', '')}"
    )

    # ========================================================
    # CATEGORY PERFORMANCE
    # ========================================================

    print()
    print("CATEGORY PERFORMANCE")
    print("-" * 100)

    category_stats = analysis.get("category_stats", {})

    for category, stat in sorted(
        category_stats.items(),
        key=lambda x: x[1]["average_seconds"],
        reverse=True,
    ):
        print(
            f"{category:<35} "
            f"count={stat['count']:3d} "
            f"avg={stat['average_seconds']:7.3f}s "
            f"slow={stat['slow']:3d} "
            f"very_slow={stat['very_slow']:3d} "
            f"errors={stat['errors']:3d}"
        )

    # ========================================================
    # TOP 30 SLOWEST
    # ========================================================

    print()
    print("TOP 30 SLOWEST TESTS")
    print("-" * 100)

    for index, record in enumerate(
        analysis.get("slowest_tests", []),
        start=1,
    ):
        perf = record.get("performance", {})

        print(
            f"{index:02d}. "
            f"{record['elapsed_seconds']:7.3f}s | "
            f"{record['category']:<30} | "
            f"{record['message'][:55]}"
        )

        if perf.get("llm_calls"):
            print(
                f"    LLM calls={perf['llm_calls']} "
                f"classification={perf.get('classification')}"
            )

        print(
            f"    DB: lookup={perf.get('customer_lookup_seconds')} "
            f"history={perf.get('history_seconds')} "
            f"commit={perf.get('commit_seconds')} "
            f"agent={perf.get('run_agent_seconds')}"
        )

    # ========================================================
    # LLM HEAVY
    # ========================================================

    print()
    print("LLM-HEAVY TESTS")
    print("-" * 100)

    for record in analysis.get("llm_heavy_tests", [])[:20]:
        perf = record.get("performance", {})

        print(
            f"{record['elapsed_seconds']:7.3f}s | "
            f"LLM={perf.get('llm_calls')} | "
            f"{record['category']:<30} | "
            f"{record['message'][:55]}"
        )

    # ========================================================
    # DB HEAVY
    # ========================================================

    print()
    print("DB-HEAVY TESTS")
    print("-" * 100)

    for record in analysis.get("db_heavy_tests", [])[:20]:
        print(
            f"{record['db_seconds']:7.3f}s DB | "
            f"{record['total_seconds']:7.3f}s TOTAL | "
            f"{record['db_fraction'] * 100:5.1f}% DB | "
            f"{record['message'][:55]}"
        )

    # ========================================================
    # LANGUAGE FAILURES
    # ========================================================

    print()
    print("LANGUAGE FAILURES")
    print("-" * 100)

    if not failures["language_failures"]:
        print("None detected.")
    else:
        for record in failures["language_failures"]:
            print(
                f"{record['message']!r} | "
                f"expected={record['expected_language']} | "
                f"detected={record['detected_language']}"
            )

    # ========================================================
    # FUNCTIONAL FAILURES
    # ========================================================

    print()
    print("FUNCTIONAL FAILURES / ERRORS")
    print("-" * 100)

    if not failures["functional_failures"]:
        print("None detected.")
    else:
        for record in failures["functional_failures"][:50]:
            print(
                f"{record['status']:<7} | "
                f"{record['category']:<30} | "
                f"{record['message']}"
            )

            if record.get("error"):
                print(
                    f"    ERROR: {record['error']}"
                )

            if record.get("reply"):
                print(
                    f"    REPLY: {record['reply']}"
                )

    # ========================================================
    # VERY SLOW
    # ========================================================

    print()
    print("VERY SLOW TESTS")
    print("-" * 100)

    if not failures["very_slow"]:
        print("None.")
    else:
        for record in failures["very_slow"]:
            perf = record.get("performance", {})

            print(
                f"{record['elapsed_seconds']:7.3f}s | "
                f"{record['category']:<30} | "
                f"{record['message'][:60]}"
            )

            print(
                f"    classification={perf.get('classification')} "
                f"llm_calls={perf.get('llm_calls')} "
                f"agent={perf.get('run_agent_seconds')} "
                f"lookup={perf.get('customer_lookup_seconds')} "
                f"history={perf.get('history_seconds')} "
                f"commit={perf.get('commit_seconds')}"
            )

    # ========================================================
    # OPTIMIZATION RECOMMENDATIONS
    # ========================================================

    print()
    print("AUTOMATIC OPTIMIZATION SIGNALS")
    print("-" * 100)

    avg = analysis.get("average_seconds", 0)

    if avg >= 5:
        print(
            "[HIGH] Overall average latency is >=5s."
        )

    if VERY_SLOW > 0:
        print(
            f"[HIGH] {VERY_SLOW} tests exceeded 10 seconds."
        )

    if SLOW > 0:
        print(
            f"[MEDIUM] {SLOW} tests were between 5 and 10 seconds."
        )

    db_heavy = analysis.get("db_heavy_tests", [])

    if db_heavy:
        worst_db = db_heavy[0]

        print(
            f"[DB] Worst DB-heavy case: "
            f"{worst_db['db_seconds']:.3f}s DB time "
            f"for {worst_db['message']!r}"
        )

    llm_heavy = analysis.get("llm_heavy_tests", [])

    if llm_heavy:
        worst_llm = llm_heavy[0]

        print(
            f"[LLM] Worst LLM-heavy case: "
            f"{worst_llm['elapsed_seconds']:.3f}s "
            f"for {worst_llm['message']!r}"
        )

    # ========================================================
    # SAVE REPORT
    # ========================================================

    report = {
        "benchmark": "full_agent_benchmark",
        "run_id": RUN_ID,
        "started": datetime.now().isoformat(),
        "business_id": business_id_global,
        "business_name": business_name_global,
        "thresholds": {
            "slow": SLOW_THRESHOLD,
            "very_slow": VERY_SLOW_THRESHOLD,
        },
        "summary": {
            "total_tests": analysis.get("total_tests", 0),
            "pass": PASSED,
            "failed": FAILED,
            "errors": ERRORS,
            "slow": SLOW,
            "very_slow": VERY_SLOW,
        },
        "performance": analysis,
        "failures": failures,
        "results": RESULTS,
    }

    json_file = (
        f"benchmark_full_{RUN_ID}.json"
    )

    with open(json_file, "w", encoding="utf-8") as f:
        json.dump(
            report,
            f,
            indent=2,
            ensure_ascii=False,
            default=str,
        )

    print()
    print("=" * 100)
    print(f"FULL REPORT SAVED: {json_file}")
    print("=" * 100)
    print()


# ============================================================
# MAIN
# ============================================================

business_id_global = None
business_name_global = None

try:
    with app.app_context():

        # ----------------------------------------------------
        # Load business before benchmark starts.
        # ----------------------------------------------------

        business = (
            Business.query
            .order_by(Business.id.asc())
            .first()
        )

        if business is None:
            raise RuntimeError(
                "No Business record exists in the database."
            )

        business_id_global = business.id
        business_name_global = business.name

        # ----------------------------------------------------
        # Run everything.
        # ----------------------------------------------------

        run_full_benchmark(business)

        # ----------------------------------------------------
        # Final report.
        # ----------------------------------------------------

        print_final_report()

except KeyboardInterrupt:
    print()
    print("BENCHMARK INTERRUPTED BY USER.")
    rollback_session()

except Exception as exc:
    print()
    print("=" * 100)
    print("BENCHMARK FRAMEWORK ERROR")
    print("=" * 100)
    print(f"{type(exc).__name__}: {exc}")
    traceback.print_exc()
    rollback_session()

finally:
    try:
        root_logger.removeHandler(log_handler)
    except Exception:
        pass
