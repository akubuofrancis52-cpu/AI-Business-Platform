from uuid import uuid4

from app import app
from database.db import db
from models.business import Business
from models.order import Order
from models.payment import Payment
from models.user import User


def _seed_order(payment_method, payment_status="Paid", payment_token=None, payment_record_method=None):
    suffix = uuid4().hex
    owner = User(
        username=f"unpay-owner-{suffix}",
        email=f"unpay-owner-{suffix}@example.test",
        password="test-only-hash",
    )
    db.session.add(owner)
    db.session.flush()
    business = Business(
        name=f"Unpay Restaurant {suffix}",
        business_type="restaurant",
        owner_id=owner.id,
    )
    db.session.add(business)
    db.session.flush()
    order = Order(
        customer_name="Payment Customer",
        customer_phone=f"+229{suffix[:8]}",
        delivery_address="Cotonou",
        total_price=2500,
        status="Pending",
        payment_status=payment_status,
        payment_method=payment_method,
        payment_token=payment_token,
        payment_transaction_id=(f"tx-{suffix}" if payment_method == "PayDunya" else None),
        business_id=business.id,
    )
    db.session.add(order)
    db.session.flush()
    payment = Payment(
        order_id=order.id,
        business_id=business.id,
        amount=2500,
        status=payment_status,
        method=payment_record_method or payment_method,
        transaction_id=(f"tx-{suffix}" if (payment_record_method or payment_method) == "PayDunya" else None),
    )
    db.session.add(payment)
    db.session.commit()
    return owner.id, business.id, order.id, payment.id


def _owner_client(owner_id):
    client = app.test_client()
    with client.session_transaction() as current:
        current["user_id"] = owner_id
    return client


def test_paydunya_paid_order_cannot_be_manually_marked_unpaid():
    with app.app_context():
        owner_id, business_id, order_id, payment_id = _seed_order(
            "PayDunya",
            payment_status="Paid",
            payment_token="paydunya-token-guard",
        )

    response = _owner_client(owner_id).post(
        f"/business/{business_id}/orders/{order_id}/unpay",
    )
    assert response.status_code == 400

    with app.app_context():
        order = db.session.get(Order, order_id)
        payment = db.session.get(Payment, payment_id)
        assert order.payment_status == "Paid"
        assert order.payment_method == "PayDunya"
        assert order.payment_token == "paydunya-token-guard"
        assert payment.status == "Paid"
        assert payment.method == "PayDunya"


def test_payment_ledger_paydunya_method_also_blocks_manual_unpay():
    with app.app_context():
        owner_id, business_id, order_id, payment_id = _seed_order(
            "Cash",
            payment_status="Paid",
            payment_token=None,
            payment_record_method="PayDunya",
        )

    response = _owner_client(owner_id).post(
        f"/business/{business_id}/orders/{order_id}/unpay",
    )
    assert response.status_code == 400

    with app.app_context():
        order = db.session.get(Order, order_id)
        payment = db.session.get(Payment, payment_id)
        assert order.payment_status == "Paid"
        assert payment.status == "Paid"
        assert payment.method == "PayDunya"


def test_manual_cash_unpay_reconciles_payment_record():
    with app.app_context():
        owner_id, business_id, order_id, payment_id = _seed_order(
            "Cash",
            payment_status="Paid",
            payment_record_method="Cash",
        )

    response = _owner_client(owner_id).post(
        f"/business/{business_id}/orders/{order_id}/unpay",
    )
    assert response.status_code == 302

    with app.app_context():
        order = db.session.get(Order, order_id)
        payment = db.session.get(Payment, payment_id)
        assert order.payment_status == "Unpaid"
        assert order.payment_method is None
        assert payment.status == "Pending"
        assert payment.method is None
        assert payment.transaction_id is None
        assert payment.paid_at is None


def test_manual_cash_payment_creates_payment_ledger_record():
    with app.app_context():
        owner_id, business_id, order_id, payment_id = _seed_order(
            "Cash",
            payment_status="Unpaid",
            payment_record_method="Cash",
        )
        db.session.delete(db.session.get(Payment, payment_id))
        db.session.commit()

    response = _owner_client(owner_id).post(
        f"/business/{business_id}/orders/{order_id}/pay",
        data={"payment_method": "Cash", "payment_transaction_id": "cash-receipt-001"},
    )
    assert response.status_code == 302

    with app.app_context():
        order = db.session.get(Order, order_id)
        payment = Payment.query.filter_by(order_id=order_id).one()
        assert order.payment_status == "Paid"
        assert order.payment_method == "Cash"
        assert payment.status == "Paid"
        assert payment.method == "Cash"
        assert payment.transaction_id == "cash-receipt-001"
        assert payment.amount == 2500


def test_manual_cash_payment_updates_existing_ledger_record():
    with app.app_context():
        owner_id, business_id, order_id, payment_id = _seed_order(
            "Cash",
            payment_status="Unpaid",
            payment_record_method="Cash",
        )

    response = _owner_client(owner_id).post(
        f"/business/{business_id}/orders/{order_id}/pay",
        data={"payment_method": "Cash"},
    )
    assert response.status_code == 302

    with app.app_context():
        order = db.session.get(Order, order_id)
        payment = db.session.get(Payment, payment_id)
        assert order.payment_status == "Paid"
        assert payment.status == "Paid"
        assert payment.method == "Cash"
        assert payment.transaction_id is None
        assert payment.paid_at is not None


def test_manual_payment_cannot_override_paydunya_payment_ledger():
    with app.app_context():
        owner_id, business_id, order_id, payment_id = _seed_order(
            "Cash",
            payment_status="Unpaid",
            payment_record_method="PayDunya",
        )

    response = _owner_client(owner_id).post(
        f"/business/{business_id}/orders/{order_id}/pay",
        data={"payment_method": "Cash"},
    )
    assert response.status_code == 400

    with app.app_context():
        order = db.session.get(Order, order_id)
        payment = db.session.get(Payment, payment_id)
        assert order.payment_status == "Unpaid"
        assert payment.status == "Unpaid"
        assert payment.method == "PayDunya"
