from uuid import uuid4

import app as app_module
from app import app
from database.db import db
from models.business import Business
from models.order import Order
from models.payment import Payment
from models.user import User


def _seed_order(currency="XOF"):
    suffix = uuid4().hex
    owner = User(
        username=f"paydunya-integrity-{suffix}",
        email=f"paydunya-integrity-{suffix}@example.test",
        password="test-only-hash",
    )
    db.session.add(owner)
    db.session.flush()
    business = Business(
        name="PayDunya Integrity Restaurant",
        business_type="restaurant",
        owner_id=owner.id,
    )
    db.session.add(business)
    db.session.flush()
    token = f"pd-{suffix}"
    order = Order(
        customer_name="Integrity Customer",
        customer_phone=f"+229{suffix[:8]}",
        total_price=2500,
        status="Pending",
        payment_status="Unpaid",
        payment_method="PayDunya",
        payment_token=token,
        currency_code=currency,
        business_id=business.id,
    )
    db.session.add(order)
    db.session.flush()
    payment = Payment(
        order_id=order.id,
        business_id=business.id,
        amount=2500,
        status="Pending",
        method="PayDunya",
    )
    db.session.add(payment)
    db.session.commit()
    return owner.id, business.id, order.id, payment.id, token


def _provider_result(token, **overrides):
    result = {
        "success": True,
        "status": "completed",
        "invoice_token": token,
        "total_amount": "2500",
        "transaction_id": f"tx-{uuid4().hex}",
        "payment_method": "mtn-benin",
        "custom_data": {"order_id": "1", "business_id": "1"},
    }
    result.update(overrides)
    return result


def _cleanup(ids):
    owner_id, business_id, order_id, payment_id, _ = ids
    payment = db.session.get(Payment, payment_id)
    order = db.session.get(Order, order_id)
    business = db.session.get(Business, business_id)
    owner = db.session.get(User, owner_id)
    for record in (payment, order, business, owner):
        if record is not None:
            db.session.delete(record)
    db.session.commit()


def test_completed_payment_requires_matching_invoice_token_and_tenant_metadata(monkeypatch):
    with app.app_context():
        ids = _seed_order()
        _, business_id, order_id, payment_id, token = ids
        provider_result = _provider_result(
            token,
            transaction_id=f"stable-{uuid4().hex}",
            custom_data={"order_id": str(order_id), "business_id": str(business_id)},
        )
        monkeypatch.setattr(
            app_module,
            "confirm_paydunya_payment",
            lambda requested: provider_result,
        )
        result = app_module.process_paydunya_payment(token)
        duplicate = app_module.process_paydunya_payment(token)
        order = db.session.get(Order, order_id)
        payment = db.session.get(Payment, payment_id)
        assert result["paid"] is True
        assert duplicate["paid"] is True
        assert duplicate["already_processed"] is True
        assert order.payment_status == "Paid"
        assert payment.status == "Paid"
        _cleanup(ids)


def test_completed_payment_rejects_wrong_invoice_token(monkeypatch):
    with app.app_context():
        ids = _seed_order()
        _, _, order_id, payment_id, token = ids
        monkeypatch.setattr(
            app_module,
            "confirm_paydunya_payment",
            lambda requested: _provider_result(
                requested,
                invoice_token="a-different-provider-invoice",
                custom_data={"order_id": str(order_id), "business_id": str(ids[1])},
            ),
        )
        result = app_module.process_paydunya_payment(token)
        assert result["paid"] is False
        assert db.session.get(Order, order_id).payment_status == "Unpaid"
        assert db.session.get(Payment, payment_id).status == "Pending"
        _cleanup(ids)


def test_completed_payment_rejects_cross_tenant_custom_data(monkeypatch):
    with app.app_context():
        ids = _seed_order()
        _, _, order_id, payment_id, token = ids
        monkeypatch.setattr(
            app_module,
            "confirm_paydunya_payment",
            lambda requested: _provider_result(
                requested,
                custom_data={"order_id": str(order_id), "business_id": "999999"},
            ),
        )
        result = app_module.process_paydunya_payment(token)
        assert result["paid"] is False
        assert db.session.get(Order, order_id).payment_status == "Unpaid"
        assert db.session.get(Payment, payment_id).status == "Pending"
        _cleanup(ids)


def test_completed_payment_rejects_amount_mismatch(monkeypatch):
    with app.app_context():
        ids = _seed_order()
        _, business_id, order_id, payment_id, token = ids
        monkeypatch.setattr(
            app_module,
            "confirm_paydunya_payment",
            lambda requested: _provider_result(
                requested,
                total_amount="2499",
                custom_data={"order_id": str(order_id), "business_id": str(business_id)},
            ),
        )
        result = app_module.process_paydunya_payment(token)
        assert result["paid"] is False
        assert db.session.get(Order, order_id).payment_status == "Unpaid"
        assert db.session.get(Payment, payment_id).status == "Pending"
        _cleanup(ids)


def test_completed_payment_rejects_non_xof_order(monkeypatch):
    with app.app_context():
        ids = _seed_order(currency="NGN")
        _, business_id, order_id, payment_id, token = ids
        monkeypatch.setattr(
            app_module,
            "confirm_paydunya_payment",
            lambda requested: _provider_result(
                requested,
                custom_data={"order_id": str(order_id), "business_id": str(business_id)},
            ),
        )
        result = app_module.process_paydunya_payment(token)
        assert result["paid"] is False
        assert db.session.get(Order, order_id).payment_status == "Unpaid"
        assert db.session.get(Payment, payment_id).status == "Pending"
        _cleanup(ids)


def test_undocumented_success_alias_does_not_mark_order_paid(monkeypatch):
    with app.app_context():
        ids = _seed_order()
        _, _, order_id, payment_id, token = ids
        monkeypatch.setattr(
            app_module,
            "confirm_paydunya_payment",
            lambda requested: _provider_result(
                requested,
                status="success",
            ),
        )
        result = app_module.process_paydunya_payment(token)
        assert result["paid"] is False
        assert result["status"] == "success"
        assert db.session.get(Order, order_id).payment_status == "Unpaid"
        assert db.session.get(Payment, payment_id).status == "Pending"
        _cleanup(ids)


def test_cancelled_invoice_is_recorded_and_order_stays_unpaid(monkeypatch):
    with app.app_context():
        ids = _seed_order()
        _, _, order_id, payment_id, token = ids
        monkeypatch.setattr(
            app_module,
            "confirm_paydunya_payment",
            lambda requested: _provider_result(requested, status="cancelled"),
        )
        result = app_module.process_paydunya_payment(token)
        order = db.session.get(Order, order_id)
        payment = db.session.get(Payment, payment_id)
        assert result["paid"] is False
        assert result["status"] == "cancelled"
        assert order.payment_status == "Unpaid"
        assert order.payment_token is None
        assert payment.status == "Cancelled"
        # A delayed duplicate callback for the old terminal token is harmless.
        stale = app_module.process_paydunya_payment(token)
        assert stale["success"] is True
        assert stale["paid"] is False
        assert stale["status"] == "unmatched"

        # A new checkout can be created after the provider confirms the old
        # invoice is terminal; the old token is no longer active.
        monkeypatch.setattr(app_module, "PAYDUNYA_MASTER_KEY", "test-master")
        monkeypatch.setattr(app_module, "PAYDUNYA_PRIVATE_KEY", "test-private")
        monkeypatch.setattr(app_module, "PAYDUNYA_TOKEN", "test-token")
        monkeypatch.setattr(
            app_module,
            "PAYDUNYA_CREATE_URL",
            "https://paydunya.invalid/checkout-invoice/create",
        )

        class FakeResponse:
            ok = True
            status_code = 200

            def json(self):
                return {
                    "response_code": "00",
                    "token": "replacement-invoice-token",
                    "response_text": "https://checkout.example.invalid/replacement",
                }

        monkeypatch.setattr("requests.post", lambda *args, **kwargs: FakeResponse())
        order = db.session.get(Order, order_id)
        retry = app_module.create_paydunya_invoice(order)
        assert retry["success"] is True
        assert retry["token"] == "replacement-invoice-token"
        assert db.session.get(Order, order_id).payment_token == "replacement-invoice-token"
        assert db.session.get(Payment, payment_id).status == "Pending"
        _cleanup(ids)


def test_failed_invoice_is_recorded_and_order_stays_unpaid(monkeypatch):
    with app.app_context():
        ids = _seed_order()
        _, _, order_id, payment_id, token = ids
        monkeypatch.setattr(
            app_module,
            "confirm_paydunya_payment",
            lambda requested: _provider_result(requested, status="failed"),
        )
        result = app_module.process_paydunya_payment(token)
        order = db.session.get(Order, order_id)
        payment = db.session.get(Payment, payment_id)
        assert result["paid"] is False
        assert result["status"] == "failed"
        assert order.payment_status == "Unpaid"
        assert order.payment_token is None
        assert payment.status == "Failed"
        _cleanup(ids)


def test_completed_payment_for_cancelled_order_is_flagged_for_review_not_paid(monkeypatch):
    with app.app_context():
        ids = _seed_order()
        _, business_id, order_id, payment_id, token = ids
        order = db.session.get(Order, order_id)
        order.status = "Cancelled"
        db.session.commit()
        monkeypatch.setattr(
            app_module,
            "confirm_paydunya_payment",
            lambda requested: _provider_result(
                requested,
                custom_data={"order_id": str(order_id), "business_id": str(business_id)},
            ),
        )
        result = app_module.process_paydunya_payment(token)
        order = db.session.get(Order, order_id)
        payment = db.session.get(Payment, payment_id)
        assert result["success"] is True
        assert result["paid"] is False
        assert result["status"] == "review_required"
        assert order.payment_status == "Unpaid"
        assert order.status == "Cancelled"
        assert payment.status == "NeedsReview"
        assert payment.transaction_id is not None
        _cleanup(ids)
