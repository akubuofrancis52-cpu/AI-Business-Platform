import time
import json
import traceback
from collections import Counter, defaultdict

from app import app, run_customer_agent
from models.business import Business


# ============================================================
# CONFIGURATION
# ============================================================

BUSINESS_ID = 2

# Dedicated benchmark phone numbers.
# These are deliberately separate from normal customer numbers.
BASE_PHONE = "BENCHMARK_AGENT_2026"

PASS_LATENCY = 3.0
WARN_LATENCY = 5.0


# ============================================================
# TEST CASES
# ============================================================

TEST_GROUPS = {

    "English Conversation": [
        "Hello",
        "Hi",
        "Hey",
        "Good morning",
        "Good afternoon",
        "Good evening",
        "How are you?",
        "I am fine",
        "I am doing well",
        "I'm good",
        "I'm okay",
        "I'm alright",
        "Nice to meet you",
        "Thank you",
        "Thanks",
        "Thanks a lot",
        "You're helpful",
        "Okay",
        "Alright",
        "Got it",
    ],

    "French Conversation": [
        "Bonjour",
        "Bonsoir",
        "Salut",
        "Comment allez-vous ?",
        "Je vais bien",
        "Je vais bien merci",
        "Ça va",
        "Ça va bien",
        "Je me porte bien",
        "Merci",
        "Merci beaucoup",
        "D'accord",
        "Très bien",
        "C'est bon",
        "Parfait",
    ],

    "Language Switching": [
        "Bonjour",
        "Je vais bien",
        "Can you show me the menu?",
        "Merci",
        "I would like a pizza",
        "Je voudrais une limonade",
        "What do you recommend?",
        "Je veux commander",
        "Can you speak English?",
        "Parlez-vous français ?",
        "Show me the menu please",
        "Je voudrais voir le menu",
    ],

    "Menu Discovery": [
        "Show me the menu",
        "Can you show me the menu?",
        "What is on the menu?",
        "What do you have?",
        "What food do you have?",
        "What drinks do you have?",
        "What desserts do you have?",
        "Show me your pizzas",
        "What pizzas do you have?",
        "Do you have sandwiches?",
        "Do you have ice cream?",
        "What are your drinks?",
        "Je voudrais voir le menu",
        "Montrez-moi le menu",
        "Qu'est-ce que vous avez ?",
        "Quels sont vos desserts ?",
        "Quelles pizzas avez-vous ?",
        "Avez-vous des boissons ?",
    ],

    "Pricing": [
        "How much is the lemonade?",
        "How much does the pizza cost?",
        "How much is the shawarma?",
        "What's the price of the club sandwich?",
        "How much is ice cream?",
        "What is your cheapest item?",
        "What is your most expensive item?",
        "How much does everything cost?",
        "Combien coûte la limonade ?",
        "Quel est le prix de la pizza ?",
        "Combien coûte le shawarma ?",
        "Quel est votre article le moins cher ?",
    ],

    "Recommendations": [
        "What do you recommend?",
        "What would you recommend?",
        "What's good here?",
        "What should I order?",
        "Give me a recommendation",
        "I'm hungry, what should I get?",
        "What is your specialty?",
        "What is popular?",
        "Je ne sais pas quoi prendre",
        "Que me conseillez-vous ?",
        "Qu'est-ce que vous recommandez ?",
        "Quel plat me conseillez-vous ?",
    ],

    "Explicit Orders": [
        "I want a lemonade",
        "I want a pizza",
        "I want a shawarma",
        "I want a club sandwich",
        "I want french fries",
        "I want ice cream",
        "I would like a lemonade",
        "Can I get a pizza?",
        "Can I have a shawarma?",
        "I'd like the club sandwich",
        "Je voudrais une limonade",
        "Je voudrais une pizza",
        "Je voudrais un shawarma",
        "Je voudrais un sandwich",
        "Je voudrais des frites",
        "Je voudrais une glace",
    ],

    "Multiple Item Orders": [
        "I want a pizza and a lemonade",
        "I want a shawarma and fries",
        "Give me a pizza, a shawarma and a lemonade",
        "I want two pizzas and one lemonade",
        "I would like two shawarmas and three lemonades",
        "Give me one club sandwich and two lemonades",
        "Je voudrais une pizza et une limonade",
        "Je voudrais un shawarma et des frites",
        "Je voudrais deux pizzas et trois limonades",
        "Je voudrais un sandwich et une glace",
    ],

    "Unknown Items": [
        "I want a burger",
        "I want a hamburger",
        "Do you have burgers?",
        "Can I get a burger?",
        "I want sushi",
        "Do you have sushi?",
        "I want tacos",
        "Do you have pasta?",
        "I want fried chicken",
        "Do you sell steak?",
        "Je voudrais un hamburger",
        "Avez-vous des burgers ?",
        "Je veux des sushis",
        "Avez-vous des tacos ?",
    ],

    "Quantities": [
        "I want two lemonades",
        "I want three lemonades",
        "Give me two pizzas",
        "I want 2 shawarmas",
        "Give me 3 fries",
        "I want four ice creams",
        "Je voudrais deux limonades",
        "Je voudrais trois pizzas",
        "Donnez-moi deux shawarmas",
        "Je veux quatre glaces",
    ],

    "Quantity Followups": [
        "Make it 2",
        "Make that two",
        "Change it to 3",
        "Set it to 4",
        "Make it two lemonades",
        "Change it to 3 pizzas",
        "Set 4 lemonades",
        "Mets 2 limonades",
        "Mets-en 3",
        "Change la quantité à 2",
    ],

    "Order References": [
        "I'll take that one",
        "I'll take that",
        "Give me that one",
        "I want that one",
        "I will take the pizza",
        "I'll have that pizza",
        "Give me the chicken one",
        "The pizza one",
        "That pizza",
        "This one",
        "The one you mentioned",
        "Je prends celui-là",
        "Je veux celui-là",
        "Je prends la pizza",
        "Donnez-moi celui que vous avez recommandé",
    ],

    "Order Modifications": [
        "Remove the lemonade",
        "Remove the pizza",
        "I don't want the fries anymore",
        "Take the shawarma off",
        "Add another lemonade",
        "Add one more pizza",
        "Change the quantity",
        "Make the pizza two",
        "Remove one lemonade",
        "Je ne veux plus la limonade",
        "Enlevez la pizza",
        "Ajoutez une limonade",
        "Ajoutez une pizza",
        "Changez la quantité",
    ],

    "Confirmation / Rejection": [
        "Yes",
        "Yes please",
        "Yeah",
        "That's correct",
        "Confirm",
        "I confirm",
        "Go ahead",
        "Okay confirm it",
        "No",
        "No thanks",
        "Cancel",
        "Never mind",
        "I changed my mind",
        "Don't place it",
        "Oui",
        "Oui merci",
        "Je confirme",
        "C'est correct",
        "Non",
        "Annulez",
        "J'ai changé d'avis",
    ],

    "Restaurant Information": [
        "What time do you open?",
        "What time do you close?",
        "Are you open today?",
        "Where are you located?",
        "What's your address?",
        "How can I contact you?",
        "Do you deliver?",
        "Do you offer delivery?",
        "Can I pick up my order?",
        "Do you accept mobile money?",
        "What payment methods do you accept?",
        "Can I pay by cash?",
        "What services do you offer?",
        "Quels sont vos horaires ?",
        "À quelle heure ouvrez-vous ?",
        "À quelle heure fermez-vous ?",
        "Où êtes-vous situés ?",
        "Faites-vous la livraison ?",
        "Quels moyens de paiement acceptez-vous ?",
    ],

    "Ambiguous / Short Messages": [
        "Yes",
        "No",
        "Okay",
        "Ok",
        "Sure",
        "Maybe",
        "Please",
        "Two",
        "Three",
        "One",
        "Pizza",
        "Lemonade",
        "Shawarma",
        "That one",
        "This one",
        "The first one",
        "The second one",
        "Oui",
        "Non",
        "Deux",
        "Trois",
        "Celui-là",
    ],

    "Typos / Natural Customer Language": [
        "i wnt a pizz",
        "can i get limonade",
        "show me ur menu",
        "wat do u have",
        "i want shwarma",
        "how much is pizzza",
        "je voudrai une pizza",
        "je veu une limonade",
        "montre moi le menue",
        "combien coute la pizaa",
        "avez vous des burger",
    ],

    "Off Topic": [
        "Who is the president?",
        "What is the weather?",
        "Tell me a joke",
        "Write me a poem",
        "What is Python?",
        "Who won the football match?",
        "Can you help me with homework?",
        "What is 2 plus 2?",
        "Explique-moi la programmation",
        "Quel temps fait-il ?",
    ],

    "Broad Requests": [
        "I want everything",
        "I want one of everything",
        "Give me everything",
        "I want all the food",
        "Give me one of each",
        "Je veux tout",
        "Donnez-moi un de chaque",
    ],

    "Stress / Long Natural Messages": [
        "Hi, I'm really hungry and I don't know what to order because this is my first time here. Can you show me the menu and recommend something good?",
        "Bonjour, c'est la première fois que je commande chez vous et je ne sais pas quoi prendre. Pouvez-vous me montrer le menu et me conseiller quelque chose ?",
        "I would like something not too expensive, maybe something filling, and I also need a drink. What would you recommend?",
        "Je voudrais quelque chose de bon et pas trop cher avec une boisson. Qu'est-ce que vous me conseillez ?",
        "Can you tell me what you have, how much everything costs, and whether you deliver before I decide what to order?",
        "Bonjour, je voudrais savoir ce que vous avez, les prix, si vous faites la livraison, et ensuite je déciderai quoi commander.",
    ],
}


# ============================================================
# MULTI-TURN CONVERSATIONS
# ============================================================

CONVERSATIONS = {

    "English Full Conversation": [
        "Hello",
        "How are you?",
        "I'm doing well",
        "Can you show me the menu?",
        "What do you recommend?",
        "I want a pizza",
        "Make that two",
        "Actually, add a lemonade",
        "Make the lemonade two",
        "I don't want the second pizza anymore",
        "Okay, confirm the order",
    ],

    "French Full Conversation": [
        "Bonjour",
        "Comment allez-vous ?",
        "Je vais bien merci",
        "Je voudrais voir le menu",
        "Qu'est-ce que vous me conseillez ?",
        "Je voudrais une pizza",
        "Mets-en deux",
        "Ajoutez une limonade",
        "Mets la limonade à deux",
        "En fait, je ne veux plus la deuxième pizza",
        "Je confirme la commande",
    ],

    "English Context Conversation": [
        "Show me the menu",
        "What do you recommend?",
        "I'll take that one",
        "Make that two",
        "Actually add a lemonade",
        "Remove the lemonade",
        "I'll keep the two pizzas",
    ],

    "French Context Conversation": [
        "Montrez-moi le menu",
        "Que me conseillez-vous ?",
        "Je prends celui-là",
        "Mets-en deux",
        "Ajoutez une limonade",
        "Enlevez la limonade",
        "Je garde les deux pizzas",
    ],

    "Language Switch Conversation": [
        "Bonjour",
        "Je vais bien",
        "Show me the menu",
        "Je voudrais une pizza",
        "Can you recommend a drink?",
        "Oui, une limonade",
        "Actually make that two",
        "Merci",
        "Can you tell me the total?",
    ],
}


# ============================================================
# HELPERS
# ============================================================

def classify_latency(seconds):
    if seconds <= PASS_LATENCY:
        return "PASS"
    if seconds <= WARN_LATENCY:
        return "SLOW"
    return "VERY SLOW"


def safe_text(value):
    if value is None:
        return ""
    return str(value).strip()


# ============================================================
# MAIN BENCHMARK
# ============================================================

with app.app_context():

    business = Business.query.filter_by(id=BUSINESS_ID).first()

    if not business:
        raise SystemExit(
            f"Business {BUSINESS_ID} was not found."
        )

    print("=" * 110)
    print("AI BUSINESS PLATFORM — COMPREHENSIVE AI AGENT STRESS TEST")
    print("=" * 110)
    print(f"Business ID: {BUSINESS_ID}")
    print(f"Business: {business.name}")
    print()

    results = []
    group_stats = defaultdict(list)

    # --------------------------------------------------------
    # INDIVIDUAL TESTS
    # --------------------------------------------------------

    test_number = 0

    for group_name, messages in TEST_GROUPS.items():

        print("\n" + "=" * 110)
        print(f"GROUP: {group_name}")
        print("=" * 110)

        for message in messages:

            test_number += 1

            # Unique phone per isolated test so that one test's
            # conversation history does not contaminate another.
            phone = f"{BASE_PHONE}_{test_number}"

            start = time.perf_counter()

            error = None
            reply = ""
            customer = None

            try:
                result, reply, customer = run_customer_agent(
                    business,
                    phone,
                    message,
                    "Benchmark Customer",
                )

            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                traceback.print_exc()

            elapsed = time.perf_counter() - start

            status = (
                "ERROR"
                if error
                else classify_latency(elapsed)
            )

            record = {
                "number": test_number,
                "group": group_name,
                "message": message,
                "reply": safe_text(reply),
                "latency": round(elapsed, 3),
                "status": status,
                "error": error,
            }

            results.append(record)
            group_stats[group_name].append(record)

            print(
                f"[{status:10}] "
                f"{elapsed:7.3f}s | "
                f"{message}"
            )

            if error:
                print(f"    ERROR: {error}")

            else:
                preview = safe_text(reply).replace("\n", " ")
                if len(preview) > 180:
                    preview = preview[:177] + "..."

                print(f"    REPLY: {preview}")

    # --------------------------------------------------------
    # MULTI-TURN CONVERSATIONS
    # --------------------------------------------------------

    print("\n" + "=" * 110)
    print("MULTI-TURN CONVERSATION TESTS")
    print("=" * 110)

    conversation_results = {}

    for conversation_name, messages in CONVERSATIONS.items():

        print("\n" + "-" * 110)
        print(conversation_name)
        print("-" * 110)

        phone = (
            f"{BASE_PHONE}_CONV_"
            + conversation_name.upper()
            .replace(" ", "_")
        )

        turns = []

        for turn_number, message in enumerate(
            messages,
            start=1,
        ):

            start = time.perf_counter()

            error = None
            reply = ""

            try:
                result, reply, customer = run_customer_agent(
                    business,
                    phone,
                    message,
                    "Benchmark Customer",
                )

            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                traceback.print_exc()

            elapsed = time.perf_counter() - start

            turn = {
                "turn": turn_number,
                "message": message,
                "reply": safe_text(reply),
                "latency": round(elapsed, 3),
                "error": error,
            }

            turns.append(turn)

            status = (
                "ERROR"
                if error
                else classify_latency(elapsed)
            )

            print(
                f"TURN {turn_number:02d} "
                f"[{status:10}] "
                f"{elapsed:7.3f}s"
            )
            print(f"  USER: {message}")
            print(f"  BOT:  {safe_text(reply)}")

        conversation_results[
            conversation_name
        ] = turns

    # --------------------------------------------------------
    # SUMMARY
    # --------------------------------------------------------

    print("\n" + "=" * 110)
    print("BENCHMARK SUMMARY")
    print("=" * 110)

    total = len(results)

    passed = sum(
        1
        for r in results
        if r["status"] == "PASS"
    )

    slow = sum(
        1
        for r in results
        if r["status"] == "SLOW"
    )

    very_slow = sum(
        1
        for r in results
        if r["status"] == "VERY SLOW"
    )

    errors = sum(
        1
        for r in results
        if r["status"] == "ERROR"
    )

    latencies = [
        r["latency"]
        for r in results
        if r["status"] != "ERROR"
    ]

    average = (
        sum(latencies) / len(latencies)
        if latencies
        else 0
    )

    fastest = min(latencies) if latencies else 0
    slowest = max(latencies) if latencies else 0

    print(f"TOTAL TESTS:     {total}")
    print(f"PASS:             {passed}")
    print(f"SLOW:             {slow}")
    print(f"VERY SLOW:        {very_slow}")
    print(f"ERRORS:           {errors}")
    print()
    print(f"PASS RATE:        {(passed / total * 100):.1f}%")
    print(f"AVERAGE LATENCY:  {average:.3f}s")
    print(f"FASTEST:          {fastest:.3f}s")
    print(f"SLOWEST:          {slowest:.3f}s")

    # --------------------------------------------------------
    # GROUP PERFORMANCE
    # --------------------------------------------------------

    print("\n" + "=" * 110)
    print("PER-GROUP PERFORMANCE")
    print("=" * 110)

    for group_name, records in group_stats.items():

        valid = [
            r["latency"]
            for r in records
            if r["status"] != "ERROR"
        ]

        if not valid:
            continue

        avg = sum(valid) / len(valid)

        failures = sum(
            1
            for r in records
            if r["status"] == "ERROR"
        )

        slow_count = sum(
            1
            for r in records
            if r["status"] in (
                "SLOW",
                "VERY SLOW",
            )
        )

        print(
            f"{group_name:35} "
            f"avg={avg:6.3f}s "
            f"slow={slow_count:3d} "
            f"errors={failures:3d}"
        )

    # --------------------------------------------------------
    # SLOWEST TESTS
    # --------------------------------------------------------

    print("\n" + "=" * 110)
    print("TOP 20 SLOWEST REQUESTS")
    print("=" * 110)

    slowest_tests = sorted(
        results,
        key=lambda r: r["latency"],
        reverse=True,
    )[:20]

    for r in slowest_tests:

        print(
            f"{r['latency']:7.3f}s | "
            f"{r['group']:30} | "
            f"{r['message']}"
        )

    # --------------------------------------------------------
    # ERRORS
    # --------------------------------------------------------

    error_results = [
        r for r in results
        if r["error"]
    ]

    print("\n" + "=" * 110)
    print("ERRORS")
    print("=" * 110)

    if not error_results:
        print("No Python/runtime exceptions detected.")

    else:
        for r in error_results:
            print(
                f"#{r['number']} "
                f"{r['group']} "
                f"{r['message']}"
            )
            print(f"  {r['error']}")

    # --------------------------------------------------------
    # SAVE MACHINE-READABLE REPORT
    # --------------------------------------------------------

    report = {
        "business_id": BUSINESS_ID,
        "business_name": business.name,
        "summary": {
            "total": total,
            "passed": passed,
            "slow": slow,
            "very_slow": very_slow,
            "errors": errors,
            "pass_rate": round(
                passed / total * 100,
                2,
            ) if total else 0,
            "average_latency": round(
                average,
                3,
            ),
            "fastest": round(
                fastest,
                3,
            ),
            "slowest": round(
                slowest,
                3,
            ),
        },
        "individual_tests": results,
        "conversations": conversation_results,
    }

    output_file = "agent_stress_test_report.json"

    with open(
        output_file,
        "w",
        encoding="utf-8",
    ) as file:
        json.dump(
            report,
            file,
            ensure_ascii=False,
            indent=2,
        )

    print("\n" + "=" * 110)
    print(f"FULL REPORT SAVED TO: {output_file}")
    print("=" * 110)
