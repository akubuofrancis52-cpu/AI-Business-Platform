"""Tenant-scoped restaurant allergen catalogue and menu assessments."""

from datetime import datetime, timezone

from database.db import db


class Allergen(db.Model):
    __tablename__ = "allergens"
    __table_args__ = (
        db.UniqueConstraint("business_id", "code", name="uq_allergen_business_code"),
        db.Index("ix_allergen_business_active", "business_id", "active"),
    )

    id = db.Column(db.Integer, primary_key=True)
    business_id = db.Column(
        db.Integer, db.ForeignKey("business.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    code = db.Column(db.String(80), nullable=False)
    name = db.Column(db.String(120), nullable=False)
    name_fr = db.Column(db.String(120), nullable=True)
    aliases_json = db.Column(db.Text, nullable=True)
    active = db.Column(db.Boolean, nullable=False, default=True)


class MenuAllergenAssessment(db.Model):
    """Verified allergen assessment for a base dish or one configured add-on.

    A missing row means UNKNOWN, never allergen-free. For an allergy to be
    considered clear, the assessment must explicitly confirm absence and
    confirm no cross-contact for that allergen.
    """

    __tablename__ = "menu_allergen_assessments"
    __table_args__ = (
        db.UniqueConstraint(
            "business_id", "menu_id", "allergen_id", "modifier_key",
            name="uq_menu_allergen_scope",
        ),
        db.Index("ix_menu_allergen_business_menu", "business_id", "menu_id"),
        db.CheckConstraint(
            "presence_status IN ('contains', 'may_contain', 'confirmed_absent', 'unknown')",
            name="ck_menu_allergen_presence_status",
        ),
        db.CheckConstraint(
            "cross_contact_status IN ('possible', 'controlled', 'none', 'unknown')",
            name="ck_menu_allergen_cross_contact_status",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    business_id = db.Column(
        db.Integer, db.ForeignKey("business.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    menu_id = db.Column(
        db.Integer, db.ForeignKey("menu.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    allergen_id = db.Column(
        db.Integer, db.ForeignKey("allergens.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    # Empty string is the base dish. Selected add-ons use their normalized name.
    modifier_key = db.Column(db.String(120), nullable=False, default="")
    presence_status = db.Column(db.String(24), nullable=False, default="unknown")
    cross_contact_status = db.Column(db.String(24), nullable=False, default="unknown")
    verified_at = db.Column(db.DateTime(timezone=True), nullable=True)
    verified_by_user_id = db.Column(
        db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True,
    )
    verification_source = db.Column(db.String(80), nullable=True)
    verification_note = db.Column(db.String(255), nullable=True)


class AllergenSafetyAuditEvent(db.Model):
    """Append-only tenant-scoped history for allergen configuration changes."""

    __tablename__ = "allergen_safety_audit_events"
    __table_args__ = (
        db.Index("ix_allergen_audit_business_created", "business_id", "created_at"),
        db.Index("ix_allergen_audit_target", "business_id", "target_type", "target_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    business_id = db.Column(
        db.Integer, db.ForeignKey("business.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    actor_user_id = db.Column(
        db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True,
    )
    event_type = db.Column(db.String(40), nullable=False)
    target_type = db.Column(db.String(40), nullable=False)
    target_id = db.Column(db.Integer, nullable=False)
    target_label = db.Column(db.String(180), nullable=False)
    before_json = db.Column(db.Text, nullable=True)
    after_json = db.Column(db.Text, nullable=True)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    actor = db.relationship("User", foreign_keys=[actor_user_id], lazy="joined")
