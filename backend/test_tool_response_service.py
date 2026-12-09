from services.ai.tool_response import compose_tool_response


class CapturingProvider:
    def __init__(self, response="A concise response."):
        self.response = response
        self.prompt = None

    def generate(self, prompt, **kwargs):
        self.prompt = prompt
        return self.response


def _compose(provider=None, *, language="English", tool_result=None):
    return compose_tool_response(
        provider=provider,
        business_id=77,
        phone="+22900000000",
        message="Please help",
        language=language,
        history=[],
        tool_result=tool_result or {},
        clean_text_fn=lambda value: "" if value is None else str(value).strip(),
        customer_response_fn=lambda text, customer_message="": text,
        currency_symbol_for_business_fn=lambda business_id: "FCFA",
        append_item_customization_lines_fn=lambda lines, item, currency, language="English": None,
        append_tax_breakdown_fn=lambda lines, source, currency, language="English": None,
        translate_order_preview_for_customer_fn=lambda lines, language, provider=None: lines,
        format_history_fn=lambda history: "No recent conversation.",
    )


def test_service_composes_general_restaurant_information_without_agent_imports():
    result = _compose(tool_result={
        "success": True,
        "info_type": "general",
        "name": "Restaurant 77",
        "business_type": "restaurant",
        "address": "Cotonou centre",
        "phone": "+229 00 00 00 00",
        "opening_hours": "09:00-22:00",
        "delivery_policy": "Delivery within selected zones",
    })

    assert result["type"] == "response"
    assert "Restaurant 77" in result["message"]
    assert "Cotonou centre" in result["message"]
    assert "+229 00 00 00 00" in result["message"]
    assert "09:00-22:00" in result["message"]
    assert "Delivery within selected zones" in result["message"]


def test_service_does_not_claim_unpaid_demo_checkout_was_paid():
    result = _compose(tool_result={
        "success": True,
        "order": {
            "id": 901,
            "total": 2500,
            "currency": "FCFA",
            "items": [{"name": "Burger", "quantity": 1}],
        },
        "payment": {
            "provider": "PayDunya",
            "status": "Unpaid",
            "demo": True,
            "checkout_url": "https://pay.example/checkout/901",
        },
    })

    assert "Payment is required" in result["message"]
    assert "Payment received" not in result["message"]
    assert "https://pay.example/checkout/901" in result["message"]


def test_service_redacts_nested_provider_credentials_before_generic_prompt():
    provider = CapturingProvider()
    result = _compose(
        provider=provider,
        tool_result={
            "success": False,
            "message": "The operation needs review.",
            "payment": {
                "token": "PRIVATE_PAYMENT_TOKEN",
                "paydunya_token": "PRIVATE_PROVIDER_TOKEN",
                "checkout_url": "https://pay.example/private",
            },
            "debug": {
                "authorization": "Bearer PRIVATE_AUTH",
                "api_key": "PRIVATE_API_KEY",
            },
        },
    )

    assert result["type"] == "response"
    assert provider.prompt is not None
    assert "The operation needs review." in provider.prompt
    for secret in (
        "PRIVATE_PAYMENT_TOKEN",
        "PRIVATE_PROVIDER_TOKEN",
        "https://pay.example/private",
        "PRIVATE_AUTH",
        "PRIVATE_API_KEY",
    ):
        assert secret not in provider.prompt


def test_service_keeps_french_general_information_wording():
    result = _compose(
        language="French",
        tool_result={
            "success": True,
            "info_type": "general",
            "name": "Restaurant 77",
            "business_type": "restaurant",
            "address": "Cotonou centre",
            "phone": "+229 00 00 00 00",
            "opening_hours": "09:00-22:00",
            "delivery_policy": "Livraison dans certaines zones",
        },
    )

    assert "Bienvenue chez Restaurant 77" in result["message"]
    assert "Adresse : Cotonou centre" in result["message"]
    assert "Téléphone : +229 00 00 00 00" in result["message"]
    assert "Horaires d'ouverture" in result["message"]
    assert "Livraison : Livraison dans certaines zones" in result["message"]
