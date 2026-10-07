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
        db.session.rollback()

        for model in (
            OrderItem,
            Order,
            Customer,
            Menu,
            Business,
            User,
        ):
            db.session.query(model).delete()

        db.session.commit()
        db.session.remove()


@pytest.fixture
def client(app, tenant):
    test_client = app.test_client()

    with test_client.session_transaction() as session:
        session["user_id"] = tenant["user_id"]

    return test_client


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
