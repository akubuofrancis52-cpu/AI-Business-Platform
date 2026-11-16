# Phase 1.5R — Finalization, Security Audit, and Regression Closure

Date: 2026-10-17
Owner: Agent 1 (Phase 1.5R)
Branch: `master` (HEAD `e1fd8dc`), shared working tree
Scope: order-management hardening, global CSRF audit, external
callback audit, design-system failure closure, regression evidence.

This report is written against the **current working tree**, not
against any earlier report. Every claim below was re-derived this
session by reading the code and running the tests.

---

## 0. Preservation and ownership

Nothing was reset, cleaned, stashed, or deleted. No test was weakened,
skipped, or removed to make a suite pass. No production data or
database was touched. No commit, push, or deploy was performed.

Phase 1.6A/B-owned files were **not modified** this session:
`backend/services/auth/` (incl. `password_reset.py`),
`backend/templates/login.html` (recovery-adjacent),
`backend/templates/forgot_password.html`,
`backend/templates/reset_password.html`,
`backend/static/css/auth.css`, `backend/models/user.py`,
`backend/upgrade_password_recovery_schema.py`,
`backend/test_password_recovery.py`. The Phase 1.6A CSRF hook in
`app.py` (`AUTH_RECOVERY_CSRF_ENDPOINTS`, `_password_recovery_csrf`,
`_password_recovery_response_headers`) was read but not edited.

Files edited **this session** (small, targeted):

- `backend/app.py` — WhatsApp GET subscription handshake hardened.
- `backend/services/order_management/csrf.py` — docstring accuracy
  only (no behaviour change).
- `backend/test_whatsapp_voice_ingress_regressions.py` — three new
  handshake regression tests.

The larger set of modified files in the working tree is the combined
Phase 1.5 (order hardening, CSRF rollout, idempotency) and Phase 1.6A
(password recovery) work from earlier sessions; it was inspected and
verified, not assumed.

---

## 1. The known design-system failure — RESOLVED

**Finding (was reported failing):** `test_frontend_design_system.py::
test_template_classes_are_defined` failed because
`backend/templates/orders.html` referenced the classes
`orders-filters` and `orders-pagination`, which no stylesheet defined.

**Reproduction of current state:**

```
$ .venv/bin/python -m pytest test_frontend_design_system.py -q
14 passed
```

**Why the fix is genuine, not a loosened assertion.** The test unions
every `.class` selector across `static/css/*.css` and fails if a
template references a class outside that union (minus an explicit
`ALLOW_UNSTYLED` markup-hook set). `orders-filters` and
`orders-pagination` are **not** in `ALLOW_UNSTYLED`. I re-ran the
test's own logic with those two classes removed from the union:

```
gaps WITH css:            []
gaps WITHOUT those 2:     ['orders-filters', 'orders-pagination']
```

So the assertion still bites; the class was made to exist rather than
the test made to ignore it.

**The fix:** the two containers' inline styles were extracted into
token-based rules in `backend/static/css/saas_frontend.css`
(`.orders-filters` at line 1799, `.orders-pagination` at line 1813),
using existing design tokens (`--space-*`, `--radius-*`,
`--surface-glass`, `--border`). The order filters, pagination, and
layout behaviour are unchanged; the classes the template already
carried are now the styling contract. `orders.html` is untouched by
this specific fix (it already carried the class names), so filter,
pagination, accessibility, and visual behaviour are preserved.

This was Phase 1.6A's residual risk #10, explicitly handed to
Phase 1.5R. It is now closed.

---

## 2. Order-management authorization and tenant isolation — VERIFIED

Routes audited in `backend/app.py`: `view_orders` (L3921),
`update_order_status` (L4027), `cancel_order` (L3835),
`modify_order` (L3685), `mark_order_paid` (L4150),
`mark_order_unpaid` (L4241), `create_order` (L4351),
`start_paydunya_payment` (L12350). Read library:
`services/order_management/query.py`. Lifecycle:
`services/orders/state.py` + `lifecycle.py`.

| Property | Status | Evidence |
|---|---|---|
| Tenant scope from session, not URL | PASS | Every route resolves `Business.query.filter_by(id=<url>, owner_id=session["user_id"])` and 404s on miss; then `Order.query.filter_by(id=..., business_id=business.id)`. |
| Cross-business id cannot read/modify | PASS | `order_detail`, `build_order_query`, `_item_counts`, `_items_for_orders` all carry the business predicate; transition re-checks tenant on the **locked** row (`state.py:220-226`). Tests: `test_other_tenant_cannot_update_orders`, `test_forged_business_id_cannot_select_another_tenants_order`, `test_other_tenant_order_listing_is_404`. |
| Canonical statuses + valid transitions | PASS | Only `transition_order_status` writes status; it normalises via `lifecycle.normalize_status`, rejects unreadable/unknown statuses and illegal moves under a row lock (`lock_order_for_update` uses `with_for_update().populate_existing()`). Test: `test_invalid_status_transition_is_rejected_and_leaves_order_unchanged`. |
| Pagination/filtering bounded + validated | PASS | `MAX_PAGE_SIZE=100`, `MAX_SEARCH_LENGTH=120`, `normalize_page_size` caps; `parse_filters` raises `OrderFilterError` → 400 on unknown status/payment/fulfillment/sort. Tests: `test_query_page_size_is_capped`, `test_orders_page_rejects_an_unknown_status_filter`. |
| No N+1 / bounded query count | PASS | Items for the whole page load in one `IN (...)` query (`_items_for_orders`) plus one grouped count (`_item_counts`). Test `test_orders_page_item_load_is_constant_per_page` compares a 3-row vs 9-row page and asserts equal query counts. |
| DB exceptions roll back | PASS | `update_order_status`, `cancel_order`, `mark_order_paid/unpaid` wrap commit/transition in try/except → `db.session.rollback()`; `create_order` catches `IntegrityError` → rollback. |
| Idempotency key scoped by business | PASS | `Order.idempotency_key` (nullable) + unique index `uq_order_business_idempotency_key (business_id, idempotency_key)` (`models/order.py:358-370`). Tests: `test_the_same_key_is_independent_across_tenants`, `test_the_database_refuses_a_duplicate_key_for_one_business`, `test_keyless_orders_are_unconstrained`. |
| Duplicate protected under concurrency | PASS | Route pre-check + `IntegrityError` catch returns the winner. Test `test_a_lost_insert_race_returns_the_winner` forces the pre-check to miss once and asserts the winner row is returned (302), exactly one row exists. |
| Conflicting key reuse rejected | PASS | Same key + different fields → 409. Test `test_reusing_a_key_with_different_details_is_refused`. |
| n8n only after a genuine commit | PASS | `create_order` inserts + `db.session.commit()` first, then builds the n8n payload with the real `order.id`; both replay paths return before the n8n block. |

No order-management authorization or isolation defect was found.

---

## 3. Global CSRF protection — VERIFIED

**Hook.** `app.py` installs `@app.before_request def _csrf_protection()`
(L13001) which denies by default and stands down only for the named
exemptions, the `static` endpoint, unmatched URLs (404), and requests
with no `user_id` in the session. `services/order_management/csrf.py`
mints a per-session `itsdangerous`-signed token (12h max age) and
verifies it with `hmac.compare_digest`; failure aborts 400.

**The anonymous gate is sound.** A cross-site forgery still sends the
victim's cookies, so an authenticated victim is always checked. The
gate only skips requests with no `user_id`; I confirmed the *only*
auth session key in the app is `user_id` (the other session keys are
`demo_phone`/`demo_business_id`/`demo_trial_expires_at`, all owned by
the exempt demo routes). No protected route authenticates off a
non-`user_id` session key, so the gate cannot be side-stepped.

**Exemptions** (`CSRF_EXEMPT_ENDPOINTS`, app.py L12985), each with a
concrete reason. All nine exist as live routes (verified from
`app.url_map`):

| Endpoint | Reason |
|---|---|
| `paydunya_ipn` | External provider callback. Not browser-session driven; authenticity is a server-side PayDunya confirm call (see §4). |
| `whatsapp_webhook` | Meta callback. Body is HMAC-SHA256 verified against `META_APP_SECRET` before any processing (see §4). |
| `login` | Pre-authentication. No session-bound privilege to borrow. Login CSRF is a distinct, low-severity class — see §7. |
| `register` | Pre-authentication/public account creation. |
| `demo_chat`, `demo_reset` | Public demo endpoints, no authenticated state. |
| `support` | Public support-ticket form. |
| `station_order_action`, `station_heartbeat` | Station device API authenticated by a `station_id` bearer credential, not the session cookie; there is no cookie for a cross-site request to ride. |

`station_register` / `station_shift` are **not** exempt — they use
`_staff_business` (i.e. `user_id`) and are protected.

**Forms.** I scanned every `<form>` in `templates/*.html`: 48 POST
forms; 45 carry `csrf_token`/`hidden_csrf_field()`, and the 3 without
are exactly `login.html`, `register.html`, `support.html`, all exempt.
No non-exempt POST form is missing a token.

**fetch / XHR / JSON.** `base.html` renders
`<meta name="csrf-token">` and installs a same-origin shim that adds
`X-CSRF-Token` to `fetch` and `XMLHttpRequest` unsafe methods and
injects the hidden field into any POST form without one. The
cross-origin guard (`url` starts with `/` or the page origin) means
third-party calls are untouched, so legitimate JSON and cross-origin
requests are not broken. The server accepts the header or the form
field identically.

**Fail-safe.** Missing, unsigned, wrong-session, wrong-format, and
expired tokens all return 400 (tests `test_status_post_without_a_token_is_refused`,
`test_malformed_and_wrong_session_tokens_are_rejected`,
`test_expired_token_is_rejected_at_the_route`).

**Recovery routes.** `forgot_password` and `reset_password` are
deliberately **not** in the global exemption set. They are enforced
unconditionally, even when anonymous, by Phase 1.6A's
`_password_recovery_csrf` hook. The two hooks compose correctly
(recovery hook registered first, global hook second; double
enforcement on an authenticated recovery POST is harmless).

---

## 4. External callback security — VERIFIED (one finding fixed)

### PayDunya IPN / callback — `paydunya_ipn` (app.py L12595)
The callback body is **not trusted**. The handler extracts only a
`token` and calls `process_paydunya_payment(token)` (L12032), which:

1. Resolves the order by `Order.payment_token == token`.
2. Calls `confirm_paydunya_payment(token)` (L11774) — a credentialed
   server-side `GET {PAYDUNYA_CONFIRM_URL}/{token}` with the PayDunya
   master/private/token headers. **The paid decision comes from this
   authoritative response, never from the callback body.**
3. Cross-checks the verified invoice's `custom_data` against the
   resolved order/tenant (`_paydunya_custom_data_matches_order`,
   L11970): a mismatch refuses the write and logs it.
4. Takes a row lock (`with_for_update().populate_existing()`),
   re-reads, and replays idempotently if already paid.
5. Refuses cancelled orders; verifies the `Payment` row's
   `business_id` matches the order; avoids stealing another order's
   `transaction_id`; handles `IntegrityError`.

`services/payments/paydunya.py::verify_callback_hash` exists but is
**unwired**; this is not a gap — the server-side confirm call is a
stronger control than a shared-secret callback hash, and it is the
mechanism this repo actually uses. The return route (`paydunya_return`,
GET) is also keyed by the secret token and goes through the same
authoritative confirm. No order can be marked paid without genuine
PayDunya confirmation. Covered by
`test_audit_p0_p1_regressions.py` (idempotent replay, wrong-tenant
refusal, wrong-order refusal, failed payment, cancelled order,
production demo-payment gate).

Residual (informational): the IPN response echoes `order_id` to a
caller who already knows the secret payment token; the token is a
server-generated random secret, so this is acceptable.

### WhatsApp webhook — `whatsapp_webhook` (app.py L9670)
POST bodies are verified with HMAC-SHA256 of the **raw request body**
using `META_APP_SECRET`, compared with `hmac.compare_digest`, and the
handler **fails closed** when the secret is unset
(`verify_whatsapp_webhook_signature`, L9613). Verification runs before
`request.get_json()`, so the raw body is intact. Replay/tenant
association is handled by the turn-level idempotency and number→
business resolution downstream (covered by
`test_turn_level_idempotency.py`,
`test_whatsapp_voice_ingress_regressions.py`,
`test_whatsapp_idempotency.py`, `test_whatsapp_message_lease.py`).

**Finding (Low) — FIXED this session.** The GET subscription handshake
compared `token == WHATSAPP_VERIFY_TOKEN` with `==`. When the env var
was unset (`""`), a caller presenting an empty `hub.verify_token` would
satisfy it, and the attacker-controlled `hub.challenge` was echoed as
HTML. Fixed in `app.py`:

```python
if (
    WHATSAPP_VERIFY_TOKEN
    and mode == "subscribe"
    and token
    and hmac.compare_digest(str(token), str(WHATSAPP_VERIFY_TOKEN))
):
    return challenge, 200
return "Verification failed", 403
```

Three regression tests added to
`test_whatsapp_voice_ingress_regressions.py`: correct token echoes the
challenge; wrong token 403; unconfigured token fails closed for both an
empty and a non-empty presented token. No provider header, signature,
or payload field was invented; the mechanism matches Meta's documented
`hub.*` handshake, which the repository already implemented.

---

## 5. Phase 1.6A residual risks — shared-infrastructure impact

Read from `PHASE_1_6A_PASSWORD_RECOVERY_2026-10-17.md` §11. Mapping to
Phase 1.5R/shared infrastructure:

| # | 1.6A residual risk | Touches shared infra? | Action |
|---|---|---|---|
| 1 | SMTP outage user-invisible | No (recovery-only) | None |
| 2 | Reset token in URL | No (recovery-only) | None |
| 3 | Rate limiting is per process | **Yes** — shared rate-limiting infra | Documented (§7). Any future login limiter inherits the N-worker caveat. |
| 4 | Password floor unchanged | No | None |
| 5 | No session revocation elsewhere | **Yes** — shared auth infra | Documented; architectural, out of Phase 1.5R scope |
| 6 | No reset of compromised mailbox | No | None |
| 7 | No audit row | No | None |
| 8 | Timing enumeration | No | None |
| 9 | Concurrent resets (no row lock) | Reference to the **order** row-lock helper | The order service already uses `lock_order_for_update`; recovery does not. Recovery-only fix — documented, not edited. |
| 10 | `orders.html` undefined CSS classes | **Phase 1.5R-owned** | **FIXED** (§1) |

Deployment note with a shared-security consequence: `csrf.py` falls
back to `SECRET_KEY` to sign CSRF tokens. Rotating `SECRET_KEY`
invalidates in-flight CSRF tokens (users see a 400 and must reload),
exactly as it invalidates in-flight reset links. Deployments that want
to rotate independently can set `ORDER_MGMT_CSRF_SECRET_KEY`. No edit
made; recorded here for the integrator.

---

## 6. Regression testing — EXACT COMMANDS AND RESULTS

Interpreter:
`/home/Kamsi/projects/AI-Business-Platform/AI-Business-Platform-main/.venv/bin/python`
Python 3.14.4, Flask 3.1.3, pytest 9.1.1. `backend/conftest.py` forces
an isolated in-memory SQLite database; no production database is
touched.

Focused runs (during the audit):

```
pytest test_order_management_security.py test_frontend_design_system.py test_frontend_render.py -q
    → 97 passed

pytest test_menu_management.py test_menu_import.py test_restaurant_onboarding.py -q
    → 356 passed

pytest test_phase1_operations.py test_operations_dashboard.py -q
    → 246 passed

pytest test_order_contract_regressions.py test_order_concurrency.py \
       test_ordering_reliability.py test_pending_order_empty_modify.py \
       test_order_pipeline.py -q
    → 114 passed

pytest test_audit_p0_p1_regressions.py test_turn_level_idempotency.py -q
    → 108 passed

pytest test_whatsapp_voice_ingress_regressions.py test_password_recovery.py -q
    → 65 passed (before the 3 new handshake tests)

pytest test_production_migration_fresh_db.py \
       test_cleanup_diagnostic_test_artifacts.py -q
    → 11 passed, 1 skipped

pytest test_agent_regression.py test_ai_grounding_regressions.py \
       test_classifier.py test_menu_full_request_parity.py \
       test_whatsapp_idempotency.py test_whatsapp_message_lease.py \
       test_whatsapp_voice_note.py -q
    → 216 passed, 2 skipped

pytest test_multimodal_foundation.py test_response_modality.py \
       test_voice_chatterbox.py test_provider_failover.py \
       test_provider_resilience.py test_openrouter.py \
       test_recommendation_evaluation.py test_recommendation_guardrails.py \
       test_health_endpoint.py test_customer_memory_reliability.py -q
    → 188 passed, 1 skipped

pytest test_live_voice_check.py -q
    → 11 passed
```

**Authoritative full-suite run against the final tree:**

```
$ .venv/bin/python -m pytest -p no:cacheprovider -q
1415 passed, 4 skipped, 164 warnings in 392.25s (0:06:32)
```

- 0 failures.
- Test count increased by 3 this session (the new handshake tests).
- The earlier full run before this session's edits was 1412 passed,
  4 skipped; the delta is exactly the three added tests.

**The 4 skips (all intentional / environment-bound, none fabricated):**

1. `test_production_migration_fresh_db.py:215` — PostgreSQL fresh-DB
   migration NOT verified in this run (`BOTIFY_MIGRATION_TEST_DATABASE_URL`
   not set). See §7.
2. `test_openrouter.py:15` — `OPENROUTER_API_KEY` not configured.
3. `test_menu_full_request_parity.py:783` (×2) — phrasing intentionally
   resolved by the model fallback.

No failures were pre-existing, new, or unrelated — the suite is green.

---

## 7. Unresolved risks, blockers, and integration steps

1. **PostgreSQL fresh-database migration unverified (blocker for full
   sign-off, documented).** The only test that exercises the migration
   plan end-to-end against real PostgreSQL skips without
   `BOTIFY_MIGRATION_TEST_DATABASE_URL`. The new
   `upgrade_order_idempotency_schema.py` was verified by hand against a
   throwaway SQLite database (idempotent on re-run; column + index
   present; multiple NULL keys allowed; duplicate non-null key rejected;
   `db.create_all()` produces the same index name), and it was executed
   through `run_production_migrations.py` by the file-SQLite conftest
   path with no error. It is **not** verified against PostgreSQL in
   this environment.
2. **Login / registration are CSRF-exempt (Low).** Documented design
   choice: login CSRF (forcing a victim into an attacker's session) is
   a distinct, low-severity class; `login` calls `session.clear()` before
   setting `user_id`, which closes session fixation. There is **no
   rate limiting on `login`/`register`** either. Closing login CSRF
   means adding `hidden_csrf_field()` to `login.html`/`register.html`
   and removing them from `CSRF_EXEMPT_ENDPOINTS`. **Do not edit:
   `login.html` is shared with Phase 1.6A.** Proposed integration:
   Phase 1.6A/B adds the token fields; Agent 1 removes the exemptions
   and adds the tests.
3. **No server-side login rate limiting (Low/Medium, shared infra).**
   Only the password-recovery path is rate limited, and that limiter is
   per-process (1.6A risk #3). A real edge limiter is the recommended
   fix; out of Phase 1.5R scope.
4. **`SECRET_KEY` rotation invalidates in-flight CSRF tokens (Info).**
   Documented in §5; set `ORDER_MGMT_CSRF_SECRET_KEY` to decouple.
5. **No session revocation (Info, shared auth).** 1.6A risk #5;
   architectural, out of scope.

No unresolved **blocker** prevents Phase 1.5R completion: the design
system failure is resolved, the in-scope security properties are
verified, and the full relevant suite passes. Items 1–5 are documented
gaps, not regressions.

---

## 8. Completion criteria

- [x] Known design-system failure resolved and shown to be a genuine
  fix, not a weakened assertion.
- [x] Order-management authorization / tenant isolation verified.
- [x] Global CSRF hook, exemptions, and all POST forms verified.
- [x] PayDunya and WhatsApp callback authenticity mechanisms verified;
  one low-severity handshake defect fixed with tests.
- [x] Phase 1.6A residual risks mapped to shared infrastructure.
- [x] Relevant regressions pass: **1415 passed, 4 skipped, 0 failed**.
- [x] Remaining blockers/gaps explicitly documented.
