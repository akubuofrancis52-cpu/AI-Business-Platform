# Allergen safety operations

## Scope

ELYRO now has a tenant-scoped allergen catalogue and a deterministic safety evaluator. Customer allergy memory remains in `CustomerPreference` as `explicit_allergy`; it is not mixed with ordinary likes, dislikes, or dietary preferences.

## Data model

- `Allergen`: one restaurant-owned canonical allergen (`code`, English/French labels, aliases, active flag).
- `MenuAllergenAssessment`: one assessment for a menu item's base recipe or one configured add-on (`modifier_key`). It stores ingredient-presence status, cross-contact status, verification timestamp, source, optional staff user, and a note.
- Both tables are tenant-scoped with `business_id`. The service writer verifies that the menu item and allergen belong to the same restaurant.

### Allowed assessment values

| Field | Values | Meaning |
|---|---|---|
| `presence_status` | `contains` | Restaurant confirms the allergen is present |
| | `may_contain` | Restaurant cannot rule out allergen presence |
| | `confirmed_absent` | Restaurant has verified the allergen is absent from the assessed recipe/scope |
| | `unknown` | Not yet established |
| `cross_contact_status` | `none` | Restaurant has verified no cross-contact for this allergen in this scope |
| | `possible` | Cross-contact is possible |
| | `controlled` | Controls exist, but absence of exposure is not guaranteed |
| | `unknown` | Not yet established |

**An item is considered clear for a recorded allergy only when its assessment is `confirmed_absent`, `cross_contact_status` is `none`, `verified_at` is present, and `verification_source` is present.** Missing records, ambiguous aliases, unverified records, `controlled` cross-contact, and unknown states all block the item. `contains` and `may_contain` always block it.

Selected add-ons require their own assessment for each recorded allergy. The base dish assessment does not silently cover a selected add-on.

## Ordering enforcement

The evaluator is called at all relevant boundaries:

1. New `create_order_preview` calls, including the repeat-order path that reconstructs a previous order.
2. Quantity-only follow-ups before the pending preview is saved.
3. Add/remove/set-quantity modifications before the pending preview is saved.
4. Final pending-order confirmation after current menu items and modifiers are revalidated, immediately before real order creation.
5. Active-order additions, replacements, and quantity changes after the final order contents are assembled and before inventory reservation/commit.

A blocked new preview does not delete or replace an existing pending preview. A blocked follow-up does not save the changed quantity/items. Confirmation is blocked before an `Order` is created. Active-order removals remain available so a customer can remove a risky line; additions, replacements, and quantity changes are rechecked. No payment or PayDunya behavior is changed.

## Coverage report

The owner-facing allergen page includes a live coverage summary for currently available menu items. For each active allergen it counts the base dish and each configured add-on as separate required assessment scopes. The report shows verified-clear scopes, confirmed-risk scopes (contains, may-contain, possible cross-contact, or controlled cross-contact), and incomplete scopes (missing, unknown, or unverified data). The verified coverage percentage is verified scopes divided by all required scopes; risk and incomplete records never count as verified. Unavailable menu items are excluded from the current operational percentage and their count is shown separately. A restaurant with no active allergen catalogue is explicitly unconfigured, not 100% covered.

## Restaurant data entry

The owner-facing management page is available at `/business/<business_id>/allergens` (linked from the business dashboard). It supports creating/updating canonical allergen entries, archiving/reactivating catalogue entries, and recording a base-recipe or configured-add-on assessment. Access is restricted to the authenticated owner of that business; POST requests are protected by the application's CSRF middleware. The page displays unknown/missing assessments as needing review rather than treating them as clear.

The service functions remain the authoritative write boundary and can also be used by a future role-based staff workflow:

- `create_or_update_allergen(business_id, code, name, name_fr=..., aliases=[...])`
- `set_menu_allergen_assessment(business_id, menu_id, allergen_id, presence_status=..., cross_contact_status=..., modifier_name=..., verified_by_user_id=..., verification_source=..., verification_note=...)`

The caller owns the transaction and must commit only after validating the authenticated user's restaurant ownership. Do not expose these functions through a public or customer-facing endpoint. The owner-facing page also displays the latest 50 append-only audit events for catalogue and assessment changes, including the actor, timestamp, target, and before/after snapshots. Audit events are staged in the same database transaction as the change, are tenant-scoped, and are not editable through the UI. Customer allergy memories and other customer personal data are never copied into these audit snapshots. Additional role-based staff access and bulk allergen import remain future improvements. Until a restaurant has entered and verified its allergen data, allergy-related orders will be blocked rather than assumed safe.

## Migration

The schema migration is `migrations/add_allergen_safety.py`. It creates the allergen catalogue, menu assessment, and append-only audit event tables. It supports SQLite and PostgreSQL and is idempotent. It was smoke-tested against an isolated in-memory SQLite database only. **It has not been applied to staging or production.**

Before applying it to any shared database, verify the exact `DATABASE_URL` and backup/rollback plan, then explicitly set `BOTIFY_ALLOW_SCHEMA_MIGRATION=1` for the migration process. Never run this migration against production as part of ordinary pytest.

## Verification

`test_allergen_safety.py` covers missing data, verified absence, contains/may-contain, cross-contact, French aliases, multiple allergies in one memory record, unknown allergies, modifiers, tenant isolation, repeat-order preview creation, quantity follow-ups, final confirmation, and active-order add/replace/quantity mutations. Coverage-report tests verify unconfigured catalogues, verified/risk/incomplete classification, add-on requirements, cross-contact risk, and owner-page rendering. `test_order_modifiers.py` provides additional active-order mutation regression coverage.
