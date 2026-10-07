"""
Phase 1.1 restaurant onboarding: focused tests.

Two levels, deliberately separate:

    * the deterministic service, exercised directly with no HTTP
      and no network, so a validation rule cannot regress silently;
    * the routes, driven through the real Flask test client, because
      what the owner actually experiences is the route's behaviour —
      which value got written, what survived a rejected submission,
      and whether another tenant can reach any of it.

The recurring theme is that completion is *derived*. These tests
therefore assert the negative too: visiting a step, rendering the
page, or posting the "done" value must never by itself mark a step
complete, and the go-live gate must be re-validated against the
database at submit time rather than trusting what the browser was
last shown.

A note on the app context: Flask-SQLAlchemy scopes its session to the
application context, so an ORM object handed out of one context and
mutated in another is detached and the write is silently dropped.
Every test that loads a model object and then modifies it therefore
holds the context open for the whole sequence, via `_on_ctx`.
"""

from contextlib import contextmanager
from datetime import datetime, timezone

import json

import pytest


# ============================================================
# FIXTURES AND HELPERS
# ============================================================

@pytest.fixture
def app():
    from app import app as flask_app

    flask_app.config.update(TESTING=True)

    return flask_app


def _make_tenant(app, slug, **business_kwargs):
    """
    One owner plus one restaurant, with a slug unique to the test so
    the session-scoped schema's unique constraints never collide.

    `name` and `business_type` are NOT NULL with no server default, so
    a type is always supplied.
    """

    from database.db import db
    from models.user import User
    from models.business import Business

    with app.app_context():

        db.create_all()

        user = User(
            username=f"ob_user_{slug}",
            email=f"ob_{slug}@example.test",
        )
        user.set_password("ob-password")
        db.session.add(user)
        db.session.flush()

        business_kwargs.setdefault(
            "business_type", f"{slug} Type"
        )

        # Both fulfillment columns are NOT NULL with a *server* default
        # of true, so a brand new restaurant already reads as offering
        # both. They are switched off here explicitly: these tests are
        # about what the owner configures, and a column default is not
        # onboarding. `test_the_database_default_does_not_count_as_`
        # covers the default itself.
        business_kwargs.setdefault(
            "fulfillment_pickup_enabled", False
        )
        business_kwargs.setdefault(
            "fulfillment_delivery_enabled", False
        )

        business = Business(
            name=business_kwargs.pop(
                "name", f"{slug} Restaurant"
            ),
            owner_id=user.id,
            **business_kwargs,
        )

        db.session.add(business)
        db.session.commit()

        return user.id, business.id


def _cleanup_tenant(app, user_id, business_id):
    """
    Remove this tenant's rows. The schema is session-scoped, so every
    test must clean up after itself or later tests collide on the
    unique constraints.
    """

    from database.db import db
    from models.business import Business
    from models.restaurant_onboarding import RestaurantOnboarding
    from models.menu import Menu
    from models.user import User

    with app.app_context():

        db.session.rollback()

        db.session.query(Menu).filter_by(
            business_id=business_id
        ).delete()
        db.session.query(RestaurantOnboarding).filter_by(
            business_id=business_id
        ).delete()
        db.session.query(Business).filter_by(
            id=business_id
        ).delete()
        db.session.query(User).filter_by(
            id=user_id
        ).delete()

        db.session.commit()
        db.session.remove()


@pytest.fixture
def tenant(app):
    user_id, business_id = _make_tenant(app, "alpha")

    yield {"user_id": user_id, "business_id": business_id}

    _cleanup_tenant(app, user_id, business_id)


@pytest.fixture
def other_tenant(app):
    """
    A second, unrelated owner. Used to prove that tenant isolation is
    a property of the routes rather than an accident of there being
    only one restaurant in the test database.
    """

    user_id, business_id = _make_tenant(app, "beta")

    yield {"user_id": user_id, "business_id": business_id}

    _cleanup_tenant(app, user_id, business_id)


@pytest.fixture
def client(app, tenant):
    test_client = app.test_client()

    with test_client.session_transaction() as session:
        session["user_id"] = tenant["user_id"]

    return test_client


def _login_as(app, user_id):
    test_client = app.test_client()

    with test_client.session_transaction() as session:
        session["user_id"] = user_id

    return test_client


@contextmanager
def _on_ctx(app, business_id):
    """
    Yield the restaurant inside a live application context, so that
    loading it and then mutating it are the same operation.
    """

    from database.db import db
    from models.business import Business

    with app.app_context():

        yield Business.query.filter_by(id=business_id).first()

        db.session.rollback()


def _business_snapshot(app, business_id):
    """
    Read the committed values of the restaurant as a plain dict, which
    is safe to assert on after the app context has gone away.
    """

    from database.db import db
    from models.business import Business

    with app.app_context():

        business = Business.query.filter_by(id=business_id).first()

        if business is None:
            return None

        return {
            field: getattr(business, field)
            for field in (
                "name",
                "business_type",
                "address",
                "phone",
                "description",
                "opening_hours",
                "opening_hours_json",
                "fulfillment_pickup_enabled",
                "fulfillment_delivery_enabled",
                "estimated_preparation_minutes",
                "delivery_policy",
                "whatsapp_phone_number_id",
                "whatsapp_phone_number_id_confirmed_at",
            )
        }


def _onboarding_snapshot(app, business_id):
    from database.db import db
    from models.restaurant_onboarding import RestaurantOnboarding

    with app.app_context():

        row = RestaurantOnboarding.query.filter_by(
            business_id=business_id
        ).first()

        if row is None:
            return None

        return {
            "id": row.id,
            "current_step": row.current_step,
            "payment_mode": row.payment_mode,
            "ai_test_passed_at": row.ai_test_passed_at,
            "went_live_at": row.went_live_at,
        }


def _set_field(app, business_id, field, value):
    """Write one Business column from outside a test's own context."""

    from database.db import db
    from models.business import Business

    with app.app_context():

        business = Business.query.filter_by(id=business_id).first()
        setattr(business, field, value)
        db.session.commit()


def _add_menu_item(app, business_id, name):
    from database.db import db
    from models.menu import Menu

    with app.app_context():

        db.create_all()

        item = Menu(
            name=name,
            price=3000.0,
            category="Mains",
            available=True,
            business_id=business_id,
        )

        db.session.add(item)
        db.session.commit()


def _delete_menu_items(app, business_id):
    from database.db import db
    from models.menu import Menu

    with app.app_context():

        db.session.query(Menu).filter_by(
            business_id=business_id
        ).delete()
        db.session.commit()


def _open_week():
    """A Monday-to-Friday week, submitted the way the form does."""

    form = {}

    for key in ("mon", "tue", "wed", "thu", "fri"):
        form[f"{key}-open"] = "1"
        form[f"{key}-from"] = "09:00"
        form[f"{key}-to"] = "17:00"

    return form


def _configure_everything(app, business_id, ai_passed=True):
    """
    Drive a restaurant into the state where the go-live checklist is
    genuinely satisfied, through the same columns and rows the wizard
    writes.
    """

    from services.onboarding.service import get_or_create_onboarding

    _set_field(app, business_id, "name", "Ready Restaurant")
    _set_field(app, business_id, "business_type", "Restaurant")
    _set_field(app, business_id, "address", "1 Test Street")
    _set_field(app, business_id, "phone", "+22900000000")
    _set_field(
        app, business_id, "fulfillment_pickup_enabled", True
    )
    _set_field(
        app, business_id, "fulfillment_delivery_enabled", False
    )
    _set_field(
        app, business_id,
        "whatsapp_phone_number_id",
        "100000000000900",
    )
    _set_field(
        app, business_id,
        "opening_hours_json",
        json.dumps({
            "mon": {"closed": False, "from": "09:00", "to": "17:00"},
            "tue": {"closed": False, "from": "09:00", "to": "17:00"},
        }),
    )

    with _on_ctx(app, business_id) as business:

        onboarding = get_or_create_onboarding(business)
        onboarding.payment_mode = "MANUAL"

        if ai_passed:
            onboarding.ai_test_passed_at = datetime.now(timezone.utc)

        from database.db import db
        db.session.commit()

    _add_menu_item(app, business_id, "Jollof")


# ============================================================
# HOURS PARSING AND VALIDATION
# ============================================================

class TestHours:

    def test_unset_hours_are_not_structured(self, app, tenant):
        from services.onboarding.service import parse_opening_hours

        with _on_ctx(app, tenant["business_id"]) as business:

            assert parse_opening_hours(business) is None

    def test_legacy_free_text_is_not_structured(self, app, tenant):
        """
        Prose hours cannot be validated, so they must read as "not
        configured" rather than being optimistically accepted.
        """

        from services.onboarding.service import parse_opening_hours

        _set_field(
            app, tenant["business_id"],
            "opening_hours", "Open Monday to Friday",
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            assert parse_opening_hours(business) is None

    def test_corrupt_json_is_not_structured(self, app, tenant):
        from services.onboarding.service import parse_opening_hours

        _set_field(
            app, tenant["business_id"],
            "opening_hours_json", "{not json",
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            assert parse_opening_hours(business) is None

    def test_json_that_is_not_an_object_is_not_structured(
        self, app, tenant
    ):
        from services.onboarding.service import parse_opening_hours

        _set_field(
            app, tenant["business_id"],
            "opening_hours_json", '["mon"]',
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            assert parse_opening_hours(business) is None

    def test_valid_week_round_trips(self, app, tenant):
        from services.onboarding.service import (
            parse_opening_hours,
            validate_hours_payload,
        )

        structured = validate_hours_payload(_open_week())

        assert structured["mon"] == {
            "closed": False,
            "from": "09:00",
            "to": "17:00",
        }

        _set_field(
            app, tenant["business_id"],
            "opening_hours_json", json.dumps(structured),
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            parsed = parse_opening_hours(business)

        assert parsed["fri"]["closed"] is False

    def test_day_without_checkbox_is_closed(self, app, tenant):
        """
        An unchecked day is expressed by the checkbox being absent from
        the submission, not by sending a false value.
        """

        from services.onboarding.service import validate_hours_payload

        form = _open_week()
        del form["fri-open"]

        structured = validate_hours_payload(form)

        assert structured["fri"] == {"closed": True}

    def test_open_day_without_times_is_rejected(self, app, tenant):
        from services.onboarding.service import (
            validate_hours_payload,
            OnboardingError,
        )

        for missing in ("mon-from", "mon-to", "tue-from", "fri-to"):
            form = _open_week()
            del form[missing]

            with pytest.raises(OnboardingError):
                validate_hours_payload(form)

    @pytest.mark.parametrize(
        "start,end",
        [
            ("17:00", "09:00"),   # closes before it opens
            ("09:00", "09:00"),   # zero-length day
            ("9:00", "17:00"),    # not zero-padded
            ("25:00", "26:00"),   # not a real time
            ("09:60", "17:00"),   # not a real time
        ],
    )
    def test_malformed_or_backwards_times_rejected(
        self, app, tenant, start, end
    ):
        from services.onboarding.service import (
            validate_hours_payload,
            OnboardingError,
        )

        form = _open_week()
        form["mon-from"] = start
        form["mon-to"] = end

        with pytest.raises(OnboardingError):
            validate_hours_payload(form)

    def test_every_bad_day_is_reported_at_once(self, app, tenant):
        """
        The owner should not have to rediscover the problem one day at
        a time.
        """

        from services.onboarding.service import (
            validate_hours_payload,
            OnboardingError,
        )

        form = _open_week()
        form["mon-from"] = "oops"
        form["tue-to"] = "nope"

        with pytest.raises(OnboardingError) as excinfo:
            validate_hours_payload(form)

        assert len(excinfo.value.messages) == 2

    def test_fully_closed_week_is_rejected(self, app, tenant):
        from services.onboarding.service import (
            validate_hours_payload,
            OnboardingError,
        )

        # No day is checked, so the whole week is closed.
        with pytest.raises(OnboardingError) as excinfo:
            validate_hours_payload({})

        assert "At least one day must be open" in str(excinfo.value)

    def test_summary_lists_every_day(self, app, tenant):
        from services.onboarding.service import (
            validate_hours_payload,
            hours_summary,
        )

        summary = hours_summary(validate_hours_payload(_open_week()))

        assert "Monday: 09:00 - 17:00" in summary
        assert "Saturday: Closed" in summary
        assert "Sunday: Closed" in summary

    def test_open_now_is_unknown_without_hours(self, app, tenant):
        """
        "Unknown" must never be reported as open: that would let the
        assistant take an order at 3am.
        """

        from services.onboarding.service import open_now

        with _on_ctx(app, tenant["business_id"]) as business:

            assert open_now(business) is None

    def test_open_now_reads_the_stored_week(self, app, tenant):
        from services.onboarding.service import (
            open_now,
            validate_hours_payload,
        )

        structured = validate_hours_payload(_open_week())

        _set_field(
            app, tenant["business_id"],
            "opening_hours_json", json.dumps(structured),
        )

        monday_noon = datetime(2026, 1, 5, 12, 0)      # a Monday
        monday_evening = datetime(2026, 1, 5, 20, 0)
        saturday_noon = datetime(2026, 1, 10, 12, 0)   # closed

        with _on_ctx(app, tenant["business_id"]) as business:

            assert open_now(business, monday_noon) is True
            assert open_now(business, monday_evening) is False
            assert open_now(business, saturday_noon) is False

    def test_hours_rows_echo_a_rejected_submission(
        self, app, tenant
    ):
        """
        A validation error must not silently discard what the owner
        typed.
        """

        from services.onboarding.service import hours_rows

        form = _open_week()
        form["mon-from"] = "oops"
        form["sat-open"] = "1"
        form["sat-from"] = "10:00"
        form["sat-to"] = "23:00"

        with _on_ctx(app, tenant["business_id"]) as business:

            rows = {
                row["key"]: row
                for row in hours_rows(business, form)
            }

        assert rows["mon"]["from"] == "oops"
        assert rows["sat"]["closed"] is False
        assert rows["sat"]["to"] == "23:00"

    def test_hours_rows_fall_back_to_stored_values(
        self, app, tenant
    ):
        from services.onboarding.service import (
            hours_rows,
            validate_hours_payload,
        )

        structured = validate_hours_payload(_open_week())

        _set_field(
            app, tenant["business_id"],
            "opening_hours_json", json.dumps(structured),
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            rows = {
                row["key"]: row
                for row in hours_rows(business)
            }

        assert rows["mon"]["closed"] is False
        assert rows["mon"]["from"] == "09:00"
        assert rows["sat"]["closed"] is True


# ============================================================
# STEP VALIDATION
# ============================================================

class TestRestaurantInfoValidation:

    def test_requires_the_customer_facing_fields(self, app, tenant):
        from services.onboarding.service import (
            validate_restaurant_info,
            OnboardingError,
        )

        with pytest.raises(OnboardingError) as excinfo:
            validate_restaurant_info({})

        message = str(excinfo.value)

        assert "Restaurant name is required" in message
        assert "Business type is required" in message
        assert "Address is required" in message
        assert "Contact phone number is required" in message

    def test_trims_and_allows_blank_description(self, app, tenant):
        from services.onboarding.service import validate_restaurant_info

        values = validate_restaurant_info({
            "name": "  Mama Africa  ",
            "business_type": " Restaurant ",
            "address": " 12 Rue Crete ",
            "phone": " +229 0000 0000 ",
            "description": "",
        })

        assert values["name"] == "Mama Africa"
        assert values["business_type"] == "Restaurant"
        assert values["address"] == "12 Rue Crete"
        assert values["description"] == ""

    def test_oversized_values_are_rejected(self, app, tenant):
        from services.onboarding.service import (
            validate_restaurant_info,
            OnboardingError,
        )

        base = {
            "name": "A",
            "business_type": "B",
            "address": "C",
            "phone": "D",
        }

        for override in (
            {"name": "x" * 151},
            {"business_type": "x" * 51},
            {"address": "x" * 256},
            {"phone": "x" * 31},
            {"description": "x" * 501},
        ):
            with pytest.raises(OnboardingError):
                validate_restaurant_info({**base, **override})


class TestServiceModesValidation:

    def test_requires_at_least_one_option(self, app, tenant):
        from services.onboarding.service import (
            validate_service_modes,
            OnboardingError,
        )

        with pytest.raises(OnboardingError):
            validate_service_modes({})

    def test_parses_preparation_minutes(self, app, tenant):
        from services.onboarding.service import validate_service_modes

        values = validate_service_modes({
            "pickup": "1",
            "estimated_preparation_minutes": "25",
        })

        assert values["pickup"] is True
        assert values["delivery"] is False
        assert values["estimated_preparation_minutes"] == 25

    def test_blank_preparation_time_stays_none(self, app, tenant):
        from services.onboarding.service import validate_service_modes

        values = validate_service_modes({
            "delivery": "1",
            "estimated_preparation_minutes": "",
        })

        assert values["estimated_preparation_minutes"] is None

    @pytest.mark.parametrize(
        "value", ["0", "601", "abc", "-5", "12.5"]
    )
    def test_bad_preparation_minutes_rejected(
        self, app, tenant, value
    ):
        from services.onboarding.service import (
            validate_service_modes,
            OnboardingError,
        )

        with pytest.raises(OnboardingError):
            validate_service_modes({
                "delivery": "1",
                "estimated_preparation_minutes": value,
            })

    def test_oversized_delivery_policy_rejected(self, app, tenant):
        from services.onboarding.service import (
            validate_service_modes,
            OnboardingError,
        )

        with pytest.raises(OnboardingError):
            validate_service_modes({
                "delivery": "1",
                "delivery_policy": "x" * 2001,
            })


class TestPaymentValidation:

    def test_mode_must_be_known(self, app, tenant):
        from services.onboarding.service import (
            validate_payment_choice,
            OnboardingError,
        )

        for value in ("", "CASH", "paydunya-ish"):
            with pytest.raises(OnboardingError):
                validate_payment_choice(
                    {"payment_mode": value}, True
                )

    def test_online_payment_refused_when_provider_absent(
        self, app, tenant
    ):
        """
        The owner must not be able to store a capability the
        deployment does not have.
        """

        from services.onboarding.service import (
            validate_payment_choice,
            OnboardingError,
        )

        with pytest.raises(OnboardingError) as excinfo:
            validate_payment_choice({"payment_mode": "PAYDUNYA"}, False)

        assert "not connected" in str(excinfo.value)

    def test_online_payment_allowed_when_provider_present(
        self, app, tenant
    ):
        from services.onboarding.service import validate_payment_choice

        assert validate_payment_choice(
            {"payment_mode": "PAYDUNYA"}, True
        ) == "PAYDUNYA"

        assert validate_payment_choice(
            {"payment_mode": " manual "}, False
        ) == "MANUAL"


class TestWhatsAppValidation:

    def test_blank_is_allowed(self, app, tenant):
        from services.onboarding.service import (
            validate_whatsapp_number,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            assert validate_whatsapp_number({}, business) is None
            assert validate_whatsapp_number(
                {"phone_number_id": "   "}, business
            ) is None

    def test_shape_is_validated_and_trimmed(self, app, tenant):
        from services.onboarding.service import (
            validate_whatsapp_number,
            OnboardingError,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            assert validate_whatsapp_number(
                {"phone_number_id": " 123456789 "}, business
            ) == "123456789"

            for bad in ("12", "123 456", "123+456", "x" * 101):
                with pytest.raises(OnboardingError):
                    validate_whatsapp_number(
                        {"phone_number_id": bad}, business
                    )

    def test_conflict_with_another_tenant_is_refused(
        self, app, tenant, other_tenant
    ):
        """
        The column decides which tenant inbound messages reach, so it
        is globally unique and a collision must be refused.
        """

        from services.onboarding.service import (
            validate_whatsapp_number,
            OnboardingError,
        )

        _set_field(
            app, tenant["business_id"],
            "whatsapp_phone_number_id", "100000000000001",
        )

        with _on_ctx(app, other_tenant["business_id"]) as claimant:

            with pytest.raises(OnboardingError) as excinfo:
                validate_whatsapp_number(
                    {"phone_number_id": "100000000000001"},
                    claimant,
                )

        # The message must not disclose the other restaurant.
        assert "already linked" in str(excinfo.value)
        assert "alpha" not in str(excinfo.value)

    def test_keeping_your_own_number_is_not_a_conflict(
        self, app, tenant
    ):
        from services.onboarding.service import (
            validate_whatsapp_number,
        )

        _set_field(
            app, tenant["business_id"],
            "whatsapp_phone_number_id", "100000000000002",
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            assert validate_whatsapp_number(
                {"phone_number_id": "100000000000002"}, business
            ) == "100000000000002"


# ============================================================
# COMPLETION IS DERIVED, NEVER STORED
# ============================================================

class TestDerivedCompletion:

    def test_a_fresh_restaurant_has_nothing_complete(
        self, app, tenant
    ):
        from services.onboarding.service import (
            get_or_create_onboarding,
            step_completion,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)

            completion = step_completion(
                business, onboarding, 0, False
            )

        assert completion == {
            "restaurant-info": False,
            "opening-hours": False,
            "service-modes": False,
            "payment": False,
            "menu": False,
            "whatsapp": False,
            "test-ai": False,
            "go-live": False,
        }

    def test_opening_the_wizard_does_not_complete_anything(
        self, app, tenant
    ):
        """
        The whole point: visiting a step is not progress.
        """

        from services.onboarding.service import (
            get_or_create_onboarding,
            step_completion,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            for _ in range(3):
                get_or_create_onboarding(business)

            onboarding = get_or_create_onboarding(business)

            completion = step_completion(
                business, onboarding, 0, False
            )

        assert not any(completion.values())

    def test_the_database_default_is_not_onboarding(
        self, app, tenant
    ):
        """
        `fulfillment_*_enabled` carry a server default of true, so a
        restaurant that never opened the wizard still reads as
        offering both. That is the model's existing behaviour and it is
        genuinely "configured" — but it is worth pinning down, because
        the onboarding checklist is otherwise the only thing that would
        have surfaced it.
        """

        from services.onboarding.service import (
            get_or_create_onboarding,
            step_completion,
        )

        _set_field(
            app, tenant["business_id"],
            "fulfillment_pickup_enabled", True
        )
        _set_field(
            app, tenant["business_id"],
            "fulfillment_delivery_enabled", True
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)

            completion = step_completion(
                business, onboarding, 0, False
            )

        assert completion["service-modes"] is True

    def test_only_one_onboarding_row_per_business(
        self, app, tenant
    ):
        from database.db import db
        from models.restaurant_onboarding import RestaurantOnboarding
        from services.onboarding.service import (
            get_or_create_onboarding,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            first = get_or_create_onboarding(business)
            second = get_or_create_onboarding(business)

            assert first.id == second.id

            count = RestaurantOnboarding.query.filter_by(
                business_id=tenant["business_id"]
            ).count()

        assert count == 1

    def test_free_text_hours_do_not_complete_the_step(
        self, app, tenant
    ):
        from services.onboarding.service import (
            get_or_create_onboarding,
            step_completion,
        )

        _set_field(
            app, tenant["business_id"],
            "opening_hours", "Open every day",
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)

            completion = step_completion(
                business, onboarding, 0, False
            )

        assert completion["opening-hours"] is False

    def test_online_payment_needs_the_provider_to_count(
        self, app, tenant
    ):
        from services.onboarding.service import (
            get_or_create_onboarding,
            step_completion,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)
            onboarding.payment_mode = "PAYDUNYA"

            assert step_completion(
                business, onboarding, 0, False
            )["payment"] is False

            assert step_completion(
                business, onboarding, 0, True
            )["payment"] is True

    def test_menu_step_tracks_real_rows(self, app, tenant):
        from services.onboarding.service import (
            get_or_create_onboarding,
            step_completion,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)

            assert step_completion(
                business, onboarding, 0, False
            )["menu"] is False

            assert step_completion(
                business, onboarding, 3, False
            )["menu"] is True

    def test_restaurant_info_needs_every_field(self, app, tenant):
        from services.onboarding.service import (
            get_or_create_onboarding,
            step_completion,
        )

        _set_field(app, tenant["business_id"], "name", "Alpha")
        _set_field(
            app, tenant["business_id"], "business_type", "Restaurant"
        )
        _set_field(app, tenant["business_id"], "address", "1 Street")
        _set_field(app, tenant["business_id"], "phone", "   ")

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)

            # A whitespace-only phone is not a phone number.
            assert step_completion(
                business, onboarding, 0, False
            )["restaurant-info"] is False

            business.phone = "+22900000000"

            assert step_completion(
                business, onboarding, 0, False
            )["restaurant-info"] is True


class TestStepResolution:

    def test_an_explicit_valid_step_wins(self, app, tenant):
        from services.onboarding.service import (
            get_or_create_onboarding,
            resolve_step,
            step_completion,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)

            completion = step_completion(
                business, onboarding, 0, False
            )

            assert resolve_step(
                "payment", onboarding, completion
            ) == "payment"

    def test_an_invented_step_is_ignored(self, app, tenant):
        from services.onboarding.service import (
            get_or_create_onboarding,
            resolve_step,
            step_completion,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)
            onboarding.current_step = "definitely-not-a-step"

            completion = step_completion(
                business, onboarding, 0, False
            )

            # Falls back to the first genuinely incomplete step.
            assert resolve_step(
                "definitely-not-a-step", onboarding, completion
            ) == "restaurant-info"

    def test_resume_uses_the_pointer(self, app, tenant):
        from services.onboarding.service import (
            get_or_create_onboarding,
            resolve_step,
            step_completion,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)
            onboarding.current_step = "whatsapp"

            completion = step_completion(
                business, onboarding, 0, False
            )

            assert resolve_step(
                None, onboarding, completion
            ) == "whatsapp"

    def test_advance_moves_to_the_next_gap(self, app, tenant):
        from services.onboarding.service import (
            get_or_create_onboarding,
            advance_pointer,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)

            completion = {
                key: False for key in (
                    "restaurant-info", "opening-hours",
                    "service-modes", "payment", "menu", "whatsapp",
                    "test-ai", "go-live",
                )
            }
            completion["restaurant-info"] = True

            assert advance_pointer(
                onboarding, "restaurant-info", completion
            ) == "opening-hours"

            assert onboarding.current_step == "opening-hours"

    def test_advance_skips_a_step_that_is_already_done(
        self, app, tenant
    ):
        from services.onboarding.service import (
            get_or_create_onboarding,
            advance_pointer,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)

            completion = {
                key: False for key in (
                    "restaurant-info", "opening-hours",
                    "service-modes", "payment", "menu", "whatsapp",
                    "test-ai", "go-live",
                )
            }
            completion["opening-hours"] = True

            # The owner saved restaurant-info, and hours were already
            # configured through another route, so the pointer must not
            # park them on a step that is done.
            assert advance_pointer(
                onboarding, "restaurant-info", completion
            ) == "service-modes"

    def test_advance_lands_on_go_live_when_everything_is_done(
        self, app, tenant
    ):
        from services.onboarding.service import (
            get_or_create_onboarding,
            advance_pointer,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)

            completion = {key: True for key in (
                "restaurant-info", "opening-hours", "service-modes",
                "payment", "menu", "whatsapp", "test-ai", "go-live",
            )}

            assert advance_pointer(
                onboarding, "test-ai", completion
            ) == "go-live"

    def test_advance_of_an_unknown_step_changes_nothing(
        self, app, tenant
    ):
        from services.onboarding.service import (
            get_or_create_onboarding,
            advance_pointer,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)
            onboarding.current_step = "payment"

            assert advance_pointer(
                onboarding, "nope", {}
            ) == "payment"

    def test_build_state_reports_progress(self, app, tenant):
        from services.onboarding.service import (
            get_or_create_onboarding,
            build_state,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)

            state = build_state(business, onboarding, 0, False)

        assert state["progress_percent"] == 0
        assert state["ready_to_go_live"] is False
        assert state["went_live"] is False
        assert state["open_now"] is None
        assert state["current_step"] == "restaurant-info"
        assert len(state["steps"]) == 8

    def test_build_state_progress_reflects_real_steps(
        self, app, tenant
    ):
        from services.onboarding.service import (
            get_or_create_onboarding,
            build_state,
        )

        _set_field(app, tenant["business_id"], "name", "Alpha")
        _set_field(
            app, tenant["business_id"], "business_type", "Restaurant"
        )
        _set_field(app, tenant["business_id"], "address", "1 Street")
        _set_field(app, tenant["business_id"], "phone", "+2290000")

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)

            state = build_state(business, onboarding, 0, False)

        done = [
            step["key"] for step in state["steps"] if step["done"]
        ]

        assert done == ["restaurant-info"]


# ============================================================
# GO-LIVE CHECKLIST
# ============================================================

class TestGoLiveChecklist:

    def test_incomplete_checklist_blocks_go_live(self, app, tenant):
        from services.onboarding.service import (
            build_checklist,
            validate_go_live,
            get_or_create_onboarding,
            OnboardingError,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)

            checklist = build_checklist(
                business, onboarding, 0, False
            )

        assert not any(item["ready"] for item in checklist)

        with pytest.raises(OnboardingError) as excinfo:
            validate_go_live(checklist)

        assert "Not ready to go live" in str(excinfo.value)

    def test_checklist_explains_what_is_missing(self, app, tenant):
        from services.onboarding.service import (
            build_checklist,
            get_or_create_onboarding,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)

            checklist = {
                item["key"]: item
                for item in build_checklist(
                    business, onboarding, 0, False
                )
            }

        assert "Missing:" in checklist["restaurant-info"]["detail"]
        assert checklist["menu"]["detail"] == "No menu items yet"
        assert (
            checklist["payment"]["detail"]
            == "No payment method chosen"
        )
        assert (
            checklist["whatsapp"]["detail"]
            == "No WhatsApp phone number linked"
        )
        assert (
            checklist["test-ai"]["detail"]
            == "AI test has not passed yet"
        )

    def test_free_text_hours_are_called_out_on_the_checklist(
        self, app, tenant
    ):
        from services.onboarding.service import (
            build_checklist,
            get_or_create_onboarding,
        )

        _set_field(
            app, tenant["business_id"],
            "opening_hours", "Open every day",
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)

            checklist = {
                item["key"]: item
                for item in build_checklist(
                    business, onboarding, 0, False
                )
            }

        assert checklist["opening-hours"]["ready"] is False
        assert "free text" in checklist["opening-hours"]["detail"]

    def test_a_fully_configured_restaurant_passes(self, app, tenant):
        from services.onboarding.service import (
            build_checklist,
            validate_go_live,
            get_or_create_onboarding,
        )

        _configure_everything(app, tenant["business_id"])

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)

            checklist = build_checklist(
                business, onboarding, 1, False
            )

            # Must not raise.
            validate_go_live(checklist)

        assert all(item["ready"] for item in checklist)

    def test_a_linked_but_unconfirmed_number_still_allows_go_live(
        self, app, tenant
    ):
        """
        Operator confirmation is how an operator learns the mapping
        needs checking; it is not the owner's go-live gate, so it must
        not silently block a restaurant that is otherwise ready.
        """

        from services.onboarding.service import (
            build_checklist,
            get_or_create_onboarding,
        )

        _configure_everything(app, tenant["business_id"])

        with _on_ctx(app, tenant["business_id"]) as business:

            assert business.whatsapp_number_confirmed is False

            onboarding = get_or_create_onboarding(business)

            checklist = {
                item["key"]: item
                for item in build_checklist(
                    business, onboarding, 1, False
                )
            }

        assert checklist["whatsapp"]["ready"] is True
        assert "confirmation pending" in checklist["whatsapp"]["detail"]

    def test_a_recorded_ai_pass_counts(self, app, tenant):
        from services.onboarding.service import (
            get_or_create_onboarding,
            step_completion,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            onboarding = get_or_create_onboarding(business)
            onboarding.ai_test_passed_at = datetime.now(timezone.utc)

            completion = step_completion(
                business, onboarding, 0, False
            )

        assert completion["test-ai"] is True


# ============================================================
# AI TEST
# ============================================================

class TestAiTest:

    @staticmethod
    def _patch_agent(monkeypatch, context, reply=None,
                     raise_in_agent=False):
        """
        The agent is imported inside run_ai_test(), so patching the
        module attribute is enough to reach it without touching app
        startup.
        """

        import services.ai.agent as agent

        monkeypatch.setattr(
            agent, "get_restaurant_context",
            lambda b, *a, **kw: context,
        )

        if raise_in_agent:

            def boom(*a, **kw):
                raise RuntimeError("provider exploded")

            monkeypatch.setattr(agent, "run_agent", boom)

        else:

            monkeypatch.setattr(
                agent, "run_agent", lambda *a, **kw: reply
            )

    def test_missing_context_fails_without_calling_the_agent(
        self, app, tenant, monkeypatch
    ):
        from services.onboarding.service import run_ai_test

        called = []

        import services.ai.agent as agent

        monkeypatch.setattr(
            agent, "get_restaurant_context",
            lambda b, *a, **kw: called.append("context") or {
                "business": {}
            },
        )

        def unreachable(*a, **kw):
            called.append("run")
            return {"message": "should not happen"}

        monkeypatch.setattr(agent, "run_agent", unreachable)

        with _on_ctx(app, tenant["business_id"]) as business:

            result = run_ai_test(business)

        assert result["ok"] is False
        assert "context did not load" in result["error"]
        assert called == ["context"]

    def test_agent_exception_is_contained(
        self, app, tenant, monkeypatch
    ):
        from services.onboarding.service import run_ai_test

        self._patch_agent(
            monkeypatch,
            {"business": {"name": "Alpha Restaurant"}, "menu": []},
            raise_in_agent=True,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            result = run_ai_test(business)

        assert result["ok"] is False
        assert "could not complete a test turn" in result["error"]

    def test_empty_reply_fails(self, app, tenant, monkeypatch):
        from services.onboarding.service import run_ai_test

        self._patch_agent(
            monkeypatch,
            {"business": {"name": "Alpha Restaurant"}, "menu": []},
            reply={"message": "   "},
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            result = run_ai_test(business)

        assert result["ok"] is False
        assert "empty response" in result["error"]

    @pytest.mark.parametrize(
        "reply,expected",
        [
            ("A plain string", "A plain string"),
            ({"message": "Top level"}, "Top level"),
            ({"message": {"text": "Nested"}}, "Nested"),
            ({"text": "Top text"}, "Top text"),
            ({"reply": "Top reply"}, "Top reply"),
        ],
    )
    def test_reply_shapes_are_all_read(
        self, app, tenant, monkeypatch, reply, expected
    ):
        from services.onboarding.service import run_ai_test

        self._patch_agent(
            monkeypatch,
            {
                "business": {"name": "Alpha Restaurant"},
                "menu": [{"name": "Cornetto"}, {"name": "Jollof"}],
            },
            reply=reply,
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            result = run_ai_test(business)

        assert result["ok"] is True
        assert result["reply"] == expected
        assert result["context_business"] == "Alpha Restaurant"
        assert result["menu_items_in_context"] == 2

    def test_the_test_uses_this_restaurants_context(
        self, app, tenant, monkeypatch
    ):
        """
        The context loader must be called with the restaurant the route
        resolved, never with a browser-supplied value.
        """

        from services.onboarding.service import run_ai_test

        seen = {}

        import services.ai.agent as agent

        def spy(business_id, *a, **kw):
            seen["business_id"] = business_id
            return {"business": {"name": "Alpha Restaurant"}}

        monkeypatch.setattr(
            agent, "get_restaurant_context", spy
        )
        monkeypatch.setattr(
            agent, "run_agent", lambda *a, **kw: "Reply"
        )

        with _on_ctx(app, tenant["business_id"]) as business:

            run_ai_test(business)

        assert seen["business_id"] == tenant["business_id"]


# ============================================================
# ROUTES — WIZARD
# ============================================================

class TestWizardRoute:

    def test_wizard_renders(self, app, client, tenant):
        response = client.get(
            f"/business/{tenant['business_id']}/onboarding"
        )

        assert response.status_code == 200

        body = response.get_data(as_text=True)

        assert "<html" in body
        assert "Traceback" not in body
        assert "<h1" in body
        assert "Skip to content" in body
        assert "css/style.css" in body

    def test_every_step_panel_is_reachable(self, app, client, tenant):
        """
        A step that cannot be opened is a step that cannot be
        completed.
        """

        for step in (
            "restaurant-info", "opening-hours", "service-modes",
            "payment", "menu", "whatsapp", "test-ai", "go-live",
        ):
            response = client.get(
                f"/business/{tenant['business_id']}/onboarding"
                f"?step={step}"
            )

            assert response.status_code == 200, step
            assert "Traceback" not in response.get_data(as_text=True)

    def test_wizard_shows_the_first_incomplete_step(
        self, app, client, tenant
    ):
        body = client.get(
            f"/business/{tenant['business_id']}/onboarding"
        ).get_data(as_text=True)

        assert "Restaurant information" in body

    def test_an_explicit_step_is_shown(self, app, client, tenant):
        response = client.get(
            f"/business/{tenant['business_id']}/onboarding"
            "?step=whatsapp"
        )

        assert "WhatsApp phone number ID" in response.get_data(
            as_text=True
        )

    def test_wizard_creates_the_pointer_on_first_visit(
        self, app, client, tenant
    ):
        client.get(f"/business/{tenant['business_id']}/onboarding")

        row = _onboarding_snapshot(app, tenant["business_id"])

        assert row is not None
        assert row["current_step"] == "restaurant-info"
        assert row["went_live_at"] is None
        assert row["ai_test_passed_at"] is None

    def test_visit_does_not_complete_a_step(self, app, client, tenant):
        """
        Rendering the wizard is not progress.
        """

        for _ in range(3):
            client.get(
                f"/business/{tenant['business_id']}/onboarding"
            )

        payload = client.get(
            f"/business/{tenant['business_id']}/onboarding/status"
        ).get_json()

        assert payload["progress_percent"] == 0
        assert all(
            step["done"] is False for step in payload["steps"]
        )
        assert payload["ready_to_go_live"] is False

    def test_anonymous_visitor_is_sent_to_login(self, app, tenant):
        anonymous = app.test_client()

        response = anonymous.get(
            f"/business/{tenant['business_id']}/onboarding"
        )

        assert response.status_code == 302
        assert "/login" in response.headers["Location"]


# ============================================================
# ROUTES — SAVING EACH STEP
# ============================================================

class TestSaveRoutes:

    def test_restaurant_info_is_written_to_the_tenant_row(
        self, app, client, tenant
    ):
        response = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/save/restaurant-info",
            data={
                "name": "Alpha Kitchen",
                "business_type": "Restaurant",
                "address": "5 Marina Road",
                "phone": "+22900001111",
                "description": "Grills and cold drinks",
            },
        )

        assert response.status_code == 302

        business = _business_snapshot(app, tenant["business_id"])

        assert business["name"] == "Alpha Kitchen"
        assert business["business_type"] == "Restaurant"
        assert business["address"] == "5 Marina Road"
        assert business["phone"] == "+22900001111"
        assert business["description"] == "Grills and cold drinks"

    def test_invalid_restaurant_info_writes_nothing(
        self, app, client, tenant
    ):
        response = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/save/restaurant-info",
            data={"name": "", "business_type": ""},
        )

        assert response.status_code == 400

        body = response.get_data(as_text=True)

        assert "Restaurant name is required" in body
        assert "Traceback" not in body

        business = _business_snapshot(app, tenant["business_id"])

        assert business["address"] is None
        assert business["phone"] is None

    def test_a_rejected_form_keeps_what_was_typed(
        self, app, client, tenant
    ):
        """
        A validation error must not discard the owner's input.
        """

        response = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/save/restaurant-info",
            data={
                "name": "Alpha Kitchen",
                "business_type": "",
                "address": "5 Marina Road",
                "phone": "+22900001111",
            },
        )

        body = response.get_data(as_text=True)

        assert "Alpha Kitchen" in body
        assert "5 Marina Road" in body

    def test_hours_persist_structurally_and_as_a_summary(
        self, app, client, tenant
    ):
        response = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/save/opening-hours",
            data=_open_week(),
        )

        assert response.status_code == 302

        business = _business_snapshot(app, tenant["business_id"])

        stored = json.loads(business["opening_hours_json"])

        assert stored["mon"]["from"] == "09:00"
        assert stored["sat"] == {"closed": True}
        assert "Monday: 09:00 - 17:00" in business["opening_hours"]

    def test_bad_hours_are_refused_and_not_saved(
        self, app, client, tenant
    ):
        form = _open_week()
        form["mon-from"] = "25:00"

        response = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/save/opening-hours",
            data=form,
        )

        assert response.status_code == 400

        business = _business_snapshot(app, tenant["business_id"])

        assert business["opening_hours_json"] is None
        assert business["opening_hours"] is None

    def test_saved_hours_are_reflected_in_availability(
        self, app, client, tenant
    ):
        client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/save/opening-hours",
            data=_open_week(),
        )

        payload = client.get(
            f"/business/{tenant['business_id']}/onboarding/status"
        ).get_json()

        # "Unknown" until structured hours exist; a weekday must now be
        # answerable from the stored week.
        assert payload["open_now"] is not None

        body = client.get(
            f"/business/{tenant['business_id']}/onboarding"
        ).get_data(as_text=True)

        assert "currently marked" in body

    def test_service_modes_persist(self, app, client, tenant):
        response = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/save/service-modes",
            data={
                "pickup": "1",
                "delivery_policy": "Free above 5000",
                "estimated_preparation_minutes": "30",
            },
        )

        assert response.status_code == 302

        business = _business_snapshot(app, tenant["business_id"])

        assert business["fulfillment_pickup_enabled"] is True
        assert business["fulfillment_delivery_enabled"] is False
        assert business["estimated_preparation_minutes"] == 30

    def test_turning_delivery_off_keeps_the_stored_policy(
        self, app, client, tenant
    ):
        """
        The policy field is only rendered while delivery is on, so its
        absence from the submission must not mean "delete it".
        """

        base = (
            f"/business/{tenant['business_id']}"
            "/onboarding/save/service-modes"
        )

        client.post(base, data={
            "delivery": "1",
            "delivery_policy": "Free above 5000",
        })

        business = _business_snapshot(app, tenant["business_id"])
        assert business["delivery_policy"] == "Free above 5000"

        client.post(base, data={"pickup": "1"})

        business = _business_snapshot(app, tenant["business_id"])

        assert business["fulfillment_delivery_enabled"] is False
        assert business["delivery_policy"] == "Free above 5000"

    def test_switching_service_modes_off_is_refused(
        self, app, client, tenant
    ):
        base = (
            f"/business/{tenant['business_id']}"
            "/onboarding/save/service-modes"
        )

        response = client.post(base, data={})

        assert response.status_code == 400

        business = _business_snapshot(app, tenant["business_id"])

        assert business["fulfillment_pickup_enabled"] is False
        assert business["fulfillment_delivery_enabled"] is False

    def test_payment_manual_is_stored(self, app, client, tenant):
        response = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/save/payment",
            data={"payment_mode": "MANUAL"},
        )

        assert response.status_code == 302

        row = _onboarding_snapshot(app, tenant["business_id"])

        assert row["payment_mode"] == "MANUAL"

    def test_online_payment_refused_when_provider_absent(
        self, app, client, tenant, monkeypatch
    ):
        import app as app_module

        monkeypatch.setattr(
            app_module, "PAYDUNYA_MASTER_KEY", ""
        )
        monkeypatch.setattr(
            app_module, "PAYDUNYA_PRIVATE_KEY", ""
        )
        monkeypatch.setattr(app_module, "PAYDUNYA_TOKEN", "")

        response = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/save/payment",
            data={"payment_mode": "PAYDUNYA"},
        )

        assert response.status_code == 400
        assert "not connected" in response.get_data(as_text=True)

        row = _onboarding_snapshot(app, tenant["business_id"])

        assert row["payment_mode"] is None

    def test_online_payment_stored_when_provider_present(
        self, app, client, tenant, monkeypatch
    ):
        import app as app_module

        monkeypatch.setattr(
            app_module, "PAYDUNYA_MASTER_KEY", "master"
        )
        monkeypatch.setattr(
            app_module, "PAYDUNYA_PRIVATE_KEY", "private"
        )
        monkeypatch.setattr(app_module, "PAYDUNYA_TOKEN", "token")

        response = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/save/payment",
            data={"payment_mode": "PAYDUNYA"},
        )

        assert response.status_code == 302

        row = _onboarding_snapshot(app, tenant["business_id"])

        assert row["payment_mode"] == "PAYDUNYA"

    def test_whatsapp_number_is_linked(self, app, client, tenant):
        response = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/save/whatsapp",
            data={"phone_number_id": "100000000000777"},
        )

        assert response.status_code == 302

        business = _business_snapshot(app, tenant["business_id"])

        assert (
            business["whatsapp_phone_number_id"]
            == "100000000000777"
        )
        assert (
            business["whatsapp_phone_number_id_confirmed_at"] is None
        )

    def test_changing_the_number_clears_a_stale_confirmation(
        self, app, client, tenant
    ):
        """
        An operator confirmed the *previous* mapping. The new number
        must not inherit that confirmation.
        """

        base = (
            f"/business/{tenant['business_id']}"
            "/onboarding/save/whatsapp"
        )

        client.post(base, data={
            "phone_number_id": "100000000000778",
        })

        _set_field(
            app, tenant["business_id"],
            "whatsapp_phone_number_id_confirmed_at",
            datetime.now(timezone.utc),
        )

        client.post(base, data={
            "phone_number_id": "100000000000779",
        })

        business = _business_snapshot(app, tenant["business_id"])

        assert (
            business["whatsapp_phone_number_id"]
            == "100000000000779"
        )
        assert (
            business["whatsapp_phone_number_id_confirmed_at"] is None
        )

    def test_re_saving_the_same_number_keeps_the_confirmation(
        self, app, client, tenant
    ):
        base = (
            f"/business/{tenant['business_id']}"
            "/onboarding/save/whatsapp"
        )

        client.post(base, data={
            "phone_number_id": "100000000000780",
        })

        _set_field(
            app, tenant["business_id"],
            "whatsapp_phone_number_id_confirmed_at",
            datetime.now(timezone.utc),
        )

        client.post(base, data={
            "phone_number_id": "100000000000780",
        })

        business = _business_snapshot(app, tenant["business_id"])

        assert (
            business["whatsapp_phone_number_id_confirmed_at"]
            is not None
        )

    def test_clearing_the_number_unlinks_it(self, app, client, tenant):
        base = (
            f"/business/{tenant['business_id']}"
            "/onboarding/save/whatsapp"
        )

        client.post(base, data={
            "phone_number_id": "100000000000781",
        })

        response = client.post(base, data={})

        assert response.status_code == 302

        business = _business_snapshot(app, tenant["business_id"])

        assert business["whatsapp_phone_number_id"] is None

    def test_a_foreign_number_cannot_be_stolen(
        self, app, other_tenant, tenant
    ):
        """
        Tenant B must not be able to claim the number tenant A already
        routes inbound messages to.
        """

        _set_field(
            app, other_tenant["business_id"],
            "whatsapp_phone_number_id", "100000000000782",
        )

        client = _login_as(app, tenant["user_id"])

        response = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/save/whatsapp",
            data={"phone_number_id": "100000000000782"},
        )

        assert response.status_code == 400
        assert "already linked" in response.get_data(as_text=True)

        # And the owner's own row is untouched.
        business = _business_snapshot(app, tenant["business_id"])
        assert business["whatsapp_phone_number_id"] is None

    def test_a_non_form_step_is_not_saveable(self, app, client, tenant):
        """
        `test-ai` and `go-live` are completed through their own
        endpoints, not by POSTing a value at the save route.
        """

        for step in ("test-ai", "go-live", "not-a-step"):
            response = client.post(
                f"/business/{tenant['business_id']}"
                f"/onboarding/save/{step}",
                data={},
            )

            assert response.status_code == 404, step

    def test_saving_a_step_advances_the_pointer(
        self, app, client, tenant
    ):
        client.get(f"/business/{tenant['business_id']}/onboarding")

        client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/save/restaurant-info",
            data={
                "name": "Alpha Kitchen",
                "business_type": "Restaurant",
                "address": "5 Marina Road",
                "phone": "+22900001111",
            },
        )

        row = _onboarding_snapshot(app, tenant["business_id"])

        assert row["current_step"] == "opening-hours"

    def test_the_redirect_lands_on_the_next_step(
        self, app, client, tenant
    ):
        client.get(f"/business/{tenant['business_id']}/onboarding")

        response = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/save/restaurant-info",
            data={
                "name": "Alpha Kitchen",
                "business_type": "Restaurant",
                "address": "5 Marina Road",
                "phone": "+22900001111",
            },
        )

        location = response.headers["Location"]

        assert "step=opening-hours" in location
        assert "saved=restaurant-info" in location

        follow = client.get(location)

        assert "Opening hours" in follow.get_data(as_text=True)


# ============================================================
# ROUTES — AI TEST
# ============================================================

class TestTestAiRoute:

    def test_a_pass_is_recorded_by_the_server(
        self, app, client, tenant, monkeypatch
    ):
        import services.ai.agent as agent

        monkeypatch.setattr(
            agent, "get_restaurant_context",
            lambda b, *a, **kw: {
                "business": {"name": "Alpha Restaurant"},
                "menu": [{"name": "Cornetto"}],
            },
        )
        monkeypatch.setattr(
            agent, "run_agent",
            lambda *a, **kw: {"message": "Hello!"},
        )

        response = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/test-ai"
        )

        assert response.status_code == 200
        assert "AI test passed" in response.get_data(as_text=True)

        row = _onboarding_snapshot(app, tenant["business_id"])

        assert row["ai_test_passed_at"] is not None

    def test_a_failure_records_no_pass(
        self, app, client, tenant, monkeypatch
    ):
        import services.ai.agent as agent

        monkeypatch.setattr(
            agent, "get_restaurant_context",
            lambda b, *a, **kw: {"business": {}},
        )

        def unreachable(*a, **kw):
            raise AssertionError("the agent must not be reached")

        monkeypatch.setattr(agent, "run_agent", unreachable)

        response = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/test-ai"
        )

        assert response.status_code == 200
        assert "context did not load" in response.get_data(
            as_text=True
        )

        row = _onboarding_snapshot(app, tenant["business_id"])

        assert row["ai_test_passed_at"] is None

    def test_a_failing_provider_does_not_crash_the_page(
        self, app, client, tenant, monkeypatch
    ):
        import services.ai.agent as agent

        monkeypatch.setattr(
            agent, "get_restaurant_context",
            lambda b, *a, **kw: {
                "business": {"name": "Alpha Restaurant"},
                "menu": [],
            },
        )

        def boom(*a, **kw):
            raise RuntimeError("provider exploded")

        monkeypatch.setattr(agent, "run_agent", boom)

        response = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/test-ai"
        )

        assert response.status_code == 200

        body = response.get_data(as_text=True)

        assert "could not complete a test turn" in body
        assert "Traceback" not in body

    def test_the_test_does_not_create_a_conversation(
        self, app, client, tenant, monkeypatch
    ):
        """
        The test invokes the agent directly. It must not leave a
        customer or a conversation behind for a customer who never
        wrote in.
        """

        from database.db import db
        from models.customer import Customer
        from models.conversation import Conversation

        import services.ai.agent as agent

        monkeypatch.setattr(
            agent, "get_restaurant_context",
            lambda b, *a, **kw: {
                "business": {"name": "Alpha Restaurant"},
                "menu": [],
            },
        )
        monkeypatch.setattr(
            agent, "run_agent",
            lambda *a, **kw: {"message": "Hello!"},
        )

        with app.app_context():
            before = Conversation.query.count()

        client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/test-ai"
        )

        with app.app_context():
            customers = Customer.query.filter_by(
                business_id=tenant["business_id"]
            ).count()

            after = Conversation.query.count()

        assert customers == 0
        assert after == before

    def test_the_pass_advances_the_pointer(
        self, app, client, tenant, monkeypatch
    ):
        import services.ai.agent as agent

        monkeypatch.setattr(
            agent, "get_restaurant_context",
            lambda b, *a, **kw: {
                "business": {"name": "Alpha Restaurant"},
                "menu": [{"name": "Cornetto"}],
            },
        )
        monkeypatch.setattr(
            agent, "run_agent",
            lambda *a, **kw: {"message": "Hello!"},
        )

        client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/test-ai"
        )

        row = _onboarding_snapshot(app, tenant["business_id"])

        assert row["current_step"] == "go-live"


# ============================================================
# ROUTES — GO LIVE
# ============================================================

class TestGoLiveRoute:

    def test_go_live_is_blocked_when_incomplete(
        self, app, client, tenant
    ):
        response = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/go-live"
        )

        assert response.status_code == 400
        assert "Not ready to go live" in response.get_data(
            as_text=True
        )

        row = _onboarding_snapshot(app, tenant["business_id"])

        assert row["went_live_at"] is None

    def test_go_live_succeeds_once_everything_is_real(
        self, app, client, tenant
    ):
        _configure_everything(app, tenant["business_id"])

        response = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/go-live"
        )

        assert response.status_code == 302

        row = _onboarding_snapshot(app, tenant["business_id"])

        assert row["went_live_at"] is not None

    def test_go_live_is_revalidated_at_submit_time(
        self, app, client, tenant
    ):
        """
        The checklist the owner was shown is not the gate. Something
        removed after that page rendered must still block the submit.
        """

        _configure_everything(app, tenant["business_id"])

        # Prove the checklist passed, then break it behind the owner's
        # back the way a deleted menu row would.
        payload = client.get(
            f"/business/{tenant['business_id']}/onboarding/status"
        ).get_json()
        assert payload["ready_to_go_live"] is True

        _delete_menu_items(app, tenant["business_id"])

        response = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/go-live"
        )

        assert response.status_code == 400
        assert "Menu" in response.get_data(as_text=True)

        row = _onboarding_snapshot(app, tenant["business_id"])

        assert row["went_live_at"] is None

    def test_going_live_twice_keeps_the_first_timestamp(
        self, app, client, tenant
    ):
        _configure_everything(app, tenant["business_id"])

        first = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/go-live"
        )
        assert first.status_code == 302

        original = _onboarding_snapshot(
            app, tenant["business_id"]
        )["went_live_at"]

        second = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/go-live"
        )
        assert second.status_code == 302

        assert _onboarding_snapshot(
            app, tenant["business_id"]
        )["went_live_at"] == original

    def test_a_live_restaurant_stays_live(
        self, app, client, tenant
    ):
        _configure_everything(app, tenant["business_id"])

        client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/go-live"
        )

        response = client.get(
            f"/business/{tenant['business_id']}/onboarding"
        )

        body = response.get_data(as_text=True)

        assert response.status_code == 200
        assert "Your restaurant is live" in body

    def test_a_failed_test_blocks_go_live(
        self, app, client, tenant
    ):
        """
        `ai_test_passed=False` is the one scenario the helper can
        express, so it is the case that proves the AI gate is real
        rather than decorative.
        """

        _configure_everything(
            app, tenant["business_id"], ai_passed=False
        )

        response = client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/go-live"
        )

        assert response.status_code == 400
        assert "AI test" in response.get_data(as_text=True)


# ============================================================
# ROUTES — STATUS
# ============================================================

class TestStatusRoute:

    def test_status_reflects_real_state(self, app, client, tenant):
        response = client.get(
            f"/business/{tenant['business_id']}/onboarding/status"
        )

        assert response.status_code == 200

        payload = response.get_json()

        assert payload["business_id"] == tenant["business_id"]
        assert payload["current_step"] == "restaurant-info"
        assert payload["progress_percent"] == 0
        assert payload["ready_to_go_live"] is False
        assert payload["went_live"] is False
        assert payload["open_now"] is None
        assert len(payload["steps"]) == 8

    def test_every_checklist_item_explains_itself(
        self, app, client, tenant
    ):
        payload = client.get(
            f"/business/{tenant['business_id']}/onboarding/status"
        ).get_json()

        assert payload["checklist"]

        for item in payload["checklist"]:
            assert "key" in item
            assert "label" in item
            assert isinstance(item["ready"], bool)
            assert item["detail"]

    def test_status_is_json_not_a_page(
        self, app, client, tenant
    ):
        response = client.get(
            f"/business/{tenant['business_id']}/onboarding/status"
        )

        assert response.content_type.startswith(
            "application/json"
        )

    def test_status_honours_a_step_request(self, app, client, tenant):
        payload = client.get(
            f"/business/{tenant['business_id']}"
            "/onboarding/status?step=payment"
        ).get_json()

        assert payload["current_step"] == "payment"

    def test_anonymous_status_is_sent_to_login(self, app, tenant):
        anonymous = app.test_client()

        response = anonymous.get(
            f"/business/{tenant['business_id']}/onboarding/status"
        )

        assert response.status_code == 302
        assert "/login" in response.headers["Location"]

    def test_status_matches_the_page(self, app, client, tenant):
        """
        The JSON and the rendered wizard are two views of the same
        computation and must not drift.
        """

        _configure_everything(app, tenant["business_id"])

        payload = client.get(
            f"/business/{tenant['business_id']}/onboarding/status"
        ).get_json()

        body = client.get(
            f"/business/{tenant['business_id']}/onboarding"
            "?step=go-live"
        ).get_data(as_text=True)

        assert str(payload["progress_percent"]) + "%" in body

        for item in payload["checklist"]:
            assert item["label"] in body
            assert item["detail"] in body


# ============================================================
# TENANT ISOLATION
# ============================================================

class TestTenantIsolation:

    """
    Every onboarding route must resolve the restaurant through the
    owner's session. None of them may act on a business_id the session
    does not own, whatever the browser sends.
    """

    READ_WRITE = [
        ("get", "/business/{business_id}/onboarding"),
        ("get", "/business/{business_id}/onboarding/status"),
        ("post", "/business/{business_id}/onboarding/test-ai"),
        ("post", "/business/{business_id}/onboarding/go-live"),
        (
            "post",
            "/business/{business_id}/onboarding/save/restaurant-info",
        ),
        (
            "post",
            "/business/{business_id}/onboarding/save/opening-hours",
        ),
        (
            "post",
            "/business/{business_id}/onboarding/save/service-modes",
        ),
        ("post", "/business/{business_id}/onboarding/save/payment"),
        (
            "post",
            "/business/{business_id}/onboarding/save/whatsapp",
        ),
    ]

    @pytest.mark.parametrize("method,path", READ_WRITE)
    def test_another_tenants_business_is_not_found(
        self, app, other_tenant, tenant, method, path
    ):
        client = _login_as(app, tenant["user_id"])

        response = getattr(client, method)(
            path.format(
                business_id=other_tenant["business_id"]
            ),
            **({"data": {
                "name": "Stolen",
                "business_type": "X",
                "address": "Y",
                "phone": "Z",
            }} if method == "post" else {}),
        )

        assert response.status_code == 404

    def test_another_tenants_business_is_not_touched(
        self, app, other_tenant, tenant
    ):
        """
        The 404 must not have written anything to the other tenant's
        row, or created an onboarding pointer for them.
        """

        client = _login_as(app, tenant["user_id"])

        target = other_tenant["business_id"]

        client.post(
            f"/business/{target}/onboarding/save/restaurant-info",
            data={
                "name": "Stolen",
                "business_type": "X",
                "address": "Attacker Lane",
                "phone": "+22999999999",
            },
        )

        client.post(
            f"/business/{target}/onboarding/save/payment",
            data={"payment_mode": "MANUAL"},
        )

        client.post(f"/business/{target}/onboarding/go-live")

        business = _business_snapshot(app, target)

        assert business["name"] == "beta Restaurant"
        assert business["address"] is None
        assert business["phone"] is None

        row = _onboarding_snapshot(app, target)

        assert row is None

    def test_a_hidden_business_id_field_is_ignored(
        self, app, other_tenant, tenant
    ):
        """
        The restaurant comes from the URL, so a form cannot redirect
        its write at another tenant by adding a field.
        """

        client = _login_as(app, tenant["user_id"])

        response = client.post(
            f"/business/{other_tenant['business_id']}"
            "/onboarding/save/restaurant-info",
            data={
                "business_id": other_tenant["business_id"],
                "name": "Injected",
                "business_type": "Restaurant",
                "address": "Attacker Lane",
                "phone": "+22999999999",
            },
        )

        assert response.status_code == 404

        business = _business_snapshot(
            app, other_tenant["business_id"]
        )

        assert business["name"] == "beta Restaurant"

    def test_each_tenant_keeps_its_own_onboarding_pointer(
        self, app, other_tenant, tenant
    ):
        first = _login_as(app, tenant["user_id"])
        second = _login_as(app, other_tenant["user_id"])

        base = "/business/{}/onboarding/save/restaurant-info"

        first.post(base.format(tenant["business_id"]), data={
            "name": "Alpha Kitchen",
            "business_type": "Restaurant",
            "address": "5 Marina Road",
            "phone": "+22900001111",
        })

        second.post(
            base.format(other_tenant["business_id"]), data={
                "name": "Beta Bistro",
                "business_type": "Bistro",
                "address": "9 Rue du Port",
                "phone": "+22900002222",
            },
        )

        alpha = _business_snapshot(app, tenant["business_id"])
        beta = _business_snapshot(
            app, other_tenant["business_id"]
        )

        assert alpha["name"] == "Alpha Kitchen"
        assert beta["name"] == "Beta Bistro"
        assert alpha["address"] == "5 Marina Road"
        assert beta["address"] == "9 Rue du Port"

        alpha_row = _onboarding_snapshot(
            app, tenant["business_id"]
        )
        beta_row = _onboarding_snapshot(
            app, other_tenant["business_id"]
        )

        assert alpha_row["id"] != beta_row["id"]

    def test_payment_mode_is_per_tenant(self, app, other_tenant, tenant):
        client = _login_as(app, tenant["user_id"])

        client.post(
            f"/business/{tenant['business_id']}"
            "/onboarding/save/payment",
            data={"payment_mode": "MANUAL"},
        )

        assert _onboarding_snapshot(
            app, tenant["business_id"]
        )["payment_mode"] == "MANUAL"

        assert _onboarding_snapshot(
            app, other_tenant["business_id"]
        ) is None

        # And the other tenant, asking its own status, sees its own
        # (unconfigured) state.
        other = _login_as(app, other_tenant["user_id"])

        payload = other.get(
            "/business/{}/onboarding/status".format(
                other_tenant["business_id"]
            )
        ).get_json()

        assert payload["ready_to_go_live"] is False

    def test_each_tenant_sees_only_its_own_menu(
        self, app, client, other_tenant, tenant
    ):
        _add_menu_item(app, tenant["business_id"], "Alpha Special")

        body = client.get(
            f"/business/{tenant['business_id']}/onboarding?step=menu"
        ).get_data(as_text=True)

        assert "Alpha Special" in body

        other = _login_as(app, other_tenant["user_id"])

        body = other.get(
            "/business/{}/onboarding?step=menu".format(
                other_tenant["business_id"]
            )
        ).get_data(as_text=True)

        assert "Alpha Special" not in body
        assert "No menu items yet" in body

    def test_a_menu_row_cannot_be_attributed_to_another_tenant(
        self, app, other_tenant, tenant
    ):
        """
        The go-live gate reads the menu count, so a cross-tenant row
        must not be able to make a restaurant look ready.
        """

        _add_menu_item(app, other_tenant["business_id"], "Beta Dish")

        client = _login_as(app, tenant["user_id"])

        payload = client.get(
            f"/business/{tenant['business_id']}/onboarding/status"
        ).get_json()

        assert payload["ready_to_go_live"] is False

        menu_item = {
            item["key"]: item for item in payload["checklist"]
        }["menu"]

        assert menu_item["ready"] is False
        assert menu_item["detail"] == "No menu items yet"