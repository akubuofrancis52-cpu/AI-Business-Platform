import json
from uuid import uuid4

import pytest

from app import app
from database.db import db
from models.allergen import Allergen, MenuAllergenAssessment, AllergenSafetyAuditEvent
from models.business import Business
from models.customer import Customer
from models.customer_preference import CustomerPreference
from models.menu import Menu
from models.order import Order
from models.order_item import OrderItem
from models.pending_order import PendingOrder
from models.user import User
from services.allergen_safety import (
    build_allergen_coverage_report,
    create_or_update_allergen,
    evaluate_customer_allergen_safety,
    set_menu_allergen_assessment,
)


def _tenant(label="allergen"):
    suffix = uuid4().hex
    owner = User(
        username=f"{label}-{suffix}",
        email=f"{label}-{suffix}@example.test",
        password="test-only-hash",
    )
    db.session.add(owner)
    db.session.flush()
    business = Business(
        name=f"{label} restaurant",
        business_type="restaurant",
        owner_id=owner.id,
    )
    db.session.add(business)
    db.session.flush()
    customer = Customer(
        name="Allergy test customer",
        phone=f"+229{suffix[:10]}",
        business_id=business.id,
        language="English",
    )
    menu = Menu(
        name="Chicken Bowl",
        description="Test dish",
        price=100,
        business_id=business.id,
        available=True,
    )
    db.session.add_all([customer, menu])
    db.session.flush()
    return business, customer, menu


def _add_allergy(customer, business, value="peanuts"):
    db.session.add(CustomerPreference(
        customer_id=customer.id,
        business_id=business.id,
        preference_type="explicit_allergy",
        preference_value=value,
        strength=1,
        source="explicit_message",
    ))
    db.session.flush()


def _add_catalogue(business):
    return create_or_update_allergen(
        business.id,
        "peanut",
        "Peanut",
        name_fr="Arachide",
        aliases=["peanuts", "groundnut", "groundnuts", "arachides"],
    )


def _assess(business, menu, allergen, presence="confirmed_absent", cross_contact="none", modifier=None, actor_user_id=None):
    return set_menu_allergen_assessment(
        business.id,
        menu.id,
        allergen.id,
        presence_status=presence,
        cross_contact_status=cross_contact,
        modifier_name=modifier,
        verification_source="restaurant_staff_review",
        actor_user_id=actor_user_id,
    )


def test_allergy_with_no_menu_assessment_fails_closed():
    with app.app_context():
        business, customer, menu = _tenant("missing-assessment")
        _add_allergy(customer, business)
        _add_catalogue(business)

        result = evaluate_customer_allergen_safety(
            business.id, customer.id, [{"name": menu.name, "quantity": 1}],
        )

        assert result["safe"] is False
        assert result["issues"][0]["reason"] == "assessment_missing"


def test_verified_absence_and_no_cross_contact_allows_item():
    with app.app_context():
        business, customer, menu = _tenant("verified-clear")
        _add_allergy(customer, business)
        allergen = _add_catalogue(business)
        _assess(business, menu, allergen)

        result = evaluate_customer_allergen_safety(
            business.id, customer.id, [{"name": menu.name, "quantity": 1}],
        )

        assert result == {"safe": True, "reason": "verified_clear", "issues": []}


def test_contains_and_may_contain_are_blocked():
    for status in ("contains", "may_contain"):
        with app.app_context():
            business, customer, menu = _tenant(f"blocked-{status}")
            _add_allergy(customer, business)
            allergen = _add_catalogue(business)
            _assess(business, menu, allergen, presence=status)

            result = evaluate_customer_allergen_safety(
                business.id, customer.id, [{"name": menu.name, "quantity": 1}],
            )

            assert result["safe"] is False
            assert result["issues"][0]["reason"] == status


def test_possible_cross_contact_blocks_even_when_ingredient_absence_is_verified():
    with app.app_context():
        business, customer, menu = _tenant("cross-contact")
        _add_allergy(customer, business)
        allergen = _add_catalogue(business)
        _assess(business, menu, allergen, cross_contact="possible")

        result = evaluate_customer_allergen_safety(
            business.id, customer.id, [{"name": menu.name, "quantity": 1}],
        )

        assert result["safe"] is False
        assert result["issues"][0]["reason"] == "cross_contact_unverified"


def test_french_allergy_phrase_maps_through_restaurant_alias():
    with app.app_context():
        business, customer, menu = _tenant("french-alias")
        _add_allergy(customer, business, "arachides")
        allergen = _add_catalogue(business)
        _assess(business, menu, allergen)

        result = evaluate_customer_allergen_safety(
            business.id, customer.id, [{"name": menu.name, "quantity": 1}],
        )
        assert result["safe"] is True


def test_selected_modifier_requires_its_own_verified_assessment():
    with app.app_context():
        business, customer, menu = _tenant("modifier-unknown")
        menu.modifiers_json = json.dumps([{"name": "Extra Sauce", "price": 10}])
        _add_allergy(customer, business)
        allergen = _add_catalogue(business)
        _assess(business, menu, allergen)

        item = {
            "name": menu.name,
            "quantity": 1,
            "modifiers": [{"name": "Extra Sauce", "quantity": 1}],
        }
        result = evaluate_customer_allergen_safety(business.id, customer.id, [item])
        assert result["safe"] is False
        assert result["issues"][0]["reason"] == "modifier_assessment_missing"

        _assess(business, menu, allergen, presence="contains", modifier="Extra Sauce")
        result = evaluate_customer_allergen_safety(business.id, customer.id, [item])
        assert result["safe"] is False
        assert result["issues"][0]["reason"] == "modifier_contains"


def test_customer_and_menu_allergen_data_cannot_cross_tenant_boundaries():
    with app.app_context():
        business_a, customer_a, _menu_a = _tenant("tenant-a")
        business_b, _customer_b, menu_b = _tenant("tenant-b")
        _add_allergy(customer_a, business_a)

        result = evaluate_customer_allergen_safety(
            business_b.id, customer_a.id, [{"name": menu_b.name, "quantity": 1}],
        )
        assert result["safe"] is False
        assert result["reason"] == "customer_tenant_mismatch"


def test_no_recorded_allergy_does_not_block_menu_item_without_catalogue_data():
    with app.app_context():
        business, customer, menu = _tenant("no-allergy")
        result = evaluate_customer_allergen_safety(
            business.id, customer.id, [{"name": menu.name, "quantity": 1}],
        )
        assert result["safe"] is True
        assert result["reason"] == "no_recorded_allergies"



def test_multiple_allergens_in_one_memory_are_each_checked():
    with app.app_context():
        business, customer, menu = _tenant("multiple-allergies")
        _add_allergy(customer, business, "peanuts and shellfish")
        peanut = _add_catalogue(business)
        shellfish = create_or_update_allergen(
            business.id, "shellfish", "Shellfish", name_fr="Crustacés",
            aliases=["crustaceans", "crustaces", "shellfish"],
        )
        _assess(business, menu, peanut)
        _assess(business, menu, shellfish, presence="contains")

        result = evaluate_customer_allergen_safety(
            business.id, customer.id, [{"name": menu.name, "quantity": 1}],
        )
        assert result["safe"] is False
        assert any(issue["allergy"] == "shellfish" for issue in result["issues"])


def test_unmapped_customer_allergy_blocks_order_instead_of_being_ignored():
    with app.app_context():
        business, customer, menu = _tenant("unmapped-allergy")
        _add_allergy(customer, business, "an unlisted allergen")
        _add_catalogue(business)

        result = evaluate_customer_allergen_safety(
            business.id, customer.id, [{"name": menu.name, "quantity": 1}],
        )
        assert result["safe"] is False
        assert result["reason"] == "allergy_catalogue_incomplete"


def test_assessment_writer_rejects_cross_tenant_menu_or_allergen():
    with app.app_context():
        business_a, _customer_a, menu_a = _tenant("writer-tenant-a")
        business_b, _customer_b, _menu_b = _tenant("writer-tenant-b")
        allergen_b = _add_catalogue(business_b)

        with pytest.raises(ValueError, match="same restaurant"):
            set_menu_allergen_assessment(
                business_a.id, menu_a.id, allergen_b.id,
                presence_status="confirmed_absent",
                cross_contact_status="none",
            )

def test_new_preview_guard_preserves_existing_preview_for_repeat_order(monkeypatch):
    with app.app_context():
        business, customer, menu = _tenant("repeat-order-block")
        _add_allergy(customer, business)
        allergen = _add_catalogue(business)
        _assess(business, menu, allergen, presence="contains")
        old_preview = PendingOrder(
            business_id=business.id,
            customer_id=customer.id,
            items_json=json.dumps([{"name": "Old Dish", "quantity": 1, "price": 50}]),
            total_price=50,
            status="pending",
        )
        db.session.add(old_preview)
        db.session.commit()

        import services.ai.agent_tools as agent_tools
        import services.fulfillment_config as fulfillment_config
        import services.turn_idempotency as turn_idempotency
        import services.whatsapp_lease as whatsapp_lease

        monkeypatch.setattr(agent_tools, "order_mutations_enabled", lambda: True)
        monkeypatch.setattr(agent_tools, "extract_order", lambda *_args: {
            "items": [{"name": menu.name, "quantity": 1, "price": 100, "modifiers": []}],
            "total": 100,
            "unmatched": [],
        })
        monkeypatch.setattr(agent_tools, "get_or_create_customer", lambda **_kwargs: (customer, False))
        monkeypatch.setattr(fulfillment_config, "validate_customer_order_window", lambda _business_id: {"success": True})
        monkeypatch.setattr(turn_idempotency, "claim_turn_effect", lambda *_args: True)
        monkeypatch.setattr(whatsapp_lease, "current_whatsapp_message_id", lambda: "allergen-test-turn")

        result = agent_tools.create_order_preview(
            business.id, customer.phone, "same as last time",
        )

        assert result["success"] is False
        assert result["safety_blocked"] is True
        assert PendingOrder.query.filter_by(id=old_preview.id, status="pending").count() == 1
        assert PendingOrder.query.filter_by(business_id=business.id, customer_id=customer.id).count() == 1


def test_quantity_follow_up_cannot_increase_an_unsafe_pending_item():
    with app.app_context():
        business, customer, menu = _tenant("quantity-block")
        _add_allergy(customer, business)
        allergen = _add_catalogue(business)
        _assess(business, menu, allergen, presence="contains")
        preview = PendingOrder(
            business_id=business.id,
            customer_id=customer.id,
            items_json=json.dumps([{
                "name": menu.name, "quantity": 1, "price": 100,
                "modifiers": [], "subtotal": 100,
            }]),
            total_price=100,
            items_subtotal=100,
            status="pending",
        )
        db.session.add(preview)
        db.session.commit()

        from services.ai.agent import update_pending_order_quantity
        result = update_pending_order_quantity(
            business.id, customer.phone, "make it 2",
        )

        db.session.refresh(preview)
        assert result["type"] == "response"
        assert "peanuts" in result["message"].lower()
        assert json.loads(preview.items_json)[0]["quantity"] == 1


def test_confirmation_rechecks_allergen_safety_before_creating_order(monkeypatch):
    with app.app_context():
        business, customer, menu = _tenant("confirm-block")
        _add_allergy(customer, business)
        allergen = _add_catalogue(business)
        _assess(business, menu, allergen, presence="may_contain")
        preview = PendingOrder(
            business_id=business.id,
            customer_id=customer.id,
            items_json=json.dumps([{
                "name": menu.name, "quantity": 1, "price": 100,
                "modifiers": [], "special_instructions": "",
            }]),
            total_price=100,
            items_subtotal=100,
            status="pending",
            fulfillment_type="pickup",
        )
        db.session.add(preview)
        db.session.commit()

        import services.ai.agent_tools as agent_tools
        import services.fulfillment_config as fulfillment_config
        monkeypatch.setattr(agent_tools, "order_mutations_enabled", lambda: True)
        monkeypatch.setattr(fulfillment_config, "validate_customer_order_window", lambda _business_id: {"success": True})
        monkeypatch.setattr(fulfillment_config, "validate_fulfillment", lambda *_args, **_kwargs: {"success": True, "fee": 0})

        result = agent_tools.confirm_pending_order(business.id, customer.phone)

        assert result["success"] is False
        assert result["safety_blocked"] is True
        assert Order.query.filter_by(business_id=business.id, customer_id=customer.id).count() == 0
        assert PendingOrder.query.filter_by(id=preview.id, status="pending").count() == 1


def test_active_order_add_item_rechecks_allergen_safety_before_commit():
    with app.app_context():
        business, customer, menu = _tenant("active-add-allergen")
        _add_allergy(customer, business)
        allergen = _add_catalogue(business)
        _assess(business, menu, allergen, presence="contains")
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

        from services.ai.order_executor import execute_order_action
        result = execute_order_action(
            business.id,
            order,
            {"action": "add_item", "item_name": menu.name, "quantity": 1},
        )

        assert result["success"] is False
        assert result["safety_blocked"] is True
        assert "contains" in result["message"].lower()
        assert OrderItem.query.filter_by(order_id=order.id).count() == 0
        assert db.session.get(Order, order.id).total_price == 0


def test_active_order_quantity_change_rechecks_allergen_safety():
    with app.app_context():
        business, customer, menu = _tenant("active-quantity-allergen")
        _add_allergy(customer, business)
        allergen = _add_catalogue(business)
        _assess(business, menu, allergen, presence="contains")
        order = Order(
            customer_name=customer.name,
            customer_phone=customer.phone,
            total_price=100,
            status="Pending",
            payment_status="Unpaid",
            business_id=business.id,
            customer_id=customer.id,
        )
        db.session.add(order)
        db.session.flush()
        item = OrderItem(
            name=menu.name,
            quantity=1,
            price=100,
            subtotal=100,
            order_id=order.id,
        )
        db.session.add(item)
        db.session.commit()

        from services.ai.order_executor import execute_order_action
        result = execute_order_action(
            business.id,
            order,
            {"action": "set_quantity", "item_name": menu.name, "quantity": 2},
        )

        assert result["success"] is False
        assert result["safety_blocked"] is True
        saved_item = OrderItem.query.filter_by(order_id=order.id).one()
        assert saved_item.quantity == 1
        assert db.session.get(Order, order.id).total_price == 100


def test_active_order_replacement_rechecks_allergen_safety_and_rolls_back():
    with app.app_context():
        business, customer, menu = _tenant("active-replace-allergen")
        _add_allergy(customer, business)
        allergen = _add_catalogue(business)
        _assess(business, menu, allergen, presence="may_contain")
        order = Order(
            customer_name=customer.name,
            customer_phone=customer.phone,
            total_price=80,
            status="Pending",
            payment_status="Unpaid",
            business_id=business.id,
            customer_id=customer.id,
        )
        db.session.add(order)
        db.session.flush()
        old_item = OrderItem(
            name="Old Dish",
            quantity=1,
            price=80,
            subtotal=80,
            order_id=order.id,
        )
        db.session.add(old_item)
        db.session.commit()

        from services.ai.order_executor import execute_order_action
        result = execute_order_action(
            business.id,
            order,
            {
                "action": "replace_item",
                "item_name": "Old Dish",
                "new_item_name": menu.name,
            },
        )

        assert result["success"] is False
        assert result["safety_blocked"] is True
        saved_item = OrderItem.query.filter_by(order_id=order.id).one()
        assert saved_item.name == "Old Dish"
        assert db.session.get(Order, order.id).total_price == 80


def _login_client(client, user_id):
    with client.session_transaction() as session:
        session["user_id"] = user_id


def test_allergen_management_page_is_owner_scoped_and_renders_dashboard_link():
    with app.app_context():
        business, _customer, _menu = _tenant("admin-page")
        owner_id = business.owner_id
        other_business, _other_customer, _other_menu = _tenant("admin-page-other")
        client = app.test_client()
        _login_client(client, owner_id)

        response = client.get(f"/business/{business.id}/allergens")
        assert response.status_code == 200
        assert b"Allergen management" in response.data
        assert b"Create canonical allergens" in response.data
        assert f"/business/{business.id}".encode() in response.data

        forbidden = client.get(f"/business/{other_business.id}/allergens")
        assert forbidden.status_code == 404


def test_allergen_management_post_creates_catalogue_and_saves_assessment():
    with app.app_context():
        business, _customer, menu = _tenant("admin-post")
        client = app.test_client()
        _login_client(client, business.owner_id)

        created = client.post(
            f"/business/{business.id}/allergens",
            data={
                "action": "create_allergen",
                "code": "tree_nut",
                "name": "Tree nut",
                "name_fr": "Fruit à coque",
                "aliases": "tree nuts, noix",
            },
            follow_redirects=True,
        )
        assert created.status_code == 200
        allergen = Allergen.query.filter_by(
            business_id=business.id, code="tree_nut",
        ).one()
        assert "tree nuts" in json.loads(allergen.aliases_json)

        saved = client.post(
            f"/business/{business.id}/allergens",
            data={
                "action": "save_assessment",
                "menu_id": str(menu.id),
                "allergen_id": str(allergen.id),
                "presence_status": "confirmed_absent",
                "cross_contact_status": "none",
                "verification_source": "Recipe review",
                "verification_note": "Checked with kitchen",
            },
            follow_redirects=True,
        )
        assert saved.status_code == 200
        assessment = MenuAllergenAssessment.query.filter_by(
            business_id=business.id, menu_id=menu.id, allergen_id=allergen.id,
        ).one()
        assert assessment.presence_status == "confirmed_absent"
        assert assessment.cross_contact_status == "none"
        assert assessment.verified_by_user_id == business.owner_id
        assert assessment.verified_at is not None


def test_allergen_management_escapes_aliases_instead_of_rendering_html():
    with app.app_context():
        business, _customer, _menu = _tenant("admin-escape")
        allergen = create_or_update_allergen(
            business.id, "safe_test", "Safe test",
            aliases=["<img src=x onerror=alert(1)>"] ,
        )
        db.session.commit()
        client = app.test_client()
        _login_client(client, business.owner_id)

        response = client.get(f"/business/{business.id}/allergens")
        assert response.status_code == 200
        assert b"<img src=x onerror=alert(1)>" not in response.data
        assert b"img src x onerror alert 1" in response.data


def test_modifier_assessment_key_normalization_matches_admin_lookup():
    from services.allergen_safety import normalize_modifier_key

    assert normalize_modifier_key("Crème brûlée!") == "creme brulee"
    assert normalize_modifier_key(" EXTRA-Sauce ") == "extra sauce"


def test_allergen_management_page_renders_modifier_assessments_with_normalized_keys():
    with app.app_context():
        business, _customer, menu = _tenant("admin-modifier")
        menu.modifiers_json = json.dumps([{"name": "Crème brûlée!", "price": 25}])
        allergen = _add_catalogue(business)
        _assess(business, menu, allergen, modifier="Creme brulee")
        db.session.commit()
        client = app.test_client()
        _login_client(client, business.owner_id)

        response = client.get(f"/business/{business.id}/allergens")
        assert response.status_code == 200
        assert "Crème brûlée!".encode() in response.data
        assert b"Verified absent" in response.data


def test_allergen_management_route_rejects_post_without_csrf_when_enabled(monkeypatch):
    with app.app_context():
        business, _customer, _menu = _tenant("admin-csrf")
        client = app.test_client()
        _login_client(client, business.owner_id)
        monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)

        response = client.post(
            f"/business/{business.id}/allergens",
            data={"action": "create_allergen", "code": "peanut", "name": "Peanut"},
        )
        assert response.status_code == 400


def test_admin_cannot_create_assessment_for_unconfigured_modifier():
    with app.app_context():
        business, _customer, menu = _tenant("unknown-modifier")
        allergen = _add_catalogue(business)
        with pytest.raises(ValueError, match="not configured"):
            set_menu_allergen_assessment(
                business.id, menu.id, allergen.id,
                presence_status="confirmed_absent",
                cross_contact_status="none",
                modifier_name="Imaginary topping",
                verification_source="Kitchen review",
            )


def test_coverage_report_does_not_treat_empty_catalogue_as_complete():
    with app.app_context():
        business, _customer, _menu = _tenant("coverage-empty-catalogue")
        report = build_allergen_coverage_report(business.id)

        assert report["configured"] is False
        assert report["active_allergen_count"] == 0
        assert report["coverage_percent"] == 0.0
        assert report["items"][0]["status"] == "unconfigured"


def test_coverage_report_separates_verified_risk_and_incomplete_scopes():
    with app.app_context():
        business, _customer, menu = _tenant("coverage-statuses")
        allergen = _add_catalogue(business)
        _assess(business, menu, allergen, presence="confirmed_absent", cross_contact="none")
        second = create_or_update_allergen(
            business.id, "milk", "Milk", name_fr="Lait", aliases=["lait"],
        )
        _assess(business, menu, second, presence="may_contain", cross_contact="none")
        third = create_or_update_allergen(
            business.id, "soy", "Soy", name_fr="Soja", aliases=["soja"],
        )
        # The missing assessment for soy must remain incomplete, not clear.
        db.session.flush()

        report = build_allergen_coverage_report(business.id)
        item = report["items"][0]

        assert report["totals"] == {
            "verified": 1,
            "risk": 1,
            "incomplete": 1,
            "required": 3,
        }
        assert report["coverage_percent"] == 33.3
        assert item["status"] == "risk"
        assert {detail["status"] for detail in item["details"]} == {
            "verified", "risk", "incomplete",
        }


def test_coverage_report_requires_separate_addon_assessment():
    with app.app_context():
        business, _customer, menu = _tenant("coverage-addon")
        allergen = _add_catalogue(business)
        menu.modifiers_json = json.dumps([
            {"name": "Extra cheese", "price": 20, "max_quantity": 1},
        ])
        db.session.flush()
        _assess(business, menu, allergen, presence="confirmed_absent", cross_contact="none")

        report = build_allergen_coverage_report(business.id)
        item = report["items"][0]

        assert item["counts"]["required"] == 2
        assert item["counts"]["verified"] == 1
        assert item["counts"]["incomplete"] == 1
        assert item["status"] == "incomplete"
        assert any(detail["scope"] == "Extra cheese" and detail["status"] == "incomplete" for detail in item["details"])


def test_coverage_report_marks_possible_cross_contact_as_risk():
    with app.app_context():
        business, _customer, menu = _tenant("coverage-cross-contact")
        allergen = _add_catalogue(business)
        _assess(business, menu, allergen, presence="confirmed_absent", cross_contact="possible")

        report = build_allergen_coverage_report(business.id)

        assert report["totals"]["risk"] == 1
        assert report["totals"]["incomplete"] == 0
        assert report["items"][0]["status"] == "risk"


def test_allergen_management_page_displays_live_coverage_summary():
    with app.app_context():
        business, _customer, menu = _tenant("coverage-page")
        allergen = _add_catalogue(business)
        _assess(business, menu, allergen, presence="confirmed_absent", cross_contact="none")
        db.session.commit()
        client = app.test_client()
        _login_client(client, business.owner_id)

        response = client.get(f"/business/{business.id}/allergens")

        assert response.status_code == 200
        assert b"Menu allergen coverage" in response.data
        assert b"100.0%" in response.data
        assert menu.name.encode() in response.data
        assert b"Verified" in response.data



def test_allergen_catalogue_and_assessment_writes_create_append_only_audit_events():
    with app.app_context():
        business, customer, menu = _tenant("audit-events")
        owner = business.owner
        allergen = create_or_update_allergen(
            business.id, "sesame", "Sesame", actor_user_id=owner.id,
        )
        _assess(business, menu, allergen, actor_user_id=owner.id)
        set_menu_allergen_assessment(
            business.id, menu.id, allergen.id,
            presence_status="contains",
            cross_contact_status="none",
            verification_source="updated kitchen recipe review",
            actor_user_id=owner.id,
        )
        events = AllergenSafetyAuditEvent.query.filter_by(
            business_id=business.id,
        ).order_by(AllergenSafetyAuditEvent.id.asc()).all()

        assert [event.event_type for event in events] == [
            "allergen_created", "assessment_created", "assessment_updated",
        ]
        assert all(event.actor_user_id == owner.id for event in events)
        assert events[0].before_json is None
        assert json.loads(events[0].after_json)["name"] == "Sesame"
        assert json.loads(events[2].before_json)["presence_status"] == "confirmed_absent"
        assert json.loads(events[2].after_json)["presence_status"] == "contains"


def test_allergen_audit_history_is_tenant_scoped():
    with app.app_context():
        first, _, _ = _tenant("audit-tenant-a")
        second, _, _ = _tenant("audit-tenant-b")
        allergen = create_or_update_allergen(first.id, "milk", "Milk")
        events = AllergenSafetyAuditEvent.query.filter_by(
            business_id=second.id,
        ).all()

        assert events == []
        assert AllergenSafetyAuditEvent.query.filter_by(
            business_id=first.id,
            target_id=allergen.id,
        ).count() == 1
