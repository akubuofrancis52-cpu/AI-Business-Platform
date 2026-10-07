"""
Persistent restaurant onboarding state.

One row per business, created the first time the owner opens the
setup wizard. The row is the *pointer* (which step to resume on,
when the AI test passed, when the restaurant went live); whether a
step is complete is always derived from real configuration — the
Business columns, the menu rows, the WhatsApp mapping — never from
a "the user visited this page" flag.

Nothing here duplicates the restaurant itself. Business information,
hours, service modes, menu and WhatsApp mapping stay where they
already were; this table only remembers where the owner was and
what has actually been proven.
"""

from datetime import datetime, timezone

from database.db import db


def _utcnow():
    return datetime.now(timezone.utc)


class RestaurantOnboarding(db.Model):

    __tablename__ = "restaurant_onboarding"

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    # Exactly one onboarding record per restaurant. The uniqueness is
    # a database constraint rather than an application check: two
    # concurrent first visits must not create two pointers that then
    # disagree about the current step.
    business_id = db.Column(
        db.Integer,
        db.ForeignKey("business.id"),
        nullable=False,
        unique=True
    )

    started_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=_utcnow
    )

    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow
    )

    # Hyphenated step slug from services.onboarding.service.STEP_ORDER.
    # Free text with a known vocabulary; the service refuses unknown
    # values rather than trusting this column blindly.
    current_step = db.Column(
        db.String(40),
        nullable=False,
        default="restaurant-info"
    )

    # PAYDUNYA (online checkout through the existing PayDunya
    # integration) or MANUAL (customer pays at fulfillment and staff
    # records it, the existing mark-paid flow). NULL means the owner
    # has not chosen yet, which is "not configured".
    payment_mode = db.Column(
        db.String(20),
        nullable=True
    )

    # Written only by the server after the real agent answered a test
    # turn with this restaurant's context loaded.
    ai_test_passed_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True
    )

    # Written only after every go-live prerequisite was re-validated
    # against the database at submit time.
    went_live_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True
    )

    @property
    def is_live(self):
        return self.went_live_at is not None
