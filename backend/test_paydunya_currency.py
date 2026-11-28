from types import SimpleNamespace

import pytest

from services.payments.currency import ensure_paydunya_xof


def test_paydunya_accepts_xof_order_currency():
    order = SimpleNamespace(currency_code="XOF", business_id=1)
    assert ensure_paydunya_xof(order) == "XOF"


def test_paydunya_rejects_non_xof_without_silent_conversion():
    order = SimpleNamespace(currency_code="NGN", business_id=1)
    with pytest.raises(ValueError, match="XOF only"):
        ensure_paydunya_xof(order)


def test_paydunya_rejects_xaf_even_though_it_is_a_cfa_currency():
    order = SimpleNamespace(currency_code="XAF", business_id=1)
    with pytest.raises(ValueError, match="XOF only"):
        ensure_paydunya_xof(order)


def test_paydunya_invoice_lines_reconcile_with_tax_and_configured_addons():
    from decimal import Decimal
    from types import SimpleNamespace

    from services.payments.paydunya import build_paydunya_invoice_items

    order = SimpleNamespace(
        total_price=1770,
        tax_enabled=True,
        tax_inclusive=False,
        tax_amount=270,
        tax_rate=18,
    )
    items = [
        {
            "name": "Chicken Burger",
            "quantity": 1,
            "base_price": 1000,
            "price": 1500,
            "modifiers": [
                {"name": "Extra cheese", "price": 500, "quantity": 1}
            ],
            "special_instructions": "No onions",
            "subtotal": 1500,
        }
    ]

    invoice_items = build_paydunya_invoice_items(items, order)
    total = sum(
        Decimal(line["total_price"])
        for line in invoice_items.values()
    )

    assert total == Decimal("1770")
    assert invoice_items["item_0"]["description"] == "No onions"
    assert invoice_items["item_0_addon_0"]["total_price"] == "500"
    assert invoice_items["tax"]["total_price"] == "270"


def test_paydunya_tax_inclusive_invoice_does_not_add_tax_twice():
    from decimal import Decimal
    from types import SimpleNamespace

    from services.payments.paydunya import build_paydunya_invoice_items

    order = SimpleNamespace(
        total_price=1500,
        tax_enabled=True,
        tax_inclusive=True,
        tax_amount=228,
        tax_rate=18,
    )
    invoice_items = build_paydunya_invoice_items(
        [{"name": "Pasta", "quantity": 1, "base_price": 1500, "price": 1500}],
        order,
    )

    assert "tax" not in invoice_items
    assert sum(
        Decimal(line["total_price"])
        for line in invoice_items.values()
    ) == Decimal("1500")


def test_paydunya_invoice_builder_rejects_total_mismatch():
    from types import SimpleNamespace
    from services.payments.paydunya import build_paydunya_invoice_items

    order = SimpleNamespace(
        total_price=1200,
        tax_enabled=False,
        tax_inclusive=False,
        tax_amount=0,
        tax_rate=0,
    )
    with pytest.raises(ValueError, match="do not reconcile"):
        build_paydunya_invoice_items(
            [{"name": "Pasta", "quantity": 1, "base_price": 1000, "price": 1000}],
            order,
        )


def test_paydunya_invoice_builder_rejects_fractional_xof_order_total():
    from types import SimpleNamespace
    from services.payments.paydunya import build_paydunya_invoice_items

    order = SimpleNamespace(
        total_price=1000.5,
        tax_enabled=False,
        tax_inclusive=False,
        tax_amount=0,
        tax_rate=0,
    )
    with pytest.raises(ValueError, match="whole-number XOF"):
        build_paydunya_invoice_items(
            [{"name": "Meal", "quantity": 1, "base_price": 1000}],
            order,
        )


def test_paydunya_invoice_includes_delivery_fee_as_separate_line():
    from types import SimpleNamespace
    from services.payments.paydunya import build_paydunya_invoice_items

    order = SimpleNamespace(
        total_price=4500,
        tax_enabled=False,
        tax_inclusive=False,
        tax_amount=0,
        tax_rate=0,
        delivery_fee=500,
    )
    lines = build_paydunya_invoice_items(
        [{"name": "Meal", "quantity": 1, "base_price": 4000}],
        order,
    )
    assert lines["delivery_fee"]["total_price"] == "500"
    assert sum(int(line["total_price"]) for line in lines.values()) == 4500


def test_paydunya_invoice_keeps_tax_inclusive_menu_tax_embedded_but_adds_taxable_fee_tax():
    from types import SimpleNamespace
    from services.payments.paydunya import build_paydunya_invoice_items

    order = SimpleNamespace(
        total_price=1210, tax_enabled=True, tax_inclusive=True,
        tax_amount=110, tax_rate=10, delivery_fee=100,
        delivery_fee_tax_amount=10,
    )
    lines = build_paydunya_invoice_items(
        [{"name": "Meal", "quantity": 1, "base_price": 1100}], order
    )
    assert lines["tax"]["total_price"] == "10"
    assert lines["delivery_fee"]["total_price"] == "100"
    assert sum(int(line["total_price"]) for line in lines.values()) == 1210
