import pytest
from services.ai.agent import classify_message_fast, recommendation_opted_out


def test_modify_intent_routing():
    assert classify_message_fast("Add a Lemonade") == "modify_order"
    assert classify_message_fast("I want to add a Lemonade") == "modify_order"
    assert classify_message_fast("Actually remove the Lemonade") == "modify_order"
    assert classify_message_fast("Remove Lemonade") == "modify_order"
    assert classify_message_fast("Take off the Lemonade") == "modify_order"


def test_order_intent_stays_order():
    assert (
        classify_message_fast(
            "I want a Signature Lebanese Shawarma"
        )
        == "order"
    )


def test_recommendation_opt_out():
    assert recommendation_opted_out("No thanks") is True
    assert recommendation_opted_out("Nothing else") is True
    assert recommendation_opted_out("That's all") is True
    assert recommendation_opted_out("Don't recommend anything") is True
    assert recommendation_opted_out("I want a shawarma") is False

@pytest.mark.parametrize(
    "message",
    [
        "make it two",
        "make that three",
        "make this four",
        "change it to two",
        "change that to three",
        "set it to four",
        "remove that one",
        "remove the second item",
        "take off the first one",
        "mets-en deux",
        "mets le deuxième à trois",
        "supprime le premier",
        "retire celui-là",
    ],
)
def test_conversational_modify_messages_route_to_modify_order(message):
    assert classify_message_fast(message) == "modify_order"


@pytest.mark.parametrize(
    "message",
    [
        "I want a shawarma",
        "Give me two lemonades",
        "I want a Classic Margherita Pizza",
        "Je veux un shawarma",
        "Donne-moi deux limonades",
    ],
)
def test_explicit_food_orders_stay_order_intent(message):
    assert classify_message_fast(message) == "order"


@pytest.mark.parametrize(
    "message",
    [
        # The indefinite article is not a quantity. These were all
        # classified as orders by the explicit-quantity rule, which
        # treated "a"/"an" from NUMBER_WORDS as the number one.
        "i have a question",
        "it was a great meal",
        "is this a restaurant",
        "what is a good dish",
        "give me a call later",
        "can i pay a card",
        "i need a receipt",
    ],
)
def test_article_is_not_order_evidence(message):
    assert classify_message_fast(message) != "order"


@pytest.mark.parametrize(
    "message",
    [
        "i want a refund",
        "i want my money back",
        "you charged me twice",
        "i need a receipt",
        "send me the invoice",
        "how do i pay",
        "i want to pay",
        "can i pay by card",
        "do you take mobile money",
        "can i speak to the manager",
        "call me back",
        "my order was wrong",
        "order never arrived",
        "je veux un remboursement",
        "la facture svp",
        "comment je peux payer",
        "je veux parler a quelqu un",
    ],
)
def test_account_topics_route_to_support_not_order(message):
    assert classify_message_fast(message) == "support"


@pytest.mark.parametrize(
    "message",
    [
        # An explicit order verb plus a concrete item is an order
        # even when this classifier cannot recognise the noun as
        # food. It has no menu; the menu-aware extractor decides
        # whether the item is orderable.
        "i want suya",
        "i want attieke",
        "i want the fried rice",
        "i want a signature lebanese shawarma",
        "i want 2 chicken",
        "donne moi un wrap",
    ],
)
def test_order_verb_with_specific_item_stays_order(message):
    assert classify_message_fast(message) == "order"


@pytest.mark.parametrize(
    "message",
    [
        # An order verb with nothing to order must not be an order.
        "i want to pay now",
        "i wanna pay",
        "i want to cancel",
        "i want to add the fries",
    ],
)
def test_order_verb_without_an_item_is_not_an_order(message):
    assert classify_message_fast(message) != "order"

