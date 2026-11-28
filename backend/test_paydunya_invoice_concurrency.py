from __future__ import annotations

import threading

import app as app_module
from app import app
from database.db import db
from models.business import Business
from models.order import Order
from models.order_item import OrderItem
from models.payment import Payment
from models.user import User


def _create_test_order():
    user = User(
        username="paydunya-concurrency-test-owner",
        email="paydunya-concurrency-test@example.invalid",
        password="test-only-hash-placeholder",
    )
    db.session.add(user)
    db.session.flush()

    business = Business(
        name="PayDunya Concurrency Test Restaurant",
        business_type="restaurant",
        owner_id=user.id,
    )
    db.session.add(business)
    db.session.flush()

    order = Order(
        customer_name="Concurrency Test Customer",
        customer_phone="TEST-PAYDUNYA-CONCURRENCY",
        total_price=2500,
        status="Pending",
        payment_status="Unpaid",
        business_id=business.id,
    )
    db.session.add(order)
    db.session.flush()

    db.session.add(
        OrderItem(
            name="Test Meal",
            quantity=1,
            price=2500,
            subtotal=2500,
            order_id=order.id,
        )
    )
    db.session.commit()
    return user.id, business.id, order.id


def _delete_test_order(user_id, business_id, order_id):
    Payment.query.filter_by(order_id=order_id).delete(synchronize_session=False)
    OrderItem.query.filter_by(order_id=order_id).delete(synchronize_session=False)
    Order.query.filter_by(id=order_id).delete(synchronize_session=False)
    Business.query.filter_by(id=business_id).delete(synchronize_session=False)
    User.query.filter_by(id=user_id).delete(synchronize_session=False)
    db.session.commit()


def test_concurrent_invoice_creation(monkeypatch):
    """Two threads requesting one order must reuse one PayDunya invoice.

    The test uses only the isolated SQLite database configured by conftest
    and a mocked HTTP boundary. No real PayDunya request is made.
    """
    with app.app_context():
        user_id, business_id, order_id = _create_test_order()

    monkeypatch.setattr(app_module, "PAYDUNYA_MASTER_KEY", "test-master-key")
    monkeypatch.setattr(app_module, "PAYDUNYA_PRIVATE_KEY", "test-private-key")
    monkeypatch.setattr(app_module, "PAYDUNYA_TOKEN", "test-token")
    monkeypatch.setattr(
        app_module,
        "PAYDUNYA_CREATE_URL",
        "https://paydunya.invalid/checkout-invoice/create",
    )

    calls = []
    calls_lock = threading.Lock()
    results = []
    errors = []
    results_lock = threading.Lock()
    barrier = threading.Barrier(2)

    class FakeResponse:
        status_code = 200
        ok = True
        text = (
            '{"response_code":"00","token":"TEST_CONCURRENT_TOKEN",'
            '"response_text":"https://checkout.example.invalid/test"}'
        )

        def json(self):
            return {
                "response_code": "00",
                "token": "TEST_CONCURRENT_TOKEN",
                "response_text": "https://checkout.example.invalid/test",
            }

    def fake_post(*args, **kwargs):
        with calls_lock:
            calls.append((args, kwargs))
        return FakeResponse()

    monkeypatch.setattr("requests.post", fake_post)

    def worker():
        try:
            with app.app_context():
                local_order = db.session.get(Order, order_id)
                assert local_order is not None
                barrier.wait(timeout=5)
                result = app_module.create_paydunya_invoice(local_order)
                with results_lock:
                    results.append(result)
        except Exception as exc:
            with results_lock:
                errors.append(exc)

    try:
        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)

        assert all(not thread.is_alive() for thread in threads), "Invoice workers did not finish."
        assert not errors, errors
        assert len(results) == 2, results
        assert all(result.get("success") is True for result in results), results
        assert len(calls) == 1, f"Expected one provider request, got {len(calls)}"
        assert {result.get("token") for result in results} == {"TEST_CONCURRENT_TOKEN"}
        assert {
            result.get("checkout_url") for result in results
        } == {"https://checkout.example.invalid/test"}

        with app.app_context():
            final_order = db.session.get(Order, order_id)
            final_payment = Payment.query.filter_by(order_id=order_id).one()
            assert final_order.payment_token == "TEST_CONCURRENT_TOKEN"
            assert final_order.payment_status == "Unpaid"
            assert final_payment.status == "Pending"
            assert final_payment.checkout_url == "https://checkout.example.invalid/test"
    finally:
        with app.app_context():
            _delete_test_order(user_id, business_id, order_id)
