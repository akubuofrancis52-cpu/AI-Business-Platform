from services.ai import agent


def test_menu_response_uses_explicit_business_currency_when_item_currency_missing(monkeypatch):
    seen = {}

    def currency_for_business(business_id):
        seen["business_id"] = business_id
        return "XOF"

    monkeypatch.setattr(agent, "_currency_symbol_for_business", currency_for_business)
    monkeypatch.setattr(
        agent,
        "translate_menu_for_customer",
        lambda lines, language, provider=None: lines,
    )

    result = agent.build_menu_response(
        {
            "success": True,
            "results": [
                {"name": "Poulet braisé", "category": "Main", "price": 1500}
            ],
        },
        language="French",
        customer_message="Montre-moi le menu",
        business_id=42,
    )

    assert seen["business_id"] == 42
    assert result["type"] == "response"
    assert "1,500 XOF" in result["message"]
    assert "Poulet braisé" in result["message"]


def test_menu_response_still_uses_currency_from_tool_result(monkeypatch):
    def unexpected_currency_lookup(_business_id):
        raise AssertionError("Configured item currency should avoid a tenant currency lookup")

    monkeypatch.setattr(agent, "_currency_symbol_for_business", unexpected_currency_lookup)
    monkeypatch.setattr(
        agent,
        "translate_menu_for_customer",
        lambda lines, language, provider=None: lines,
    )

    result = agent.build_menu_response(
        {
            "success": True,
            "results": [
                {"name": "Mango Juice", "category": "Drinks", "price": 800, "currency": "FCFA"}
            ],
        },
        business_id=42,
    )

    assert "800 FCFA" in result["message"]
