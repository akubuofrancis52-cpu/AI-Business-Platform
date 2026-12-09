"""Create tenant-scoped allergen catalogue and menu assessment tables."""

from sqlalchemy import inspect


def upgrade(engine):
    if engine.dialect.name not in {"sqlite", "postgresql"}:
        raise RuntimeError(f"Unsupported database dialect: {engine.dialect.name}")

    # Register referenced tables before compiling foreign keys. This migration
    # never chooses a database URL or connects to an application database itself.
    import models.user  # noqa: F401
    import models.business  # noqa: F401
    import models.menu  # noqa: F401
    from models.allergen import Allergen, MenuAllergenAssessment, AllergenSafetyAuditEvent

    Allergen.__table__.create(bind=engine, checkfirst=True)
    MenuAllergenAssessment.__table__.create(bind=engine, checkfirst=True)
    AllergenSafetyAuditEvent.__table__.create(bind=engine, checkfirst=True)
    inspector = inspect(engine)
    return {
        "created_tables": [
            name for name in (
                "allergens", "menu_allergen_assessments",
                "allergen_safety_audit_events",
            ) if inspector.has_table(name)
        ]
    }


if __name__ == "__main__":
    import os
    import sys
    from pathlib import Path

    if os.environ.get("BOTIFY_ALLOW_SCHEMA_MIGRATION") != "1":
        raise SystemExit(
            "Refusing to migrate without explicit approval. Set "
            "BOTIFY_ALLOW_SCHEMA_MIGRATION=1 only after verifying DATABASE_URL."
        )
    backend_dir = str(Path(__file__).resolve().parents[1])
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    from app import app, db
    with app.app_context():
        print(upgrade(db.engine))
