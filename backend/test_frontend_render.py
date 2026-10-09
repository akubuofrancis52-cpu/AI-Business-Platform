"""
Frontend render smoke tests.

The redesign rewrote the styling layer and restructured
base.html, index.html and order_station.html. None of that is
visible to the Flask test suite, because a Jinja template that
fails to render still returns HTTP 500 and a template that
renders with a broken class still returns HTTP 200.

So these tests render every user-facing page and assert three
things a static audit cannot:

    * the page actually renders (200, real content, not a traceback)
    * the shared shell is present and coherent on each of them
    * every anchor href points at a route that exists

That last one matters because the new navigation and the new
footer are dense with internal links, and a typo in any of them
is a silent 404 for a user.
"""

import re
import pytest


@pytest.fixture
def app():
    """
    The real application, imported inside the fixture so that
    conftest.py has already swapped DATABASE_URL for the isolated
    test database before the module-level app is constructed.
    """

    from app import app as flask_app

    flask_app.config.update(TESTING=True)

    return flask_app


@pytest.fixture
def tenant(app):
    """
    A logged-in business with a menu, a customer and an order, so
    dashboard/orders/customers/station render their populated
    branches rather than only their empty states.
    """

    from database.db import db
    from models.user import User
    from models.business import Business
    from models.menu import Menu
    from models.customer import Customer
    from models.order import Order
    from models.order_item import OrderItem
    from models.pending_order import PendingOrder

    with app.app_context():

        db.create_all()

        user = User(
            username="render_user",
            email="render@example.test",
        )
        user.set_password("render-password")
        db.session.add(user)
        db.session.flush()

        business = Business(
            name="Render Test Restaurant",
            business_type="Restaurant",
            owner_id=user.id,
            address="1 Render Street",
            fulfillment_pickup_enabled=True,
            fulfillment_delivery_enabled=True,
        )
        db.session.add(business)
        db.session.flush()

        menu = Menu(
            name="Cornetto",
            description="A classic Italian ice cream",
            price=2500.0,
            category="Desserts",
            available=True,
            business_id=business.id,
        )
        db.session.add(menu)
        db.session.flush()

        customer = Customer(
            name="Render Customer",
            phone="+22900000001",
            business_id=business.id,
        )
        db.session.add(customer)
        db.session.flush()

        order = Order(
            customer_id=customer.id,
            business_id=business.id,
            status="NEW",
            total_price=5000.0,
            customer_name=customer.name,
            customer_phone=customer.phone,
        )
        db.session.add(order)
        db.session.flush()

        db.session.add(
            OrderItem(
                order_id=order.id,
                name=menu.name,
                quantity=2,
                price=2500.0,
                subtotal=5000.0,
            )
        )
        db.session.commit()

        yield {
            "user_id": user.id,
            "business_id": business.id,
            "customer_id": customer.id,
            "menu_id": menu.id,
            "order_id": order.id,
        }

        # conftest's schema is session-scoped, so this fixture has
        # to remove its own rows or the next test collides on the
        # unique username/email constraints.
        #
        # "Its own rows" has to mean exactly that. This used to
        # truncate whole tables instead:
        #
        #     for model in (OrderItem, Order, Customer, Menu, Business, User):
        #         db.session.query(model).delete()
        #
        # which is not a cleanup, it is a cross-module deletion: every
        # business, menu, customer and user that any earlier test
        # module had created was removed out from under it. Two things
        # followed from that, and both were invisible until a later
        # module reused the freed identifiers.
        #
        # 1. PendingOrder rows were not in the list, so the drafts of
        #    the deleted customers survived as orphans whose
        #    business_id/customer_id pointed at nothing.
        # 2. SQLite allocates a rowid as max(rowid) + 1, so once the
        #    highest row is gone the next insert is handed the same
        #    integer again. A module that later allocated the same
        #    business_id and customer_id then adopted the orphan as
        #    its own draft, because the pending-order merge looks up
        #    rows by exactly those two columns.
        #
        #    That is how a draft created by one test module ended up
        #    holding another module's line items. It was never a
        #    tenant-isolation defect in the product code, which is
        #    scoped correctly throughout; it was this fixture handing
        #    two tenants the same primary keys.
        db.session.rollback()

        # Owned children first. PendingOrder is the row that used to
        # be orphaned, so it is deleted with the customer it belongs
        # to rather than left behind.
        db.session.query(PendingOrder).filter(
            PendingOrder.business_id == business.id,
        ).delete(synchronize_session=False)

        db.session.query(OrderItem).filter(
            OrderItem.order_id == order.id,
        ).delete(synchronize_session=False)

        db.session.query(Order).filter(
            Order.id == order.id,
        ).delete(synchronize_session=False)

        db.session.query(Menu).filter(
            Menu.id == menu.id,
        ).delete(synchronize_session=False)

        db.session.query(Customer).filter(
            Customer.id == customer.id,
        ).delete(synchronize_session=False)

        db.session.query(Business).filter(
            Business.id == business.id,
        ).delete(synchronize_session=False)

        db.session.query(User).filter(
            User.id == user.id,
        ).delete(synchronize_session=False)

        db.session.commit()
        db.session.remove()


@pytest.fixture
def client(app, tenant):
    test_client = app.test_client()

    with test_client.session_transaction() as session:
        session["user_id"] = tenant["user_id"]

    return test_client


@pytest.fixture
def bystander_tenant(app):
    """
    A second tenant, created before `tenant` and verified after it.

    Fixture teardown runs in the reverse of setup, so asking for this
    fixture ahead of `tenant` is what lets the check below observe the
    state of the database *after* the tenant fixture has been torn
    down.
    """

    from database.db import db
    from models.user import User
    from models.business import Business
    from models.menu import Menu
    from models.customer import Customer
    from models.pending_order import PendingOrder

    with app.app_context():

        db.create_all()

        user = User(
            username="render_bystander_user",
            email="render_bystander@example.test",
        )
        user.set_password("test-password")
        db.session.add(user)
        db.session.flush()

        business = Business(
            name="Render Bystander Restaurant",
            business_type="Restaurant",
            owner_id=user.id,
        )
        db.session.add(business)
        db.session.flush()

        menu = Menu(
            name="Bystander Special",
            description="Not the render fixture's business",
            price=1800.0,
            category="Mains",
            available=True,
            business_id=business.id,
        )
        db.session.add(menu)
        db.session.flush()

        customer = Customer(
            name="Render Bystander Customer",
            phone="+22900000002",
            business_id=business.id,
        )
        db.session.add(customer)
        db.session.flush()

        # A draft that has to survive, together with the business and
        # the customer it belongs to.
        draft = PendingOrder(
            business_id=business.id,
            customer_id=customer.id,
            items_json=(
                '[{"name": "Bystander Special", "quantity": 3, '
                '"price": 1800.0, "subtotal": 5400.0}]'
            ),
            total_price=5400.0,
            status="pending",
        )
        db.session.add(draft)
        db.session.commit()

        yield {
            "user_id": user.id,
            "business_id": business.id,
            "menu_id": menu.id,
            "customer_id": customer.id,
        }


@pytest.fixture
def bystander_outlives_the_tenant_fixture(
    app,
    bystander_tenant,
):
    """
    Assert, once `tenant` has been torn down, that its teardown only
    removed the rows it created.
    """

    from database.db import db
    from models.user import User
    from models.business import Business
    from models.menu import Menu
    from models.customer import Customer
    from models.pending_order import PendingOrder

    yield

    with app.app_context():

        db.create_all()

        assert Business.query.filter_by(
            id=bystander_tenant["business_id"],
        ).first() is not None, (
            "the render fixture deleted a business it did not create"
        )

        assert User.query.filter_by(
            id=bystander_tenant["user_id"],
        ).first() is not None, (
            "the render fixture deleted a user it did not create"
        )

        assert Menu.query.filter_by(
            id=bystander_tenant["menu_id"],
        ).first() is not None, (
            "the render fixture deleted a menu it did not create"
        )

        assert Customer.query.filter_by(
            id=bystander_tenant["customer_id"],
        ).first() is not None, (
            "the render fixture deleted a customer it did not create"
        )

        assert PendingOrder.query.filter_by(
            business_id=bystander_tenant["business_id"],
            customer_id=bystander_tenant["customer_id"],
        ).first() is not None, (
            "the render fixture orphaned a pending order by deleting "
            "the business and customer behind it, which frees the row "
            "ids for the next tenant to be handed and adopts"
        )

        db.session.query(PendingOrder).filter_by(
            business_id=bystander_tenant["business_id"],
            customer_id=bystander_tenant["customer_id"],
        ).delete(synchronize_session=False)
        db.session.query(Menu).filter_by(
            id=bystander_tenant["menu_id"],
        ).delete(synchronize_session=False)
        db.session.query(Customer).filter_by(
            id=bystander_tenant["customer_id"],
        ).delete(synchronize_session=False)
        db.session.query(Business).filter_by(
            id=bystander_tenant["business_id"],
        ).delete(synchronize_session=False)
        db.session.query(User).filter_by(
            id=bystander_tenant["user_id"],
        ).delete(synchronize_session=False)
        db.session.commit()


def test_the_tenant_fixture_cleans_up_after_itself_only(
    bystander_outlives_the_tenant_fixture,
    bystander_tenant,
    tenant,
):
    """
    The teardown must remove the rows this fixture created and nothing
    else.

    It used to truncate the business, menu, customer and user tables
    wholesale. That is invisible while the suite runs one module at a
    time, because every module re-seeds whatever it needs. In a full
    run it deleted rows other modules were still relying on, and -
    because PendingOrder was not in the list - it left those
    customers' drafts behind as orphans. SQLite then handed the freed
    row ids out again, and a module that allocated the same
    business_id and customer_id merged into the orphan and reported
    another tenant's items as its own.

    Two assertions pin the property that was missing.

    In the body: the two fixtures were handed distinct identities in
    the first place. Without that, "the bystander survived" proves
    nothing - if both tenants had been given the same business_id, the
    bystander's rows would have been indistinguishable from the rows
    the tenant fixture owns, and a teardown that deleted either set
    would look identical to a teardown that deleted both correctly.

    In the fixture's teardown: the bystander's business, user, menu,
    customer and draft are all still there, which pytest orders after
    the tenant fixture's teardown because this test asks for
    bystander_tenant ahead of tenant.
    """

    assert tenant["business_id"] != bystander_tenant["business_id"], (
        "the two tenants must not share a business id, otherwise the "
        "survival checks below cannot distinguish them"
    )

    assert tenant["customer_id"] != bystander_tenant["customer_id"], (
        "the two tenants must not share a customer id, otherwise a "
        "draft written by one is indistinguishable from the other's"
    )

    assert tenant["user_id"] != bystander_tenant["user_id"], (
        "the two tenants must not share a user id"
    )


def test_homepage_renders(client):
    response = client.get("/")

    assert response.status_code == 200

    body = response.get_data(as_text=True)

    assert "Let your business" in body
    assert "Botify AI Platform" in body


def test_homepage_has_every_editorial_section(client):
    """
    The homepage was rebuilt from scratch. This pins the section
    anchors the navigation links to, so losing one is a failure
    rather than a dead link.
    """

    body = client.get("/").get_data(as_text=True)

    for anchor in (
        'id="platform"',
        'id="features"',
        'id="conversations"',
        'id="operations"',
        'id="intelligence"',
        'id="workflow"',
        'id="company"',
    ):
        assert anchor in body, f"homepage is missing section {anchor}"


def test_homepage_has_no_inline_style_blocks(client):
    """
    Styling lives in the stylesheet layer. A reintroduced inline
    <style> block is how the order station and the demo page ended
    up with their own competing palettes.
    """

    body = client.get("/").get_data(as_text=True)

    assert "<style" not in body


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/about",
        "/login",
        "/register",
        "/support",
        "/support/tickets",
        "/dashboard",
    ],
)
def test_public_pages_render(client, path):
    response = client.get(path)

    assert response.status_code == 200, (
        f"{path} returned {response.status_code}"
    )

    body = response.get_data(as_text=True)

    assert "<html" in body
    assert "Traceback" not in body


@pytest.mark.parametrize(
    "template",
    [
        "/business/{business_id}",
        "/business/{business_id}/orders",
        "/business/{business_id}/customers",
        "/business/{business_id}/customer/{customer_id}",
        "/business/{business_id}/menu/create",
        "/business/{business_id}/orders/create",
        "/business/{business_id}/ai",
        "/business/{business_id}/ai-order",
        "/business/{business_id}/order-station",
        "/business/{business_id}/settings",
        "/create-business",
        "/menu/{menu_id}/edit",
    ],
)
def test_authenticated_pages_render(client, tenant, template):
    path = template.format(**tenant)

    response = client.get(path)

    assert response.status_code == 200, (
        f"{path} returned {response.status_code}"
    )

    body = response.get_data(as_text=True)

    assert "<html" in body
    assert "Traceback" not in body


def test_order_station_renders_its_actions(client, tenant):
    """
    The station page lost a 170-line inline stylesheet and gained
    real classes. Its action buttons come from the order
    lifecycle, so an unacknowledged NEW order must still offer
    them.
    """

    response = client.get(
        f"/business/{tenant['business_id']}/order-station"
    )

    assert response.status_code == 200

    body = response.get_data(as_text=True)

    assert "station-shell" in body
    assert "station-btn" in body

    # The inline style block must be gone.
    assert "<style" not in body


def test_every_page_carries_the_shared_shell(client, tenant):
    """
    base.html is what makes every page look like the same product:
    skip link, nav, main landmark, stylesheet. A template that
    extends base.html must get all of it.
    """

    paths = [
        "/",
        "/login",
        "/dashboard",
        f"/business/{tenant['business_id']}",
        f"/business/{tenant['business_id']}/orders",
    ]

    for path in paths:

        body = client.get(path).get_data(as_text=True)

        assert "css/style.css" in body, f"{path} lost the stylesheet"
        assert "Skip to content" in body, f"{path} lost the skip link"
        assert 'class="app-nav"' in body, f"{path} lost the nav"
        assert 'id="main-content"' in body, f"{path} lost the main landmark"
        assert "<h1" in body, f"{path} has no level-one heading"


def test_navigation_targets_resolve(client):
    """
    The new nav and footer are dense with internal links. Every
    one must point at a real route.
    """

    from app import app as flask_app

    body = client.get("/").get_data(as_text=True)

    hrefs = set(re.findall(r'href="(/[^"#?]*)"', body))

    rules = {
        str(rule)
        for rule in flask_app.url_map.iter_rules()
        if rule.endpoint != "static"
    }

    def resolves(path):
        # Static files are served by the static endpoint.
        if path.startswith("/static/"):
            return True

        # Dynamic segments: compare on the shape of the rule.
        target = [r for r in rules if _shape(r) == _shape(path)]

        return bool(target)

    for href in sorted(hrefs):

        assert resolves(href), (
            f"homepage links to {href}, which matches no route"
        )


def _shape(path):
    """Replace <converter:name> segments so /a/1 matches /a/<int:x>."""

    return re.sub(r"<[^>]+>", "*", path)


def test_css_files_are_all_served(client):
    """
    A 404 on a stylesheet renders the page unstyled with HTTP 200,
    so this has to be asserted rather than assumed.
    """

    import glob
    import os

    here = os.path.dirname(os.path.abspath(__file__))

    for path in glob.glob(os.path.join(here, "static", "css", "*.css")):

        name = os.path.basename(path)

        response = client.get(f"/static/css/{name}")

        assert response.status_code == 200, (
            f"static/css/{name} is not served"
        )

        assert len(response.get_data()) > 0

def test_demo_page_renders(app, tenant):
    """
    demo.html had an 892-line inline stylesheet, now demo.css. It
    is reachable only through a signed trial token, so nothing
    else in the suite exercises it.
    """

    from app import create_demo_trial_token

    token = create_demo_trial_token(tenant["business_id"])

    with app.test_client() as demo_client:

        response = demo_client.get(f"/demo/trial/{token}")

        assert response.status_code == 200, (
            f"demo page returned {response.status_code}"
        )

        body = response.get_data(as_text=True)

        assert 'class="app"' in body
        assert 'class="messages"' in body
        assert "<style" not in body


def test_demo_expired_page_renders_and_links_the_design_system(
    app,
):
    """
    This template never extended base.html and used to link no
    stylesheet at all, relying entirely on its inline <style>. It
    now links the token layer directly.
    """

    with app.test_client() as client:

        response = client.get("/demo/trial/not-a-real-token")

        assert response.status_code == 410

        body = response.get_data(as_text=True)

        assert "css/variables.css" in body
        assert "css/demo_expired.css" in body
        assert "<style" not in body
        assert "Demo trial expired" in body
