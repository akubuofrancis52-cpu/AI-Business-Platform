"""
Phase 1.2 menu management: focused tests.

The menu is the one representation the customer-facing AI and the
ordering pipeline read. These tests therefore hold one line above every
other assertion in the suite:

    what the owner saves is what the AI quotes.

Concretely they cover three things separately, because they fail in
different ways:

  * the service, directly, so a validation rule cannot regress
    quietly;
  * the routes, driven through the test client, so tenant isolation and
    what actually reaches the database are checked the way a browser
    would exercise them;
  * the AI's own readers, asked what they can see, so a change made
    through the owner screen is proven to reach `get_restaurant_context`,
    the prompt builder, the extractor and the menu intelligence layer
    without any of them being edited.

Availability and archiving are tested together on purpose. They are
separate owner-facing concepts but one customer-facing fact, and the
interesting failures live in the interaction: restoring an archived
category must not silently put a sold-out item back on sale.
"""

import re
from contextlib import contextmanager
from io import BytesIO
import os

import pytest


# ============================================================
# FIXTURES
# ============================================================

@pytest.fixture(autouse=True)
def image_sandbox(tmp_path, monkeypatch):
    """
    Write uploaded menu images into a temporary directory.

    store_item_image() resolves the static tree relative to the real
    backend directory, because in production that is the point. Left
    alone, every run of this module leaves real PNGs inside the tracked
    static/ tree, so a developer who runs the suite ends up with
    restaurant photographs in their working copy.

    `_backend_root` is the seam, not IMAGE_STORAGE_ROOT: the root is
    where the static tree lives, whereas IMAGE_STORAGE_ROOT is the
    path *inside* it. Redirecting the root keeps the stored URL
    genuinely production-shaped (/static/images/menu/<business>/...)
    so the tests still assert what a deployment would store.
    """

    from services.menu import service as menu_service

    target = tmp_path / "backend"
    (target / "static" / "images" / "menu").mkdir(
        parents=True, exist_ok=True
    )

    monkeypatch.setattr(
        menu_service, "_backend_root", lambda: str(target)
    )

    return target


@pytest.fixture
def app():
    from app import app as flask_app

    flask_app.config.update(TESTING=True)

    return flask_app


def _make_tenant(app, slug):
    from database.db import db
    from models.user import User
    from models.business import Business

    with app.app_context():
        from database.db import db

        db.create_all()

        user = User(
            username=f"menu_{slug}",
            email=f"menu_{slug}@example.test",
        )
        user.set_password("menu-password")
        db.session.add(user)
        db.session.flush()

        business = Business(
            name=f"{slug} Kitchen",
            business_type="Restaurant",
            owner_id=user.id,
        )

        db.session.add(business)
        db.session.commit()

        return user.id, business.id


def _cleanup_tenant(app, user_id, business_id):
    """
    Unwind everything this tenant created.

    One test places a real order line to prove the variant and extra
    snapshot persists, so the teardown has to take that order, its
    customer and its conversation with it. Leaving a customer behind
    leaked into the next module's tenant and made a Phase 1.1 test
    fail in the full suite while passing on its own.
    """

    from database.db import db
    from models.business import Business
    from models.conversation import Conversation
    from models.customer import Customer
    from models.menu import Menu
    from models.menu_category import MenuCategory
    from models.menu_item_modifier import MenuItemModifier
    from models.menu_item_variant import MenuItemVariant
    from models.order import Order
    from models.order_item import OrderItem
    from models.restaurant_onboarding import RestaurantOnboarding
    from models.user import User

    with app.app_context():

        db.session.rollback()

        def ids_of(model, **filters):
            return [
                row[0]
                for row in db.session.query(model.id).filter_by(
                    **filters
                )
            ]

        menu_ids = ids_of(Menu, business_id=business_id)
        order_ids = ids_of(Order, business_id=business_id)
        customer_ids = ids_of(Customer, business_id=business_id)

        db.session.query(MenuItemModifier).filter(
            MenuItemModifier.menu_id.in_(menu_ids)
        ).delete(synchronize_session=False)

        db.session.query(MenuItemVariant).filter(
            MenuItemVariant.menu_id.in_(menu_ids)
        ).delete(synchronize_session=False)

        if order_ids:
            db.session.query(OrderItem).filter(
                OrderItem.order_id.in_(order_ids)
            ).delete(synchronize_session=False)

        if customer_ids:
            db.session.query(Conversation).filter(
                Conversation.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)

        if order_ids:
            db.session.query(Order).filter(
                Order.id.in_(order_ids)
            ).delete(synchronize_session=False)

        if customer_ids:
            db.session.query(Customer).filter(
                Customer.id.in_(customer_ids)
            ).delete(synchronize_session=False)

        db.session.query(RestaurantOnboarding).filter_by(
            business_id=business_id
        ).delete(synchronize_session=False)

        db.session.query(Menu).filter(
            Menu.id.in_(menu_ids)
        ).delete(synchronize_session=False)

        db.session.query(MenuCategory).filter_by(
            business_id=business_id
        ).delete(synchronize_session=False)

        db.session.query(Business).filter_by(
            id=business_id
        ).delete(synchronize_session=False)

        db.session.query(User).filter_by(
            id=user_id
        ).delete(synchronize_session=False)

        db.session.commit()
        db.session.remove()


@pytest.fixture
def tenant(app):
    user_id, business_id = _make_tenant(app, "alpha")

    yield {"user_id": user_id, "business_id": business_id}

    _cleanup_tenant(app, user_id, business_id)


@pytest.fixture
def other_tenant(app):
    user_id, business_id = _make_tenant(app, "beta")

    yield {"user_id": user_id, "business_id": business_id}

    _cleanup_tenant(app, user_id, business_id)


def _login_as(app, user_id):
    client = app.test_client()

    with client.session_transaction() as session:
        session["user_id"] = user_id

    return client


@pytest.fixture
def client(app, tenant):
    return _login_as(app, tenant["user_id"])


@contextmanager
def _menu_ctx(app, business_id):
    """
    Yield the tenant's Business inside a live app context, so loading
    a row and then mutating it are the same operation.
    """

    from database.db import db
    from models.business import Business

    with app.app_context():
        from database.db import db

        yield Business.query.filter_by(id=business_id).first()

        db.session.rollback()


def _row(app, model, **filters):
    from database.db import db

    with app.app_context():

        found = model.query.filter_by(**filters).first()

        if found is None:
            return None

        return {
            column.name: getattr(found, column.name)
            for column in model.__table__.columns
        }


def _rows(app, model, order_by=None, **filters):
    from database.db import db

    with app.app_context():

        query = model.query.filter_by(**filters)

        if order_by is not None:
            query = query.order_by(order_by)

        found = query.all()

        return [
            {
                column.name: getattr(item, column.name)
                for column in model.__table__.columns
            }
            for item in found
        ]


def _make_png():
    """
    A real 1x1 PNG, so the content sniffing in store_item_image() is
    exercised against actual bytes rather than a stubbed function.
    """

    return bytes.fromhex(
        "89504e470d0a1a0a0000000d494844520000000100000001"
        "0806000000"
        "1f15c4890000000a49444154789c6360000002000100"
        "05fe02fa0000000049454e44ae426082"
    )


def _make_bogus_file():
    return b"#!/bin/sh\necho definitely not an image\n"


# ============================================================
# PRICING
# ============================================================

class TestPricing:

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("2500", 2500.0),
            ("2500.50", 2500.5),
            ("0", 0.0),
            ("  3000  ", 3000.0),
            ("2,500", 2500.0),          # what owners actually type
            (2500, 2500.0),
            (2500.0, 2500.0),
        ],
    )
    def test_valid_prices_are_accepted(
        self, app, tenant, raw, expected
    ):
        from services.menu.service import parse_price

        assert parse_price(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        ["", "   ", None, "abc", "-1", "1e400", "nan", "inf",
         "12.345", True],
    )
    def test_invalid_prices_are_refused(self, app, tenant, raw):
        from services.menu.service import (
            parse_price,
            MenuError,
        )

        with pytest.raises(MenuError):
            parse_price(raw)

    def test_a_price_error_is_a_message_not_a_crash(
        self, app, client, tenant
    ):
        """
        The old routes called float() unguarded, so this was a 500 with
        a stack trace.
        """

        response = client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={"name": "Jollof", "price": "not-a-price"},
        )

        assert response.status_code == 400

        body = response.get_data(as_text=True)

        assert "Traceback" not in body
        assert "must be a number" in body

    def test_the_stored_price_is_the_one_the_ai_quotes(
        self, app, client, tenant
    ):
        from services.ai.agent import get_restaurant_context

        client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={"name": "Jollof", "price": "3,250.50"},
        )

        context = get_restaurant_context(tenant["business_id"])

        quoted = [
            entry for entry in context["menu"]
            if entry["name"] == "Jollof"
        ]

        assert len(quoted) == 1
        assert quoted[0]["price"] == 3250.5

    def test_a_changed_price_reaches_the_ai_immediately(
        self, app, client, tenant
    ):
        from models.menu import Menu
        from services.ai.agent import get_restaurant_context

        client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={"name": "Jollof", "price": "3000"},
        )

        created = _row(app, Menu, business_id=tenant["business_id"])

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{created['id']}",
            data={"price": "4500"},
        )

        context = get_restaurant_context(tenant["business_id"])

        assert [
            entry["price"] for entry in context["menu"]
            if entry["name"] == "Jollof"
        ] == [4500.0]

    def test_the_browser_cannot_choose_the_price_field(
        self, app, client, tenant
    ):
        """
        Only `price` is read. A second, differently named money field
        in the request body must not create a second source of truth.
        """

        from models.menu import Menu

        client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={
                "name": "Jollof",
                "price": "3000",
                "unit_price": "1",
                "cost": "1",
            },
        )

        stored = _row(app, Menu, business_id=tenant["business_id"])

        assert stored["price"] == 3000.0


# ============================================================
# ITEMS
# ============================================================

class TestItemCrud:

    def test_an_item_is_created_for_this_tenant_only(
        self, app, client, tenant
    ):
        from models.menu import Menu

        response = client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={
                "name": "Jollof",
                "description": "Smoky rice",
                "price": "3000",
            },
        )

        assert response.status_code == 302

        stored = _row(app, Menu, business_id=tenant["business_id"])

        assert stored["name"] == "Jollof"
        assert stored["description"] == "Smoky rice"
        assert stored["price"] == 3000.0
        assert stored["availability"] == "AVAILABLE"
        assert stored["available"] is True

    def test_a_new_item_is_immediately_discoverable(
        self, app, client, tenant
    ):
        """
        The acceptance path: create an item, and the AI can see it.
        """

        from services.ai.agent import get_restaurant_context
        from services.ai.order_extractor import (
            load_available_menu,
        )
        from services.ai.prompt_builder import (
            build_restaurant_prompt,
        )
        from services.ai.menu_intelligence import (
            get_menu_items,
        )

        client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={"name": "Jollof", "price": "3000",
                  "description": "Smoky rice"},
        )

        bid = tenant["business_id"]

        assert any(
            entry["name"] == "Jollof"
            for entry in get_restaurant_context(bid)["menu"]
        )

        assert any(
            item.name == "Jollof"
            for item in load_available_menu(bid)
        )

        assert "Jollof" in build_restaurant_prompt(
            bid, "What is on the menu?"
        )

        assert any(
            item.name == "Jollof" for item in get_menu_items(bid)
        )

    def test_a_name_is_required(self, app, client, tenant):
        from models.menu import Menu

        response = client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={"name": "   ", "price": "3000"},
        )

        assert response.status_code == 400
        assert _row(app, Menu, business_id=tenant["business_id"]) is None

    def test_a_long_name_is_refused(self, app, client, tenant):
        from models.menu import Menu

        response = client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={"name": "x" * 151, "price": "3000"},
        )

        assert response.status_code == 400
        assert _row(app, Menu, business_id=tenant["business_id"]) is None

    def test_an_oversized_description_is_refused(
        self, app, client, tenant
    ):
        from models.menu import Menu

        response = client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={
                "name": "Jollof",
                "price": "3000",
                "description": "x" * 501,
            },
        )

        assert response.status_code == 400
        assert _row(app, Menu, business_id=tenant["business_id"]) is None

    def test_an_item_can_be_edited(self, app, client, tenant):
        from models.menu import Menu

        client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={"name": "Jollof", "price": "3000"},
        )

        created = _row(app, Menu, business_id=tenant["business_id"])

        response = client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{created['id']}",
            data={
                "name": "Jollof Rice",
                "price": "3500",
                "description": "With chicken",
            },
        )

        assert response.status_code == 302

        stored = _row(app, Menu, business_id=tenant["business_id"])

        assert stored["name"] == "Jollof Rice"
        assert stored["price"] == 3500.0
        assert stored["description"] == "With chicken"

    def test_a_rejected_edit_writes_nothing(self, app, client, tenant):
        from models.menu import Menu

        client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={"name": "Jollof", "price": "3000"},
        )

        created = _row(app, Menu, business_id=tenant["business_id"])

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{created['id']}",
            data={"name": "Fixed", "price": "-5"},
        )

        stored = _row(app, Menu, business_id=tenant["business_id"])

        assert stored["name"] == "Jollof"
        assert stored["price"] == 3000.0

    def test_editing_an_unknown_item_is_a_404(self, app, client, tenant):
        response = client.post(
            f"/business/{tenant['business_id']}/menu/items/999999",
            data={"name": "Ghost", "price": "100"},
        )

        assert response.status_code in (400, 404)

        assert "Traceback" not in response.get_data(as_text=True)


# ============================================================
# AVAILABILITY
# ============================================================

class TestAvailability:

    def _create(self, app, client, tenant, **overrides):
        from models.menu import Menu

        payload = {
            "name": overrides.pop("name", "Jollof"),
            "price": "3000",
        }
        payload.update(overrides)

        client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data=payload,
        )

        return _row(
            app,
            Menu,
            business_id=tenant["business_id"],
            name=payload["name"],
        )

    def test_each_state_is_stored(self, app, client, tenant):
        for state in ("AVAILABLE", "UNAVAILABLE", "SOLD_OUT"):

            stored = self._create(
                app, client, tenant,
                name=f"Item {state}",
                availability=state,
            )

            assert stored["availability"] == state

    def test_an_unknown_state_is_refused(self, app, client, tenant):
        """
        An unrecognised availability must not be coerced into a real
        state, and must not create the row either.
        """

        stored = self._create(
            app, client, tenant, availability="MOSTLY_AVAILABLE"
        )

        assert stored is None

    @pytest.mark.parametrize(
        "state,available", [
            ("AVAILABLE", True),
            ("UNAVAILABLE", False),
            ("SOLD_OUT", False),
        ],
    )
    def test_only_available_is_sellable(
        self, app, client, tenant, state, available
    ):
        """
        The derived customer-visible flag is the one the AI reads, so
        it has to track the owner's choice exactly.
        """

        stored = self._create(
            app, client, tenant, availability=state
        )

        assert stored["available"] is available

    @pytest.mark.parametrize(
        "state", ["UNAVAILABLE", "SOLD_OUT"]
    )
    def test_the_ai_does_not_see_an_unavailable_item(
        self, app, client, tenant, state
    ):
        from services.ai.agent import get_restaurant_context
        from services.ai.order_extractor import (
            load_available_menu,
        )

        self._create(app, client, tenant, availability=state)

        bid = tenant["business_id"]

        assert get_restaurant_context(bid)["menu"] == []
        assert load_available_menu(bid) == []

    @pytest.mark.parametrize(
        "state", ["UNAVAILABLE", "SOLD_OUT"]
    )
    def test_the_order_pipeline_refuses_an_unavailable_item(
        self, app, client, tenant, state
    ):
        """
        Frontend state is not enough: the deterministic path that
        actually builds an order must also refuse it.
        """

        from services.ai.order_executor import (
            find_available_menu_item,
        )

        self._create(app, client, tenant, availability=state)

        assert find_available_menu_item(
            tenant["business_id"], "Jollof"
        ) is None

    def test_becoming_available_again_is_immediate(
        self, app, client, tenant
    ):
        from services.ai.agent import get_restaurant_context

        stored = self._create(
            app, client, tenant, availability="SOLD_OUT"
        )

        bid = tenant["business_id"]

        assert get_restaurant_context(bid)["menu"] == []

        client.post(
            f"/business/{bid}/menu/items/{stored['id']}",
            data={"availability": "AVAILABLE"},
        )

        assert [
            entry["name"] for entry in
            get_restaurant_context(bid)["menu"]
        ] == ["Jollof"]

    def test_sold_out_and_archived_are_distinct(
        self, app, client, tenant
    ):
        """
        Sold out is a temporary customer-facing state; archived is out
        of the menu. The owner must be able to tell them apart, and
        restoring an archive must not clear a sold-out.
        """

        from models.menu import Menu

        stored = self._create(
            app, client, tenant, availability="SOLD_OUT"
        )

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{stored['id']}/archive"
        )

        archived = _row(app, Menu, business_id=tenant["business_id"])

        assert archived["archived_at"] is not None
        assert archived["availability"] == "SOLD_OUT"
        assert archived["available"] is False

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{stored['id']}/restore"
        )

        restored = _row(app, Menu, business_id=tenant["business_id"])

        assert restored["archived_at"] is None
        # Still sold out: restoring an archive is not going on sale.
        assert restored["availability"] == "SOLD_OUT"
        assert restored["available"] is False

    def test_an_archived_item_is_not_offered(
        self, app, client, tenant
    ):
        from services.ai.agent import get_restaurant_context

        stored = self._create(app, client, tenant)

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{stored['id']}/archive"
        )

        assert get_restaurant_context(
            tenant["business_id"]
        )["menu"] == []

    def test_archived_rows_survive(self, app, client, tenant):
        """
        Archiving replaces a hard delete. The row must still be there
        so the owner can undo it.
        """

        from models.menu import Menu

        stored = self._create(app, client, tenant)

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{stored['id']}/archive"
        )

        assert _row(
            app, Menu, id=stored["id"]
        ) is not None

    def test_deleting_is_now_an_archive(self, app, client, tenant):
        from models.menu import Menu

        stored = self._create(app, client, tenant)

        response = client.post(
            f"/menu/{stored['id']}/delete"
        )

        assert response.status_code == 302

        row = _row(app, Menu, id=stored["id"])

        assert row is not None
        assert row["archived_at"] is not None

    def test_deleting_is_not_reachable_by_get(self, app, client, tenant):
        """
        It used to be a GET link, which meant a prefetcher or a link
        scanner destroyed a menu item.
        """

        from models.menu import Menu

        stored = self._create(app, client, tenant)

        response = client.get(f"/menu/{stored['id']}/delete")

        assert response.status_code == 405

        row = _row(app, Menu, id=stored["id"])

        assert row["archived_at"] is None


# ============================================================
# CATEGORIES
# ============================================================

class TestCategories:

    def test_a_category_is_created_and_belongs_to_the_tenant(
        self, app, client, tenant
    ):
        from models.menu_category import MenuCategory

        response = client.post(
            f"/business/{tenant['business_id']}/menu/categories",
            data={"name": "Mains"},
        )

        assert response.status_code == 302

        stored = _row(
            app, MenuCategory, business_id=tenant["business_id"]
        )

        assert stored["name"] == "Mains"
        assert stored["archived_at"] is None

    def test_duplicate_names_are_refused_per_tenant(
        self, app, client, tenant
    ):
        from models.menu_category import MenuCategory

        base = f"/business/{tenant['business_id']}/menu/categories"

        client.post(base, data={"name": "Mains"})

        # Case-insensitively: the AI would otherwise report "Mains"
        # and "mains" as two different categories.
        response = client.post(base, data={"name": "mains"})

        assert response.status_code == 400

        assert len(_rows(
            app, MenuCategory, business_id=tenant["business_id"]
        )) == 1

    def test_the_same_name_is_allowed_in_another_tenant(
        self, app, other_tenant
    ):
        from models.menu_category import MenuCategory

        client = _login_as(app, other_tenant["user_id"])

        response = client.post(
            f"/business/{other_tenant['business_id']}"
            "/menu/categories",
            data={"name": "Mains"},
        )

        assert response.status_code == 302

        assert _row(
            app,
            MenuCategory,
            business_id=other_tenant["business_id"],
            name="Mains",
        ) is not None

    def test_a_category_can_be_renamed(self, app, client, tenant):
        from models.menu_category import MenuCategory

        client.post(
            f"/business/{tenant['business_id']}/menu/categories",
            data={"name": "Mains"},
        )

        category = _row(
            app, MenuCategory, business_id=tenant["business_id"]
        )

        response = client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/categories/{category['id']}",
            data={"name": "Main Courses"},
        )

        assert response.status_code == 302

        stored = _row(app, MenuCategory, id=category["id"])

        assert stored["name"] == "Main Courses"

    def test_renaming_carries_the_items_with_it(
        self, app, client, tenant
    ):
        """
        `menu.category` is the grouping key five services read. A rename
        that did not follow through would leave the AI reporting a
        category the owner no longer has.
        """

        from models.menu import Menu
        from models.menu_category import MenuCategory
        from services.ai.agent import get_restaurant_context

        client.post(
            f"/business/{tenant['business_id']}/menu/categories",
            data={"name": "Mains"},
        )

        category = _row(
            app, MenuCategory, business_id=tenant["business_id"]
        )

        client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={
                "name": "Jollof",
                "price": "3000",
                "category_id": str(category["id"]),
            },
        )

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/categories/{category['id']}",
            data={"name": "Main Courses"},
        )

        assert _row(
            app, Menu, business_id=tenant["business_id"]
        )["category"] == "Main Courses"

        assert get_restaurant_context(
            tenant["business_id"]
        )["menu"][0]["category"] == "Main Courses"

    def test_a_category_can_be_archived_and_hides_its_items(
        self, app, client, tenant
    ):
        from models.menu import Menu
        from models.menu_category import MenuCategory
        from services.ai.agent import get_restaurant_context

        client.post(
            f"/business/{tenant['business_id']}/menu/categories",
            data={"name": "Mains"},
        )

        category = _row(
            app, MenuCategory, business_id=tenant["business_id"]
        )

        client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={
                "name": "Jollof",
                "price": "3000",
                "category_id": str(category["id"]),
            },
        )

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/categories/{category['id']}/archive"
        )

        assert _row(
            app, MenuCategory, id=category["id"]
        )["archived_at"] is not None

        assert _row(
            app, Menu, business_id=tenant["business_id"]
        )["available"] is False

        assert get_restaurant_context(
            tenant["business_id"]
        )["menu"] == []

    def test_restoring_a_category_does_not_resurrect_a_sold_out_item(
        self, app, client, tenant
    ):
        from models.menu import Menu
        from models.menu_category import MenuCategory

        client.post(
            f"/business/{tenant['business_id']}/menu/categories",
            data={"name": "Mains"},
        )

        category = _row(
            app, MenuCategory, business_id=tenant["business_id"]
        )

        client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={
                "name": "Jollof",
                "price": "3000",
                "category_id": str(category["id"]),
                "availability": "SOLD_OUT",
            },
        )

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/categories/{category['id']}/archive"
        )

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/categories/{category['id']}/restore"
        )

        item = _row(app, Menu, business_id=tenant["business_id"])

        assert item["availability"] == "SOLD_OUT"
        assert item["available"] is False

    def test_restoring_a_category_does_not_resurrect_an_archived_item(
        self, app, client, tenant
    ):
        from models.menu import Menu
        from models.menu_category import MenuCategory

        client.post(
            f"/business/{tenant['business_id']}/menu/categories",
            data={"name": "Mains"},
        )

        category = _row(
            app, MenuCategory, business_id=tenant["business_id"]
        )

        client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={
                "name": "Jollof",
                "price": "3000",
                "category_id": str(category["id"]),
            },
        )

        item = _row(app, Menu, business_id=tenant["business_id"])

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}/archive"
        )

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/categories/{category['id']}/archive"
        )

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/categories/{category['id']}/restore"
        )

        restored = _row(app, Menu, id=item["id"])

        assert restored["archived_at"] is not None
        assert restored["available"] is False

    def test_a_category_name_with_markup_is_refused(
        self, app, client, tenant
    ):
        from models.menu_category import MenuCategory

        # `menu.category` is interpolated into the AI prompt.
        response = client.post(
            f"/business/{tenant['business_id']}/menu/categories",
            data={"name": "<script>alert(1)</script>"},
        )

        assert response.status_code == 400

        assert _row(
            app, MenuCategory, business_id=tenant["business_id"]
        ) is None

    def test_categories_are_ordered(self, app, client, tenant):
        from models.menu_category import MenuCategory

        base = f"/business/{tenant['business_id']}/menu/categories"

        ids = []

        for name in ("Mains", "Drinks", "Desserts"):
            client.post(base, data={"name": name})

            ids.append(_row(
                app, MenuCategory,
                business_id=tenant["business_id"],
                name=name,
            )["id"])

        # Reversed.
        response = client.post(
            f"{base}/reorder",
            data={
                "category_id": [
                    str(ids[2]), str(ids[1]), str(ids[0])
                ]
            },
        )

        assert response.status_code == 302

        listed = _rows(
            app, MenuCategory,
            business_id=tenant["business_id"],
            order_by=MenuCategory.sort_order.asc(),
        )

        assert [row["id"] for row in listed] == list(reversed(ids))

    def test_the_customer_menu_follows_the_owner_order(
        self, app, client, tenant
    ):
        from models.menu import Menu
        from models.menu_category import MenuCategory
        from services.ai.prompt_builder import build_restaurant_prompt

        base = f"/business/{tenant['business_id']}"

        client.post(f"{base}/menu/categories", data={"name": "Mains"})
        client.post(f"{base}/menu/categories", data={"name": "Drinks"})

        mains = _row(
            app, MenuCategory,
            business_id=tenant["business_id"], name="Mains",
        )
        drinks = _row(
            app, MenuCategory,
            business_id=tenant["business_id"], name="Drinks",
        )

        client.post(f"{base}/menu/items", data={
            "name": "Jollof", "price": "3000",
            "category_id": str(mains["id"]),
        })
        client.post(f"{base}/menu/items", data={
            "name": "Cola", "price": "500",
            "category_id": str(drinks["id"]),
        })

        # Alphabetically "Drinks" would come first; the owner wants
        # Mains first.
        client.post(
            f"{base}/menu/categories/reorder",
            data={"category_id": [str(mains["id"]), str(drinks["id"])]},
        )

        with app.app_context():
            from services.menu.service import list_menu_items

            listed = list_menu_items(tenant["business_id"])

            assert [item.name for item in listed] == [
                "Jollof", "Cola"
            ]

        with app.app_context():
            section = build_restaurant_prompt(
                tenant["business_id"], "What is on the menu?"
            )

        assert section.index("Jollof") < section.index("Cola")

    def test_uncategorised_items_sort_last(self, app, client, tenant):
        from services.menu.service import list_menu_items

        base = f"/business/{tenant['business_id']}"

        client.post(f"{base}/menu/categories", data={"name": "Mains"})

        client.post(f"{base}/menu/items", data={
            "name": "Loose item", "price": "1000",
        })
        client.post(f"{base}/menu/items", data={
            "name": "Categorised", "price": "2000",
            "category": "Mains",
        })

        with app.app_context():
            listed = list_menu_items(tenant["business_id"])

            assert [item.name for item in listed] == [
                "Categorised", "Loose item"
            ]

    def test_reordering_rejects_a_foreign_category(
        self, app, other_tenant, tenant
    ):
        from models.menu_category import MenuCategory

        client = _login_as(app, other_tenant["user_id"])

        other_id = other_tenant["business_id"]

        client.post(
            f"/business/{other_id}/menu/categories",
            data={"name": "Theirs"},
        )

        theirs = _row(app, MenuCategory, business_id=other_id)

        attacker = _login_as(app, tenant["user_id"])

        response = attacker.post(
            f"/business/{tenant['business_id']}"
            "/menu/categories/reorder",
            data={"category_id": [str(theirs["id"])]},
        )

        assert response.status_code == 400

        assert _row(
            app, MenuCategory, id=theirs["id"]
        )["sort_order"] == 0

    def test_a_foreign_category_cannot_be_assigned_to_an_item(
        self, app, other_tenant, client, tenant
    ):
        from models.menu import Menu
        from models.menu_category import MenuCategory

        other_id = other_tenant["business_id"]

        client2 = _login_as(app, other_tenant["user_id"])

        client2.post(
            f"/business/{other_id}/menu/categories",
            data={"name": "Theirs"},
        )

        theirs = _row(app, MenuCategory, business_id=other_id)

        response = client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={
                "name": "Jollof",
                "price": "3000",
                "category_id": str(theirs["id"]),
            },
        )

        assert response.status_code == 400

        assert _row(app, Menu, business_id=tenant["business_id"]) is None


# ============================================================
# VARIANTS
# ============================================================

class TestVariants:

    def _item(self, app, client, tenant):
        from models.menu import Menu

        client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={"name": "Pizza", "price": "5000"},
        )

        return _row(app, Menu, business_id=tenant["business_id"])

    def test_a_variant_is_created_with_a_price_adjustment(
        self, app, client, tenant
    ):
        from models.menu_item_variant import MenuItemVariant

        item = self._item(app, client, tenant)

        response = client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}/variants",
            data={"name": "Large", "price_adjustment": "2000"},
        )

        assert response.status_code == 302

        stored = _row(
            app, MenuItemVariant, menu_id=item["id"]
        )

        assert stored["name"] == "Large"
        assert stored["price_adjustment"] == 2000.0
        assert stored["available"] is True

    def test_pricing_is_deterministic_and_derived_from_the_parent(
        self, app, client, tenant
    ):
        """
        A variant stores a delta, so changing the item's price cannot
        leave a stale absolute price behind.
        """

        from services.menu.service import resolve_variant_price
        from models.menu import Menu
        from models.menu_item_variant import MenuItemVariant

        item = self._item(app, client, tenant)

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}/variants",
            data={"name": "Large", "price_adjustment": "2000"},
        )

        variant = _row(app, MenuItemVariant, menu_id=item["id"])

        base = f"/business/{tenant['business_id']}/menu/items/{item['id']}"

        with app.app_context():
            from database.db import db
            from services.menu.service import (
                get_menu_item,
                get_variant,
            )
            from models.business import Business

            business = Business.query.filter_by(
                id=tenant["business_id"]
            ).first()

            menu = get_menu_item(business.id, item["id"])
            stored = get_variant(business, item["id"], variant["id"])

            assert resolve_variant_price(menu, stored) == 7000.0

            menu.price = 6000.0
            db.session.commit()

            assert resolve_variant_price(menu, stored) == 8000.0

    def test_a_negative_adjustment_is_allowed(
        self, app, client, tenant
    ):
        """
        A small size normally costs less. Refusing a negative delta
        would make the common case impossible.
        """

        from models.menu_item_variant import MenuItemVariant

        item = self._item(app, client, tenant)

        response = client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}/variants",
            data={"name": "Small", "price_adjustment": "-1500"},
        )

        assert response.status_code == 302

        stored = _row(app, MenuItemVariant, menu_id=item["id"])

        assert stored["price_adjustment"] == -1500.0

    def test_a_malformed_adjustment_is_refused(
        self, app, client, tenant
    ):
        from models.menu_item_variant import MenuItemVariant

        item = self._item(app, client, tenant)

        response = client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}/variants",
            data={"name": "Large", "price_adjustment": "cheap"},
        )

        assert response.status_code == 400

        assert _row(
            app, MenuItemVariant, menu_id=item["id"]
        ) is None

    def test_duplicate_variant_names_are_refused(
        self, app, client, tenant
    ):
        from models.menu_item_variant import MenuItemVariant

        item = self._item(app, client, tenant)

        base = (
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}/variants"
        )

        client.post(base, data={"name": "Large"})

        response = client.post(base, data={"name": "large"})

        assert response.status_code == 400

        assert len(_rows(
            app, MenuItemVariant, menu_id=item["id"]
        )) == 1

    def test_a_variant_can_be_switched_off_and_back(
        self, app, client, tenant
    ):
        from models.menu_item_variant import MenuItemVariant

        item = self._item(app, client, tenant)

        base = (
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}/variants"
        )

        client.post(base, data={"name": "Large"})

        variant = _row(app, MenuItemVariant, menu_id=item["id"])

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}"
            f"/variants/{variant['id']}/archive"
        )

        assert _row(
            app, MenuItemVariant, id=variant["id"]
        )["archived_at"] is not None

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}"
            f"/variants/{variant['id']}/restore"
        )

        restored = _row(app, MenuItemVariant, id=variant["id"])

        assert restored["archived_at"] is None

    def test_an_unavailable_variant_is_not_orderable(
        self, app, client, tenant
    ):
        from models.menu import Menu
        from services.menu.service import resolve_order_selection

        item = self._item(app, client, tenant)

        base = (
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}/variants"
        )

        client.post(base, data={"name": "Large"})
        client.post(base, data={"name": "Small"})

        with app.app_context():
            from database.db import db
            from models.business import Business
            from models.menu_item_variant import MenuItemVariant

            business = Business.query.filter_by(
                id=tenant["business_id"]
            ).first()

            small = MenuItemVariant.query.filter_by(
                menu_id=item["id"], name="Small"
            ).first()

            small.available = False
            db.session.commit()

            menu = db.session.get(Menu, item["id"])

            with pytest.raises(Exception) as excinfo:
                resolve_order_selection(menu, "Small")

            assert "not available" in str(excinfo.value)

            assert resolve_order_selection(
                menu, "Large"
            )["unit_price"] == 5000.0

    def test_a_foreign_variant_id_is_not_found(
        self, app, other_tenant, client, tenant
    ):
        """
        A variant is owned by an item, which is owned by a tenant.
        """

        from models.menu import Menu
        from models.menu_item_variant import MenuItemVariant

        other_id = other_tenant["business_id"]

        other_client = _login_as(app, other_tenant["user_id"])

        other_client.post(
            f"/business/{other_id}/menu/items",
            data={"name": "Theirs", "price": "100"},
        )

        theirs = _row(app, Menu, business_id=other_id)

        other_client.post(
            f"/business/{other_id}"
            f"/menu/items/{theirs['id']}/variants",
            data={"name": "Theirs Large"},
        )

        variant = _row(app, MenuItemVariant, menu_id=theirs["id"])

        own_item = self._item(app, client, tenant)

        for path in (
            f"/business/{tenant['business_id']}"
            f"/menu/items/{own_item['id']}"
            f"/variants/{variant['id']}/archive",
            f"/business/{tenant['business_id']}"
            f"/menu/items/{own_item['id']}"
            f"/variants/{variant['id']}/restore",
        ):
            response = client.post(path)

            assert response.status_code == 400

        assert _row(
            app, MenuItemVariant, id=variant["id"]
        )["archived_at"] is None

    def test_a_variant_cannot_be_moved_to_another_item(
        self, app, client, tenant
    ):
        from models.menu import Menu
        from models.menu_item_variant import MenuItemVariant

        first = self._item(app, client, tenant)

        client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={"name": "Burger", "price": "2000"},
        )

        second = _row(
            app, Menu, business_id=tenant["business_id"], name="Burger"
        )

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{first['id']}/variants",
            data={"name": "Large"},
        )

        variant = _row(app, MenuItemVariant, menu_id=first["id"])

        response = client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{second['id']}"
            f"/variants/{variant['id']}",
            data={"name": "Hacked"},
        )

        assert response.status_code == 400

        assert _row(
            app, MenuItemVariant, id=variant["id"]
        )["name"] == "Large"


# ============================================================
# EXTRAS / MODIFIERS
# ============================================================

class TestModifiers:

    def _item(self, app, client, tenant):
        from models.menu import Menu

        client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={"name": "Burger", "price": "2000"},
        )

        return _row(app, Menu, business_id=tenant["business_id"])

    def test_an_extra_is_created_with_an_absolute_price(
        self, app, client, tenant
    ):
        from models.menu_item_modifier import MenuItemModifier

        item = self._item(app, client, tenant)

        response = client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}/modifiers",
            data={"name": "Extra cheese", "price": "300"},
        )

        assert response.status_code == 302

        stored = _row(
            app, MenuItemModifier, menu_id=item["id"]
        )

        assert stored["name"] == "Extra cheese"
        assert stored["price"] == 300.0

    def test_the_order_snapshot_carries_the_choice(
        self, app, client, tenant
    ):
        """
        The order must persist what was chosen, so a later menu change
        cannot rewrite what the customer was quoted.
        """

        import json

        from services.menu.service import resolve_order_selection
        from models.menu import Menu

        item = self._item(app, client, tenant)

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}/modifiers",
            data={"name": "Fries", "price": "500"},
        )

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}/variants",
            data={"name": "Large", "price_adjustment": "700"},
        )

        with app.app_context():
            from database.db import db
            menu = db.session.get(Menu, item["id"])

            selection = resolve_order_selection(
                menu,
                variant_name="Large",
                modifier_names=["Fries"],
            )

        assert selection["variant_name"] == "Large"
        assert selection["base_price"] == 2000.0
        assert selection["unit_price"] == 3200.0
        assert json.loads(selection["modifiers_json"]) == [
            {"name": "Fries", "price": 500.0}
        ]

    def test_order_item_persists_the_selection(
        self, app, client, tenant
    ):
        from models.customer import Customer
        from models.order import Order
        from models.order_item import OrderItem
        from services.menu.service import resolve_order_selection
        from models.menu import Menu

        item = self._item(app, client, tenant)

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}/modifiers",
            data={"name": "Sauce", "price": "200"},
        )

        with app.app_context():
            from database.db import db

            menu = db.session.get(Menu, item["id"])

            selection = resolve_order_selection(
                menu, modifier_names=["Sauce"]
            )

            customer = Customer(
                name="Buyer",
                phone="+22900000001",
                business_id=tenant["business_id"],
            )
            db.session.add(customer)
            db.session.flush()

            order = Order(
                customer_id=customer.id,
                business_id=tenant["business_id"],
                status="NEW",
                total_price=selection["unit_price"],
                customer_name=customer.name,
                customer_phone=customer.phone,
            )
            db.session.add(order)
            db.session.flush()

            db.session.add(OrderItem(
                order_id=order.id,
                name=menu.name,
                quantity=1,
                price=selection["unit_price"],
                subtotal=selection["unit_price"],
                variant_name=selection["variant_name"],
                modifiers=selection["modifiers_json"],
            ))
            db.session.commit()

            order_id = order.id

        line = _row(app, OrderItem, order_id=order_id)

        assert line["name"] == "Burger"
        assert line["price"] == 2200.0
        assert line["variant_name"] is None
        assert "Sauce" in line["modifiers"]

    def test_an_unknown_extra_is_refused_not_silently_ignored(
        self, app, client, tenant
        ):
        from models.menu import Menu
        from services.menu.service import (
            resolve_order_selection,
            MenuError,
        )

        item = self._item(app, client, tenant)

        with app.app_context():
            from database.db import db
            menu = db.session.get(Menu, item["id"])

            with pytest.raises(MenuError):
                resolve_order_selection(
                    menu, modifier_names=["Truffle oil"]
                )

    def test_an_extra_of_another_item_cannot_be_used(
        self, app, client, tenant
    ):
        """
        Resolution walks only the item's own extras, so an extra
        belonging to a different item cannot be attached to this one.
        """

        from models.menu import Menu
        from services.menu.service import (
            resolve_order_selection,
            MenuError,
        )

        burger = self._item(app, client, tenant)

        client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={"name": "Pizza", "price": "5000"},
        )

        pizza = _row(
            app, Menu, business_id=tenant["business_id"], name="Pizza"
        )

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{pizza['id']}/modifiers",
            data={"name": "Olives", "price": "200"},
        )

        with app.app_context():
            from database.db import db
            menu = db.session.get(Menu, burger["id"])

            with pytest.raises(MenuError):
                resolve_order_selection(menu, modifier_names=["Olives"])

    def test_duplicate_extra_names_are_refused(
        self, app, client, tenant
    ):
        from models.menu_item_modifier import MenuItemModifier

        item = self._item(app, client, tenant)

        base = (
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}/modifiers"
        )

        client.post(base, data={"name": "Sauce", "price": "100"})

        response = client.post(base, data={"name": "sauce"})

        assert response.status_code == 400

        assert len(_rows(
            app, MenuItemModifier, menu_id=item["id"]
        )) == 1

    def test_an_extra_can_be_archived_and_restored(
        self, app, client, tenant
    ):
        from models.menu_item_modifier import MenuItemModifier

        item = self._item(app, client, tenant)

        base = (
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}/modifiers"
        )

        client.post(base, data={"name": "Bacon", "price": "400"})

        modifier = _row(app, MenuItemModifier, menu_id=item["id"])

        client.post(f"{base}/{modifier['id']}/archive")

        assert _row(
            app, MenuItemModifier, id=modifier["id"]
        )["archived_at"] is not None

        client.post(f"{base}/{modifier['id']}/restore")

        assert _row(
            app, MenuItemModifier, id=modifier["id"]
        )["archived_at"] is None


# ============================================================
# IMAGES
# ============================================================

class TestImages:

    def _item(self, app, client, tenant):
        from models.menu import Menu

        client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={"name": "Jollof", "price": "3000"},
        )

        return _row(app, Menu, business_id=tenant["business_id"])

    def test_a_png_is_stored_as_a_static_url(
        self, app, client, tenant
    ):
        item = self._item(app, client, tenant)

        response = client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}/image",
            data={
                "image": (
                    BytesIO(_make_png()), "jollof.png"
                )
            },
            content_type="multipart/form-data",
        )

        assert response.status_code == 302

        from models.menu import Menu

        stored = _row(app, Menu, id=item["id"])

        assert stored["image_url"].startswith(
            f"/static/images/menu/{tenant['business_id']}/"
        )
        assert stored["image_url"].endswith(".png")

    def test_the_stored_url_never_exposes_a_filesystem_path(
        self, app, client, tenant
    ):
        item = self._item(app, client, tenant)

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}/image",
            data={
                "image": (BytesIO(_make_png()), "jollof.png")
            },
            content_type="multipart/form-data",
        )

        from models.menu import Menu

        stored = _row(app, Menu, id=item["id"])

        url = stored["image_url"]

        assert ".." not in url
        assert url.startswith("/static/")
        # The backend's own location must not appear anywhere in it.
        assert "backend" not in url

    def test_a_non_image_is_refused(self, app, client, tenant):
        """
        The declared filename and content type come from the client, so
        the bytes are what decide.
        """

        item = self._item(app, client, tenant)

        response = client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}/image",
            data={
                "image": (
                    BytesIO(_make_bogus_file()), "payload.png"
                )
            },
            content_type="multipart/form-data",
        )

        assert response.status_code == 400

        from models.menu import Menu

        assert _row(app, Menu, id=item["id"])["image_url"] is None

    def test_an_image_can_be_removed(self, app, client, tenant):
        from models.menu import Menu

        item = self._item(app, client, tenant)

        base = (
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}/image"
        )

        client.post(
            base,
            data={"image": (BytesIO(_make_png()), "a.png")},
            content_type="multipart/form-data",
        )

        assert _row(app, Menu, id=item["id"])["image_url"]

        client.post(base, data={"remove_image": "1"})

        assert _row(app, Menu, id=item["id"])["image_url"] is None

    def test_a_url_cannot_point_off_the_static_root(
        self, app, client, tenant
    ):
        from services.menu.service import (
            validate_image_url,
            MenuError,
        )

        for bad in (
            "/etc/passwd",
            "../../etc/passwd",
            "/static/../../etc/passwd",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "data:image/png;base64,AAAA",
            "//evil.example/x.png",
            "static/images/x.png",
        ):
            with pytest.raises(MenuError):
                validate_image_url(bad)

        assert validate_image_url(
            "https://cdn.example/jollof.jpg"
        ) == "https://cdn.example/jollof.jpg"

        assert validate_image_url(
            "/static/images/menu/1/x.png"
        ) == "/static/images/menu/1/x.png"

        assert validate_image_url("") is None

    def test_an_image_url_survives_a_round_trip(
        self, app, client, tenant
    ):
        from models.menu import Menu

        item = self._item(app, client, tenant)

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}",
            data={"image_url": "https://cdn.example/jollof.jpg"},
        )

        assert _row(app, Menu, id=item["id"])["image_url"] == (
            "https://cdn.example/jollof.jpg"
        )

    def test_a_rejected_image_url_writes_nothing(
        self, app, client, tenant
    ):
        from models.menu import Menu

        item = self._item(app, client, tenant)

        response = client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{item['id']}",
            data={"name": "Renamed",
                  "image_url": "/etc/passwd"},
        )

        assert response.status_code == 400

        stored = _row(app, Menu, id=item["id"])

        assert stored["name"] == "Jollof"
        assert stored["image_url"] is None

    def test_one_tenant_cannot_overwrite_another_tenants_image(
        self, app, other_tenant, client, tenant
    ):
        """
        The image is stored under the tenant's own directory, so this
        is a defence-in-depth check as well as a tenancy one.
        """

        from models.menu import Menu

        item = self._item(app, client, tenant)

        response = client.post(
            f"/business/{other_tenant['business_id']}"
            f"/menu/items/{item['id']}/image",
            data={
                "image": (BytesIO(_make_png()), "x.png")
            },
            content_type="multipart/form-data",
        )

        assert response.status_code == 404

        assert _row(app, Menu, id=item["id"])["image_url"] is None


# ============================================================
# TENANT ISOLATION AND AUTHORIZATION
# ============================================================

class TestTenantIsolation:

    def _own_item(self, app, owner):
        """
        Create an item as `owner` (a tenant dict).

        Takes the whole dict rather than a bare id: the session needs
        the *user* id and the request needs the *business* id. Passing
        one number for both happens to work when they are both 1, which
        is how a test can pass alone and fail in the full suite.
        """

        from models.menu import Menu

        client = _login_as(app, owner["user_id"])

        client.post(
            f"/business/{owner['business_id']}/menu/items",
            data={"name": "Jollof", "price": "3000"},
        )

        return _row(
            app, Menu, business_id=owner["business_id"]
        )

    def _own_category(self, app, owner):
        from models.menu_category import MenuCategory

        client = _login_as(app, owner["user_id"])

        client.post(
            f"/business/{owner['business_id']}/menu/categories",
            data={"name": "Mains"},
        )

        return _row(
            app,
            MenuCategory,
            business_id=owner["business_id"],
        )

    READ_ROUTES = [
        "/business/{business_id}/menu",
    ]

    WRITE_ROUTES = [
        "/business/{business_id}/menu/categories",
        "/business/{business_id}/menu/categories/reorder",
        "/business/{business_id}/menu/items",
        "/business/{business_id}/menu/items/reorder",
        "/business/{business_id}/menu/create",
    ]

    @pytest.mark.parametrize("path", READ_ROUTES)
    def test_another_tenants_menu_page_is_not_found(
        self, app, other_tenant, tenant, path
    ):
        client = _login_as(app, tenant["user_id"])

        response = client.get(
            path.format(business_id=other_tenant["business_id"])
        )

        assert response.status_code == 404

    @pytest.mark.parametrize("path", WRITE_ROUTES)
    def test_another_tenants_business_is_not_found(
        self, app, other_tenant, tenant, path
    ):
        client = _login_as(app, tenant["user_id"])

        response = client.post(
            path.format(business_id=other_tenant["business_id"]),
            data={
                "name": "Injected",
                "price": "1",
                "category_id": "1",
                "category": "x",
            },
        )

        assert response.status_code == 404

    def test_another_tenants_items_cannot_be_edited(
        self, app, other_tenant, tenant
    ):
        from models.menu import Menu

        theirs = self._own_item(app, other_tenant)

        client = _login_as(app, tenant["user_id"])

        response = client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/items/{theirs['id']}",
            data={"name": "Stolen", "price": "1"},
        )

        # 404 when the business itself is not the caller's, 400 when the
        # item is not in the business it is. Either way it must be an
        # error and the row must be untouched.
        assert response.status_code in (400, 404)

        assert _row(app, Menu, id=theirs["id"])["name"] == "Jollof"
        assert _row(app, Menu, id=theirs["id"])["price"] == 3000.0

    def test_another_tenants_items_cannot_be_archived(
        self, app, other_tenant, tenant
    ):
        from models.menu import Menu

        theirs = self._own_item(app, other_tenant)

        client = _login_as(app, tenant["user_id"])

        for action in ("archive", "restore"):
            response = client.post(
                f"/business/{tenant['business_id']}"
                f"/menu/items/{theirs['id']}/{action}"
            )

            assert response.status_code in (400, 404)

        assert _row(
            app, Menu, id=theirs["id"]
        )["archived_at"] is None

    def test_another_tenants_categories_cannot_be_renamed(
        self, app, other_tenant, tenant
    ):
        from models.menu_category import MenuCategory

        theirs = self._own_category(app, other_tenant)

        client = _login_as(app, tenant["user_id"])

        response = client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/categories/{theirs['id']}",
            data={"name": "Stolen"},
        )

        assert response.status_code in (400, 404)

        assert _row(
            app, MenuCategory, id=theirs["id"]
        )["name"] == "Mains"

    def test_another_tenants_category_cannot_be_archived(
        self, app, other_tenant, tenant
    ):
        from models.menu_category import MenuCategory

        theirs = self._own_category(app, other_tenant)

        client = _login_as(app, tenant["user_id"])

        response = client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/categories/{theirs['id']}/archive"
        )

        assert response.status_code in (400, 404)

        assert _row(
            app, MenuCategory, id=theirs["id"]
        )["archived_at"] is None

    def test_the_legacy_edit_page_is_a_404_for_another_tenant(
        self, app, other_tenant, tenant
    ):
        """
        It used to fetch the item by id first and answer "Unauthorized"
        with HTTP 200, which both leaked that the row existed and let a
        client treat it as a success.
        """

        theirs = self._own_item(app, other_tenant)

        client = _login_as(app, tenant["user_id"])

        for method in ("get", "post"):
            response = getattr(client, method)(
                f"/menu/{theirs['id']}/edit",
                **({"data": {"name": "x", "price": "1"}}
                   if method == "post" else {}),
            )

            assert response.status_code == 404

    def test_the_legacy_delete_route_is_a_404_for_another_tenant(
        self, app, other_tenant, tenant
    ):
        from models.menu import Menu

        theirs = self._own_item(app, other_tenant)

        client = _login_as(app, tenant["user_id"])

        response = client.post(f"/menu/{theirs['id']}/delete")

        assert response.status_code == 404

        assert _row(
            app, Menu, id=theirs["id"]
        )["archived_at"] is None

    def test_a_menu_search_cannot_leak_another_tenant(
        self, app, other_tenant, tenant
    ):
        from services.ai.menu_intelligence import search_menu

        self._own_item(app, other_tenant)

        assert search_menu(
            tenant["business_id"], "Jollof"
        ) == []

    def test_the_restaurant_context_is_tenant_scoped(
        self, app, other_tenant, tenant
    ):
        from services.ai.agent import get_restaurant_context

        self._own_item(app, other_tenant)

        assert get_restaurant_context(
            tenant["business_id"]
        )["menu"] == []

    @pytest.mark.parametrize(
        "method,path",
        [
            ("get", "/business/{business_id}/menu"),
            ("post", "/business/{business_id}/menu/items"),
            ("post", "/business/{business_id}/menu/categories"),
        ],
    )
    def test_anonymous_access_is_refused(
        self, app, tenant, method, path
    ):
        anonymous = app.test_client()

        response = getattr(anonymous, method)(
            path.format(business_id=tenant["business_id"]),
            **({"data": {"name": "x", "price": "1"}}
               if method == "post" else {}),
        )

        # The menu page redirects to login; writes answer 404 rather
        # than leaking that the business exists.
        assert response.status_code in (302, 404)

        if response.status_code == 302:
            assert "/login" in response.headers["Location"]

    def test_a_hidden_business_id_field_is_ignored(
        self, app, other_tenant, tenant
    ):
        client = _login_as(app, tenant["user_id"])

        response = client.post(
            f"/business/{other_tenant['business_id']}/menu/items",
            data={
                "business_id": str(other_tenant["business_id"]),
                "name": "Injected",
                "price": "1000",
            },
        )

        assert response.status_code == 404

        from models.menu import Menu

        assert _row(
            app, Menu, business_id=other_tenant["business_id"]
        ) is None


# ============================================================
# THE MANAGEMENT PAGE
# ============================================================

class TestManagementPage:

    def test_the_page_renders(self, app, client, tenant):
        base = f"/business/{tenant['business_id']}/menu"

        client.post(f"{base}/items", data={
            "name": "Jollof", "price": "3000",
        })

        response = client.get(base)

        assert response.status_code == 200

        body = response.get_data(as_text=True)

        assert "<html" in body
        assert "<h1" in body
        assert "Skip to content" in body
        assert "Traceback" not in body
        assert "Jollof" in body

    def test_the_page_shows_the_canonical_state(
        self, app, client, tenant
    ):
        from models.menu import Menu
        from models.menu_category import MenuCategory
        from models.menu_item_variant import MenuItemVariant

        base = f"/business/{tenant['business_id']}/menu"

        client.post(f"{base}/categories", data={"name": "Mains"})

        category = _row(
            app, MenuCategory, business_id=tenant["business_id"]
        )

        client.post(f"{base}/items", data={
            "name": "Jollof", "price": "3000",
            "category_id": str(category["id"]),
        })

        item = _row(app, Menu, business_id=tenant["business_id"])

        client.post(
            f"{base}/items/{item['id']}/variants",
            data={"name": "Large", "price_adjustment": "2000"},
        )

        body = client.get(base).get_data(as_text=True)

        assert "Mains" in body
        assert "On sale" in body
        assert "Large" in body
        # 3000 + 2000, computed server-side.
        assert "5000" in body

    def test_a_rejected_submission_re_renders_with_the_input(
        self, app, client, tenant
    ):
        response = client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={"name": "Jollof", "price": "-3"},
        )

        assert response.status_code == 400

        body = response.get_data(as_text=True)

        assert "Jollof" in body
        assert "Traceback" not in body

    def test_the_page_offers_no_state_changing_get(
        self, app, client, tenant
    ):
        """
        An `<a href>` to archive would let a prefetcher archive a menu
        item by loading a page.

        The assertion is per link, not per page: the archive URL is in
        the page on purpose, as the `action` of a POST form. What must
        not exist is a *link* to it. A page-wide check of the form
        "if any href starts with the menu base, no marker may appear
        anywhere" used to express that, and it stopped being true the
        moment the workspace navigation added a plain link to /menu —
        while still passing for every page that had no links at all.
        Checking each href directly states the property it means.
        """

        base = f"/business/{tenant['business_id']}/menu"

        client.post(f"{base}/items", data={
            "name": "Jollof", "price": "3000",
        })

        body = client.get(base).get_data(as_text=True)

        hrefs = re.findall(r'href="([^"]*)"', body)

        assert hrefs, "the page should still have links to check"

        for marker in ("/archive", "/restore", "/delete"):

            offenders = [
                href for href in hrefs if marker in href
            ]

            assert not offenders, (
                f"{marker} is reachable by GET through {offenders}"
            )

        # The state-changing URLs are still on the page, as POST form
        # actions, which is how a staff member is meant to use them.
        assert "method=\"POST\"" in body or "method='POST'" in body

    def test_the_legacy_create_page_renders(self, app, client, tenant):
        response = client.get(
            f"/business/{tenant['business_id']}/menu/create"
        )

        assert response.status_code == 200
        assert "Traceback" not in response.get_data(as_text=True)

    def test_the_legacy_create_page_creates_an_item(
        self, app, client, tenant
    ):
        from models.menu import Menu

        response = client.post(
            f"/business/{tenant['business_id']}/menu/create",
            data={"name": "Jollof", "price": "3000"},
        )

        assert response.status_code == 302

        assert _row(
            app, Menu, business_id=tenant["business_id"]
        )["name"] == "Jollof"

    def test_the_legacy_create_page_survives_a_bad_price(
        self, app, client, tenant
    ):
        response = client.post(
            f"/business/{tenant['business_id']}/menu/create",
            data={"name": "Jollof", "price": "abc"},
        )

        assert response.status_code == 400

        body = response.get_data(as_text=True)

        assert "Traceback" not in body
        assert "must be a number" in body

    def test_the_legacy_edit_page_renders_and_saves(
        self, app, client, tenant
    ):
        from models.menu import Menu

        client.post(
            f"/business/{tenant['business_id']}/menu/create",
            data={"name": "Jollof", "price": "3000"},
        )

        item = _row(app, Menu, business_id=tenant["business_id"])

        page = client.get(f"/menu/{item['id']}/edit")

        assert page.status_code == 200

        saved = client.post(
            f"/menu/{item['id']}/edit",
            data={"name": "Jollof Rice", "price": "3200"},
        )

        assert saved.status_code == 302

        assert _row(
            app, Menu, id=item["id"]
        )["price"] == 3200.0

    def test_the_legacy_edit_page_survives_a_bad_price(
        self, app, client, tenant
    ):
        from models.menu import Menu

        client.post(
            f"/business/{tenant['business_id']}/menu/create",
            data={"name": "Jollof", "price": "3000"},
        )

        item = _row(app, Menu, business_id=tenant["business_id"])

        response = client.post(
            f"/menu/{item['id']}/edit",
            data={"name": "Jollof", "price": "free"},
        )

        assert response.status_code == 400
        assert "Traceback" not in response.get_data(as_text=True)

        assert _row(
            app, Menu, id=item["id"]
        )["price"] == 3000.0


# ============================================================
# REGRESSION: THE EXISTING MENU CONTRACT
# ============================================================

class TestExistingMenuContract:

    """
    What Phase 1.2 must not have changed.
    """

    def test_a_plain_row_created_the_old_way_still_works(
        self, app, tenant
    ):
        """
        Rows created directly against the model, as fixtures and seed
        scripts do, must get the new defaults and still be sellable.
        """

        from models.business import Business
        from models.menu import Menu
        from services.ai.agent import get_restaurant_context

        with app.app_context():
            from database.db import db

            db.create_all()

            business = Business.query.filter_by(
                id=tenant["business_id"]
            ).first()

            legacy = Menu(
                name="Legacy Item",
                price=1234.0,
                category="Old Category",
                available=True,
                business_id=business.id,
            )
            db.session.add(legacy)
            db.session.commit()

            legacy_id = legacy.id

        context = get_restaurant_context(tenant["business_id"])

        assert any(
            entry["name"] == "Legacy Item"
            and entry["price"] == 1234.0
            and entry["category"] == "Old Category"
            for entry in context["menu"]
        )

        row = _row(app, Menu, id=legacy_id)

        assert row["availability"] == "AVAILABLE"
        assert row["archived_at"] is None
        assert row["category_sort_order"] is None

    def test_manually_setting_available_false_still_hides_an_item(
        self, app, tenant
    ):
        """
        inventory.py already documented `available=False` as the manual
        off switch. Phase 1.2 must not have repurposed it.
        """

        from models.menu import Menu
        from services.ai.agent import get_restaurant_context

        client = _login_as(app, tenant["user_id"])

        client.post(
            f"/business/{tenant['business_id']}/menu/items",
            data={"name": "Jollof", "price": "3000"},
        )

        item = _row(app, Menu, business_id=tenant["business_id"])

        with app.app_context():
            from database.db import db

            row = db.session.get(Menu, item["id"])
            row.available = False
            db.session.commit()

        assert get_restaurant_context(
            tenant["business_id"]
        )["menu"] == []

    def test_the_active_count_ignores_archived_rows(
        self, app, client, tenant
    ):
        """
        The onboarding checklist used a raw row count. Retiring every
        item must make the menu step incomplete again.
        """

        from services.menu.service import active_menu_count
        from models.menu import Menu

        base = f"/business/{tenant['business_id']}/menu"

        client.post(f"{base}/items", data={
            "name": "Jollof", "price": "3000",
        })

        item = _row(app, Menu, business_id=tenant["business_id"])

        assert active_menu_count(tenant["business_id"]) == 1

        client.post(f"{base}/items/{item['id']}/archive")

        assert active_menu_count(tenant["business_id"]) == 0

    def test_the_onboarding_menu_step_follows_availability(
        self, app, client, tenant
    ):
        from models.menu import Menu

        base = f"/business/{tenant['business_id']}"

        client.post(f"{base}/menu/items", data={
            "name": "Jollof", "price": "3000",
        })

        item = _row(app, Menu, business_id=tenant["business_id"])

        client.post(f"{base}/menu/items/{item['id']}/archive")

        payload = client.get(
            f"{base}/onboarding/status"
        ).get_json()

        steps = {step["key"]: step["done"] for step in payload["steps"]}

        assert steps["menu"] is False
