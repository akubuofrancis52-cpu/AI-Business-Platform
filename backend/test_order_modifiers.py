import json
from uuid import uuid4

from app import app
from database.db import db
from models.business import Business
from models.customer import Customer
from models.menu import Menu
from models.order import Order
from models.order_item import OrderItem
from models.conversation import Conversation
from services.turn_idempotency import add_conversation_once
from services.whatsapp_lease import hold_message_lease
from models.user import User
from services.ai.order_executor import execute_order_action


def _order_context(name="Modifier Test"):
    suffix = uuid4().hex
    owner = User(
        username=f"modifier-owner-{suffix}",
        email=f"modifier-owner-{suffix}@example.test",
        password="test-only-hash",
    )
    db.session.add(owner)
    db.session.flush()
    business = Business(
        name=f"{name} {suffix[:6]}",
        business_type="restaurant",
        owner_id=owner.id,
    )
    db.session.add(business)
    db.session.flush()
    customer = Customer(
        name="Modifier Customer",
        phone=f"+229{suffix[:8]}",
        business_id=business.id,
    )
    db.session.add(customer)
    db.session.flush()
    menu = Menu(
        name="Chicken Burger",
        description="Grilled chicken burger",
        price=3000,
        category="Main",
        available=True,
        modifiers_json=json.dumps([
            {"name": "Extra cheese", "price": 500, "max_quantity": 2},
            {"name": "Extra chicken", "price": 1000, "max_quantity": 1},
        ]),
        business_id=business.id,
    )
    db.session.add(menu)
    db.session.flush()
    order = Order(
        customer_name=customer.name,
        customer_phone=customer.phone,
        total_price=0,
        status="Pending",
        payment_status="Unpaid",
        business_id=business.id,
        customer_id=customer.id,
    )
    db.session.add(order)
    db.session.commit()
    return business, customer, menu, order


def test_active_order_add_item_prices_and_persists_configured_addons():
    with app.app_context():
        business, _customer, _menu, order = _order_context()

        result = execute_order_action(
            business_id=business.id,
            order=order,
            command={
                "action": "add_item",
                "item_name": "Chicken Burger",
                "quantity": 1,
                "modifiers": [
                    {"name": "Extra cheese", "quantity": 1, "price": 0}
                ],
                "special_instructions": "No onions",
            },
        )

        assert result["success"] is True
        saved = OrderItem.query.filter_by(order_id=order.id).one()
        assert saved.base_price == 3000
        assert saved.price == 3500
        assert saved.subtotal == 3500
        assert saved.modifiers == [
            {"name": "Extra cheese", "price": 500.0, "quantity": 1}
        ]
        assert saved.special_instructions == "No onions"
        assert order.total_price == 3500


def test_active_order_rejects_unconfigured_addon_without_mutating_order():
    with app.app_context():
        business, _customer, _menu, order = _order_context()

        result = execute_order_action(
            business_id=business.id,
            order=order,
            command={
                "action": "add_item",
                "item_name": "Chicken Burger",
                "quantity": 1,
                "modifiers": [{"name": "Pineapple", "quantity": 1}],
            },
        )

        assert result["success"] is False
        assert "Pineapple" in result["message"]
        assert OrderItem.query.filter_by(order_id=order.id).count() == 0
        assert order.total_price == 0


def test_active_order_keeps_different_customization_variants_as_separate_lines():
    with app.app_context():
        business, _customer, _menu, order = _order_context()

        first = execute_order_action(
            business.id,
            order,
            {
                "action": "add_item",
                "item_name": "Chicken Burger",
                "quantity": 1,
                "modifiers": [{"name": "Extra cheese", "quantity": 1}],
            },
        )
        second = execute_order_action(
            business.id,
            order,
            {
                "action": "add_item",
                "item_name": "Chicken Burger",
                "quantity": 2,
                "modifiers": [{"name": "Extra chicken", "quantity": 1}],
            },
        )
        third = execute_order_action(
            business.id,
            order,
            {
                "action": "add_item",
                "item_name": "Chicken Burger",
                "quantity": 1,
                "modifiers": [{"name": "Extra cheese", "quantity": 1}],
            },
        )

        assert first["success"] is True
        assert second["success"] is True
        assert third["success"] is True
        saved = OrderItem.query.filter_by(order_id=order.id).order_by(OrderItem.id).all()
        assert len(saved) == 2
        assert saved[0].quantity == 2
        assert saved[0].price == 3500
        assert saved[1].quantity == 2
        assert saved[1].price == 4000
        assert order.total_price == (2 * 3500) + (2 * 4000)


def test_active_order_rejects_invalid_or_excessive_quantities():
    with app.app_context():
        business, _customer, _menu, order = _order_context()

        for quantity in (0, -1, 1001):
            result = execute_order_action(
                business.id,
                order,
                {
                    "action": "add_item",
                    "item_name": "Chicken Burger",
                    "quantity": quantity,
                },
            )
            assert result["success"] is False

        assert OrderItem.query.filter_by(order_id=order.id).count() == 0


def test_order_modifier_parser_receives_only_the_current_tenant_menu_options(monkeypatch):
    from services.ai import order_modifier

    class FakeProvider:
        def __init__(self):
            self.prompt = ""

        def generate(self, prompt):
            self.prompt = prompt
            return json.dumps({
                "action": "add_item",
                "item_name": "Chicken Burger",
                "quantity": 1,
                "new_item_name": None,
                "modifiers": [{"name": "Extra cheese", "quantity": 1}],
                "special_instructions": "No onions",
            })

    with app.app_context():
        business, _customer, _menu, order = _order_context("Modifier Prompt Tenant")
        other_suffix = uuid4().hex
        other_owner = User(
            username=f"other-modifier-owner-{other_suffix}",
            email=f"other-modifier-owner-{other_suffix}@example.test",
            password="test-only-hash",
        )
        db.session.add(other_owner)
        db.session.flush()
        other_business = Business(
            name="Other Modifier Tenant",
            business_type="restaurant",
            owner_id=other_owner.id,
        )
        db.session.add(other_business)
        db.session.flush()
        db.session.add(Menu(
            name="Other Tenant Pizza",
            price=5000,
            available=True,
            modifiers_json=json.dumps([
                {"name": "Other Tenant Secret Add-on", "price": 99}
            ]),
            business_id=other_business.id,
        ))
        db.session.commit()

        provider = FakeProvider()
        monkeypatch.setattr(order_modifier, "get_provider", lambda: provider)
        result = order_modifier.interpret_order_request(
            "Add one chicken burger with extra cheese, no onions",
            order,
            business_id=business.id,
        )

        assert result["action"] == "add_item"
        assert result["modifiers"] == [{"name": "Extra cheese", "quantity": 1}]
        assert result["special_instructions"] == "No onions"
        assert "Extra cheese" in provider.prompt
        assert "Other Tenant Secret Add-on" not in provider.prompt


def test_active_order_remove_targets_the_requested_customized_variant():
    with app.app_context():
        business, _customer, _menu, order = _order_context()
        cheese = OrderItem(
            name="Chicken Burger",
            quantity=1,
            price=3500,
            base_price=3000,
            subtotal=3500,
            modifiers_json=json.dumps([
                {"name": "Extra cheese", "price": 500, "quantity": 1}
            ]),
            order_id=order.id,
        )
        chicken = OrderItem(
            name="Chicken Burger",
            quantity=1,
            price=4000,
            base_price=3000,
            subtotal=4000,
            modifiers_json=json.dumps([
                {"name": "Extra chicken", "price": 1000, "quantity": 1}
            ]),
            order_id=order.id,
        )
        db.session.add_all([cheese, chicken])
        order.total_price = 7500
        db.session.commit()

        result = execute_order_action(
            business.id,
            order,
            {
                "action": "remove_item",
                "item_name": "Chicken Burger",
                "target_modifiers": [
                    {"name": "Extra cheese", "price": 500, "quantity": 1}
                ],
            },
        )

        assert result["success"] is True
        remaining = OrderItem.query.filter_by(order_id=order.id).all()
        assert len(remaining) == 1
        assert remaining[0].modifiers[0]["name"] == "Extra chicken"
        assert order.total_price == 4000


def test_active_order_remove_refuses_to_guess_between_customized_variants():
    with app.app_context():
        business, _customer, _menu, order = _order_context()
        db.session.add_all([
            OrderItem(
                name="Chicken Burger",
                quantity=1,
                price=3500,
                base_price=3000,
                subtotal=3500,
                modifiers_json=json.dumps([
                    {"name": "Extra cheese", "price": 500, "quantity": 1}
                ]),
                order_id=order.id,
            ),
            OrderItem(
                name="Chicken Burger",
                quantity=1,
                price=4000,
                base_price=3000,
                subtotal=4000,
                modifiers_json=json.dumps([
                    {"name": "Extra chicken", "price": 1000, "quantity": 1}
                ]),
                order_id=order.id,
            ),
        ])
        order.total_price = 7500
        db.session.commit()

        result = execute_order_action(
            business.id,
            order,
            {"action": "remove_item", "item_name": "Chicken Burger"},
        )

        assert result["success"] is False
        assert "multiple customized versions" in result["message"].lower()
        assert OrderItem.query.filter_by(order_id=order.id).count() == 2


def test_same_whatsapp_turn_cannot_add_the_same_order_item_twice():
    with app.app_context():
        business, _customer, _menu, order = _order_context()
        message_id = "wamid.order-add-replay-test"
        command = {"action": "add_item", "item_name": "Chicken Burger", "quantity": 1}
        with hold_message_lease(message_id, "test-owner", app.app_context, interval_seconds=60):
            first = execute_order_action(business.id, order, command)
            second = execute_order_action(business.id, order, command)

        assert first["success"] is True
        assert second["idempotent_replay"] is True
        saved = OrderItem.query.filter_by(order_id=order.id).all()
        assert len(saved) == 1
        assert saved[0].quantity == 1


def test_whatsapp_conversation_is_unique_per_inbound_message():
    with app.app_context():
        _business, customer, _menu, _order = _order_context()
        message_id = "wamid.conversation-replay-test"
        first = Conversation(customer_id=customer.id, message="Bonjour", response="Salut")
        second = Conversation(customer_id=customer.id, message="Bonjour", response="Salut")

        assert add_conversation_once(first, message_id) is True
        db.session.commit()
        assert add_conversation_once(second, message_id) is False
        db.session.commit()
        assert Conversation.query.filter_by(whatsapp_message_id=message_id).count() == 1


def test_same_whatsapp_turn_cannot_remove_same_order_line_twice():
    with app.app_context():
        business, _customer, _menu, order = _order_context()
        line = OrderItem(
            name="Chicken Burger", quantity=2, price=3000,
            base_price=3000, subtotal=6000, order_id=order.id,
        )
        db.session.add(line)
        order.total_price = 6000
        db.session.commit()
        command = {"action": "remove_item", "item_name": "Chicken Burger"}
        with hold_message_lease("wamid.remove-replay", "owner-remove", app.app_context, interval_seconds=60):
            first = execute_order_action(business.id, order, command)
            second = execute_order_action(business.id, order, command)
        assert first["success"] is True
        assert OrderItem.query.filter_by(order_id=order.id).count() == 0
        assert order.total_price == 0
        assert second["success"] is False  # target is already gone; no second mutation


def test_same_whatsapp_turn_cannot_repeat_set_quantity_side_effect():
    with app.app_context():
        business, _customer, _menu, order = _order_context()
        line = OrderItem(
            name="Chicken Burger", quantity=1, price=3000,
            base_price=3000, subtotal=3000, order_id=order.id,
        )
        db.session.add(line)
        order.total_price = 3000
        db.session.commit()
        command = {"action": "set_quantity", "item_name": "Chicken Burger", "quantity": 3}
        with hold_message_lease("wamid.quantity-replay", "owner-quantity", app.app_context, interval_seconds=60):
            first = execute_order_action(business.id, order, command)
            second = execute_order_action(business.id, order, command)
        assert first["success"] is True
        assert second["idempotent_replay"] is True
        db.session.refresh(line)
        assert line.quantity == 3
        assert order.total_price == 9000


def test_same_whatsapp_turn_cannot_repeat_replace_item_side_effect():
    with app.app_context():
        business, _customer, _menu, order = _order_context()
        fries = Menu(
            name="Fries", price=1500, available=True,
            business_id=business.id,
        )
        line = OrderItem(
            name="Chicken Burger", quantity=2, price=3000,
            base_price=3000, subtotal=6000, order_id=order.id,
        )
        db.session.add_all([fries, line])
        order.total_price = 6000
        db.session.commit()
        command = {
            "action": "replace_item",
            "item_name": "Chicken Burger",
            "new_item_name": "Fries",
        }
        with hold_message_lease("wamid.replace-replay", "owner-replace", app.app_context, interval_seconds=60):
            first = execute_order_action(business.id, order, command)
            second = execute_order_action(business.id, order, command)
        assert first["success"] is True
        # The old target name no longer exists after the first replacement,
        # so a replay cannot locate and mutate the line a second time.
        assert second["success"] is False
        db.session.refresh(line)
        assert line.name == "Fries"
        assert line.quantity == 2
        assert order.total_price == 3000


def test_same_whatsapp_turn_cannot_repeat_cancel_transition():
    with app.app_context():
        business, _customer, _menu, order = _order_context()
        command = {"action": "cancel"}
        with hold_message_lease("wamid.cancel-replay", "owner-cancel", app.app_context, interval_seconds=60):
            first = execute_order_action(business.id, order, command)
            second = execute_order_action(business.id, order, command)
        assert first["success"] is True
        assert order.status == "Cancelled"
        assert second["success"] is False  # terminal transition is not replayed


def test_same_whatsapp_turn_creates_only_one_pending_preview(monkeypatch):
    from services.ai import agent_tools
    from models.pending_order import PendingOrder

    with app.app_context():
        business, customer, _menu, _order = _order_context()
        monkeypatch.setattr(agent_tools, "order_mutations_enabled", lambda: True)
        monkeypatch.setattr(agent_tools, "extract_order", lambda *args: {
            "items": [{"name": "Chicken Burger", "quantity": 1, "price": 3000}],
            "unmatched": [],
            "total": 3000,
        })
        with hold_message_lease("wamid.preview-replay", "owner-preview", app.app_context, interval_seconds=60):
            first = agent_tools.create_order_preview(business.id, customer.phone, "one chicken burger")
            second = agent_tools.create_order_preview(business.id, customer.phone, "one chicken burger")
        assert first["success"] is True
        assert second["success"] is True
        assert second["idempotent_replay"] is True
        assert PendingOrder.query.filter_by(
            business_id=business.id, customer_id=customer.id, status="pending"
        ).count() == 1


def test_same_whatsapp_turn_cannot_repeat_active_order_cancellation(monkeypatch):
    from services.ai import agent_tools

    with app.app_context():
        business, customer, _menu, order = _order_context()
        monkeypatch.setattr(agent_tools, "order_mutations_enabled", lambda: True)
        with hold_message_lease("wamid.active-cancel-replay", "owner-active-cancel", app.app_context, interval_seconds=60):
            first = agent_tools.cancel_active_order(business.id, customer.phone)
            second = agent_tools.cancel_active_order(business.id, customer.phone)
        assert first["success"] is True
        assert order.status == "Cancelled"
        assert second["success"] is False


def test_same_whatsapp_turn_discards_pending_preview_once(monkeypatch):
    from services.ai import agent_tools
    from models.pending_order import PendingOrder

    with app.app_context():
        business, customer, _menu, _order = _order_context()
        preview = PendingOrder(
            business_id=business.id,
            customer_id=customer.id,
            items_json='[{"name":"Chicken Burger","quantity":1}]',
            total_price=3000,
            status="pending",
            fulfillment_type="pickup",
        )
        db.session.add(preview)
        db.session.commit()
        monkeypatch.setattr(agent_tools, "order_mutations_enabled", lambda: True)
        with hold_message_lease("wamid.preview-discard-replay", "owner-discard", app.app_context, interval_seconds=60):
            first = agent_tools.discard_pending_order(business.id, customer.phone)
            second = agent_tools.discard_pending_order(business.id, customer.phone)
        assert first["success"] is True
        assert second["success"] is False
        db.session.refresh(preview)
        assert preview.status == "cancelled"
