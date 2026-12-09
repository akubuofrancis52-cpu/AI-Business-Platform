"""Deterministic, fail-closed allergen checks at ordering boundaries."""

import json
import re
import unicodedata
from datetime import datetime, timezone

from database.db import db
from models.allergen import Allergen, MenuAllergenAssessment, AllergenSafetyAuditEvent
from models.customer import Customer
from models.customer_preference import CustomerPreference
from models.menu import Menu

PRESENCE_STATUSES = {"contains", "may_contain", "confirmed_absent", "unknown"}
CROSS_CONTACT_STATUSES = {"possible", "controlled", "none", "unknown"}


def _normalize(value):
    value = unicodedata.normalize("NFKD", str(value or "").casefold())
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = re.sub(r"[^a-z0-9]+", " ", value)
    value = " ".join(value.split())
    for article in ("de la ", "de l ", "the ", "les ", "des ", "du ", "la ", "le ", "l ", "a ", "an "):
        if value.startswith(article):
            value = value[len(article):].strip()
            break
    return value


def normalize_modifier_key(value):
    """Canonical modifier key shared by writes, evaluation, and admin views."""
    return _normalize(value)


def _split_allergy_terms(value):
    """Handle a customer memory containing multiple explicitly named allergens."""
    parts = re.split(r"\s*(?:,|;|\band\b|\bet\b|&)\s*", str(value or ""), flags=re.IGNORECASE)
    return [part.strip() for part in parts if _normalize(part)]


def _audit_snapshot(record, fields):
    if record is None:
        return None
    return {field: getattr(record, field, None) for field in fields}


def record_allergen_audit_event(
    business_id, actor_user_id, event_type, target_type, target_id,
    target_label, before=None, after=None,
):
    """Stage an audit event in the caller's transaction; never commits itself."""
    event = AllergenSafetyAuditEvent(
        business_id=business_id,
        actor_user_id=actor_user_id,
        event_type=str(event_type)[:40],
        target_type=str(target_type)[:40],
        target_id=int(target_id),
        target_label=str(target_label or target_type)[:180],
        before_json=json.dumps(before, ensure_ascii=False, sort_keys=True, default=lambda value: value.isoformat() if hasattr(value, "isoformat") else str(value)) if before is not None else None,
        after_json=json.dumps(after, ensure_ascii=False, sort_keys=True, default=lambda value: value.isoformat() if hasattr(value, "isoformat") else str(value)) if after is not None else None,
    )
    db.session.add(event)
    return event


def create_or_update_allergen(
    business_id, code, name, *, name_fr=None, aliases=None, active=True,
    actor_user_id=None,
):
    """Create/update one restaurant-owned allergen term; caller commits."""
    code = _normalize(code).replace(" ", "_")
    name = str(name or "").strip()
    if not business_id or not code or not name or len(code) > 80 or len(name) > 120:
        raise ValueError("A business, valid allergen code, and name are required.")
    if aliases is None:
        aliases = []
    if not isinstance(aliases, (list, tuple)) or any(not str(v).strip() for v in aliases):
        raise ValueError("Allergen aliases must be a list of non-empty strings.")
    cleaned_aliases = sorted({_normalize(v) for v in aliases if _normalize(v)})
    allergen = Allergen.query.filter_by(business_id=business_id, code=code).first()
    before = _audit_snapshot(allergen, (
        "code", "name", "name_fr", "aliases_json", "active",
    ))
    is_create = allergen is None
    if allergen is None:
        allergen = Allergen(business_id=business_id, code=code)
        db.session.add(allergen)
    allergen.name = name
    allergen.name_fr = str(name_fr or "").strip() or None
    allergen.aliases_json = json.dumps(cleaned_aliases, ensure_ascii=False)
    allergen.active = bool(active)
    db.session.flush()
    after = _audit_snapshot(allergen, (
        "code", "name", "name_fr", "aliases_json", "active",
    ))
    record_allergen_audit_event(
        business_id, actor_user_id,
        "allergen_created" if is_create else "allergen_updated",
        "allergen", allergen.id, allergen.name, before, after,
    )
    return allergen


def set_menu_allergen_assessment(
    business_id, menu_id, allergen_id, *, presence_status,
    cross_contact_status, modifier_name=None, verified_by_user_id=None,
    verification_source="restaurant_staff", verification_note=None,
    verified_at=None, actor_user_id=None,
):
    """Upsert an assessment after checking both records belong to the tenant."""
    if presence_status not in PRESENCE_STATUSES:
        raise ValueError("Unsupported allergen presence status.")
    if cross_contact_status not in CROSS_CONTACT_STATUSES:
        raise ValueError("Unsupported cross-contact status.")
    menu = Menu.query.filter_by(id=menu_id, business_id=business_id).first()
    allergen = Allergen.query.filter_by(
        id=allergen_id, business_id=business_id, active=True,
    ).first()
    if menu is None or allergen is None:
        raise ValueError("Menu item and allergen must belong to the same restaurant.")
    source = str(verification_source or "").strip()
    if not source:
        raise ValueError("A verification source is required.")
    modifier_key = normalize_modifier_key(modifier_name) if modifier_name else ""
    if modifier_key:
        from services.ai.menu_customizations import get_menu_modifiers
        configured_modifiers = {
            normalize_modifier_key(option.get("name"))
            for option in get_menu_modifiers(menu)
            if option.get("name")
        }
        if modifier_key not in configured_modifiers:
            raise ValueError("The selected add-on is not configured for this menu item.")
    assessment = MenuAllergenAssessment.query.filter_by(
        business_id=business_id,
        menu_id=menu_id,
        allergen_id=allergen_id,
        modifier_key=modifier_key,
    ).first()
    before = _audit_snapshot(assessment, (
        "presence_status", "cross_contact_status", "verified_at",
        "verified_by_user_id", "verification_source", "verification_note",
    ))
    is_create = assessment is None
    if assessment is None:
        assessment = MenuAllergenAssessment(
            business_id=business_id,
            menu_id=menu_id,
            allergen_id=allergen_id,
            modifier_key=modifier_key,
        )
        db.session.add(assessment)
    assessment.presence_status = presence_status
    assessment.cross_contact_status = cross_contact_status
    assessment.verified_at = verified_at or datetime.now(timezone.utc)
    assessment.verified_by_user_id = verified_by_user_id
    assessment.verification_source = source[:80]
    assessment.verification_note = str(verification_note or "").strip()[:255] or None
    db.session.flush()
    after = _audit_snapshot(assessment, (
        "presence_status", "cross_contact_status", "verified_at",
        "verified_by_user_id", "verification_source", "verification_note",
    ))
    record_allergen_audit_event(
        business_id, actor_user_id,
        "assessment_created" if is_create else "assessment_updated",
        "menu_assessment", assessment.id,
        f"{menu.name} · {allergen.name}" + (f" · {modifier_key}" if modifier_key else " · base dish"),
        before, after,
    )
    return assessment


def _assessment_issue(assessment):
    if assessment is None:
        return "assessment_missing"
    if assessment.presence_status == "contains":
        return "contains"
    if assessment.presence_status == "may_contain":
        return "may_contain"
    if assessment.presence_status != "confirmed_absent":
        return "presence_unknown"
    if assessment.verified_at is None or not str(assessment.verification_source or "").strip():
        return "assessment_unverified"
    if assessment.cross_contact_status != "none":
        return "cross_contact_unverified"
    return None


def evaluate_customer_allergen_safety(business_id, customer_id, items):
    """Return a deterministic decision. Unknown data always blocks an allergy order."""
    customer = Customer.query.filter_by(
        id=customer_id, business_id=business_id,
    ).first()
    if customer is None:
        return {"safe": False, "reason": "customer_tenant_mismatch", "issues": []}

    preferences = CustomerPreference.query.filter_by(
        customer_id=customer_id,
        business_id=business_id,
        preference_type="explicit_allergy",
    ).order_by(CustomerPreference.id.asc()).all()
    if not preferences:
        return {"safe": True, "reason": "no_recorded_allergies", "issues": []}
    if not isinstance(items, list) or not items:
        return {"safe": False, "reason": "invalid_order_items", "issues": []}

    catalogue = Allergen.query.filter_by(business_id=business_id, active=True).all()
    catalogue_by_id = {row.id: row for row in catalogue}
    resolved = []
    issues = []

    for preference in preferences:
        terms = _split_allergy_terms(preference.preference_value)
        if not terms:
            issues.append({
                "reason": "allergen_not_catalogued",
                "allergy": preference.preference_value,
                "item": None,
            })
            continue
        for allergy_term in terms:
            wanted = _normalize(allergy_term)
            matches = []
            for allergen in catalogue:
                aliases = []
                try:
                    raw_aliases = json.loads(allergen.aliases_json or "[]")
                    if isinstance(raw_aliases, list):
                        aliases = raw_aliases
                except (TypeError, json.JSONDecodeError):
                    aliases = []
                candidates = {
                    _normalize(allergen.code.replace("_", " ")),
                    _normalize(allergen.name),
                    _normalize(allergen.name_fr),
                    *(_normalize(alias) for alias in aliases),
                }
                if wanted and wanted in candidates:
                    matches.append(allergen)
            if len(matches) != 1:
                issues.append({
                    "reason": "allergen_not_catalogued" if not matches else "allergen_ambiguous",
                    "allergy": allergy_term,
                    "item": None,
                })
            else:
                resolved.append((allergy_term, matches[0]))

    if issues:
        return {"safe": False, "reason": "allergy_catalogue_incomplete", "issues": issues}

    menus = Menu.query.filter_by(business_id=business_id).all()
    menus_by_name = {}
    for menu in menus:
        menus_by_name.setdefault(_normalize(menu.name), []).append(menu)

    for item in items:
        if not isinstance(item, dict):
            issues.append({"reason": "invalid_order_item", "allergy": None, "item": None})
            continue
        item_name = str(item.get("name") or "").strip()
        candidates = menus_by_name.get(_normalize(item_name), [])
        if len(candidates) != 1:
            issues.append({"reason": "menu_item_unresolved", "allergy": None, "item": item_name or None})
            continue
        menu = candidates[0]
        modifiers = item.get("modifiers") or []
        if isinstance(modifiers, (str, dict)):
            modifiers = [modifiers]
        if not isinstance(modifiers, list):
            issues.append({"reason": "modifier_data_invalid", "allergy": None, "item": item_name})
            continue
        modifier_keys = []
        for modifier in modifiers:
            modifier_name = modifier.get("name") if isinstance(modifier, dict) else modifier
            key = normalize_modifier_key(modifier_name)
            if not key:
                issues.append({"reason": "modifier_data_invalid", "allergy": None, "item": item_name})
            else:
                modifier_keys.append((str(modifier_name), key))

        for allergy_label, allergen in resolved:
            base = MenuAllergenAssessment.query.filter_by(
                business_id=business_id,
                menu_id=menu.id,
                allergen_id=allergen.id,
                modifier_key="",
            ).first()
            base_issue = _assessment_issue(base)
            if base_issue:
                issues.append({
                    "reason": base_issue,
                    "allergy": allergy_label,
                    "item": menu.name,
                    "scope": "base",
                })
                continue
            for modifier_name, modifier_key in modifier_keys:
                assessment = MenuAllergenAssessment.query.filter_by(
                    business_id=business_id,
                    menu_id=menu.id,
                    allergen_id=allergen.id,
                    modifier_key=modifier_key,
                ).first()
                modifier_issue = _assessment_issue(assessment)
                if modifier_issue:
                    issues.append({
                        "reason": "modifier_" + modifier_issue,
                        "allergy": allergy_label,
                        "item": menu.name,
                        "modifier": modifier_name,
                    })

    return {
        "safe": not issues,
        "reason": "verified_clear" if not issues else "allergen_risk_or_unknown",
        "issues": issues,
    }


def format_allergen_safety_message(result, language="English"):
    """Customer-safe explanation that does not falsely label an item safe."""
    issues = (result or {}).get("issues") or []
    first = issues[0] if issues else {}
    item = str(first.get("item") or "this item").strip()
    allergy = str(first.get("allergy") or "your recorded allergy").strip()
    reason = first.get("reason")
    if str(language or "").lower().startswith("fr"):
        if reason in {"contains", "modifier_contains"}:
            return (
                f"Je ne peux pas inclure {item} : les informations vérifiées du restaurant indiquent "
                f"que cet article contient {allergy}. Veuillez choisir un autre article."
            )
        if reason in {"may_contain", "modifier_may_contain"}:
            return (
                f"Je ne peux pas inclure {item} : cet article peut contenir {allergy}. "
                "Veuillez choisir un autre article."
            )
        return (
            f"Je ne peux pas vérifier de manière fiable si {item} convient à votre allergie à {allergy}. "
            "Je ne vais pas l'ajouter à la commande tant que le restaurant n'a pas confirmé les informations."
        )
    if reason in {"contains", "modifier_contains"}:
        return (
            f"I can't include {item}: the restaurant's verified allergen data says it contains "
            f"{allergy}. Please choose another item."
        )
    if reason in {"may_contain", "modifier_may_contain"}:
        return (
            f"I can't include {item}: the restaurant's allergen data says it may contain "
            f"{allergy}. Please choose another item."
        )
    return (
        f"I can't reliably verify whether {item} is suitable for your allergy to {allergy}. "
        "I won't add it to the order until the restaurant confirms the allergen information."
    )


def build_allergen_coverage_report(business_id):
    """Build a tenant-scoped coverage report for currently available menu items.

    Each active allergen requires one base-dish assessment and one assessment
    for every configured add-on. Missing/unknown/unverified data is incomplete;
    confirmed presence or cross-contact is a risk, never a clear result.
    """
    from services.ai.menu_customizations import get_menu_modifiers

    allergens = Allergen.query.filter_by(
        business_id=business_id, active=True,
    ).order_by(Allergen.name.asc()).all()
    menus = Menu.query.filter_by(
        business_id=business_id, available=True,
    ).order_by(Menu.category.asc(), Menu.name.asc()).all()
    assessments = MenuAllergenAssessment.query.filter_by(
        business_id=business_id,
    ).all()
    lookup = {
        (row.menu_id, row.allergen_id, normalize_modifier_key(row.modifier_key)): row
        for row in assessments
    }

    report_items = []
    totals = {"verified": 0, "risk": 0, "incomplete": 0, "required": 0}
    for menu in menus:
        modifiers = get_menu_modifiers(menu)
        scopes = [("Base dish", "")]
        scopes.extend(
            (str(option.get("name") or "Add-on"), normalize_modifier_key(option.get("name")))
            for option in modifiers if option.get("name")
        )
        item_counts = {"verified": 0, "risk": 0, "incomplete": 0, "required": 0}
        details = []
        for allergen in allergens:
            for scope_label, modifier_key in scopes:
                assessment = lookup.get((menu.id, allergen.id, modifier_key))
                issue = _assessment_issue(assessment)
                item_counts["required"] += 1
                if issue is None:
                    status = "verified"
                elif assessment is not None and (
                    assessment.presence_status in {"contains", "may_contain"}
                    or assessment.cross_contact_status in {"possible", "controlled"}
                ):
                    status = "risk"
                else:
                    status = "incomplete"
                item_counts[status] += 1
                details.append({
                    "allergen": allergen.name,
                    "scope": scope_label,
                    "status": status,
                    "reason": issue,
                })

        for key in totals:
            totals[key] += item_counts[key]
        if not allergens:
            item_status = "unconfigured"
        elif item_counts["risk"]:
            item_status = "risk"
        elif item_counts["incomplete"]:
            item_status = "incomplete"
        else:
            item_status = "verified"
        report_items.append({
            "menu": menu,
            "status": item_status,
            "counts": item_counts,
            "details": details,
        })

    required = totals["required"]
    return {
        "configured": bool(allergens),
        "active_allergen_count": len(allergens),
        "available_menu_count": len(menus),
        "unavailable_menu_count": Menu.query.filter_by(
            business_id=business_id, available=False,
        ).count(),
        "totals": totals,
        "coverage_percent": round((totals["verified"] / required) * 100, 1) if required else 0.0,
        "items": report_items,
    }
