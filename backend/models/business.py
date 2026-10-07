from datetime import datetime, timezone

from sqlalchemy import text

from database.db import db


class Business(db.Model):

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    name = db.Column(
        db.String(150),
        nullable=False
    )

    business_type = db.Column(
        db.String(50),
        nullable=False
    )

    address = db.Column(
        db.String(255)
    )

    phone = db.Column(
        db.String(30)
    )

    # Optional short profile text the owner writes during onboarding.
    # Not read by the AI prompt (the prompt reads the facts below);
    # it is profile information, not a business rule.
    description = db.Column(
        db.String(500),
        nullable=True
    )

    opening_hours = db.Column(
        db.Text,
        nullable=True
    )

    # Structured form of the opening hours, written by the onboarding
    # hours editor as one JSON object per weekday, e.g.
    #
    #   {"mon": {"closed": false, "from": "09:00", "to": "22:00"}, ...}
    #
    # `opening_hours` above stays the human-readable summary derived
    # from it, because that is the field the AI prompt reads today.
    # Availability questions read this column, never a re-parse of
    # prose. NULL means the restaurant has never saved structured
    # hours (legacy free-text configuration).
    opening_hours_json = db.Column(
        db.Text,
        nullable=True
    )

    delivery_policy = db.Column(
        db.Text,
        nullable=True
    )

    @property
    def accepts_orders_manually(self):
        """
        Must a staff member accept before the kitchen may start?

        HYBRID is reported as True here: the automatic rules it will
        eventually describe do not exist yet, so treating it as
        automatic would mean accepting orders nobody has approved.
        """

        return self.order_acceptance_mode != "AUTO_ACCEPT"

    def fulfillment_enabled(self, method):
        """
        Does this restaurant offer this fulfillment method?
        """

        if method == "PICKUP":
            return bool(self.fulfillment_pickup_enabled)

        if method == "DELIVERY":
            return bool(self.fulfillment_delivery_enabled)

        return False

    # ========================================================
    # WHATSAPP CLOUD API
    # ========================================================

    whatsapp_phone_number_id = db.Column(
        db.String(100),
        unique=True,
        nullable=True
    )

    # When an operator confirmed that the business above really owns
    # this WhatsApp number.
    #
    # The mapping answers a question no program can answer: whose
    # restaurant is this number? A wrong value does not fail, it
    # answers a real customer with another tenant's menu and prices,
    # so the fact that a human confirmed it is stored next to it
    # rather than inferred from the value being present.
    #
    # NULL means unconfirmed. The resolver refuses to route to an
    # unconfirmed mapping only in the sense that it refuses to guess:
    # it routes to whatever is mapped, and this column is what tells
    # an operator that the answer has not been checked yet.
    whatsapp_phone_number_id_confirmed_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True
    )

    @property
    def whatsapp_number_confirmed(self):
        return (
            self.whatsapp_phone_number_id_confirmed_at
            is not None
        )

    @property
    def whatsapp_number_needs_confirmation(self):
        return (
            bool(self.whatsapp_phone_number_id)
            and self.whatsapp_phone_number_id_confirmed_at
            is None
        )

    owner_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id"),
        nullable=False
    )

    menus = db.relationship(
        "Menu",
        backref="business",
        lazy=True,
        cascade="all, delete-orphan"
    )

    orders = db.relationship(
        "Order",
        backref="business",
        lazy=True,
        cascade="all, delete-orphan"
    )

    customers = db.relationship(
        "Customer",
        backref="business",
        lazy=True,
        cascade="all, delete-orphan"
    )

    # At most one onboarding pointer per restaurant (enforced by the
    # unique constraint on RestaurantOnboarding.business_id as well).
    onboarding = db.relationship(
        "RestaurantOnboarding",
        backref="business",
        lazy=True,
        cascade="all, delete-orphan",
        uselist=False
    )

    # Phase 1.2 menu management. Deleting a restaurant takes its
    # categories with it; a category is meaningless without its owner
    # and must never survive to be adopted by another tenant.
    menu_categories = db.relationship(
        "MenuCategory",
        backref=db.backref("business", lazy=True),
        lazy=True,
        cascade="all, delete-orphan"
    )

    # ========================================================
    # RESTAURANT OPERATIONS CONFIGURATION
    # ========================================================
    #
    # These are restaurant policy, so they live on the Business and
    # are read by the deterministic backend. The LLM never sees them
    # as something it may decide: "is pickup available" and "does
    # this order need manual acceptance" are facts about the
    # restaurant, not interpretations of a sentence.

    # `server_default` as well as `default`: parts of this codebase
    # insert Business rows with raw SQL and an explicit column list
    # (test fixtures and the production diagnostic scripts). An ORM
    # default does not apply to those, so without a server default a
    # NOT NULL column with no database-level value fails the INSERT.
    # The migration declares the same defaults.
    fulfillment_delivery_enabled = db.Column(
        db.Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )

    fulfillment_pickup_enabled = db.Column(
        db.Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )

    # MANUAL_ACCEPT / AUTO_ACCEPT / HYBRID.
    #
    # Deliberately not an LLM decision and not a per-message
    # decision. It is restaurant configuration, resolved per business
    # by the order core. HYBRID is accepted as a value now so the
    # future hybrid rules do not need another migration, but Phase 1
    # treats it as MANUAL_ACCEPT because the automatic-accept rules do
    # not exist yet.
    order_acceptance_mode = db.Column(
        db.String(20),
        nullable=False,
        default="MANUAL_ACCEPT",
        server_default=text("'MANUAL_ACCEPT'"),
    )

    # How long the restaurant says it takes. Used for customer-facing
    # wording ONLY after the order has actually been accepted. It is
    # never a promise made on an unaccepted order.
    estimated_preparation_minutes = db.Column(
        db.Integer,
        nullable=True,
    )
