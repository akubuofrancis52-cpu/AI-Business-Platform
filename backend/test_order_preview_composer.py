from services.ai.order_preview_composer import compose_order_preview_lines
from services.ai.agent import (
    _append_item_customization_lines,
    _append_tax_breakdown,
    clean_text,
    translate_order_preview_for_customer,
)


def _callbacks():
    calls = []

    def append_customizations(lines, item, currency, language="English"):
        calls.append(("customizations", item["name"], currency, language))
        for modifier in item.get("modifiers", []):
            lines.append(
                f"  + {modifier['name']} × {modifier.get('quantity', 1)} "
                f"({modifier.get('price', 0):,.0f} {currency})"
            )
        if item.get("special_instructions"):
            label = "Remarque" if language == "French" else "Note"
            lines.append(f"  {label}: {item['special_instructions']}")

    def append_tax(lines, preview, currency, language="English"):
        calls.append(("tax", currency, language))
        if preview.get("tax_enabled"):
            label = "Taxe" if language == "French" else "Tax"
            lines.append(f"{label} ({preview.get('tax_rate', 0)}%): {preview.get('tax_amount', 0):,.0f} {currency}")

    def translate(lines, language, provider=None):
        calls.append(("translate", language, provider))
        return list(lines)

    return calls, append_customizations, append_tax, translate


def _preview():
    return {
        "items": [
            {
                "name": "Chicken Burger",
                "quantity": 2,
                "modifiers": [
                    {"name": "Extra cheese", "quantity": 1, "price": 500},
                ],
                "special_instructions": "No onions",
            },
            "not-a-menu-item-dict",
            {"name": "Fresh Lemonade", "quantity": 1},
        ],
        "total": 7500,
        "tax_enabled": True,
        "tax_rate": 10,
        "tax_amount": 680,
    }


def test_contextual_order_preview_preserves_delivery_pickup_prompt_and_layout():
    calls, append_customizations, append_tax, translate = _callbacks()

    lines = compose_order_preview_lines(
        preview=_preview(),
        currency_symbol="FCFA",
        closing_prompt="Would you like delivery or pickup?",
        language="English",
        clean_text_fn=lambda value: str(value).strip(),
        append_item_customization_lines_fn=append_customizations,
        append_tax_breakdown_fn=append_tax,
        translate_order_preview_fn=translate,
        suggestion="You could also add Mango Juice if you'd like a drink.",
    )

    assert lines == [
        "Your order:",
        "",
        "• *Chicken Burger* × 2",
        "  + Extra cheese × 1 (500 FCFA)",
        "  Note: No onions",
        "• *Fresh Lemonade* × 1",
        "",
        "You could also add Mango Juice if you'd like a drink.",
        "Tax (10%): 680 FCFA",
        "",
        "Total: 7,500 FCFA",
        "",
        "Would you like delivery or pickup?",
    ]
    assert calls == [
        ("customizations", "Chicken Burger", "FCFA", "English"),
        ("customizations", "Fresh Lemonade", "FCFA", "English"),
        ("tax", "FCFA", "English"),
        ("translate", "English", None),
    ]


def test_explicit_order_preview_preserves_confirmation_prompt_without_suggestion():
    calls, append_customizations, append_tax, translate = _callbacks()

    lines = compose_order_preview_lines(
        preview=_preview(),
        currency_symbol="₦",
        closing_prompt="Please confirm your order.",
        language="French",
        clean_text_fn=lambda value: str(value).strip(),
        append_item_customization_lines_fn=append_customizations,
        append_tax_breakdown_fn=append_tax,
        translate_order_preview_fn=translate,
    )

    assert lines[-1] == "Please confirm your order."
    assert "  Remarque: No onions" in lines
    assert "Taxe (10%): 680 ₦" in lines
    assert "You could also add Mango Juice if you'd like a drink." not in lines
    assert "Total: 7,500 ₦" in lines
    assert "  + Extra cheese × 1 (500 ₦)" in lines
    assert ("customizations", "Chicken Burger", "₦", "French") in calls
    assert ("tax", "₦", "French") in calls
    assert calls[-1] == ("translate", "French", None)


def test_order_preview_composer_keeps_empty_item_list_and_custom_closing_prompt():
    calls, append_customizations, append_tax, translate = _callbacks()
    lines = compose_order_preview_lines(
        preview={"items": [], "total": 0},
        currency_symbol="FCFA",
        closing_prompt="Choisissez livraison ou retrait.",
        language="fr-FR",
        clean_text_fn=str,
        append_item_customization_lines_fn=append_customizations,
        append_tax_breakdown_fn=append_tax,
        translate_order_preview_fn=translate,
    )

    assert lines == [
        "Your order:",
        "",
        "",
        "Total: 0 FCFA",
        "",
        "Choisissez livraison ou retrait.",
    ]
    assert calls == [
        ("tax", "FCFA", "French"),
        ("translate", "French", None),
    ]


def test_composer_normalizes_regional_french_alias_before_localizing_lines():
    calls, append_customizations, append_tax, translate = _callbacks()
    lines = compose_order_preview_lines(
        preview=_preview(),
        currency_symbol="FCFA",
        closing_prompt="Souhaitez-vous une livraison ou un retrait ?",
        language="fr-CA",
        clean_text_fn=str,
        append_item_customization_lines_fn=append_customizations,
        append_tax_breakdown_fn=append_tax,
        translate_order_preview_fn=translate,
    )

    assert "  Remarque: No onions" in lines
    assert "Taxe (10%): 680 FCFA" in lines
    assert ("customizations", "Chicken Burger", "FCFA", "French") in calls
    assert ("tax", "FCFA", "French") in calls
    assert calls[-1] == ("translate", "French", None)


def test_real_french_preview_is_consistent_across_header_notes_tax_and_fulfillment():
    lines = compose_order_preview_lines(
        preview={
            "items": [
                {
                    "name": "Chicken Burger",
                    "quantity": 1,
                    "special_instructions": "Sans oignons",
                },
            ],
            "total": 1180,
            "tax_enabled": True,
            "tax_amount": 180,
            "tax_rate": 18,
            "tax_inclusive": False,
            "currency_code": "XOF",
        },
        currency_symbol="FCFA",
        closing_prompt="Souhaitez-vous une livraison ou un retrait ?",
        language="fr-CA",
        clean_text_fn=clean_text,
        append_item_customization_lines_fn=_append_item_customization_lines,
        append_tax_breakdown_fn=_append_tax_breakdown,
        translate_order_preview_fn=translate_order_preview_for_customer,
    )

    assert lines[0] == "Votre commande :"
    assert "  Remarque: Sans oignons" in lines
    assert "Taxe (18%): 180 FCFA" in lines
    assert "Total : 1,180 FCFA" in lines
    assert lines[-1] == "Souhaitez-vous une livraison ou un retrait ?"
    assert not any(line.startswith(("Your order:", "Note:", "Tax (", "Total:")) for line in lines)
