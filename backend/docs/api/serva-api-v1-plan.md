# Serva API v1 — Lovable frontend integration plan

## Migration rule
Keep the existing Flask server-rendered dashboard, login, WhatsApp webhook, and PayDunya callback routes operational. Add /api/v1 endpoints in parallel; migrate the Lovable UI screen-by-screen. Do not convert existing HTML routes wholesale or duplicate AI ordering/payment business logic.

## Audited baseline
- Flask app currently registers 55 non-static routes and has 4 legacy /api routes.
- Existing authentication uses Flask's signed session cookie with session["user_id"].
- Current security settings include HttpOnly, SameSite=Lax, CSRF protection, 12-hour bounded permanent sessions, rate-limit hooks, request IDs, security headers, and private/no-store response caching for authenticated/API routes.
- Dashboard and legacy API handlers check business ownership; child resources must also be scoped to the owned tenant.
- Existing CSRF tests require protection for browser/session-authenticated POST routes.
- No blueprints existed before the initial v1 layer.

## Implemented foundation endpoints

| Method | Endpoint | Purpose | Auth | Mutation |
|---|---|---|---|
| GET | /api/v1/me | Current safe user profile | Serva session | No |
| GET | /api/v1/businesses | List only current user's restaurants and safe settings | Serva session | No |

These endpoints omit password hashes, Meta tokens, PayDunya credentials, and other secrets.

## Proposed endpoint groups

### Business and dashboard
- GET /api/v1/businesses/{business_id} — restaurant profile, branding, locale, currency, timezone, order acceptance settings.
- GET /api/v1/businesses/{business_id}/dashboard-summary — KPIs based on current dashboard calculations.

### Menu
- GET /api/v1/businesses/{business_id}/menu — paginated menu list and availability.
- POST /api/v1/businesses/{business_id}/menu — validated create.
- PATCH /api/v1/businesses/{business_id}/menu/{menu_id} — tenant-owned update.
- DELETE /api/v1/businesses/{business_id}/menu/{menu_id} — tenant-owned delete.

### Orders
- GET /api/v1/businesses/{business_id}/orders — filters, pagination, safe order snapshots.
- GET /api/v1/businesses/{business_id}/orders/{order_id} — tenant-scoped detail.
- PATCH /api/v1/businesses/{business_id}/orders/{order_id}/status — existing lifecycle transition service.
- POST /api/v1/businesses/{business_id}/orders/{order_id}/acknowledge — reuse live-order semantics.
- POST /api/v1/businesses/{business_id}/orders/{order_id}/paydunya — real PayDunya invoice creation only.

### Customers and inbox
- GET /api/v1/businesses/{business_id}/customers — paginated tenant customers.
- GET /api/v1/businesses/{business_id}/customers/{customer_id} — tenant profile and history.
- GET /api/v1/businesses/{business_id}/inbox — reuse human supervision data.
- POST /api/v1/businesses/{business_id}/customers/{customer_id}/takeover — CSRF protected.
- POST /api/v1/businesses/{business_id}/conversations/{conversation_id}/reply — CSRF protected; validate conversation/customer/business ownership.

### AI and provider integrations
- POST /api/v1/businesses/{business_id}/agent/chat — adapt existing run_agent/customer history flow; no second agent implementation.
- Keep Meta webhook at /webhook/whatsapp with Meta signature verification, separate from browser session auth.
- Keep PayDunya IPN signature validation and CSRF exemption separate from dashboard API auth.

## Authentication and deployment
### Phase 1: same-origin/reverse proxy (recommended)
Serve Lovable-built assets separately but proxy /api/v1/* through the same public origin as Flask. Retain Serva session cookies and CSRF tokens; avoid cross-origin credential complexity while API matures.

### Phase 2: separate origins (only if necessary)
Decide and implement auth deliberately. If retaining session cookies, use exact allowlisted origins, credentialed CORS, secure cookie attributes, CSRF bootstrap/header flow, and browser preflight/cookie tests. Never wildcard origins with credentials. CORS is not authentication.

## API conventions
- Success: {"success": true, ...}
- Error: {"success": false, "error": "...", "request_id": "..."} where safe.
- 401 unauthenticated, 404 missing/foreign tenant/resource, 400 invalid payload, 409 invalid lifecycle state, 429 rate limit, 500/503 safe server/provider errors.
- Validate JSON type, payload size, required fields, numeric bounds, pagination limits, and enums.
- Scope every query and mutation by authenticated owner and tenant. Never trust client-supplied business/customer/order IDs without ownership checks.
- Use existing services for menu, lifecycle, inventory, allergen, AI, and payment logic.
- Keep session-authenticated mutations CSRF protected; provider callbacks use provider-specific signature/authentication.
- Add idempotency to side-effecting endpoints where retries could duplicate orders or invoices.
- Never return stack traces, prompts, tokens, or provider secrets.

## Implementation order
1. Initial v1 blueprint and /me, /businesses, with isolated tests. (Foundation added; tests being run.)
2. Business detail + dashboard summary, extracting safe serializers.
3. Menu reads then validated writes.
4. Order list/detail then lifecycle mutations through existing services.
5. Customer/inbox endpoints with resource-level tenant tests.
6. Agent chat and payment initiation adapters.
7. OpenAPI 3.1 and generated Lovable/TypeScript client types.
8. Lovable UI against staging: auth, CSRF, tenant isolation, error/loading, browser network tests.
9. Deploy same-origin reverse proxy first; separate origins only if requirements demand it.

## Exclusions
- No frontend direct database or Lovable-managed replacement database.
- No frontend payment-state changes; paid status requires actual PayDunya confirmation/IPN.
- No mock payment success/failure.
- No wildcard CORS.
- No destructive migration or existing HTML route replacement in the initial API foundation.

## Progress update — menu management API
- Completed: tenant-scoped menu create (`POST`), partial update (`PATCH`), delete (`DELETE`), shared menu item serializer with configured add-ons, payload validation, safe commit/rollback handling, and OpenAPI/integration contract updates.
- Mutations use Serva session auth and Flask-WTF CSRF protection. Test clients must first obtain a CSRF token from the existing login page and send it in `X-CSRFToken`.
- Tests cover valid CRUD, partial updates, add-on normalization, authentication, cross-tenant isolation, unknown fields, content type/body type, invalid prices/types/add-ons, and rollback/no mutation on invalid update.
- Existing menu, inventory, allergen, and ordering logic is preserved; API does not duplicate order/payment/inventory business rules.
- Next: order detail and status transition API using the existing order lifecycle route/service; inspect its state machine and staff acknowledgement rules before implementation.

## Progress update — order read/operations API
- Completed: tenant-scoped order detail, legal lifecycle status mutation, and idempotent pending-order acknowledgement endpoints.
- Status updates call the existing `transition_order` service and therefore retain lifecycle validation and inventory consume/release behavior. Fulfillment learning remains best-effort after terminal delivery.
- No API input can mutate `payment_status`, `is_paid`, PayDunya token, or transaction ID. Payment is still handled by real PayDunya flow/IPN.
- Added regression coverage for order detail, pending acknowledgement idempotency, accepted transition, invalid transition/legacy Completed, auth, tenant isolation, CSRF enforcement, and invalid payloads.
- Next phase: customer CRM and conversation/inbox reads; audit Customer/Conversation models and existing takeover/reply semantics before adding endpoints.

## Progress update — customer CRM, inbox and supervision
- Completed: paginated customer list, customer detail with bounded orders/conversations/preferences, pending human inbox, customer takeover mutation, and staff reply adapter to the existing WhatsApp durable outbox.
- Tenant joins are explicit: Customer.business_id checked; Conversation.customer_id checked against that customer; inbox filters through Customer.business_id; preferences filter both customer_id and business_id.
- Human reply checks `human_pending` state and original WhatsAppMessage status, commits durable delivery-pending state before invoking the current outbox worker, and retains automatic retry behavior if provider delivery fails.
- No fake WhatsApp delivery result or payment behavior introduced.
- Added tests for CRM stats/detail and tenant separation, takeover type/auth/CSRF/ownership, inbox pending filtering, outbox reply success and invalid/foreign references.
- Next phase: settings and integrations API read/update. Audit BusinessSettings, WhatsApp provider configuration, PayDunya credential/config handling, secret masking, and current validation before exposing anything writable.

## Progress update — settings and integration readiness
- Completed: tenant-owned settings read and validated partial update; provider integration readiness/status endpoint with secret masking.
- Settings API preserves omitted fields and reuses current currency-change protection, delivery-zone/opening-hours parsers, timezone validation, and established tax/fulfilment/currency constraints.
- Integration API reports configured flags and the tenant Meta phone-number ID only; no token/key values or external connection claims. No credential update endpoint exposed because secrets are deployment environment config, not tenant-editable dashboard fields.
- PayDunya status remains provider-controlled; payment is not configurable as a frontend mutation and paid state remains verified provider confirmation/IPN only.
- Added tests for partial preservation, secret masking, invalid values, currency history lock, auth, tenant isolation, and provider readiness metadata.
- Next phase: analytics and operational report endpoints. Audit available source tables, paid-only rules, date/timezone semantics and query costs before exposing chart/report aggregates.

## Progress update — analytics/reporting
- Completed: bounded `GET /businesses/{business_id}/analytics?days=N` with date range, order count/status, paid-only revenue, paid order count, average paid order value, local-date revenue chart and top ten paid items.
- Requested period clamps to 7–365 days; chart timestamps convert from stored UTC to business timezone before local date grouping.
- Tests verify unpaid revenue excluded, local midnight/date placement, old orders outside range, max-range clamp, auth and tenant isolation.
- Next phase: API contract audit, remaining endpoint review and test hardening. No direct provider credential management or payment mutation is planned for dashboard API.

## Progress update — allergen safety visibility
- Completed: tenant-scoped read-only allergen catalogue, base/add-on assessments, and safety coverage report endpoint.
- Reuses the authoritative `build_allergen_coverage_report` and modifier normalization. Unknown/missing assessment state remains incomplete; risk classifications are unchanged.
- Added tests for tenant scope, authentication, and missing/unknown data reporting as incomplete rather than safe.
- Allergen write APIs remain intentionally deferred pending a separate review of audit events, verification metadata and service transaction rules.


## API v1 phase audit — implementation inventory (2026-12-10)

### Implemented and tested in this phase
- Authenticated profile and owned-business listing/detail.
- Tenant-scoped menu list/create/partial-update/delete; validated finite prices, descriptions/categories, availability and configured add-ons; update removes stale add-on allergen assessments with audit records.
- Order list/detail, legal status transitions through `services.order_lifecycle`, idempotent pending-order acknowledgement.
- Customer list/detail, paid-spend/order/conversation aggregates, bounded order/conversation/preference history.
- Human pending inbox, takeover toggle, staff reply queued through existing WhatsApp durable outbox/lease delivery path.
- Tenant business settings read/partial update with currency history guard, delivery-zone/opening-hours validation, timezone/tax/fulfilment/color/logo constraints.
- Integration readiness status for Meta WhatsApp and PayDunya; no secrets returned, no provider credentials writable through API.
- Bounded 7–365-day analytics; paid-only revenue, local-date grouping, order status, top items.
- Read-only allergen catalogue/assessment/coverage endpoint; unknown or missing assessments remain incomplete.
- Owner-only AI playground adapter added under API v1; it calls the existing playground handler, uses the synthetic test customer, retains conversation history, and disables order mutations through the existing request-local ContextVar.
- OpenAPI 3.1 updated to 20 paths, 24 schemas and all internal component references resolve.

### Explicitly not implemented / deferred
- Allergen catalogue and assessment write APIs; existing owner UI/services remain authoritative.
- Provider credential rotation/connect/disconnect flows and external connection validation; secrets remain deployment configuration.
- Order creation/payment checkout API, refunds, reconciliation overrides or any API ability to mark Paid. PayDunya checkout/confirmation/IPN remains untouched and payment status read-only.
- Customer creation/deletion, memory editing/forget APIs, conversation delete/close, agent prompt/provider tuning endpoints.
- A live customer-facing agent endpoint is intentionally not exposed; the added v1 chat endpoint is the owner-only safe playground and disables order mutations.
- Staff roles, assignment, multi-user authorization beyond current owner-only model.
- Public webhook API or client tokens; current session cookie + CSRF pattern is for authenticated same-origin dashboard.
- Automated live Meta/PayDunya smoke tests; current integration API reports configuration/readiness flags only.

### Release gates still required before dashboard production launch
1. Run browser/React integration against staging HTTPS and verify session bootstrap, CSRF header, cookie SameSite/Secure behavior, CORS only if cross-origin.
2. Run endpoint security review with a full tenant matrix and confirm all mutations fail without valid session + CSRF.
3. Validate API response shapes with generated TypeScript types/OpenAPI tooling; add schema response checks to CI.
4. Load/performance test pagination and analytics on a large tenant; add indexes if measured query plans require them.
5. Load/performance test the newly added endpoint rate limits and 64 KiB API write body cap in staging; confirm retry-after behavior and operational tuning.
6. Confirm staff reply outbox concurrency and duplicate-submit behavior under simultaneous browser requests; current API relies on the existing message lease/state guard.
7. Review whether order/customer identifiers and phone/address fields need finer permissions or redaction in staff roles when roles are implemented.
8. Decide and implement API versioning/deprecation policy, structured request IDs/logging, and consistent 400/404/409/500 response contract.
9. Test settings update atomicity with failed commit and currency migration cases; ensure no unexpected default-row creation when payload validation fails.
10. Add API-level allergen writes only after dedicated audit-event, verification-source, and stale-assessment lifecycle tests.

### API write protection audit fix
- Added shared database/Redis-backed endpoint + client-IP rate limits for menu, settings, order lifecycle/acknowledgement, customer takeover, staff replies, and AI playground mutations. Production uses the existing fail-closed rate limiter; test environment disables it as configured.
- Central JSON request parsing now rejects API write bodies over 64 KiB before parsing. Added regression for oversized menu-write payloads.
- API foundation suite after protection changes: 27 passed; full backend suite: **507 passed, 3 skipped**.

### Integration readiness audit fix
- Corrected WhatsApp inbound readiness to require tenant phone-number ID, Meta app signing secret, and webhook verify token. The prior boolean omitted the verify token even though the live webhook verification handler requires it, so it could report an incomplete setup as ready.
- Added a regression proving inbound readiness falls to false when the verify token is absent.

### Additional settings audit fix
- Fixed a transaction side effect in settings PATCH: when a legacy business has no settings row, the API now uses an unsaved default object during validation and inserts it only after the payload passes all checks.
- Added a regression proving invalid settings do not create a row and valid settings can create/update it.
- API foundation suite after this fix: 25 passed. Full backend suite rerun is required before final checkpoint.

### Current validation
- Full backend suite: **504 passed, 3 skipped** (`pytest -q --ignore=test_openrouter.py`).
- Focused API, settings, order, menu, allergen, WhatsApp and PayDunya security regression group: **174 passed** before final minor audit cleanup; API foundation/allergen focused tests passed again after cleanup.
- Python compile, `git diff --check`, OpenAPI YAML parse and component reference validation all passed.
- Tests use configured safe test setup; no live production order/payment/tenant records were modified.
