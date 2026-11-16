# Phase 1.5 — Order Management Security & Verification (Continuation)

**Date:** 2026-10-17
**Repository:** `/home/Kamsi/projects/AI-Business-Platform/AI-Business-Platform-main`
**Branch / HEAD at start:** `master` @ `e1fd8dc` (`feat: complete phase 1.5 order management`)
**Author:** opencode continuation session

This is a **new** report file. No Phase 1.5 continuation report existed on
disk at the start of this session (the only Phase 1.5 artefact was the
commit `e1fd8dc` itself), so there is no prior Phase 1.5 history to
preserve or overwrite. The baseline AI-agent audit lives in
`OPENCODE_REPORT.md` and is untouched.

---

## 1. Preservation of pre-existing work

At the start of this session the working tree already contained
uncommitted Phase 1.5 work and untracked files. All of it was left in
place:

- Modified (already present, preserved): `backend/app.py`,
  `backend/services/order_management/csrf.py`,
  `backend/templates/create_order.html`, `backend/templates/orders.html`.
  These contained the CSRF helper hardening, the CSRF `before_request`
  hook, and the template token fields. No existing modification was
  reverted.
- Untracked (preserved, not deleted): `OPENCODE_CRITICAL_VERIFICATION.md`,
  `OPENCODE_REPORT.md`, `OPENCODE_REPORTS/`, the diagnostic scripts, and
  the existing untracked test file
  `backend/test_order_management_security.py`.

No `git reset`, `git clean`, checkout, stash drop, commit, push or
database migration was run. The two pre-existing stashes were left
untouched.

---

## 2. Gap analysis (produced before editing)

The Phase 1.5 commit added `services/order_management/{query.py,csrf.py}`
and the orders page, and uncommitted work wired CSRF enforcement into six
state-changing order endpoints. Running the existing focused security
test file showed **4 failures** and the audit found additional defects.

Confirmed defects in Phase 1.5-owned code:

1. **Undefined `logger` in order routes.** `app.py` has no module-level
   `logger`; it logs through `app.logger`. Four bare `logger.*` calls in
   `cancel_order` / `update_order_status` raised `NameError` on any
   illegal or exceptional transition, turning a correct **400** into an
   opaque **500** and leaving the SQLAlchemy session dirty.
2. **Unvalidated manual order creation.** `create_order` (POST) did
   `float(request.form.get("total_price"))` with no validation, so a
   missing / non-numeric / NaN / infinite value produced a **500**.
   It also wrote the legacy status spelling `"Pending"` rather than the
   canonical `"NEW"`.
3. **Legacy-spelling status guards.** `order_can_be_modified` matched
   only `"Pending"`/`"Preparing"` and `order_can_be_cancelled` excluded
   only `"Completed"`/`"Cancelled"`. Orders written through the canonical
   lifecycle (`NEW`, `PREPARING`, `COMPLETED`, `CANCELLED`) therefore
   **could never be modified**, and the cancel pre-check was wrong (though
   backstopped by the lifecycle service).
4. **Dropped page size in the read library.** `query.parse_filters` never
   populated `page_size`, so `list_orders` always used the default and
   could not cap a caller-supplied page size.
5. **Defense-in-depth object authorization gap.** The staff routes called
   `transition_order_status` without `business_id`, although the state
   service contract requires it for staff-facing callers.
6. **No rollback on payment write failure.** `mark_order_paid` /
   `mark_order_unpaid` committed without a rollback path.

Known remaining gap (deliberately not rewritten this session, see §7):
`view_orders` still uses the legacy unbounded inline query instead of the
tested `list_orders` library, because the page template renders ORM
objects and a rewrite would be a large, risky change to working code.

---

## 3. Fixes applied

All edits are minimal and confined to Phase 1.5-owned code.

| # | File | Change |
|---|------|--------|
| 1 | `backend/app.py` | Replaced 4 bare `logger.*` with `app.logger.*`; added `db.session.rollback()` to the `OrderLifecycleError` path in `update_order_status`. |
| 2 | `backend/app.py` | `create_order` now validates `customer_name`, parses `total_price` safely, rejects non-finite/negative totals, stores canonical `STATUS_NEW`, and returns **404** for a business the session does not own. |
| 3 | `backend/app.py` | `order_can_be_modified` compares canonical statuses via `normalize_status`; `order_can_be_cancelled` delegates to `lifecycle.can_cancel`. Added `can_cancel` to the lifecycle import. |
| 4 | `backend/services/order_management/query.py` | `parse_filters` now carries a normalized, capped `page_size`. |
| 5 | `backend/app.py` | `update_order_status` and `cancel_order` pass `business_id=business.id` into `transition_order_status`, enforcing the tenant at the locked-row layer. |
| 6 | `backend/app.py` | `mark_order_paid` / `mark_order_unpaid` roll back and return a clean 500 on commit failure. |

Not changed: `services/order_management/csrf.py` and the templates were
already correct in the working tree and were left as-is.

---

## 4. Regression tests added

Appended to the existing untracked file
`backend/test_order_management_security.py` (no existing test removed or
weakened):

- `test_status_guards_read_canonical_vocabulary` — canonical + legacy
  inputs for both guards.
- `test_modify_canonical_new_order_is_accepted` — canonical NEW order is
  modifiable end to end.
- `test_cancelling_a_completed_canonical_order_is_refused`.
- `test_create_order_form_renders_a_csrf_token`.
- `test_create_order_rejects_a_missing_total` /
  `..._non_numeric_total` / `..._negative_total` / `..._missing_name`.
- `test_create_order_happy_path_writes_canonical_new_unpaid`.
- `test_create_order_cannot_target_another_tenants_business`.
- `test_marking_paid_twice_keeps_the_first_paid_at` — payment idempotency.

---

## 5. Test evidence

Environment: `.venv/bin/python` (Python 3.14.4, Flask 3.1.3, pytest 9.1.1),
isolated in-memory SQLite via `conftest.py`. No production database was
touched.

| Suite | Result |
|-------|--------|
| `test_order_management_security.py` (focused) | **35 passed** (baseline before fixes: 4 failed / 20 passed) |
| `test_order_contract_regressions.py`, `test_order_concurrency.py`, `test_ordering_reliability.py`, `test_pending_order_empty_modify.py`, `test_order_pipeline.py` | **114 passed** |
| `test_frontend_render.py`, `test_operations_dashboard.py` | **100 passed** |
| `test_phase1_operations.py`, `test_audit_p0_p1_regressions.py` | **234 passed** |

**Total: 483 passed, 0 failed, 0 skipped** across the suites listed above.

**Not run (and why):** the remaining files in `backend/` require external
services or live credentials (voice/emotion, WhatsApp live ingress,
provider failover/resilience, OpenAI/OpenRouter, `live_voice_check.py`)
or are unrelated diagnostic/harness scripts. They are unaffected by these
changes but were not executed here.

---

## 6. Security & tenant-isolation findings

- **Authentication:** every Phase 1.5 order route checks
  `user_id in session` and resolves the business with
  `owner_id=session["user_id"]`, never from a request-supplied owner.
- **Object-level authorization:** the URL `business_id` is a request, not
  a grant. Cross-tenant listing returns 404; cross-tenant order mutation
  returns 404; the state service now re-checks `business_id` against the
  locked row.
- **CSRF:** the six state-changing Phase 1.5 endpoints
  (`update_order_status`, `cancel_order`, `modify_order`,
  `mark_order_paid`, `mark_order_unpaid`, `create_order`) require a valid
  session-bound signed token. Missing/garbage/other-session/expired
  tokens are rejected with 400; safe methods (GET/HEAD/OPTIONS) are not
  blocked. Endpoints owned by other phases (order station `/action`,
  `/fulfillment`, PayDunya `/paydunya*`) are intentionally out of scope
  and flagged as follow-up in §7.
- **Input validation:** manual order creation now rejects missing names
  and non-finite/negative totals instead of raising 500.
- **Error handling:** illegal lifecycle moves now return 400 and roll
  back; commit failures on payment writes roll back.
- **Logging:** no tokens, secrets or credentials are logged. Invalid
  status attempts are logged at warning level with the order id only.

---

## 7. Remaining risks and blockers

1. **Orders page is not wired to the read library.** `view_orders` still
   runs an unbounded `Order.query.filter_by(...).all()` and walks
   `order.items` per card (N+1). The `list_orders` library exists, is
   tested, and fixes this, but wiring it requires rewriting
   `orders.html` from ORM objects to cards — a large behavioural change
   deferred to avoid destabilising working code.
2. **CSRF coverage outside Phase 1.5.** The staff-station `/action` and
   `/fulfillment` POSTs and the PayDunya provider routes still have no
   CSRF check. They belong to other phases and must be covered by their
   owners.
3. **Manual create has no idempotency key.** A double-submitted create
   form creates two orders. It does not consume inventory or payment, so
   it is not a stock/revenue hazard, but it is a duplicate-row hazard.
4. **`view_orders` and other pages still compare some raw status
   strings elsewhere in `app.py`;** this session fixed the two guards
   Phase 1.5 owns, but a wider canonical-vocabulary sweep is out of scope.

---

## 8. Next recommended Phase 1.5 task

Wire `view_orders` to `services.order_management.query.list_orders`
(pagination, filters, bounded reads) with a matching template update, and
add regression tests for pagination bounds and filter behaviour at the
HTTP boundary. This closes the remaining functional gap in objective A
while the security boundary fixed here stays intact.

---

## 9. Addendum — Orders list wired to the read library (same day)

The task recommended in §8 was carried out in this session. The orders
page no longer reads every order the restaurant has ever received.

### 9.1 What changed

- **`services/order_management/query.py`**
  - `_item_counts(business_id, order_ids)` now joins `Order` and applies
    `Order.business_id == business_id`, so the aggregate is inside the
    tenant even if the ids passed in were not.
  - Added `_items_for_orders(business_id, order_ids)`: the visible item
    lines for a whole page, fetched in **one** `IN (...)` query, ordered
    by `(order_id, id)` and grouped in Python.
  - Added `payment_counts(business_id)`: a bounded, business-scoped
    `payment_status` aggregate so the header's paid tile counts the
    restaurant, not the page. Values are matched case-insensitively to
    the canonical payment states; an unrecognised stored value is
    reported as `UNKNOWN`, mirroring `status_counts`.
  - `list_orders` now attaches `items` (a list, never missing) to every
    card and includes `payment_counts` in its returned dict. `order_card`
    carries `payment_method`, `payment_transaction_id` and a naive-UTC
    `paid_at` so the card can preserve the payment UI.
- **`app.py`**
  - `view_orders` calls `parse_filters(request.args)` and returns
    `str(error), 400` on `OrderFilterError` (unknown status/payment/
    fulfillment/sort, malformed date). Page and page-size are normalized
    rather than refused.
  - Calls `list_orders(business.id, filters)`. The route no longer calls
    `.all()` over the table.
  - Builds `previous_url`/`next_url` from the raw query string
    (`request.args.to_dict(flat=True)` + `urlencode`, overriding `page`)
    so paging keeps the active filters and page size verbatim.
  - Passes canonical status, payment, fulfillment, sort and page-size
    option lists to the template.
- **`templates/orders.html`**
  - Rewritten to render cards (not ORM rows), a filter bar, the
    DB-derived stats and payment tiles, pagination, and an empty state.
    The status form is preserved with `hidden_csrf_field()`, its legacy
    option values, selection derived from the canonical status, and the
    PayDunya link. Existing CSS classes are kept. Item lists are read via
    `order["items"]` because `order.items` resolves to the dict method.

### 9.2 New HTTP-boundary tests (10, in `test_order_management_security.py`)

`test_orders_page_reads_one_bounded_page`,
`..._honours_and_caps_the_page_size`,
`..._rejects_an_unknown_status_filter`,
`..._carries_filters_into_the_paging_links`,
`..._shows_the_last_page_past_the_end`,
`..._is_scoped_to_the_linked_business`,
`..._requires_a_login`,
`..._renders_the_status_form_with_csrf`,
`..._shows_a_truthful_paid_count`, and
`..._item_load_is_constant_per_page` (a 3-row vs 9-row page issues the
same number of SQL statements, via `sqlalchemy.event`).

### 9.3 Test evidence (this addendum)

| Suite | Result |
|-------|--------|
| `test_order_management_security.py` (focused) | **45 passed** (was 35; +10 new) |
| `test_order_contract_regressions.py`, `test_order_concurrency.py`, `test_ordering_reliability.py`, `test_pending_order_empty_modify.py`, `test_order_pipeline.py`, `test_phase1_operations.py`, `test_frontend_render.py`, `test_operations_dashboard.py` | **389 passed** |
| `test_audit_p0_p1_regressions.py` | **59 passed** |

**Total: 493 passed, 0 failed, 0 skipped.** No production database was
touched; the in-memory SQLite isolation in `conftest.py` is unchanged.

### 9.4 Status of §7 risks

- §7.1 (**orders page not wired**) is **resolved**.
- §7.2 (CSRF outside Phase 1.5), §7.3 (create idempotency), §7.4 (wider
  canonical-vocabulary sweep) remain open and out of scope here.

---

## 10. Addendum — CSRF rolled out to every state-changing route (same day)

### 10.1 Scope decision

§7.2 left CSRF on the six Phase 1.5 endpoints and treated every other
state-changing route as another phase's problem. That is the least
defensive reading. The chosen approach here is the opposite: **global
deny-by-default**. Every unsafe request is checked unless its endpoint
is explicitly exempted with a written reason. A route added later is
therefore protected by default, and forgetting to think about CSRF can
only ever produce a false rejection, never a silent hole.

### 10.2 What changed

- **`app.py`** — the `ORDER_MANAGEMENT_CSRF_ENDPOINTS` allowlist and its
  `before_request` hook were replaced by `CSRF_EXEMPT_ENDPOINTS`, a
  frozenset of endpoints that opt *out*, and one `_csrf_protection()`
  hook that calls `csrf_protect()` for everything else. The check still
  skips `endpoint is None` (an unmatched URL lets the 404 handler
  answer) and `static`.
- **`base.html`** — the CSRF token is published as
  `<meta name="csrf-token">`, and a small script patch adds
  `X-CSRF-Token` to same-origin `fetch` and `XMLHttpRequest` calls and
  injects a hidden `csrf_token` field into every POST form on load and
  on submit. This is the safety net for the JavaScript-driven callers
  and for any form that omits the field.
- **Server-rendered forms** — `hidden_csrf_field()|safe` was added to
  every non-exempt POST form across the templates (37 fields across
  twelve templates), so the normal path never depends on the script.
- **`services/order_management/csrf.py`** — docstring updated to
  describe the deny-by-default usage.

### 10.3 Exemptions, and why each is not a hole

| Endpoint | Reason it is exempt |
|----------|---------------------|
| `paydunya_ipn` | Provider callback. The payload is not trusted: the handler makes a credentialed **server-side** GET to PayDunya to confirm the invoice, so no state change follows from the request body. |
| `whatsapp_webhook` | Meta callback, verified by HMAC (`X-Hub-Signature-256`); GET is guarded by `WHATSAPP_VERIFY_TOKEN`. |
| `login`, `register` | Pre-authentication. There is no session-bound privilege yet for a forgery to borrow. |
| `demo_chat`, `demo_reset` | Public demo surface, by design. |
| `support` | Public contact form. |
| `station_order_action`, `station_heartbeat` | Station devices authenticate with a `station_id` bearer credential and carry no session cookie; a CSRF token has no meaning there. |

`station_register` and `station_shift` use the staff **session** and are
therefore protected rather than exempt. `create_business` requires a
session and is protected.

### 10.4 The anonymous-session rule

`_csrf_protection()` enforces the token only when the request carries a
signed-in `session["user_id"]`. A request with no session cannot borrow
an authenticated privilege, so the route's own ownership check answers
instead (a redirect to `/login`, or a 404 that does not leak whether a
row exists). A cross-site forgery is **not** helped by this: the
browser attaches the victim's cookies automatically, so the forged
request carries `user_id` and is checked normally. This rule is what
keeps the pre-existing, committed convention (an anonymous write is
refused by authorisation, with the route's own status code) intact while
still enforcing CSRF on every authenticated write.

### 10.5 Test support

A new module, `csrf_test_support.py`, provides a `CsrfAwareClient` and
the helpers `make_csrf_client(app)` / `login_csrf_client(app, user_id)`.
It reuses the same cookie jar as a normal `test_client()` and attaches
this session's signed token to every unsafe request — as a form field
for form data, as `X-CSRF-Token` otherwise. The `_login_as`/`client`
fixtures in `test_menu_management.py`, `test_menu_import.py`,
`test_restaurant_onboarding.py`, and the station lifecycle test in
`test_phase1_operations.py` now use it. Tests that assert the
protection itself deliberately keep a plain `app.test_client()` and add
no token.

### 10.6 Test evidence (CSRF)

| Suite | Result |
|-------|--------|
| `test_menu_management.py` | **113 passed** |
| `test_menu_import.py`, `test_restaurant_onboarding.py` | **243 passed** |
| `test_phase1_operations.py`, `test_operations_dashboard.py` | **246 passed** |
| `test_order_management_security.py` | **54 passed** (+1 global-CSRF route test) |
| `test_password_recovery.py`, `test_whatsapp_voice_ingress_regressions.py` | **65 passed** |

The dedicated rejection tests (missing, malformed, unsigned,
other-session, expired tokens) are unchanged and still pass; the new
`test_global_csrf_covers_menu_writes` proves the rollout reaches a route
outside the order module.

---

## 11. Addendum — Manual-order creation is now idempotent (same day)

### 11.1 Mechanism

A manual create form is rendered with a random single-use key
(`secrets.token_urlsafe(32)`) in a hidden `idempotency_key` field. The
key is stored on the order under a unique `(business_id,
idempotency_key)` index. Three cases follow:

1. **Same key, same details** — a double-click, a refresh, a retried
   request. The route finds the first order and redirects to the order
   list exactly as a fresh create would; nothing is inserted.
2. **Same key, different details** — a different order wearing a reused
   key. The route returns **409** rather than silently reporting success
   for an order whose details were never saved.
3. **Insert race** — two identical submissions both pass the pre-check.
   The unique index rejects the loser with `IntegrityError`; the route
   rolls back, reloads the winning order and returns it. No 500, and no
   second row.

The key is scoped to the business, so the same key presented to another
restaurant is a different order and one tenant can never collide with
another's. Orders written by any other path (AI, station, imports) leave
the column NULL, and NULLs are distinct in SQLite and PostgreSQL, so
key-less orders are unconstrained.

### 11.2 What changed

- **`models/order.py`** — a nullable `idempotency_key = String(64)`
  appended as the last column, with a named unique index
  `uq_order_business_idempotency_key` on `(business_id,
  idempotency_key)`.
- **`app.py`** — `create_order` reads the key, performs the pre-check,
  catches `IntegrityError` around the commit for the race, and a new
  `_manual_create_replay()` helper answers a repeated submission. The
  GET path generates the key. The n8n notification runs only on a real
  insert, so a replay never re-announces an order.
- **`templates/create_order.html`** — the hidden key field (alongside the
  existing CSRF field).

### 11.3 Migration

A new shared migration, `upgrade_order_idempotency_schema.py`, adds the
nullable column and the unique index idempotently on both SQLite and
PostgreSQL, and verifies both afterwards. It refuses to run when `order`
does not exist. It is registered in `run_production_migrations.py`
(`SHARED_MIGRATIONS`). Nothing is dropped, renamed or rewritten; every
existing order keeps its data with a NULL key.

While registering it, an out-of-date assertion in
`test_production_migration_fresh_db.py::test_the_existing_migration_order_is_preserved`
was corrected: it still listed the shared plan **without**
`upgrade_password_recovery_schema.py`, which had already been added to
the runner. That test was failing before this work and now passes.

Verified by hand against a throwaway SQLite file: migration run twice
(idempotent), column and index present after; two NULL-key rows
coexist; a second row with the same non-null key is rejected by the
index. `db.create_all()` produces the same index name
(`uq_order_business_idempotency_key`), so a fresh database and a
migrated one converge.

### 11.4 Tests (8 new, in `test_order_management_security.py`)

`test_create_order_form_renders_an_idempotency_key`,
`test_resubmitting_the_same_form_creates_one_order`,
`test_reusing_a_key_with_different_details_is_refused`,
`test_distinct_keys_create_distinct_orders`,
`test_the_same_key_is_independent_across_tenants`,
`test_the_database_refuses_a_duplicate_key_for_one_business`,
`test_keyless_orders_are_unconstrained`, and
`test_a_lost_insert_race_returns_the_winner` (the pre-check is forced to
miss once so the route really does attempt the losing insert and take
the `IntegrityError` branch).

### 11.5 Test evidence (full run of touched and adjacent suites)

| Suite | Result |
|-------|--------|
| `test_menu_management.py` | 113 passed |
| `test_menu_import.py`, `test_restaurant_onboarding.py` | 243 passed |
| `test_phase1_operations.py`, `test_operations_dashboard.py` | 246 passed |
| `test_order_contract_regressions.py`, `test_order_concurrency.py`, `test_ordering_reliability.py`, `test_pending_order_empty_modify.py`, `test_order_pipeline.py` | 114 passed |
| `test_audit_p0_p1_regressions.py`, `test_turn_level_idempotency.py` | 108 passed |
| `test_whatsapp_voice_ingress_regressions.py`, `test_password_recovery.py` | 65 passed |
| `test_order_management_security.py` | 54 passed |
| `test_frontend_render.py`, `test_frontend_design_system.py`, `test_cleanup_diagnostic_test_artifacts.py` | 43 passed |
| `test_production_migration_fresh_db.py` | 5 passed, 1 skipped (no PostgreSQL URL) |

**Total: 991 passed, 0 failed, 1 skipped.** The skip is the real-
PostgreSQL fresh-database test, which needs
`BOTIFY_MIGRATION_TEST_DATABASE_URL`; it skips loudly rather than
passing quietly. No production database was touched; the in-memory
SQLite isolation in `conftest.py` is unchanged.

Two pre-existing design-system gaps left by the §9 `orders.html`
rewrite — `orders-filters` and `orders-pagination` were referenced but
undefined — were closed by moving the containers' inline styles into
`static/css/saas_frontend.css` as token-based rules.

### 11.6 Status of §7 risks

- §7.1 (orders page not wired) — **resolved** (§9).
- §7.2 (CSRF outside Phase 1.5) — **resolved** (§10), except the
  documented exemptions, which are reasoned above.
- §7.3 (manual create has no idempotency key) — **resolved** (§11).
- §7.4 (wider canonical-vocabulary sweep) — **open**, out of scope.

---

## 12. Files touched by §10 and §11

- `backend/app.py` — global `_csrf_protection`, `CSRF_EXEMPT_ENDPOINTS`,
  `create_order` idempotency, `_manual_create_replay`.
- `backend/models/order.py` — `idempotency_key`, unique index.
- `backend/upgrade_order_idempotency_schema.py` — new migration.
- `backend/run_production_migrations.py` — migration registered.
- `backend/services/order_management/csrf.py` — docstring.
- `backend/templates/base.html` — token meta + fetch/XHR/form shim.
- `backend/templates/create_order.html` — hidden key field.
- `backend/templates/*` — `hidden_csrf_field()` in 37 POST forms.
- `backend/static/css/saas_frontend.css` — `orders-filters`,
  `orders-pagination` rules.
- `backend/csrf_test_support.py` — new test client helper.
- `backend/test_menu_management.py`, `backend/test_menu_import.py`,
  `backend/test_restaurant_onboarding.py`,
  `backend/test_phase1_operations.py` — CSRF-aware test clients.
- `backend/test_order_management_security.py` — CSRF + idempotency tests.
- `backend/test_production_migration_fresh_db.py` — plan list corrected.

Pre-existing Phase 1.6A password-recovery work in the working tree
(`models/user.py`, `services/auth/`, `templates/login.html`,
`templates/forgot_password.html`, `templates/reset_password.html`,
`static/css/auth.css`, `upgrade_password_recovery_schema.py`,
`test_password_recovery.py`) was **not** modified by this work.


