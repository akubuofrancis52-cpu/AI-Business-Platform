from datetime import datetime, timezone

from database.db import db


class Order(db.Model):

    __tablename__ = "order"

    # ==========================================================
    # PRE-EXISTING COLUMNS
    # ==========================================================
    #
    # Everything above the Phase 1 block keeps its original physical
    # order. That is deliberate: other parts of this repository read
    # these tables positionally (the cleanup diagnostics script and
    # its tests), and the Phase 1 migration appends columns via
    # ALTER TABLE. A fresh database created from this model and a
    # migrated database must agree on column order, so new columns
    # are only ever appended at the end of the class body.

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    customer_name = db.Column(
        db.String(100),
        nullable=False
    )

    customer_phone = db.Column(
        db.String(50),
        nullable=False
    )

    delivery_address = db.Column(
        db.String(255),
        nullable=True
    )

    total_price = db.Column(
        db.Float,
        nullable=False
    )

    # ==========================================================
    # LIFECYCLE
    # ==========================================================
    #
    # `status` moved from free-form strings to the canonical
    # vocabulary in services/orders/lifecycle.py. Existing rows keep
    # their old values and are normalized on read; new rows are
    # written only through transition_order_status().
    #
    # Nothing writes this column directly. The dashboard route, the AI
    # cancel tool and the order executor all go through the lifecycle
    # service, so an illegal move is impossible rather than merely
    # discouraged.
    status = db.Column(
        db.String(50),
        default="NEW",
        index=True,
    )

    # ==========================================================
    # PAYMENT
    # ==========================================================

    payment_status = db.Column(
        db.String(50),
        nullable=False,
        default="Unpaid"
    )

    payment_token = db.Column(
        db.String(150),
        nullable=True
    )

    payment_method = db.Column(
        db.String(50),
        nullable=True
    )

    payment_transaction_id = db.Column(
        db.String(150),
        nullable=True
    )

    paid_at = db.Column(
        db.DateTime,
        nullable=True
    )

    # ==========================================================
    # TIMESTAMPS
    # ==========================================================

    created_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=True
    )

    # ==========================================================
    # RELATIONSHIPS
    # ==========================================================

    customer_id = db.Column(
        db.Integer,
        db.ForeignKey("customer.id"),
        nullable=True
    )

    business_id = db.Column(
        db.Integer,
        db.ForeignKey("business.id"),
        nullable=False
    )

    # ==========================================================
    # CONCURRENCY
    # ==========================================================

    revision = db.Column(
        db.Integer,
        nullable=False,
        default=0
    )

    # ==========================================================
    # HELPERS
    # ==========================================================

    def mark_as_paid(
        self,
        payment_method=None,
        transaction_id=None
    ):
        """
        Mark this order as paid.

        Revenue should only be counted after this method
        has been called following verified payment confirmation.
        """

        self.payment_status = "Paid"

        if not self.paid_at:
            self.paid_at = datetime.now(timezone.utc)

        if payment_method:
            self.payment_method = payment_method

        if transaction_id:
            self.payment_transaction_id = transaction_id

    def mark_as_unpaid(self):
        """
        Mark the order as unpaid.
        """
        self.payment_status = "Unpaid"
        self.payment_method = None
        self.payment_token = None
        self.payment_transaction_id = None
        self.paid_at = None

    # `items` is the relationship backref set by OrderItem.order.
    # Defining a same-named @property here shadowed the
    # SQLAlchemy-managed attribute, which raised SAWarning on
    # configure_mappers() and silently turned `order.items.append`
    # into a no-op (the property returned a throwaway query result).

    # ==========================================================
    # PHASE 1 — RESTAURANT OPERATIONS (APPENDED)
    # ==========================================================

    # ==========================================================
    # DELIVERY DETAIL
    # ==========================================================

    delivery_notes = db.Column(
        db.String(255),
        nullable=True,
    )

    delivery_fee = db.Column(
        db.Float,
        nullable=True,
    )

    # ==========================================================
    # FULFILLMENT
    # ==========================================================
    #
    # Fulfillment is NOT payment. `fulfillment_method` answers "how
    # does this order leave the restaurant" and `payment_status`
    # answers "has this order been paid for". Every combination is
    # legal: PICKUP+PAID, PICKUP+UNPAID, DELIVERY+PAID,
    # DELIVERY+UNPAID. Coupling them would make "pay at the counter"
    # unrepresentable and "deliver now, pay later" unrepresentable.

    fulfillment_method = db.Column(
        db.String(20),
        nullable=True,
        index=True,
    )

    fulfillment_notes = db.Column(
        db.String(255),
        nullable=True,
    )

    # When the customer said they would arrive. Deliberately a plain
    # timestamp, not a scheduler: nothing books a kitchen slot yet.
    # It is recorded so the restaurant can see the customer's stated
    # intent and the customer can be told something truthful later.
    requested_pickup_time = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    # ==========================================================
    # PICKUP VERIFICATION
    # ==========================================================
    #
    # Only the hash is stored. The plaintext code is delivered to the
    # customer once and never written to the database, so a database
    # leak does not hand an attacker every active pickup code.
    #
    # The code is a salted PBKDF2 hash, so it cannot be brute-forced
    # from a stolen row in the time an attacker has.

    pickup_code_hash = db.Column(
        db.String(255),
        nullable=True,
    )

    pickup_code_salt = db.Column(
        db.String(64),
        nullable=True,
    )

    pickup_code_expires_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    pickup_code_generated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    pickup_verified_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    pickup_verified_by = db.Column(
        db.String(150),
        nullable=True,
    )

    # ==========================================================
    # REJECTION
    # ==========================================================
    #
    # Set by staff only. The LLM never chooses this value; it may
    # only produce customer-facing wording afterwards.

    rejection_reason = db.Column(
        db.String(50),
        nullable=True,
    )

    rejection_note = db.Column(
        db.String(255),
        nullable=True,
    )

    rejected_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    # ==========================================================
    # LIFECYCLE TIMESTAMPS
    # ==========================================================
    #
    # One column per state that has an operational meaning, so the
    # order station and the kitchen ticket can answer "how long has
    # this been PREPARING" without replaying a status history.

    accepted_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    preparing_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    ready_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    ready_for_pickup_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    out_for_delivery_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    delivered_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    picked_up_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    completed_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    cancelled_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
    )

    # ==========================================================
    # MANUAL CREATE IDEMPOTENCY (APPENDED)
    # ==========================================================
    #
    # A manual order form carries a random, single-use key generated
    # when the form is rendered. If the same form is submitted twice —
    # a double-click, a refresh, a retried request — the second write
    # finds the first order by this key and returns it instead of
    # inserting a duplicate.
    #
    # The key is scoped to the business through the composite unique
    # constraint below: the same key presented to a different
    # restaurant is a different order, so one tenant can never collide
    # with another's key. Orders written by any other path (AI, the
    # order station, imports) leave the column NULL, and because NULLs
    # are distinct in both SQLite and PostgreSQL, any number of them
    # coexist under the constraint.

    idempotency_key = db.Column(
        db.String(64),
        nullable=True,
    )

    __table_args__ = (
        db.Index(
            "uq_order_business_idempotency_key",
            "business_id",
            "idempotency_key",
            unique=True,
        ),
    )

    # ==========================================================
    # PHASE 1 — DERIVED VIEWS
    # ==========================================================
    #
    # Read helpers, not stored state. Each delegates to
    # services/orders/lifecycle.py, which owns the vocabulary, so a
    # second definition of "what states exist" can never appear here.

    @property
    def canonical_status(self):
        """
        The status in the canonical vocabulary, or None if the stored
        value cannot be understood.
        """

        from services.orders.lifecycle import normalize_status

        return normalize_status(self.status)

    @property
    def normalized_fulfillment_method(self):
        """
        The fulfillment in canonical form.

        Falls back to what the presence of a delivery address implies
        for rows written before the column existed. This is a display
        and validation fallback for historical data only; it is never
        used to guess the fulfillment of a new customer order.
        """

        from services.orders.lifecycle import (
            default_fulfillment_method,
            normalize_fulfillment_method,
        )

        return (
            normalize_fulfillment_method(
                self.fulfillment_method
            )
            or default_fulfillment_method(
                self.delivery_address
            )
        )